"""Event study — does a detector move the stock more than no detector does?

/scorecard compares each flagged filing with SPY. That cannot separate a
signal from the drift of the universe it fires in: over the first eight
months every flagged filing lagged SPY by ~9% at 90 days whatever direction
was called, so bearish calls looked right and bullish calls looked wrong for
the same reason. This script measures against a control group instead.

  control group   scored 8-Ks where NO detector fired — same universe, same
                  weeks, same kind of filing, nothing found
  matched return  a filing's return vs SPY, minus the average return vs SPY
                  of controls in the same market-cap bucket whose entry falls
                  within MATCH_WINDOW_DAYS of it
  entry           "tradable": the close of the first session after the
                  morning digest could have carried the filing — no credit
                  for the announcement-day gap. "filing": the close on the
                  filing date, which is what /scorecard uses.

Read-only: SELECTs from the database, prices from Yahoo (price_history.py),
no model calls and no SEC traffic. Nothing is fitted here, so there is no
train/test split to honour — this only measures what has already been stored.

    python eventstudy.py                         # report to stdout
    python eventstudy.py --out report.md --csv events.csv
"""

import argparse
import csv
import itertools
import time
from datetime import datetime, timedelta, timezone

import numpy as np

HORIZONS = (7, 30, 90)
ENTRIES = ("tradable", "filing")
BENCHMARK = "SPY"

# Controls must enter within this many days of the event, in the same cap
# bucket. Wide enough to find a peer group, narrow enough that a market
# drawdown hits the event and its controls alike.
MATCH_WINDOW_DAYS = 21
MIN_CONTROLS = 10

# A series that stops this long before a mark was due, and this long before
# today, is a delisting rather than a data lag: the last close stands in as
# the terminal price instead of dropping the event.
TERMINAL_GAP_DAYS = 10

MIN_ROW_N = 5        # rows thinner than this are not reported
MIN_CI_N = 10        # ... and below this no interval is attempted
MIN_CI_CLUSTERS = 3
BOOTSTRAP_DRAWS = 2000
PLACEBO_DRAWS = 200

CAP_BUCKETS = (
    (300e6, "<$300M"),
    (2e9, "$300M-2B"),
    (10e9, "$2B-10B"),
    (float("inf"), ">$10B"),
)

# Which way each detector points. A detector's edge is measured in ITS
# direction, not the filing's net call: a bullish grant signal on a filing the
# judge called bearish is still a claim that the stock goes up.
BULLISH_TYPES = frozenset({
    "HURDLE_CONVICTION", "OFF_CYCLE_GRANT", "OVERSIZED_GRANT",
    "PRE_EARNINGS_GRANT", "COMP_MIX_TO_EQUITY", "INSIDER_BUY",
})

try:
    from zoneinfo import ZoneInfo
    _EASTERN = ZoneInfo("America/New_York")
except Exception:  # pragma: no cover
    _EASTERN = None


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def cap_bucket(market_cap):
    if not isinstance(market_cap, (int, float)) or isinstance(market_cap, bool) or market_cap <= 0:
        return None
    for ceiling, label in CAP_BUCKETS:
        if market_cap < ceiling:
            return label
    return None


def _add_days(day, n):
    return (datetime.strptime(day, "%Y-%m-%d") + timedelta(days=n)).strftime("%Y-%m-%d")


def _ordinal(day):
    return datetime.strptime(day, "%Y-%m-%d").toordinal()


def acceptance_day(accepted_at, filed_date):
    """The Eastern calendar day SEC accepted the filing, else the filed date."""
    if accepted_at and _EASTERN is not None:
        text = str(accepted_at).strip().replace("Z", "+00:00").replace(" ", "T", 1)
        try:
            parsed = datetime.fromisoformat(text)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(_EASTERN).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return str(filed_date)[:10] if filed_date else None


def tradable_day(accepted_at, filed_date):
    """First weekday strictly after acceptance — the morning the daily job
    (weekdays, before the open) could first have put the filing in a digest.
    Deliberately conservative for a filing accepted before that morning's run.
    """
    day = acceptance_day(accepted_at, filed_date)
    if not day:
        return None
    try:
        current = datetime.strptime(day, "%Y-%m-%d") + timedelta(days=1)
    except ValueError:
        return None
    while current.weekday() >= 5:
        current += timedelta(days=1)
    return current.strftime("%Y-%m-%d")


def _first_on_or_after(days, series, day, before):
    """(date, close) for the first session on/after `day` and before `before`."""
    import bisect
    i = bisect.bisect_left(days, day)
    if i >= len(days) or days[i] >= before:
        return None
    return days[i], series[days[i]]


def excess_returns(entry_day, stock, spy, today):
    """{horizon: (excess_pct, terminal)} for one event, or {} if no baseline.

    Excess is the stock's return minus SPY's between the same two sessions.
    `terminal` marks a horizon priced from a delisted series' last close.
    """
    if not entry_day or not stock or not spy:
        return {}
    stock_days, spy_days = sorted(stock), sorted(spy)
    base = _first_on_or_after(stock_days, stock, entry_day, today)
    if not base or base[0] not in spy:
        return {}
    base_day, p0 = base
    s0 = spy[base_day]
    last_day = stock_days[-1]
    delisted = last_day < _add_days(today, -TERMINAL_GAP_DAYS)

    out = {}
    for horizon in HORIZONS:
        due = _add_days(base_day, horizon)
        mark = _first_on_or_after(stock_days, stock, due, today)
        terminal = False
        if mark and mark[0] in spy:
            pn, sn = mark[1], spy[mark[0]]
        elif not mark and delisted and due < today:
            # The stock stopped trading before this mark came due.
            spy_mark = _first_on_or_after(spy_days, spy, due, today)
            if not spy_mark:
                continue
            pn, sn, terminal = stock[last_day], spy_mark[1], True
        else:
            continue
        out[horizon] = (((pn / p0) - (sn / s0)) * 100.0, terminal)
    return out


def detector_sign(signal_type):
    return 1.0 if signal_type in BULLISH_TYPES else -1.0


def direction_sign(direction):
    direction = (direction or "").upper()
    return 1.0 if direction == "BULLISH" else -1.0 if direction == "BEARISH" else None


def score_band(score):
    score = score or 0
    return "8-10" if score >= 8 else "7" if score >= 7 else "5-6" if score >= 5 else "0-4"


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------

class ControlIndex:
    """Control returns by cap bucket, for one entry convention and horizon."""

    def __init__(self, controls, entry, horizon):
        self._by_bucket = {}
        grouped = {}
        for event in controls:
            value = event["excess"][entry].get(horizon)
            day = event["entry"].get(entry)
            if value is None or not event["bucket"] or not day:
                continue
            grouped.setdefault(event["bucket"], []).append((_ordinal(day), value, event["ticker"]))
        for bucket, rows in grouped.items():
            self._by_bucket[bucket] = (
                np.array([r[0] for r in rows]),
                np.array([r[1] for r in rows], dtype=float),
                np.array([r[2] for r in rows]),
            )

    def baseline(self, bucket, day, ticker):
        """Mean control return near `day`, leaving out the event's own ticker
        (so a control is never its own peer). None when too few peers."""
        rows = self._by_bucket.get(bucket)
        if rows is None or not day:
            return None
        ordinals, values, tickers = rows
        mask = (np.abs(ordinals - _ordinal(day)) <= MATCH_WINDOW_DAYS) & (tickers != ticker)
        if int(mask.sum()) < MIN_CONTROLS:
            return None
        return float(values[mask].mean())


def attach_matched(events, controls):
    """Fill event["matched"][entry][horizon] = excess - control baseline."""
    for entry in ENTRIES:
        for horizon in HORIZONS:
            index = ControlIndex(controls, entry, horizon)
            for event in events:
                value = event["excess"][entry].get(horizon)
                if value is None:
                    continue
                base = index.baseline(event["bucket"], event["entry"].get(entry), event["ticker"])
                if base is not None:
                    event["matched"][entry][horizon] = value - base


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def summarize(values, clusters, rng=None):
    """n, mean, median, hit rate, and a cluster-bootstrap interval on the mean.

    Clustered by calendar month of entry: filings in the same month share a
    market, so treating them as independent would shrink the interval far
    below what the data supports. `mde` is the smallest true mean this sample
    could have detected (80% power, 5% two-sided) — what separates "no edge"
    from "not enough data".
    """
    values = np.asarray(values, dtype=float)
    n = len(values)
    if n == 0:
        return {"n": 0}
    row = {"n": n, "mean": float(values.mean()), "median": float(np.median(values)),
           "hit": float((values > 0).mean()), "lo": None, "hi": None, "p": None, "mde": None}

    clusters = np.asarray(clusters)
    names = sorted(set(clusters.tolist()))
    if n < MIN_CI_N or len(names) < MIN_CI_CLUSTERS:
        return row

    rng = rng or np.random.default_rng(0)
    sums = np.array([values[clusters == name].sum() for name in names])
    counts = np.array([(clusters == name).sum() for name in names], dtype=float)
    picks = rng.integers(0, len(names), size=(BOOTSTRAP_DRAWS, len(names)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    row["lo"], row["hi"] = (float(v) for v in np.percentile(means, [2.5, 97.5]))
    tail = min((means <= 0).mean(), (means >= 0).mean())
    row["p"] = float(min(1.0, max(2 * tail, 1.0 / BOOTSTRAP_DRAWS)))
    row["mde"] = float(2.8 * means.std(ddof=1))
    return row


def benjamini_hochberg(pvalues):
    """q-values for a list of p-values (None passes through)."""
    indexed = sorted((p, i) for i, p in enumerate(pvalues) if p is not None)
    q = [None] * len(pvalues)
    running = 1.0
    for rank in range(len(indexed), 0, -1):
        p, i = indexed[rank - 1]
        running = min(running, p * len(indexed) / rank)
        q[i] = running
    return q


def _collect(events, entry, horizon, sign_of, key="matched"):
    """(values, months) of signed returns for events where sign_of gives a sign."""
    values, months = [], []
    for event in events:
        sign = sign_of(event)
        value = event[key][entry].get(horizon)
        if sign is None or value is None:
            continue
        values.append(sign * value)
        months.append((event["entry"].get(entry) or "")[:7])
    return values, months


def group_rows(groups, entry, horizon, rng):
    """One stats row per (label, events, sign_of), on both yardsticks."""
    rows = []
    for label, members, sign_of in groups:
        matched, months = _collect(members, entry, horizon, sign_of, "matched")
        if len(matched) < MIN_ROW_N:
            continue
        spy, _ = _collect(members, entry, horizon, sign_of, "excess")
        row = summarize(matched, months, rng)
        row["label"] = label
        row["spy_mean"] = float(np.mean(spy)) if spy else None
        row["spy_hit"] = float((np.asarray(spy) > 0).mean()) if spy else None
        rows.append(row)
    for row, q in zip(rows, benjamini_hochberg([r["p"] for r in rows])):
        row["q"] = q
    return rows


# ---------------------------------------------------------------------------
# Placebos
# ---------------------------------------------------------------------------

def placebo_shuffled_directions(events, entry, horizon, rng, draws=PLACEBO_DRAWS):
    """Deal the real directions back out at random and score the result.

    A yardstick that can tell signal from drift scores this at zero. One that
    cannot gives random calls an "edge", because whichever direction the
    universe drifted is right more often than not.
    """
    out = {}
    for key in ("excess", "matched"):
        rows = [(direction_sign(e["direction"]), e[key][entry].get(horizon)) for e in events]
        rows = [(s, v) for s, v in rows if s is not None and v is not None]
        if len(rows) < MIN_CI_N:
            continue
        signs = np.array([s for s, _ in rows])
        values = np.array([v for _, v in rows])
        actual = signs * values
        means, hits = [], []
        for _ in range(draws):
            shuffled = rng.permutation(signs) * values
            means.append(shuffled.mean())
            hits.append((shuffled > 0).mean())
        out[key] = {"n": len(rows), "actual_mean": float(actual.mean()),
                    "actual_hit": float((actual > 0).mean()),
                    "placebo_mean": float(np.mean(means)), "placebo_hit": float(np.mean(hits)),
                    "placebo_lo": float(np.percentile(means, 2.5)),
                    "placebo_hi": float(np.percentile(means, 97.5))}
    return out


def placebo_random_dates(events, controls, series, spy, today, rng, draws=20):
    """Keep each call's ticker and direction, swap in another call's entry
    date, and re-price. The event is gone; any "edge" left is not from it."""
    directional = [e for e in events if direction_sign(e["direction"]) is not None
                   and e["entry"].get("tradable")]
    if len(directional) < MIN_CI_N:
        return {}
    days = [e["entry"]["tradable"] for e in directional]
    indexes = {h: ControlIndex(controls, "tradable", h) for h in HORIZONS}
    collected = {h: {"excess": [], "matched": []} for h in HORIZONS}
    for _ in range(draws):
        for event, day in zip(directional, rng.permutation(days)):
            sign = direction_sign(event["direction"])
            priced = excess_returns(str(day), series.get(event["ticker"]), spy, today)
            for horizon, (value, _terminal) in priced.items():
                collected[horizon]["excess"].append(sign * value)
                base = indexes[horizon].baseline(event["bucket"], str(day), event["ticker"])
                if base is not None:
                    collected[horizon]["matched"].append(sign * (value - base))
    return {h: {k: {"n": len(v), "mean": float(np.mean(v)), "hit": float((np.asarray(v) > 0).mean())}
                for k, v in kinds.items() if v}
            for h, kinds in collected.items()}


# ---------------------------------------------------------------------------
# Loading and pricing
# ---------------------------------------------------------------------------

def load_events():
    """Every pipeline-scored filing with a ticker. One SELECT, no writes."""
    from database import get_connection, _dict_rows

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("""
        SELECT id, ticker, company, filed_date, accepted_at, source, signal_types,
               signal_direction, triage_verdict, signal_score, market_cap_at_ingest
        FROM filings
        WHERE pipeline_version IS NOT NULL
          AND ticker IS NOT NULL AND ticker <> ''
          AND filed_date IS NOT NULL
    """)
    rows = [dict(r) for r in _dict_rows(cursor.fetchall(), cursor)]
    conn.close()
    return [build_event(row) for row in rows]


def build_event(row):
    types = [t.strip() for t in str(row.get("signal_types") or "").split(",") if t.strip()]
    source = row.get("source") or "8-K"
    filed = str(row.get("filed_date"))[:10]
    cap = row.get("market_cap_at_ingest")
    cap = float(cap) if isinstance(cap, (int, float)) and not isinstance(cap, bool) else None
    return {
        "id": row.get("id"), "ticker": str(row.get("ticker")).strip().upper(),
        "company": row.get("company"), "filed": filed, "source": source,
        "types": types, "direction": (row.get("signal_direction") or "").upper(),
        "verdict": row.get("triage_verdict") or "", "score": row.get("signal_score") or 0,
        "cap": cap, "bucket": cap_bucket(cap),
        # A control is an 8-K the detectors read and found nothing in.
        "is_control": source == "8-K" and not types,
        "entry": {"tradable": tradable_day(row.get("accepted_at"), filed), "filing": filed},
        "excess": {entry: {} for entry in ENTRIES},
        "matched": {entry: {} for entry in ENTRIES},
        "terminal": False, "priced": False,
    }


def fetch_series(tickers, start, today, pause=0.12, log_every=250):
    """{ticker: {day: adjusted close}}. A ticker Yahoo cannot serve is retried
    once, then left out — and counted, never silently dropped."""
    import price_history

    series = {}
    for i, ticker in enumerate(sorted(tickers), 1):
        closes = price_history.fetch_closes(ticker, start, today)
        if not closes:
            time.sleep(2.0)
            closes = price_history.fetch_closes(ticker, start, today)
        if closes:
            series[ticker] = closes
        if i % log_every == 0:
            print(f"[EVENTSTUDY] priced {i}/{len(tickers)} tickers "
                  f"({len(series)} with history)", flush=True)
        time.sleep(pause)
    return series


def price_events(events, series, spy, today):
    for event in events:
        stock = series.get(event["ticker"])
        for entry in ENTRIES:
            priced = excess_returns(event["entry"].get(entry), stock, spy, today)
            for horizon, (value, terminal) in priced.items():
                event["excess"][entry][horizon] = value
                event["terminal"] = event["terminal"] or terminal
            event["priced"] = event["priced"] or bool(priced)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _pct(value, signed=True):
    if value is None:
        return ""
    return f"{value:+.1f}%" if signed else f"{value:.0f}%"


def _table(header, rows):
    lines = ["| " + " | ".join(header) + " |", "|" + "---|" * len(header)]
    lines += ["| " + " | ".join(str(c) for c in row) + " |" for row in rows]
    return "\n".join(lines)


_STATS_HEADER = ["Group", "n", "vs SPY", "vs controls", "median", "right", "95% interval",
                 "q", "smallest detectable"]


def _stats_table(rows):
    body = []
    for r in sorted(rows, key=lambda r: -r["n"]):
        interval = f"{r['lo']:+.1f} to {r['hi']:+.1f}" if r.get("lo") is not None else ""
        clear = " **" if r.get("lo") is not None and (r["lo"] > 0 or r["hi"] < 0) else ""
        body.append([r["label"], r["n"], _pct(r["spy_mean"]), _pct(r["mean"]) + clear,
                     _pct(r["median"]), _pct(r["hit"] * 100, signed=False), interval,
                     f"{r['q']:.2f}" if r.get("q") is not None else "",
                     f"±{r['mde']:.1f}" if r.get("mde") is not None else ""])
    return _table(_STATS_HEADER, body)


def build_report(events, series, spy, today, seed=0):
    rng = np.random.default_rng(seed)
    controls = [e for e in events if e["is_control"]]
    flagged = [e for e in events if not e["is_control"]]
    attach_matched(events, controls)

    out = [f"# Event study — {today}", ""]

    # --- coverage ---------------------------------------------------------
    # An event too recent for its first mark is not a pricing failure. Only an
    # event old enough to have a 7-day mark and still unpriced is a real gap.
    def _due(e):
        entry = e["entry"].get("tradable") or e["entry"].get("filing")
        return bool(entry) and _add_days(entry, min(HORIZONS)) < today
    too_new = [e for e in events if not e["priced"] and not _due(e)]
    unpriced = [e for e in events if not e["priced"] and _due(e)]
    new_ids, gap_ids = {id(e) for e in too_new}, {id(e) for e in unpriced}
    out += ["## Coverage", "", _table(
        ["", "Controls (8-K, no signal)", "Signal filings"],
        [["Loaded", len(controls), len(flagged)],
         ["Priced", sum(e["priced"] for e in controls), sum(e["priced"] for e in flagged)],
         ["Too recent for a 7-day mark",
          sum(id(e) in new_ids for e in controls), sum(id(e) in new_ids for e in flagged)],
         ["No price history (reported, not scored)",
          sum(id(e) in gap_ids for e in controls), sum(id(e) in gap_ids for e in flagged)],
         ["Priced from a delisted series' last close",
          sum(e["terminal"] for e in controls), sum(e["terminal"] for e in flagged)],
         ["Unknown market cap (no cap bucket to match in)",
          sum(e["bucket"] is None for e in controls), sum(e["bucket"] is None for e in flagged)],
         ["Matched to controls at 30 days",
          sum(30 in e["matched"]["tradable"] for e in controls),
          sum(30 in e["matched"]["tradable"] for e in flagged)]]), ""]
    if unpriced:
        names = sorted({e["ticker"] for e in unpriced})
        out += [f"Tickers with no price history ({len(names)}): " + ", ".join(names[:80])
                + (" ..." if len(names) > 80 else ""), ""]

    # --- drift ------------------------------------------------------------
    out += ["## The drift a signal has to beat", "",
            "Return vs SPY of filings where no detector fired, tradable entry.", ""]
    body = []
    for label in [b[1] for b in CAP_BUCKETS] + ["All"]:
        members = [e for e in controls if label == "All" or e["bucket"] == label]
        cells = [label]
        for horizon in HORIZONS:
            values = [e["excess"]["tradable"][horizon] for e in members
                      if horizon in e["excess"]["tradable"]]
            cells.append(f"{np.mean(values):+.1f}% (n={len(values)})" if values else "")
        body.append(cells)
    out += [_table(["Market cap"] + [f"{h} days" for h in HORIZONS], body), ""]

    # --- placebos ---------------------------------------------------------
    out += ["## Placebo: do random calls score zero?", "",
            "Real directions dealt back out at random. A sound yardstick puts the "
            "placebo at zero and 50%.", ""]
    body = []
    for horizon in HORIZONS:
        result = placebo_shuffled_directions(flagged, "tradable", horizon, rng)
        for key, name in (("excess", "vs SPY (today's scorecard)"), ("matched", "vs controls")):
            r = result.get(key)
            if r:
                body.append([f"{horizon}d", name, r["n"],
                             f"{r['actual_mean']:+.1f}% / {r['actual_hit'] * 100:.0f}%",
                             f"{r['placebo_mean']:+.1f}% / {r['placebo_hit'] * 100:.0f}%",
                             f"{r['placebo_lo']:+.1f} to {r['placebo_hi']:+.1f}"])
    out += [_table(["Horizon", "Yardstick", "n", "Real calls (mean / right)",
                    "Random calls (mean / right)", "Random 95% range"], body), ""]

    dates = placebo_random_dates(flagged, controls, series, spy, today, rng)
    if dates:
        out += ["Same tickers and directions, entry dates swapped between filings:", ""]
        body = [[f"{h}d"] + [f"{dates[h][k]['mean']:+.1f}% / {dates[h][k]['hit'] * 100:.0f}% "
                             f"(n={dates[h][k]['n']})" if k in dates[h] else ""
                             for k in ("excess", "matched")]
                for h in HORIZONS if h in dates]
        out += [_table(["Horizon", "vs SPY (mean / right)", "vs controls (mean / right)"], body), ""]

    # --- entry convention -------------------------------------------------
    out += ["## What the announcement-day gap is worth", "",
            "Signed return vs controls for directional calls, by where the clock starts.", ""]
    body = []
    for horizon in HORIZONS:
        cells = [f"{horizon}d"]
        for entry in ENTRIES:
            values, _ = _collect(flagged, entry, horizon, lambda e: direction_sign(e["direction"]))
            cells.append(f"{np.mean(values):+.1f}% (n={len(values)})" if values else "")
        body.append(cells)
    out += [_table(["Horizon", "Tradable entry", "Filing-date close"], body), ""]

    # --- groups -----------------------------------------------------------
    def by_call(e):
        return direction_sign(e["direction"])

    sections = [
        ("By call and verdict", [
            (f"{d} {v}", [e for e in flagged if e["direction"] == d and e["verdict"] == v], by_call)
            for d in ("BEARISH", "BULLISH") for v in ("DEEP_LOOK", "MONITOR", "PASS")]),
        ("By call and score", [
            (f"{d} score {b}", [e for e in flagged if e["direction"] == d
                                and score_band(e["score"]) == b], by_call)
            for d in ("BEARISH", "BULLISH") for b in ("8-10", "7", "5-6", "0-4")]),
        ("By detector", [
            (t, [e for e in flagged if t in e["types"]], (lambda e, t=t: detector_sign(t)))
            for t in sorted({t for e in flagged for t in e["types"]})]),
    ]
    pairs = sorted({pair for e in flagged
                    for pair in itertools.combinations(sorted(e["types"]), 2)
                    if detector_sign(pair[0]) == detector_sign(pair[1])})
    sections.append(("By two-signal stack (same direction)", [
        (" + ".join(pair), [e for e in flagged if pair[0] in e["types"] and pair[1] in e["types"]],
         (lambda e, pair=pair: detector_sign(pair[0])))
        for pair in pairs]))

    out += ["## Results", "",
            "Positive means the stock moved the way the signal points. `vs SPY` is "
            "today's yardstick; every other column is measured against controls. "
            "`**` marks an interval that excludes zero. `q` corrects for the number "
            "of rows tested in the table. `smallest detectable` is the true edge "
            "this sample could have found; a row whose value is below it is "
            "unresolved, not disproven.", ""]
    for title, groups in sections:
        for horizon in HORIZONS:
            rows = group_rows(groups, "tradable", horizon, rng)
            if rows:
                out += [f"### {title} — {horizon} days", "", _stats_table(rows), ""]
    return "\n".join(out)


def write_csv(path, events):
    with open(path, "w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "ticker", "filed", "source", "is_control", "verdict", "score",
                         "direction", "types", "market_cap", "bucket", "entry_tradable", "terminal"]
                        + [f"{kind}_{entry}_{h}" for kind in ("excess", "matched")
                           for entry in ENTRIES for h in HORIZONS])
        for e in events:
            writer.writerow([e["id"], e["ticker"], e["filed"], e["source"], int(e["is_control"]),
                             e["verdict"], e["score"], e["direction"], ",".join(e["types"]),
                             e["cap"] or "", e["bucket"] or "", e["entry"]["tradable"] or "",
                             int(e["terminal"])]
                            + [("" if e[kind][entry].get(h) is None else round(e[kind][entry][h], 3))
                               for kind in ("excess", "matched")
                               for entry in ENTRIES for h in HORIZONS])


def run(out=None, csv_path=None, today=None):
    from database import initialize_database
    import price_history

    initialize_database()
    today = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    events = load_events()
    print(f"[EVENTSTUDY] {len(events)} scored filings "
          f"({sum(e['is_control'] for e in events)} controls)", flush=True)
    if not events:
        print("[EVENTSTUDY] Nothing to study.", flush=True)
        return None

    start = _add_days(min(e["filed"] for e in events), -10)
    spy = price_history.fetch_closes(BENCHMARK, start, today)
    if not spy:
        raise SystemExit("[EVENTSTUDY] No SPY history — nothing can be measured net of the market.")
    series = fetch_series({e["ticker"] for e in events}, start, today)
    price_events(events, series, spy, today)

    report = build_report(events, series, spy, today)
    print(report, flush=True)
    if out:
        with open(out, "w", encoding="utf-8") as handle:
            handle.write(report + "\n")
    if csv_path:
        write_csv(csv_path, events)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Measure signals against no-signal controls")
    parser.add_argument("--out", help="Write the markdown report here")
    parser.add_argument("--csv", help="Write one row per filing here")
    args = parser.parse_args()
    run(out=args.out, csv_path=args.csv)
