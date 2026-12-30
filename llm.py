# llm.py — Handles OpenAI API calls for filing classification, summarization,
# and signal analysis. Used by Stage 3 of the filtering pipeline, by
# test_prompt.py, and by the signal analysis feature on the dashboard.

import json
import os
from openai import OpenAI
import openai
from config import (
    OPENAI_API_KEY, LLM_MODEL, LLM_MODEL_PREMIUM, LLM_MODEL_JUDGE, LLM_SERVICE_TIER,
    PROMPTS_DIR, ACTIVE_PROMPT, MODELS_WITHOUT_TEMPERATURE, MAX_JUDGE_CHARS,
)


# Seconds to wait on a single API request before giving up and retrying.
# Without this the SDK inherits an effectively unbounded socket wait: a gap
# backfill once sat inside one hung request for 16 hours, mid-batch, with no
# error and no progress. A stalled call must fail loudly, not park the run.
OPENAI_TIMEOUT_SECONDS = float(os.getenv("OPENAI_TIMEOUT_SECONDS", "180"))
OPENAI_MAX_RETRIES = int(os.getenv("OPENAI_MAX_RETRIES", "3"))
# How long one Flex attempt may take before the call falls back to standard.
# Deliberately short, and with the SDK's own retries off for the Flex attempt:
# on 2026-09-24 congested Flex judge calls sat for 30+ minutes — a 600s timeout
# times four SDK attempts is 40 minutes before any fallback — and a whole
# re-score stalled behind them. Two minutes, then pay standard for that call.
OPENAI_FLEX_TIMEOUT_SECONDS = float(os.getenv("OPENAI_FLEX_TIMEOUT_SECONDS", "120"))

# Flex failures (busy, slow) per model before the rest of the run skips Flex
# for it. Congestion tends to persist; probing it on every call just adds two
# minutes to each one.
FLEX_FAILURES_BEFORE_STANDARD = int(os.getenv("FLEX_FAILURES_BEFORE_STANDARD", "3"))


class OutOfCredits(RuntimeError):
    """The OpenAI account can't pay for the call.

    Not a per-filing failure, so it must not be handled like one. From
    2026-09-14 every extraction returned "429 — You have no credits
    remaining"; each was caught as an ordinary failure, the filing was stored
    with a keyword summary and no verdict, and the daily job went green for
    ten days while 273 8-Ks never reached the inbox. Raised instead of
    returning None so the run stops and fails loudly.
    """


def _is_out_of_credits(error):
    """True for OpenAI's quota/billing refusal, as opposed to a rate limit
    that clears on retry. Both arrive as HTTP 429; only the code differs."""
    codes = {getattr(error, "code", None)}
    body = getattr(error, "body", None)
    if isinstance(body, dict):
        codes.add(body.get("code"))
        if isinstance(body.get("error"), dict):
            codes.add(body["error"].get("code"))
    if codes & _OUT_OF_CREDIT_CODES:
        return True
    text = str(error).lower()
    return (any(code in text for code in _OUT_OF_CREDIT_CODES)
            or "no credits remaining" in text or "exceeded your current quota" in text)


# insufficient_quota is the classic code; credit_balance_exhausted is the one
# OpenAI documents for a prepaid balance at zero.
_OUT_OF_CREDIT_CODES = {"insufficient_quota", "credit_balance_exhausted"}


def _raise_if_out_of_credits(error, model):
    if _is_out_of_credits(error):
        raise OutOfCredits(
            f"OpenAI account is out of credits (model={model}). Add credits at "
            f"https://platform.openai.com/settings/organization/billing and re-run."
        ) from error


def _client(timeout=None, max_retries=None):
    """The one place an OpenAI client is constructed.

    Every call site shares the same timeout and retry budget, so a network
    stall costs one filing instead of the whole run.
    """
    return OpenAI(
        api_key=OPENAI_API_KEY,
        timeout=timeout or OPENAI_TIMEOUT_SECONDS,
        max_retries=OPENAI_MAX_RETRIES if max_retries is None else max_retries,
    )


# Learned during a run, so each costs one failed call rather than one per
# filing: models that turned out not to offer the flex tier, and models that
# turned out to reject an explicit temperature (a new generation may, like
# GPT-5.6 does, without anyone updating MODELS_WITHOUT_TEMPERATURE first).
_FLEX_UNSUPPORTED = set()
_NO_TEMPERATURE = set()
_FLEX_FAILURES = {}


def _is_capacity_error(error):
    """Flex's "busy" (429 Resource Unavailable), a timeout, or an overloaded
    server: worth one retry at standard processing. Called only after the
    out-of-credits check, which also arrives as a 429."""
    return isinstance(error, (openai.RateLimitError, openai.APITimeoutError,
                              openai.InternalServerError))


def _create(messages, model, json_mode=True):
    """chat.completions.create with the cheapest tier that works.

    Tries LLM_SERVICE_TIER (flex) first. Falls back to standard processing
    for this call when flex is busy or slow, and for the rest of the run when
    the model doesn't offer flex. Raises OutOfCredits for an empty account —
    never retried, never downgraded into a per-filing failure.
    """
    tier = LLM_SERVICE_TIER if LLM_SERVICE_TIER and model not in _FLEX_UNSUPPORTED else None
    for _ in range(4):
        kwargs = _chat_kwargs(model, json_mode=json_mode)
        try:
            if tier:
                # No SDK retries on the Flex attempt: a busy or slow Flex tier
                # falls straight through to standard below.
                return _client(timeout=OPENAI_FLEX_TIMEOUT_SECONDS, max_retries=0
                               ).chat.completions.create(
                    messages=messages, service_tier=tier, **kwargs)
            return _client().chat.completions.create(messages=messages, **kwargs)
        except Exception as e:
            _raise_if_out_of_credits(e, model)
            text = str(e).lower()
            if "temperature" in kwargs and "temperature" in text:
                _NO_TEMPERATURE.add(model)
                print(f"    [LLM] {model} rejects temperature — omitting it", flush=True)
                continue
            if tier and ("service_tier" in text or "service tier" in text):
                _FLEX_UNSUPPORTED.add(model)
                print(f"    [LLM] {model} has no {tier} tier — using standard", flush=True)
                tier = None
                continue
            if tier and _is_capacity_error(e):
                failures = _FLEX_FAILURES[model] = _FLEX_FAILURES.get(model, 0) + 1
                if failures >= FLEX_FAILURES_BEFORE_STANDARD:
                    _FLEX_UNSUPPORTED.add(model)
                    print(f"    [LLM] {tier} failed {failures}x for {model} — standard "
                          f"for the rest of this run", flush=True)
                else:
                    print(f"    [LLM] {tier} unavailable for {model} ({type(e).__name__}) "
                          f"— retrying at standard", flush=True)
                tier = None
                continue
            raise
    raise RuntimeError(f"no working request shape for {model}")


def _chat_kwargs(model, json_mode=True):
    """Build the call kwargs for a model, minus anything it rejects.

    The GPT-5.6 family returns a hard 400 for an explicit temperature — only
    its default is allowed. Encoding that here means the pipeline can move
    between model generations by changing an env var, instead of discovering
    the incompatibility as a run of failed extractions in production.
    """
    kwargs = {"model": model}
    if not str(model).startswith(MODELS_WITHOUT_TEMPERATURE) and model not in _NO_TEMPERATURE:
        kwargs["temperature"] = 0
    if json_mode:
        kwargs["response_format"] = {"type": "json_object"}
    return kwargs


def _load_prompt(prompt_file=None):
    """Load a prompt template from the prompts/ folder.

    Args:
        prompt_file: Filename like "prompt_v1.txt". Uses ACTIVE_PROMPT from config if None.

    Returns:
        The prompt template string with {filing_text} placeholder
    """
    if prompt_file is None:
        prompt_file = ACTIVE_PROMPT

    path = os.path.join(PROMPTS_DIR, prompt_file)
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def classify_and_summarize(filing_text, prompt_file=None, model=None):
    """Send a filing to the LLM for classification and summarization.

    Args:
        filing_text: The plain text content of the 8-K filing
        prompt_file: Which prompt file to use (default: ACTIVE_PROMPT from config)
        model: Which model to use (default: LLM_MODEL from config). Pass a model
               name like "gpt-6.1-sol" to override for premium analysis.

    Returns:
        Dictionary with keys: relevant, category, subcategory, summary
        Returns None if the API call fails. Raises OutOfCredits when the
        account can't pay — that is the run's problem, not this filing's.
    """
    # Use the default model from config unless a specific one was requested
    use_model = model or LLM_MODEL

    # Load the prompt template and plug in the filing text
    template = _load_prompt(prompt_file)
    prompt = template.replace("{filing_text}", filing_text)

    try:
        response = _create([{"role": "user", "content": prompt}], use_model)

        # Parse the JSON response
        result = json.loads(response.choices[0].message.content)

        # Track token usage (useful for cost monitoring)
        usage = response.usage
        result["_tokens_in"] = usage.prompt_tokens
        result["_tokens_out"] = usage.completion_tokens
        result["_service_tier"] = getattr(response, "service_tier", None)

        return result

    except OutOfCredits:
        raise
    except Exception as e:
        _raise_if_out_of_credits(e, use_model)
        # Include model, text length, and full error repr so Render logs reveal
        # whether it's a 400 (bad model/params), 401 (auth), 429 (rate/quota), etc.
        print(f"    LLM call failed [model={use_model}, text_len={len(filing_text)}]: {type(e).__name__}: {e!r}", flush=True)
        return None


def judge_filing(payload, model=None, prompt_file="prompt_judge.txt"):
    """Weigh an already-detected filing and write the investor's one-liner.

    This runs only on filings the detectors already flagged, which is what
    keeps it affordable: it explains and ranks, it does not discover. It gets
    the facts, the market context, the typed signals, the user's standing
    rules, and a few of their past labels — everything the old on-demand
    "signal analysis" got, except automatically and before the user looks.

    Args:
        payload: the JSON-serializable dict rendered into the prompt.
        model: override (default LLM_MODEL_JUDGE).

    Returns the parsed judgment dict with token counts attached, or None on
    failure — callers fall back to the detector-derived verdict rather than
    dropping the filing. Raises OutOfCredits when the account can't pay.
    """
    use_model = model or LLM_MODEL_JUDGE
    template = _load_prompt(prompt_file)
    prompt = template.replace("{payload}", json.dumps(payload, indent=2, default=str))

    try:
        response = _create([{"role": "user", "content": prompt}], use_model)
        result = json.loads(response.choices[0].message.content)
        usage = response.usage
        result["_tokens_in"] = usage.prompt_tokens
        result["_tokens_out"] = usage.completion_tokens
        result["_model"] = use_model
        result["_service_tier"] = getattr(response, "service_tier", None)
        return result
    except OutOfCredits:
        raise
    except Exception as e:
        _raise_if_out_of_credits(e, use_model)
        print(f"    Judge call failed [model={use_model}]: {type(e).__name__}: {e!r}", flush=True)
        return None


def deep_analyze(filing_text, model=None):
    """Send a filing to the LLM for comprehensive investor analysis.

    Unlike classify_and_summarize() which returns structured JSON for
    classification, this returns free-form text with section headers
    (Executive Summary, Bullish/Bearish Signals, etc.) for rich display.

    Args:
        filing_text: The plain text content of the 8-K filing
        model: Which model to use (default: LLM_MODEL_PREMIUM)

    Returns:
        Dictionary with keys: analysis (str), _tokens_in (int), _tokens_out (int)
        Returns None if the API call fails
    """
    use_model = model or LLM_MODEL_PREMIUM

    # Load the deep analysis prompt (separate from the classification prompt)
    template = _load_prompt("prompt_deep_analysis.txt")
    prompt = template.replace("{filing_text}", filing_text)

    try:
        client = _client()

        response = client.chat.completions.create(
            messages=[{"role": "user", "content": prompt}],
            **_chat_kwargs(use_model, json_mode=False),
        )

        usage = response.usage
        return {
            "analysis": response.choices[0].message.content,
            "_tokens_in": usage.prompt_tokens,
            "_tokens_out": usage.completion_tokens,
        }

    except Exception as e:
        print(f"    Deep analysis LLM call failed: {e}")
        return None


# Default model for signal analysis. Now uses Chat Completions (no web_search
# needed) since context is pre-gathered, so any model works. This is the most
# judgment-heavy call in the app — worth a frontier-tier model. Env-overridable
# (LLM_MODEL_SIGNAL) so it can be tuned from Render without a code change.
LLM_MODEL_SIGNAL = os.environ.get("LLM_MODEL_SIGNAL", "gpt-6.2-sol")

# Model for the web search pre-step — must support web_search in Responses API.
# gpt-6.1-terra was confirmed to run a real search on 2026-12-30. Change it
# only after confirming the new model supports the web_search tool, or news
# context silently degrades.
LLM_MODEL_WEB_SEARCH = "gpt-6.1-terra"


def web_search_context(company, ticker):
    """Search the web for recent company news to enrich signal analysis.

    Makes a focused Responses API call with web_search so the model
    actually searches (short prompt = nothing else to prioritize over
    searching). Results get injected into the signal analysis context block.

    Args:
        company: Company name (e.g., "Apple Inc.")
        ticker: Stock ticker (e.g., "AAPL")

    Returns:
        Dictionary with keys: context (str), _tokens_in (int), _tokens_out (int)
        Returns None if the API call fails
    """
    # Build a short, search-focused prompt — the model has nothing to do
    # except search, so it will actually use the web_search tool
    search_query = f"{company} ({ticker})" if ticker else company
    prompt = (
        f"Search for recent significant news about {search_query} from the "
        f"past 3 months. Include: M&A activity, regulatory actions, earnings "
        f"surprises, guidance changes, product launches, executive changes, "
        f"restatements, lawsuits, or analyst upgrades/downgrades.\n\n"
        f"Return only factual headlines with brief one-line descriptions. "
        f"No analysis or commentary — just the facts. If nothing significant "
        f"found, say 'No significant recent news found.'"
    )

    try:
        client = _client()

        response = client.responses.create(
            model=LLM_MODEL_WEB_SEARCH,
            tools=[{"type": "web_search"}],
            input=prompt,
        )

        usage = response.usage
        return {
            "context": response.output_text,
            "_tokens_in": usage.input_tokens,
            "_tokens_out": usage.output_tokens,
        }

    except Exception as e:
        print(f"    Web search context call failed: {e}")
        return None


def signal_analyze(filing_text, context_block, model=None, prompt_version="v1"):
    """Run skeptical buy-side signal analysis on a filing.

    Uses Chat Completions (not Responses API) since all context — departure
    history, web search results, market data — is pre-gathered and injected
    into the context block before this function is called.

    Args:
        filing_text: The plain text content of the 8-K filing
        context_block: Pre-formatted string with company context (ticker,
                       market cap, stock price, earnings date, comp details,
                       departure history, and optionally web search results)
        model: Which model to use (default: LLM_MODEL_SIGNAL)
        prompt_version: "v1" for original prompt, "v2" for hardened prompt
                        with data quality gates and broader filing type coverage.

    Returns:
        Dictionary with keys: analysis (str), _tokens_in (int), _tokens_out (int)
        Returns None if the API call fails
    """
    use_model = model or LLM_MODEL_SIGNAL

    # Pick the prompt file based on version toggle
    prompt_file = "prompt_signal_analysis_v2.txt" if prompt_version == "v2" else "prompt_signal_analysis.txt"
    template = _load_prompt(prompt_file)
    prompt = template.replace("{filing_text}", filing_text)
    prompt = prompt.replace("{context_block}", context_block)

    try:
        client = _client()

        # Chat Completions — all context is already in the prompt, no tools needed
        response = client.chat.completions.create(
            messages=[{"role": "user", "content": prompt}],
            **_chat_kwargs(use_model, json_mode=False),
        )

        usage = response.usage
        return {
            "analysis": response.choices[0].message.content,
            "_tokens_in": usage.prompt_tokens,
            "_tokens_out": usage.completion_tokens,
        }

    except Exception as e:
        print(f"    Signal analysis LLM call failed: {e}")
        return None


def extract_departures(filing_snippet, filed_date, model=None):
    """Extract executive departures from an Item 5.02 filing snippet.

    Args:
        filing_snippet: text of (or starting with) the Item 5.02 section
        filed_date: the filing's filed_date as fallback when the snippet
                    doesn't state an effective departure date
        model: override LLM model (default: LLM_MODEL from config)

    Returns:
        Dict: {"departures": [...], "error": bool, "_tokens_in": int, "_tokens_out": int}
        Each departure: {"date", "person", "position", "reason"}.
    """
    use_model = model or LLM_MODEL

    template = _load_prompt("prompt_departures.txt")
    prompt = template.replace("{filing_text}", filing_snippet or "").replace("{filed_date}", filed_date or "")

    try:
        client = _client()
        # No json_mode: this prompt asks for a bare JSON array, which the
        # object-only json_object mode would reject.
        response = client.chat.completions.create(
            messages=[{"role": "user", "content": prompt}],
            **_chat_kwargs(use_model, json_mode=False),
        )
        raw = response.choices[0].message.content or ""
        usage = response.usage

        # Strip markdown code fences if the model added them despite instructions
        cleaned = raw.strip()
        if cleaned.startswith("```"):
            cleaned = cleaned.split("\n", 1)[1] if "\n" in cleaned else cleaned[3:]
            if cleaned.endswith("```"):
                cleaned = cleaned[:-3]
            cleaned = cleaned.strip()

        try:
            parsed = json.loads(cleaned)
        except json.JSONDecodeError:
            print(f"    extract_departures: JSON parse failed. Raw: {raw[:200]!r}", flush=True)
            return {
                "departures": [],
                "error": True,
                "_tokens_in": usage.prompt_tokens,
                "_tokens_out": usage.completion_tokens,
            }

        # Be lenient: accept either a bare list or {"departures": [...]}
        if isinstance(parsed, dict) and "departures" in parsed:
            departures = parsed["departures"]
        elif isinstance(parsed, list):
            departures = parsed
        else:
            departures = []

        # Drop any entries that aren't well-formed dicts
        departures = [d for d in departures if isinstance(d, dict) and d.get("person")]

        return {
            "departures": departures,
            "error": False,
            "_tokens_in": usage.prompt_tokens,
            "_tokens_out": usage.completion_tokens,
        }

    except Exception as e:
        print(f"    extract_departures failed [model={use_model}]: {type(e).__name__}: {e!r}", flush=True)
        return {"departures": [], "error": True, "_tokens_in": 0, "_tokens_out": 0}
