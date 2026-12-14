"""Event study: the yardstick must score a signal, and must not score drift."""
from datetime import datetime, timedelta

import numpy as np

import eventstudy as es


def _days(start, n):
    """n consecutive weekdays from `start`, as YYYY-MM-DD."""
    out, day = [], datetime.strptime(start, "%Y-%m-%d")
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day.strftime("%Y-%m-%d"))
        day += timedelta(days=1)
    return out


def _series(days, daily_pct, start=100.0):
    price, out = start, {}
    for day in days:
        out[day] = price
        price *= 1 + daily_pct / 100.0
    return out


DAYS = _days("2026-01-01", 200)
TODAY = "2026-12-31"
SPY = _series(DAYS, 0.0)


def _event(i, ticker, filed, types="", direction="", cap=1e8, **extra):
    row = {"id": i, "ticker": ticker, "filed_date": filed, "accepted_at": None,
           "source": "8-K", "signal_types": types, "signal_direction": direction,
           "triage_verdict": "MONITOR" if types else "PASS", "signal_score": 6,
           "market_cap_at_ingest": cap}
    row.update(extra)
    return es.build_event(row)


def test_every_configured_detector_has_a_direction():
    """A new detector must be classified, or its edge is measured backwards."""
    import signals
    bearish = set(signals.SEVERITIES) - es.BULLISH_TYPES
    assert es.BULLISH_TYPES <= set(signals.SEVERITIES)
    assert {"FORFEITURE_EXIT", "ABRUPT_CSUITE_EXIT", "RESTATEMENT_CONTEXT"} <= bearish
    assert es.detector_sign("INSIDER_BUY") == 1.0 and es.detector_sign("NO_SUCCESSOR") == -1.0


def test_cap_bucket_edges_and_unknowns():
    assert es.cap_bucket(50e6) == "<$300M"
    assert es.cap_bucket(300e6) == "$300M-2B"
    assert es.cap_bucket(5e9) == "$2B-10B"
    assert es.cap_bucket(5e10) == ">$10B"
    assert es.cap_bucket(None) is None and es.cap_bucket(0) is None


def test_tradable_day_is_the_next_weekday_after_acceptance():
    # Accepted Friday 18:10 ET (SEC stamps it Monday): first digest is Monday.
    assert es.tradable_day("2026-08-14T22:10:00.000Z", "2026-08-17") == "2026-08-17"
    # Accepted Tuesday morning: the Wednesday digest, never the same day.
    assert es.tradable_day("2026-08-18T13:00:00.000Z", "2026-08-18") == "2026-08-19"
    # No timestamp: fall back to the filed date.
    assert es.tradable_day(None, "2026-08-21") == "2026-08-24"


def test_tradable_entry_gives_no_credit_for_the_announcement_gap():
    """A stock that drops 20% the day after filing and then goes flat: the
    filing-date close books the drop, the tradable entry books nothing."""
    stock = {d: 100.0 for d in DAYS}
    filed = DAYS[20]
    for d in DAYS[21:]:
        stock[d] = 80.0
    event = _event(1, "GAP", filed, "ABRUPT_CSUITE_EXIT", "BEARISH")
    es.price_events([event], {"GAP": stock}, SPY, TODAY)
    assert round(event["excess"]["filing"][30]) == -20
    assert round(event["excess"]["tradable"][30]) == 0


def test_delisted_stock_keeps_its_terminal_return():
    """A name that stops trading is the outcome, not a missing row."""
    stock = _series(DAYS[:40], -2.0)          # falls, then vanishes
    event = _event(1, "GONE", DAYS[10], "RESTATEMENT_CONTEXT", "BEARISH")
    es.price_events([event], {"GONE": stock}, SPY, TODAY)
    assert event["terminal"] is True
    assert event["excess"]["tradable"][90] < -30


def test_unpriced_ticker_is_counted_not_dropped():
    events = [_event(1, "NOPE", DAYS[10], "NO_SUCCESSOR", "BEARISH")]
    es.price_events(events, {}, SPY, TODAY)
    report = es.build_report(events, {}, SPY, TODAY)
    assert events[0]["priced"] is False
    assert "NOPE" in report


def test_too_recent_event_is_not_reported_as_a_pricing_gap():
    events = [_event(1, "NEWCO", DAYS[-2], "NO_SUCCESSOR", "BEARISH")]
    today = DAYS[-1]
    es.price_events(events, {"NEWCO": dict(SPY)}, SPY, today)
    report = es.build_report(events, {}, SPY, today)
    assert events[0]["priced"] is False
    assert "Too recent for a 7-day mark | 0 | 1" in report
    assert "Tickers with no price history" not in report


def _universe(drift, signal_extra, n_controls=120, n_signals=40):
    """Controls and signal filings that all drift `drift`%/day vs a flat SPY;
    signal filings drift a further `signal_extra`."""
    events, series = [], {}
    for i in range(n_controls):
        ticker = f"C{i}"
        series[ticker] = _series(DAYS, drift)
        events.append(_event(i, ticker, DAYS[5 + i % 60]))
    for j in range(n_signals):
        ticker = f"S{j}"
        series[ticker] = _series(DAYS, drift + signal_extra)
        direction = "BEARISH" if j % 4 else "BULLISH"   # mostly bearish, like production
        events.append(_event(1000 + j, ticker, DAYS[5 + j % 60], "ABRUPT_CSUITE_EXIT", direction))
    es.price_events(events, series, SPY, TODAY)
    controls = [e for e in events if e["is_control"]]
    es.attach_matched(events, controls)
    return events, controls, series


def test_pure_drift_scores_zero_against_controls_but_not_against_spy():
    """The failure this module exists to remove: a universe that lags SPY
    makes every bearish call look right. Against controls it is nothing."""
    events, _, _ = _universe(drift=-0.2, signal_extra=0.0)
    flagged = [e for e in events if not e["is_control"]]
    bearish = [e for e in flagged if e["direction"] == "BEARISH"]
    vs_spy = np.mean([-e["excess"]["tradable"][30] for e in bearish])
    vs_controls = np.mean([-e["matched"]["tradable"][30] for e in bearish])
    assert vs_spy > 3            # "bearish works" on today's scorecard
    assert abs(vs_controls) < 0.01

    rng = np.random.default_rng(1)
    placebo = es.placebo_shuffled_directions(flagged, "tradable", 30, rng)
    assert placebo["excess"]["placebo_mean"] > 1        # random calls "win" vs SPY
    assert abs(placebo["matched"]["placebo_mean"]) < 0.01


def test_real_signal_survives_matching():
    events, _, _ = _universe(drift=-0.2, signal_extra=-0.3)
    flagged = [e for e in events if not e["is_control"]]
    rows = es.group_rows(
        [("ABRUPT_CSUITE_EXIT", flagged, lambda e: es.detector_sign("ABRUPT_CSUITE_EXIT"))],
        "tradable", 30, np.random.default_rng(0))
    assert rows[0]["mean"] > 3 and rows[0]["lo"] > 0
    assert rows[0]["spy_mean"] > rows[0]["mean"]       # SPY credits the drift too


def test_control_is_never_its_own_peer():
    events, controls, _ = _universe(drift=0.0, signal_extra=0.0, n_controls=es.MIN_CONTROLS)
    # Exactly MIN_CONTROLS controls: each has one too few peers once it is left out.
    assert all(30 not in e["matched"]["tradable"] for e in controls)


def test_summarize_needs_enough_clusters_for_an_interval():
    one_month = es.summarize([1.0] * 30, ["2026-05"] * 30)
    assert one_month["n"] == 30 and one_month["lo"] is None
    many = es.summarize([2.0, 3.0, 4.0] * 10, ["2026-05", "2026-06", "2026-07"] * 10)
    assert many["lo"] is not None and many["lo"] <= many["mean"] <= many["hi"]
    assert es.summarize([], [])["n"] == 0


def test_benjamini_hochberg_is_monotone_and_skips_missing():
    q = es.benjamini_hochberg([0.01, None, 0.04, 0.03])
    assert q[1] is None
    assert q[0] <= q[3] <= q[2] <= 1.0
    assert round(q[0], 3) == 0.03


def test_report_and_csv_render(tmp_path):
    events, _, series = _universe(drift=-0.1, signal_extra=-0.2)
    report = es.build_report(events, series, SPY, TODAY)
    for heading in ("## Coverage", "## Placebo", "### By detector — 30 days"):
        assert heading in report
    path = tmp_path / "events.csv"
    es.write_csv(path, events)
    assert len(path.read_text().splitlines()) == len(events) + 1
