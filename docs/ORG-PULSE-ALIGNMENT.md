# Org Pulse ↔ QG1 FPDoR alignment

QG1 and the Org Pulse readiness display are separate implementations. Both use
a fixed denominator and display the same assessed version of a Feature in the
`X/N` format.

## Agreed seven-item checklist

1. Product Manager
2. Target Version
3. Release Type
4. Assignee (Delivery Owner)
5. Feature Human Signoff via `strat-creator-human-sign-off`
6. Product Documentation Required
7. Fix Version

Feature Human Signoff is required for every in-scope AI First Feature and is
N/A for Legacy Features, which never carried the label. The label covers
requirements clarity, risks and assumptions, architectural alignment,
acceptance criteria, components/cross-team impacts, and authorization to create
Epics. It does not assert that child Epics already exist.

## QG1 evidence

| Item | QG1 evidence |
|------|--------------|
| Product Manager | `customfield_10469` set |
| Target Version | `customfield_10855` set |
| Release Type | `customfield_10851` set |
| Assignee (Delivery Owner) | `assignee` set |
| Feature Human Signoff | `strat-creator-human-sign-off` present |
| Product Documentation Required | Yes/No field set; if Yes, `Documentation` component present |
| Fix Version | `fixVersions` set |

## Retired QG1 checks

The previous 17-item model is retired. Definitions remain in
`config/pipeline-settings.yaml` under `checks.retired_hard_checks` but are not
evaluated:

- RICE
- Priority
- Components as a separate check
- Strategy Rubric Pass
- Child Epics
- Requirements Clarity
- Acceptance Criteria
- Risks and Assumptions
- Architectural Alignment
- UXD
- Cross-team Dependencies

## Org Pulse follow-up

The Org Pulse `fpdor.js` readiness model is being updated separately to match
this agreed seven-item contract. Until that follow-up lands, Org Pulse may show
a different checklist and differing `X/N` totals.
