"""MILESTONE_CONVICTION — comp tied to a specific, disclosed goal.

"PSUs based on revenue and EBITDA goals" describes nearly every company and
must stay silent. An award that vests when a named thing happens — an FDA
approval, the 500th store, $1B of revenue by 2028 — is the board writing down
its internal plan, and is the signal. The negatives below are the lookalikes.
"""
import signals
from tests.test_signals import facts, comp_event, types_of


def goal(**overrides):
    base = {
        "goal": "FDA approval of XYZ-101", "kind": "regulatory",
        "target_value": None, "target_unit": None,
        "deadline": "2027-12-31", "vest_pct": None,
        "already_announced_transaction": None,
    }
    base.update(overrides)
    return base


def milestone_event(goals=None, **overrides):
    base = dict(
        executive="Jane Doe (CEO)", role_class="CEO", grant_type="PSUs",
        grant_value="400,000 PSUs", is_annual_cycle=False, recipient_count=1,
        grant_rationale="special performance award",
        has_performance_condition=True, vesting_years=None,
        milestone_goals=[goal()] if goals is None else goals,
    )
    base.update(overrides)
    return comp_event(**base)


def detect(*events, **kw):
    return signals.detect(facts(comp_events=list(events), **kw))


def milestone(result):
    return next(s for s in result.signals if s.type == "MILESTONE_CONVICTION")


# --- what it must catch ----------------------------------------------------

def test_named_event_milestone_fires_and_reaches_the_judge():
    result = detect(milestone_event())
    signal = milestone(result)
    assert signal.direction == "BULLISH"
    assert signal.severity >= 3
    assert signals.is_judge_candidate(result)


def test_evidence_names_the_person_the_award_and_the_goal():
    evidence = milestone(detect(milestone_event())).evidence
    assert "Jane Doe" in evidence
    assert "400,000 PSUs" in evidence
    assert "FDA approval of XYZ-101" in evidence
    assert "2027-12-31" in evidence


def test_named_financial_number_counts():
    result = detect(milestone_event(goals=[goal(
        goal="cumulative revenue of $1.0 billion", kind="financial",
        target_value=1_000_000_000, target_unit="USD revenue", deadline="2028-12-31")]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_operational_quantity_counts():
    result = detect(milestone_event(goals=[goal(
        goal="opening of the 500th store", kind="operational",
        target_value=500, target_unit="stores", deadline=None)]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_uncharacterized_grant_with_a_financial_number_fires():
    """null is not 'annual': only a grant the filing CALLS annual is a scorecard."""
    result = detect(milestone_event(is_annual_cycle=None, goals=[goal(
        goal="annual recurring revenue of $500 million", kind="financial",
        target_value=500_000_000)]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_annual_grant_with_a_one_off_milestone_fires_and_is_not_called_routine():
    result = detect(milestone_event(is_annual_cycle=True, grant_rationale="annual grant",
                                    recipient_count=5))
    assert "MILESTONE_CONVICTION" in types_of(result)
    assert not any("routine annual" in r.lower() for r in result.pass_reasons)


def test_stacked_conviction_scores_higher():
    plain = milestone(detect(milestone_event(
        is_annual_cycle=None, recipient_count=6, goals=[goal(deadline=None)])))
    stacked = milestone(detect(milestone_event()))  # solo CEO, special, dated
    assert stacked.severity == plain.severity + 1


def test_several_goals_are_summarised_not_repeated():
    result = detect(milestone_event(goals=[
        goal(), goal(goal="first commercial sale of XYZ-101", kind="product")]))
    evidence = milestone(result).evidence
    assert "+1 more goal" in evidence
    assert len(milestone(result).data["goals"]) == 2


def test_share_of_award_is_shown_when_disclosed():
    evidence = milestone(detect(milestone_event(goals=[goal(vest_pct=50)]))).evidence
    assert "50% of the award" in evidence


# --- the lookalikes it must NOT catch ---------------------------------------

def test_generic_metric_award_is_silent():
    """The old schema's free text is not the event."""
    result = detect(milestone_event(
        goals=[], operating_hurdles="Revenue and Adjusted EBITDA goals"))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_missing_field_is_silent():
    event = milestone_event()
    del event["milestone_goals"]
    assert "MILESTONE_CONVICTION" not in types_of(detect(event))


def test_financial_metric_without_a_number_is_silent():
    result = detect(milestone_event(goals=[goal(
        goal="achievement of revenue targets", kind="financial", deadline=None)]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_goals_to_be_determined_are_silent():
    for text in ("performance goals to be established by the Committee",
                 "milestones to be determined", "targets as determined by the Board"):
        result = detect(milestone_event(goals=[goal(goal=text, kind="other", deadline=None)]))
        assert "MILESTONE_CONVICTION" not in types_of(result), text


def test_stock_price_goal_belongs_to_hurdle_conviction_not_here():
    for text in ("stock price of $50 for 20 trading days", "market capitalization of $5 billion",
                 "relative TSR at the 75th percentile"):
        result = detect(milestone_event(goals=[goal(goal=text, kind="other", target_value=50)]))
        assert "MILESTONE_CONVICTION" not in types_of(result), text


def test_continued_service_is_not_a_milestone():
    result = detect(milestone_event(goals=[goal(
        goal="continued employment through December 31, 2027", kind="other")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_bonus_for_closing_an_announced_deal_is_silent():
    result = detect(milestone_event(goals=[goal(
        goal="closing of the merger with Acme Corp", kind="transaction",
        already_announced_transaction=True)]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_unannounced_transaction_goal_still_fires():
    result = detect(milestone_event(goals=[goal(
        goal="completion of a spin-off of the Industrial segment", kind="transaction",
        already_announced_transaction=False)]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_annual_scorecard_with_financial_numbers_is_silent():
    """A yearly bonus plan listing its budget numbers is the routine case."""
    result = detect(milestone_event(
        is_annual_cycle=True, grant_type="Cash Bonus", grant_rationale="annual bonus plan",
        recipient_count=5, goals=[goal(
            goal="fiscal 2027 revenue of $50 million", kind="financial",
            target_value=50_000_000, deadline="2027-12-31")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)
    assert any("annual grant" in r.lower() for r in result.pass_reasons)


def test_severance_tied_to_a_transition_task_is_silent():
    result = detect(milestone_event(
        grant_type="Severance", grant_rationale="separation agreement",
        goals=[goal(goal="completion of the fiscal 2026 audit", kind="other")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_rank_and_file_and_director_awards_are_silent():
    for role in ("OTHER", "DIRECTOR"):
        result = detect(milestone_event(role_class=role, executive="Plan participants"))
        assert "MILESTONE_CONVICTION" not in types_of(result), role


def test_ragged_goal_shapes_do_not_raise_or_fire():
    for bad in ("FDA approval", [None, 7, {}], {"goal": "FDA approval"}, [{"goal": ""}]):
        result = detect(milestone_event(goals=bad))
        assert "MILESTONE_CONVICTION" not in types_of(result), bad


# --- shapes taken from stored production filings ----------------------------

def test_percent_of_an_undisclosed_plan_is_silent():
    """Seen on stored filings: a digit, but the budget itself is never given."""
    for text in ("diluted EPS at 90% of Plan threshold and 100% of Plan target",
                 "Adjusted Income above 85% and 100% of the Company's fiscal 2027 target",
                 "exceeds 90% of budgeted Net Revenue"):
        result = detect(milestone_event(goals=[goal(goal=text, kind="financial", deadline=None)]))
        assert "MILESTONE_CONVICTION" not in types_of(result), text


def test_redacted_milestones_are_silent():
    result = detect(milestone_event(goals=[goal(
        goal="development and regulatory milestones (details redacted)", kind="product")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_transition_award_milestones_are_silent():
    result = detect(milestone_event(
        grant_type="Cash Transition Award", grant_rationale="leadership transition",
        goals=[goal(goal="successor onboarding and knowledge transfer", kind="other")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_real_shapes_that_must_fire():
    cases = [
        ("FDA approval of the Biologics License Application for Deramiocel", "regulatory", None),
        ("securing at least $50,000,000 of U.S. Government funding", "transaction", 50_000_000),
        ("same store sales growth of at least 2% in fiscal 2027 and 2028", "financial", 2),
        ("fiscal 2029 Adjusted EBITDA Margin of at least 24.9%", "financial", 24.9),
    ]
    for text, kind, value in cases:
        result = detect(milestone_event(role_class="CFO", goals=[goal(
            goal=text, kind=kind, target_value=value, deadline=None)]))
        assert "MILESTONE_CONVICTION" in types_of(result), text


# --- evidence wording, from the first production run -------------------------

def test_a_sentence_long_grant_value_does_not_bury_the_goal():
    evidence = milestone(detect(milestone_event(
        grant_type="Stock Options",
        grant_value="Option to purchase 300,000 shares; exercise price of $1.91 per share"))).evidence
    assert evidence.startswith("Jane Doe (CEO): Stock Options tied to FDA approval of XYZ-101")


def test_short_value_is_kept_beside_the_type():
    evidence = milestone(detect(milestone_event(
        grant_type="Performance-Based RSUs", grant_value="$1,600,000"))).evidence
    assert "Performance-Based RSUs ($1,600,000) tied to" in evidence


def test_goal_reads_mid_sentence_without_touching_acronyms():
    lowered = milestone(detect(milestone_event(goals=[goal(
        goal="Completion of a Nasdaq uplisting", kind="transaction")]))).evidence
    assert "tied to completion of a Nasdaq uplisting" in lowered
    assert "tied to FDA approval" in milestone(detect(milestone_event())).evidence


# --- tightened after reading all 34 hits of the first production run ---------

def test_cash_bonus_scorecard_with_named_numbers_is_silent():
    """SIM Acquisition, Hour Loop, Castellum: a one-year cash bonus the filing
    never calls annual, on budget figures."""
    result = detect(milestone_event(
        grant_type="Cash Bonus", is_annual_cycle=None, grant_rationale="employment agreement",
        goals=[goal(goal="Adjusted EBITDA of $20 million for calendar year 2027",
                    kind="financial", target_value=20_000_000)]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_cash_bonus_duty_lists_are_silent():
    """Lesaka, Phunware, AIB Data Centers."""
    result = detect(milestone_event(grant_type="Cash Bonus", goals=[
        goal(goal="Execute various finance function improvement plans", kind="operational"),
        goal(goal="Successful hiring of key executives", kind="operational"),
        goal(goal="Completion of a successful Strategic Transaction", kind="transaction")]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_cash_bonus_on_a_trial_or_approval_still_fires():
    """Immunic: $200,000 on the Phase 3 trial meeting its endpoints."""
    result = detect(milestone_event(grant_type="Cash Bonus", goals=[goal(
        goal="Phase 3 trial meets primary efficacy and safety goals", kind="product")]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_unquantified_other_goals_are_silent():
    """Fluence, LSI: a duty or an approval, not an outcome."""
    for text in ("Placement of a permanent President and Chief Executive Officer",
                 "Board approval of the proposed five-year strategic plan"):
        result = detect(milestone_event(goals=[goal(goal=text, kind="other")]))
        assert "MILESTONE_CONVICTION" not in types_of(result), text


def test_peer_relative_goal_is_silent():
    """Steven Madden: the bar moves with the peer group."""
    result = detect(milestone_event(grant_type="Performance Shares", goals=[goal(
        goal="average annual return on capital at the 50th percentile relative to the peer group",
        kind="financial", target_value=50)]))
    assert "MILESTONE_CONVICTION" not in types_of(result)


def test_payout_scale_wording_does_not_hide_a_real_number():
    """Radian: missed on the first run because '100% of target' read as a
    percentage of an undisclosed target."""
    result = detect(milestone_event(goals=[goal(
        goal="Cumulative growth in LTI Book Value per Share of 35% yields 100% of target",
        kind="financial", target_value=35, deadline="2029-03-31")]))
    assert "MILESTONE_CONVICTION" in types_of(result)


def test_warrants_and_preferred_stock_count_as_equity():
    for grant_type in ("Performance Warrants", "Performance-Based Series A Preferred Stock"):
        result = detect(milestone_event(grant_type=grant_type, goals=[goal(
            goal="Butte Measured Resource of at least 2.0 times the baseline",
            kind="operational", target_value=2)]))
        assert "MILESTONE_CONVICTION" in types_of(result), grant_type


def test_zero_payout_floor_is_not_the_headline_goal():
    """Radian's line led with the tier at which the award pays nothing."""
    signal = milestone(detect(milestone_event(goals=[
        goal(goal="Cumulative growth in LTI Book Value per Share at or below 20% yields 0% of target",
             kind="financial", target_value=20, deadline="2029-03-31"),
        goal(goal="Cumulative growth in LTI Book Value per Share of 35% yields 100% of target",
             kind="financial", target_value=35, deadline="2029-03-31")])))
    assert "of 35%" in signal.evidence
    assert len(signal.data["goals"]) == 1
