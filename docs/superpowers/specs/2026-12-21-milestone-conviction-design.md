# Milestone conviction: comp tied to a specific disclosed goal

## Why

An award that vests when a named thing happens (FDA approval of a drug by a
date, the 500th store, $1B of revenue by 2028) is the board writing down its
operating plan, the way a price hurdle writes down its price target. Before
this change the scanner flattened such goals into one free-text field
(`operating_hurdles`) that no detector read, and an annual grant carrying one
was labelled "routine". A stored example: PSUs vesting on two FDA approvals
sat in PASS.

## Goals and non-goals

- Surface awards whose goal the filing actually states. Named financial
  figures count (decided by the user).
- Stay silent on the default design: "based on revenue and EBITDA goals",
  goals "to be established", redacted goals, a percentage of an undisclosed
  budget.
- Anti-goal: a signal that fires on every PSU. Of 4,136 scored 8-Ks, 229 have
  any operating-hurdle text; reading 70 of them, about 6 state a goal. Expected
  fire rate is roughly 0.5% of filings.

## Approaches considered

1. **Parse the existing free text in the detector.** Free, works on history,
   but cannot tell "revenue of $1B" from "90% of budgeted revenue" reliably
   and guesses where the project rule is never to guess. Rejected.
2. **Let the judge find them.** No schema change, but the judge only reads
   filings a detector already flagged, so the misses stay missed. Rejected.
3. **Structured extraction plus a typed detector (chosen).** `milestone_goals`
   per comp event, a `MILESTONE_CONVICTION` detector, judge guidance. Costs a
   re-extraction for old rows, limited to the 229 that can hold a goal.

## Design

- **Extraction** (`prompts/prompt_v4.txt`): `milestone_goals` list, empty by
  default; each entry has goal, kind, target_value/unit, deadline, vest_pct,
  already_announced_transaction.
- **Detector** (`signals._detect_milestone_conviction`): bullish, severity 3
  (reaches the judge), +1 when two of {dated, outside the annual cycle, sole
  grant to the CEO} hold. Officers only. Silent for exit and transition pay,
  for bonuses on closing an already-announced deal, and for annual-cycle
  awards whose only goals are financial (a budget scorecard; switch:
  `milestone_annual_financial_fires` in `config/signal_weights.json`).
- **PASS rule**: an annual grant with a one-off milestone is no longer called
  routine.
- **Judge** (`prompts/prompt_judge.txt`): weigh distance from today's
  business, deadline, weight in the award, and whether the number is new.
- **Display**: "Pays on: ..." line under each award on the filing page.
- **History**: `reanalyze.py --milestones` (and the Reanalyze workflow input)
  re-extracts only rows with operating-hurdle text read by an older prompt.
- `PIPELINE_VERSION` is `v4.6-signals`.

## Not verified

No model was called in building this. The detector is tested on goal shapes
copied from stored filings; how well the cheap extraction model fills
`milestone_goals` is unmeasured until the `--milestones` run.
