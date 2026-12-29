# CLAUDE.md: 8-K Filing Analyzer

This file tells you how to work in this project. It routes you to the right files
instead of containing every detail.

## 1. Orient

A **signal scanner**, not a filing reader and not an event finder. It reads SEC
8-K filings (and Form 4 grants) through one lens: **what does this reveal about
insiders' incentives, knowledge or beliefs, and so about the company's
prospects?** Put plainly: is the stock more likely to go up or down over the
next 7, 30 and 90 days? It ranks the filings that answer that and hides the
rest. The reader is a generalist analyst hunting longs and shorts. Live at
https://eightk-analyzer.onrender.com.

In scope: any new or changed incentive, and any change to a practice or
procedure that has no good simple explanation. There are many such patterns.
Two families are built so far (every signal type is listed in
`config/signal_weights.json`):

- **BEARISH — insiders losing confidence:** sudden C-suite exits (CEO/CFO/CAO
  matter most), no successor named, terminations for cause, acknowledged
  disagreements, departure clusters, and the loudest tell — an executive who
  **forfeits unvested comp** to leave.
- **BULLISH — board conviction via comp design:** vesting hurdles requiring
  real appreciation from today's price, off-cycle or oversized grants, grants
  dated just before a scheduled report, comp shifted to long-vesting at-risk
  equity, and pay tied to a **specific disclosed goal** (a named event, a
  quantity, a named financial figure) rather than to a metric.

These two are examples, not the boundary. A new signal type is welcome when it
passes the lens above and the precision bar below. The judge
(`prompts/prompt_judge.txt`) weighs anything in a filing's facts through this
lens, but it only reads filings whose detected signals pass the judge gate
(`judge_gate` in `config/signal_weights.json`). A pattern with no detector is
weighed only when it rides along on such a filing; to be found on its own it
still needs a detector.

The governing constraint: **precision over recall.** A signal that fires on a
quarter of all filings is worse than no signal, because it trains the user to
stop trusting the feed. That is what killed the previous version.

| Element | Definition | Location |
| --- | --- | --- |
| Work | Each weekday, rank new filings by what they reveal about insiders and prospects; hide the rest | `daily.py`, `pipeline.py`, `.github/workflows/daily.yml` |
| Input | SEC filings from EDGAR, plus context (price, market cap, earnings dates, the company's own grant and departure history) and the user's signal/noise labels | `fetcher.py`, `context.py`, `form4.py`, `labels.py` |
| Output | Ranked inbox on the live site (DEEP_LOOK / MONITOR / PASS, direction, one-line reason), a daily digest, and a scorecard of price vs. SPY at 7/30/90 days | `templates/inbox.html`, `digest.py`, `outcomes.py` |
| Key Standard | Precision over recall: a filing surfaces only with a named signal and an evidence sentence saying why it shifts the odds on the stock | `signals.py`, `evaluate.py` |

## 2. Guardrails

### How to work with the user

- The user does not read code. Explain every code finding in plain English,
  in short chunks, one idea at a time.
- Never copy secrets, API keys or anything from `.env` into a file or a
  message. This repo is **public**.

Proceed without asking, but say in one or two plain sentences what you are
doing:

- GitHub work: commits, pushes, pull requests, and running the workflows in
  `.github/workflows/`, including the ones that score or re-score rows in the
  live database. That is their job.
- A push to `main` redeploys the live site on Render. Say so when you do it.
- Before a run that spends OpenAI money, state the expected cost first.

Ask before:

- Changing anything directly on Render (settings, environment variables,
  suspending or resuming the service).
- Deleting data from the live database, or changing it by hand outside the
  project's own scripts and workflows.

### What "dry run" means here

- `backtest.py --dry-run` prints a dollar estimate and spends nothing.
- `rescore.py --dry-run` and `reanalyze.py --dry-run` print counts and write
  nothing.
- `daily.py --dry-run` is **not** free. It only holds back the digest email.
  It still fetches filings, pays for model calls and writes to the database.
- `form4.py --dry-run` still pays for the judge unless `--no-judge` is added.
  Dry run only skips saving the rows.
- `backfill.py` and `bakeoff.py` have no dry run.
- A dry run that reports zero filings or $0 on the local copy means it found
  nothing to look at, not that the real run is free.

### The local database is not the live one

`filings.db` in this folder is an old local copy. With no `DATABASE_URL` set,
`evaluate.py`, `rescore.py` and `reanalyze.py` read that copy, so their
answers say little about the live site. For the live data, run
`.github/workflows/rescore.yml` or `.github/workflows/reanalyze.yml` with
`dry_run` ticked. In the rescore workflow that box starts ticked; in the
reanalyze workflow it starts unticked, so tick it. The checks in the Playbooks table mean the
live workflow unless a row says otherwise.

Re-running `.github/workflows/daily.yml` sends the digest unless its
`dry_run` box is ticked. Say so before you run it.

### Never add a second analysis path

filter.py, app.run_resummarize and
app.run_retry_missing_summaries each used to carry their own copy of the field
mapping. They drifted, and the retry path silently lost market-target
detection for months. Everything goes through `pipeline.analyze_filing`.

### Rules that have cost real time

#### Database compatibility (SQLite local, PostgreSQL on Render)
- `sqlite3.Row` supports `row["key"]` but **not** `.get()`. PostgreSQL rows
  come back as real dicts, which do. Convert with `dict(row)` before using
  `.get()`. This has caused production bugs three separate times.
- Placeholders differ (`?` vs `%s`) — always use `_placeholder()`.
- `RETURNING id` on Postgres vs `cursor.lastrowid` on SQLite.
- `NOW() - INTERVAL 'n hours'` vs `datetime('now', '-n hours')`.
- The local test fixture is SQLite-only, so none of the above is covered by
  the default suite. `tests/test_postgres_parity.py` runs in CI against a real
  Postgres — add to it when you touch SQL.

#### Extraction fields: "mentions X" is a trap
An 8-K that *mentions* a concept is not an 8-K where that thing *happened*.
Both instances of this pattern produced false positives on 20%+ of filings:

- Item 5.02 **requires** companies to state whether a departure involved a
  disagreement, so nearly every one says "was not the result of any
  disagreement". The word is not the event.
- Every employment agreement **defines** "Cause" as a contractual term, so
  the phrase appears in filings where nobody was fired.

- Nearly every award vests on "performance goals" or "revenue and EBITDA
  targets". That names a metric. `milestone_goals` lists a goal only when the
  filing states it (FDA approval of X, the 500th store, $1B of revenue), and
  `signals._specific_goals` drops "to be established", redacted, and
  "90% of budget" goals that slip through. The first production run added
  three more: cash-bonus duty lists and budget scorecards, peer-percentile
  ranks, and unquantified "other" goals (find a successor, get a plan
  approved). Cash bonuses now count only regulatory or product outcomes.

Name extraction fields for the event (`disagreement_disclosed`,
`terminated_for_cause`), never for the mention — and guard in code too.

#### A signal needs its event in THIS filing
Context signals (departure clusters, company grant history) describe the
company, not the filing. In week one, DEPARTURE_CLUSTER fired on appointment-
only filings and director retirements purely because the company had
history, and OFF_CYCLE_GRANT fired on every new-hire package and severance
payment. 40% of analyzed filings landed in MONITOR. A context signal must be
anchored to an event actually disclosed here — an officer exit, a
discretionary equity grant — or it is company trivia, not a reason to read.

#### null ≠ false
In extraction output, `null` means the filing was silent and `false` means the
filing said no. Detectors must not fire on silence — asserting "no successor
named" because a filing didn't discuss succession puts a scary badge on a
filing that never made the claim.

#### A run-level failure must stop the run
From 2026-09-14 the OpenAI account was out of credits. Every extraction was
caught as an ordinary per-filing failure, stored with a keyword summary and
no verdict, and the daily job went green for ten days while 273 8-Ks never
reached the inbox. `llm.OutOfCredits` now propagates through
`pipeline.analyze_filing` and turns into `IngestBlocked` (red run, watermark
held). A failure that every later filing will hit too is the run's problem —
don't catch it per filing.

#### Scoring an old filing: context as of its date
`context.build_context` uses today's quote, market cap, earnings calendar,
8-K history and grant history. For a filing more than
`POINT_IN_TIME_AFTER_DAYS` old (a backfill or reanalyze) it rebuilds each of
those as of the filing date instead, and uses None where it can't — never
today's value. Without that a backtest scores hindsight: a restatement filed
months later, grants that hadn't happened, a hurdle measured against a price
the stock only reached afterwards. Context prices are **nominal**
(`price_history.closes(..., nominal=True)`) because a hurdle is a dollar
figure; outcome returns use adjusted closes.

#### Windows console
`config.py` reconfigures stdout/stderr to UTF-8 with `errors="replace"`. A
single `✓` in a boot-time print used to kill every CLI with
UnicodeEncodeError before it did any work. Real errors must be loud; a
decorative glyph must never be one of them.

#### Backfills run on Actions, not on a laptop

`backfill.py --start --end` fills a hole (8-Ks then Form 4s); `reanalyze.py`
scores rows an older pipeline version stored, which a backfill *cannot* reach
because Stage 1c dedupe skips accession numbers already stored with text.
Both are wired into `.github/workflows/backfill.yml` (workflow_dispatch,
sharing the daily job's concurrency group so the two never fight for SEC's
rate limit).

Run them there. The 2026-08-20 → 09-03 window was lost twice locally: once to
an OpenAI request with no timeout (now `llm._client()`, 180s, 3 retries), once
to the machine entering Modern Standby mid-run, which freezes the process on
a database socket the server has already dropped. Both failures look
identical from the log's last line — compare the file's **mtime** to now.

## 3. Playbooks

| Request | Required input | Process | Output destination | Check |
| --- | --- | --- | --- | --- |
| A signal fires too often, or missed a filing | `signals.py`, `config/signal_weights.json` | Change the detector or its weights; bump `PIPELINE_VERSION` when weights change | Same files | `.github/workflows/rescore.yml` with `dry_run` ticked, then read what fired on real filings |
| Add a new kind of signal | `signals.py`, `prompts/prompt_v4.txt`, `prompts/prompt_judge.txt` | Name the field for the event, not the mention; anchor it to an event in this filing; bump `PIPELINE_VERSION` | `signals.py`, `config/signal_weights.json`, `prompts/` | `.github/workflows/rescore.yml` with `dry_run` ticked, then read what fired on real filings. Stored rows lack a brand-new extraction field, so "no change" can mean the rows need re-extracting, not that the detector is wrong |
| Change what is pulled out of a filing | `prompts/prompt_v4.txt`, `llm.py`, `pipeline.py` | Edit the prompt; bump `PIPELINE_VERSION` | `prompts/` | `python -m pytest tests/ -q`, then read the extracted facts on a few real filings (re-extracting costs money) |
| Change how filings are weighed or explained | `prompts/prompt_judge.txt`, `judge.py` | Edit the judge prompt; bump `PIPELINE_VERSION` | `prompts/` | Push the change, then run `.github/workflows/rescore.yml` with a few filing ids in `rejudge_ids` and `dry_run` unticked, and read the new verdicts. Paid: one judge call per filing, and it also re-ranks every stored row. `python evaluate.py` only moves once rows have been judged again |
| Form 4 grant work | `form4.py` | Goes through `pipeline.analyze_facts` | `form4.py` | `python form4.py --date YYYY-MM-DD --dry-run --no-judge` |
| The daily job failed, or no digest arrived | `.github/workflows/daily.yml`, `daily.py`, `digest.py` | Read the failed run's log first | n/a | Re-run `.github/workflows/daily.yml` and confirm it finishes green |
| Fill a gap or score old rows | `backfill.py`, `reanalyze.py` | A missing date range: `.github/workflows/backfill.yml` (it also brings in new filings). Rows stored but never scored: `.github/workflows/reanalyze.yml` | Live database | `.github/workflows/reanalyze.yml` with `dry_run` ticked reports no unscored rows |
| Change a web page | `app.py`, `templates/`, `static/style.css` | No documented process yet | Same files | `python -m pytest tests/ -q` |

### Verifying a change

```bash
python -m pytest tests/ -q                   # ~670 tests, SQLite (Postgres in CI)
python rescore.py --dry-run                  # re-rank stored filings after a detector change — free
python rescore.py --judge --since YYYY-MM-DD --dry-run  # count unjudged candidates before paying
python reanalyze.py --since YYYY-MM-DD --dry-run  # find rows the pipeline never scored
python reanalyze.py --milestones --dry-run   # rows whose milestone goals an older prompt flattened to text
python reanalyze.py --ids 12054 --dry-run    # re-read named rows whose stored facts are wrong (paid without --dry-run)
python bakeoff.py --n 50 --judge-n 20        # compare models on stored filings (spends ~$1)
python backtest.py --days 30 --dry-run       # cost estimate first, always
python form4.py --date YYYY-MM-DD --dry-run --no-judge   # Form 4 scan, no spend
python evaluate.py                           # ranking quality vs. the user's labels
python daily.py --date YYYY-MM-DD --dry-run  # one real day, end to end (spends and writes; only the digest is held back)
```

Detector changes must be validated on **real filings**, not only fixtures.
Three false-positive patterns that unit tests could not have caught were found
by running 50 stored filings through detection and looking at what fired.

**After changing a detector, run `rescore.py`.** It re-ranks every stored
filing from its stored facts and context with zero model calls. Detectors are
deterministic; paying to re-extract to test a threshold change is waste.
`rescore.py --judge` (or `.github/workflows/rescore.yml`) also judges the
candidates that history scored with `--no-judge` — one judge call each, from
the stored facts and context, no re-extraction.

## 4. Routing

| When the task involves... | Read first |
| --- | --- |
| Any work in this project | `tasks/lessons.md` |
| Why the project was rebuilt and what it is meant to be | `docs/superpowers/specs/2026-09-02-signal-first-design.md` |
| The newest signal type and how it was designed | `docs/superpowers/specs/2026-12-21-milestone-conviction-design.md` |
| What is live and what is waiting on the user | `HANDOFF.md` (last updated 2026-09-12: treat as history and check each claim before relying on it) |
| Signals, severities, thresholds | `signals.py`, `config/signal_weights.json` |
| Price, market cap, earnings and history context | `context.py`, `price_history.py` |
| SQL or schema | `database.py`, `tests/test_postgres_parity.py` |
| Models, cost, the Flex tier | `llm.py`, `config.py`, `bakeoff.py` |
| Deploys and the scheduled job | `render.yaml`, `.github/workflows/daily.yml` |
| The last written plan (finished, from before the rebuild) | `tasks/todo.md` |

`memory.txt` and `notes.txt` are notes from early 2026, before the rebuild.
Do not treat them as current.

### Claude-specific routing

- Project Skills: `.claude/skills/` (one: `make-interfaces-feel-better`, for
  web page polish).
- Project settings: `.claude/settings.json`.
- Render connector: `.mcp.json` (reads its key from the environment).

## 5. Map

```
EDGAR search → universe filter → dedupe → fetch text + exhibits
                                      ↓
                     pipeline.analyze_filing()   ← the ONLY analysis path
   1. extract   llm.classify_and_summarize + prompts/prompt_v4.txt (cheap model, facts only)
   2. context   context.build_context()  — price, cap, earnings, cadence, history
   3. detect    signals.detect()         — typed detectors + PASS rules
   4. judge     judge.judge()            — strong model, candidates only (~1 in 4)
   5. persist   pipeline.build_fields()  — new columns + the legacy quartet
                                      ↓
        Inbox (/) · Review (/review) · Digest email · /all (archive)
                                      ↓
        judgments → evaluate.py → few-shot + guidelines → judge
```

**Form 4s enter at stage 2.** `form4.py` reads the XML (already structured —
no extraction model), builds facts, and calls `pipeline.analyze_facts`, the
same function 8-Ks use after extraction. Only top-officer grants are scored;
rows are stored only when a detector fires. Open-market buys are off by
default (`FORM4_SCORE_BUYS`): the user tracks insider buying in a separate
tool, so here they only duplicated it at ~75% of the Form 4 judge spend.

**Two feedback loops close the system:** `judgments` (the user's labels, read
by `evaluate.py` and fed to the judge as examples) and `outcomes` (price vs.
SPY at 7/30/90 days, shown on `/scorecard`). Both are updated by the daily
job. Outcomes are priced from daily closing history (`price_history.py`,
Yahoo), not the live quote feed: baseline = close on the filing date, marks =
first close ≥ N days later, so a late run or a backfilled filing still gets
the right dates. `python outcomes.py` re-prices by hand.

### Where things live

- **Prompts** live in `prompts/` as `.txt` with `{filing_text}` / `{payload}`
  placeholders. `ACTIVE_PROMPT` (config.py) selects the extraction prompt.
- **Signal weights and thresholds** live in `config/signal_weights.json`, not
  in code, so tuning is a data change `evaluate.py` can score.
- **`PIPELINE_VERSION`** (config.py) is stamped on every analyzed filing. Bump
  it when a prompt or the weights change.
- **Models** are env-overridable: `LLM_MODEL` (extraction),
  `LLM_MODEL_JUDGE`, `LLM_MODEL_PREMIUM`. The GPT-5.6 and GPT-6 families reject an
  explicit `temperature` — `llm._chat_kwargs` handles that; don't re-add it.
  `llm._create` also learns it at run time for a model not yet listed.
- **Pipeline calls use OpenAI's Flex tier** (`LLM_SERVICE_TIER`, half price,
  slower). `llm._create` falls back to standard for a call when Flex is busy
  and for the run when a model has no Flex tier. Compare models with
  `bakeoff.py` (read-only, measured cost) before changing a default.
- **The hurdle payoff ladder** (`payoff.py`, filing detail page) is display
  only: it reads stored `comp_events` and the price at ingest, never a model.
  v4.5 extraction emits structured `price_hurdles`; older rows fall back to
  parsing the hurdle text, and an unreadable tranche split is shown as
  unknown, never guessed.
- **Every signal carries an `evidence` sentence.** It is shown to the user; it
  is the product, not a debug string.
- **Web pages** are `templates/` plus `static/style.css`, served by `app.py`.
- **Tests** go in `tests/` as `test_<topic>.py`.
- **Plans and lessons** go in `tasks/todo.md` and `tasks/lessons.md`; design
  specs go in `docs/superpowers/specs/` as `YYYY-MM-DD-<topic>-design.md`.

### Deploy

- Push to `main` → Render auto-deploys the web service.
- The daily job runs on **GitHub Actions** (`.github/workflows/daily.yml`),
  not on Render — the free tier spins the web service down.
- Migrations are additive and run at boot; rolling back loses no data.
- Secrets live in GitHub Actions and Render only. This repo is **public**:
  `SECRET_KEY` must match in both places (it signs the digest's label links),
  and `labels.py` refuses to sign with the committed fallback value.
