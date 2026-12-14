# Release Planner Quality Gate

QG1 validates planning Features and RHAISTRAT Initiatives against a fixed
seven-item Definition of Ready checklist.

## Active checklist

1. Product Manager (`customfield_10469`)
2. Target Version (`customfield_10855`)
3. Release Type (`customfield_10851`)
4. Assignee / Delivery Owner (`assignee`)
5. Feature Human Signoff (`strat-creator-human-sign-off`)
6. Product Documentation Required (`customfield_10665`; if Yes, `Documentation`
   component required)
7. Fix Version (`fixVersions`)

Feature Human Signoff is required for AI First Features and N/A for Legacy Features. The label authorizes Epic
Creator and attests to the underlying readiness confirmations. QG1 does not
inspect child Epics.

## Configuration

`config/pipeline-settings.yaml` contains:

- `checks.hard_checks`: exactly seven active checks.
- `checks.retired_hard_checks`: eleven preserved but inactive definitions.
- `retired_rice_config`: preserved RICE settings, not read by QG1.

`validate_active_checks()` enforces the exact active set and count at startup.

## Architecture

Python handles discovery, field/label checks, verdicts, labels, comments, and
artifacts. QG1 no longer invokes Claude or any RICE skill.

Discovery population:

```text
(RHAISTRAT Feature/Initiative) OR (AIPCC Feature)
```

Target Versions come from future code-freeze events in
`config/release-calendar.json` and expand to RHOAI/RHAII/RHELAI names.

## Execution

```bash
python scripts/quality_gate.py --issue RHAISTRAT-1745
python scripts/quality_gate.py --issue RHAISTRAT-1745 --dry-run
python scripts/quality_gate.py
python scripts/quality_gate.py --dry-run
```

Requires `JIRA_SERVER`, `JIRA_USER`, and `JIRA_TOKEN`.

## Labels

- `rp-qg1-pass` — all seven checks pass.
- `rp-qg1-fail` — at least one active check fails.
- `rp-qg1-auto-rice` — retained only for historical tickets; QG1 no longer
  applies it.

## Testing

Run `make test`. Use `make test-unit` for script-only changes and
`make test-integration` for Jira-touching changes.
