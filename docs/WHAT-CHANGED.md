# Feature Readiness Criteria: 17 → 7

**What changed:** QG1's readiness checklist drops from 17 criteria to 7.
Eleven checks were retired, six were carried over, and one — Fix Version — was
added.

**Why:** The 17-item list had become a wall of X's, and it wasn't clear which
fields genuinely had to be closed. Many items were presence checks ("is this
field filled in?"). The new list separates the field work humans must do from
the verification that automation already handles, or that a reviewer now
performs once, in Feature Human Signoff.

This page is the companion to the FPDoR Confluence page: it explains what
changed and why, without restating the operational checklist.

## The seven critical criteria

| # | Criterion (Jira field) | Owner | What "ready" looks like |
|---|---|---|---|
| 1 | **Product Manager** | Product Manager | Populated with the PM who owns the feature. Cloning usually carries it over, but not always — verify your name is there. |
| 2 | **Target Version** | Product Manager | The release the feature is *intended* to ship in. Intent, not a guarantee. |
| 3 | **Release Type** | Product Manager | DP, TP, or GA. This selection triggers the automated onboarding epic. |
| 4 | **Assignee** | PM assigns; Assignee verifies | The person accountable for delivery. Formerly "Delivery Owner" — renamed to match the Jira field. |
| 5 | **Product Documentation Required** | Product Manager | Yes or no. Formerly "Docs Impact" — renamed to match the Jira field. |
| 6 | **Feature Human Signoff** | Assignee | The Assignee worked through the quality gate and applied `strat-creator-human-sign-off`. Required for AI First Features; N/A for Legacy. |
| 7 | **Fix Version** *(new)* | Assignee | Set last, once epics exist. The Assignee's statement that scoping is understood and complete. Only required once a Target Version exists. |

## What Feature Human Signoff covers

Signoff is the single quality gate, and the reason it is the most important item
on the list. It applies to AI First Features. Legacy Features are exempt: they
never carried the label, and requiring it retroactively would fail Features
whose owners changed nothing. A Legacy Feature fails only on the other six
criteria.

For an AI First Feature, the Assignee reviews it and confirms:

- **Components** identified by the tool are accurate (and adds any missing ones)
- **Requirements** are clear and understandable
- **Cross-team dependencies** are identified, and verified where needed
- **Acceptance criteria** are present and clear
- **Risks and assumptions** are accurate — reviewed, not merely present
- **Architectural alignment** exists
- **Scope** looks right for the feature

**How it is recorded:** once every piece above is confirmed, the Assignee
manually applies `strat-creator-human-sign-off`. Applying that label *is* the
signoff — there is no separate checkbox. Once the label appears, Epic Creator
generates child Epics.

## The 11 retired checks, and where they went

| Retired check | Why | Where it is covered now |
|---|---|---|
| RICE score | Auto-calculated; used about half the time and not referenced in prioritization | Nowhere — retired outright |
| Priority † | Not discussed in the original walkthrough; retired as part of the simplification | Not checked by QG1; Priority remains a Jira field |
| Components | Added automatically by the tools | Verified during Feature Human Signoff |
| Strategy Rubric Pass † | Not discussed in the original walkthrough; the rubric precedes human signoff | Feature Human Signoff |
| Child Epics | Created automatically, after other work is done | Assignee reviews them before setting Fix Version |
| Requirements Clarity | A presence check, not a judgment | Part of reading the refined feature at signoff |
| Acceptance Criteria | A presence check, not a judgment | Confirmed at signoff |
| Risks and Assumptions | Presence was checked instead of accuracy | Confirmed at signoff |
| Architectural Alignment | A separate box for something the reviewer already reads for | Confirmed at signoff |
| UXD | Only one of several components that may be chosen | Covered by the Components check at signoff |
| Cross-team Dependencies | Duplicated work already done by reading the feature | Verified during Feature Human Signoff |

† These two were retired without being discussed in the original walkthrough.
The rationale above is inferred from the surrounding changes and should be
confirmed before this document is circulated more widely.

**Net change:** 17 − 11 retired + 1 added = 7.

## Also no longer tracked

Two things people will notice are gone, and neither was ever a hard check:

- **Source (RFP vs. SDLC).** No longer tracked as a criterion — roughly 98% of
  features now arrive through the tooling, so the distinction stopped carrying
  information.
- **"Does the sign-off label exist?"** The label is still an active check, but
  you don't tick a separate box for it: applying the label is how the Assignee
  records that signoff happened.

## How the flow works now

1. **PM sets the five owner fields** during refinement: Product Manager, Target
   Version, Release Type, Assignee, Product Documentation Required.
2. **Assignee completes Feature Human Signoff**, working through every piece of
   the quality gate.
3. **Assignee applies the sign-off label** once all of it is confirmed.
4. **Child Epics are created automatically** — typically within about 12 hours
   of the label appearing.
5. **Assignee reviews the Epics and sets Fix Version.** The feature is now Ready.

## Why this is better

- **Fewer boxes, more judgment.** We stopped asking whether a field was filled
  in and started asking whether it was *right*.
- **Automation owns the mechanical work.** Components, child Epics, and RICE
  scores are all generated — checking them by hand added confusion, not
  confidence.
- **One place to verify quality.** Signoff absorbs the checks that used to live
  in separate rows, so reviewers have one coherent pass instead of ten small
  ones.
- **Signoff is a deliberate act, not a status.** The label only appears because
  the Assignee put it there after doing the work, so its presence means
  something.
- **Fix Version is last for a reason.** Assigning it means the Assignee has seen
  the Epics and understands the scope and magnitude of the feature. That is a
  stronger readiness signal than any individual checkbox.

## What you see in Jira

Each Feature gets **one comment and one label** (`rp-qg1-pass` or
`rp-qg1-fail`). The comment holds a seven-row table and a score like `4/7`, with
failing rows sorted to the top. When someone fixes a gap, the same comment is
rewritten on the next run — no new table is added, and nothing is written when
the result has not changed.

Two timings to know:

- **The gate runs nightly**, at roughly 03:27 UTC. Edits land in the next
  morning's run, not immediately.
- **The first run after this change rewrites every in-scope Feature**, because
  the checklist change invalidates the previous results. Expect a day of
  Features "changing" that nobody touched. That is intended revalidation.

A Feature with no Target Version now appears with that item marked FAIL, rather
than being skipped. Previously it received no comment at all, which read as "the
gate isn't running."

These unplanned Features are reported as **INCOMPLETE**, not FAIL: the table
lists the gaps, but no pass/fail label is applied, because a Feature nobody has
scheduled is not failing readiness. The same applies to Fix Version, which shows
N/A until a Target Version exists. Both are scored and labelled normally once
the Feature is planned.

## Rollout

The first run after this change is large (~1,339 in-scope issues, roughly
2.7k–3.6k Jira calls), so stage it:

```bash
python -m scripts.quality_gate --dry-run                # evaluate, write nothing
python -m scripts.quality_gate --issue RHAISTRAT-XXXX   # canary
python -m scripts.quality_gate --project AIPCC --limit 25
python -m scripts.quality_gate --limit 100
python -m scripts.quality_gate                          # full batch
```

`--limit` and `--project` are batch-only and ignored with `--issue`.
