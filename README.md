# release-planner-quality-gate

Quality Gate 1 (QG1): Feature Definition of Ready for Planning. QG1 evaluates
in-scope Features against a fixed **seven-item checklist** and applies
`rp-qg1-pass` or `rp-qg1-fail`.

The move from the former 17-item checklist to seven — what was retired, and
why — is documented in [docs/WHAT-CHANGED.md](docs/WHAT-CHANGED.md).

## Active checklist

| # | Readiness criterion | Evidence |
|---|---------------------|----------|
| 1 | Product Manager | `customfield_10469` is set |
| 2 | Target Version | `customfield_10855` is set |
| 3 | Release Type | `customfield_10851` is set |
| 4 | Assignee (Delivery Owner) | `assignee` is set |
| 5 | Feature Human Signoff | `strat-creator-human-sign-off` label is present (AI First Features; N/A for Legacy) |
| 6 | Product Documentation Required | Yes/No field is set; if Yes, the `Documentation` component is required |
| 7 | Fix Version | `fixVersions` is set; N/A until Target Version is set |

`strat-creator-human-sign-off` is required for every in-scope **AI First**
Feature (anything carrying a `strat-creator-*` label). Legacy Features evaluate
the check as N/A: they never carried this label, and requiring it retroactively
would fail Features whose owners changed nothing. A Legacy Feature therefore
fails only on the other six criteria.

For AI First Features the label attests that the Assignee has confirmed
requirements clarity, risks and assumptions, architectural alignment,
acceptance criteria, and components/cross-team impacts, and authorizes Epic
Creator to generate Epics. QG1 does not inspect or wait for child Epics.

The checklist is fixed at seven. Startup validation rejects a configuration that
does not contain exactly the seven named active checks.

## Retired checks

The former 17-item checklist components are retired, not removed. Their
definitions are preserved under `checks.retired_hard_checks` in
`config/pipeline-settings.yaml`, with supporting RICE settings under
`retired_rice_config`. They are never instantiated, evaluated, scored, or
allowed to invoke automation.

Retired items:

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

The RICE implementation remains in the repository for reference but is off the
QG1 execution path. Existing `rp-qg1-auto-rice` labels are left untouched.

## Discovery

QG1 discovers candidates with:

```text
((project = RHAISTRAT AND issuetype in (Feature, Initiative))
 OR (project = AIPCC AND issuetype = Feature))
```

It excludes Closed, Resolved, and Cancelled issues and limits Target Version to
release-calendar events whose code freeze is still in the future. The calendar
expands to RHOAI, RHAII, and RHELAI picklist values, then the expanded names
are reconciled against the Target Version picklists Jira actually has (one
`GET /project/{key}/versions` per configured project): exact matches are
kept; names are extended with the Jira picklists that add the bracket-tag
suffix (`name + " - […]"`, e.g. `3.8 GA RHOAI RELEASE` → `3.8 GA RHOAI
RELEASE - [SUMMIT]`), and both spellings are kept when they coexist, so
issues holding either stay discoverable; other unrecognized shapes are
dropped with a loud warning — Jira silently ignores unknown names in the
JQL `IN` clause, so without this a picklist rename would darken discovery
without any error. Archived picklists never satisfy a match, and picklists
for cycles the calendar does not cover trigger a reverse-coverage warning
(the failure shape that darkened 99 3.8-targeted Features while the
calendar was still valid). If the picklist fetch itself fails, the run
degrades to the calendar-expanded names with a warning, and the outcome is
recorded in the run artifact's `discovery` block. The explicit
`target_versions` override bypasses reconciliation and is used as written
(bare `3.*` entries are still expanded; emergency scope-narrowing).

Features with a blank Target Version are also in scope
(`include_blank_target_version`), so a Feature missing that field gets a gate
comment reporting it rather than disappearing from discovery. If the calendar
resolves no versions at all, discovery still fails closed — it never widens to
the whole backlog just because blank Target Versions are allowed.

Blank-Target-Version Features are **observation only**
(`observation_only_when_no_target_version`): they receive the gap table and a
`QG1-FP` fingerprint, but no `rp-qg1-pass`/`rp-qg1-fail` label, because a
Feature that has not entered planning is not failing readiness. Once a Target
Version is set, it is scored and labelled normally on the next run.

Features remain in RHAISTRAT. Engineering Epics and lower-level work may live in
other projects; QG1 does not inspect them.

## Execution

Prerequisites:

- Python 3.11+
- `uv`
- Jira API credentials:

```bash
export JIRA_SERVER=https://redhat.atlassian.net
export JIRA_USER=your-email@redhat.com
export JIRA_TOKEN=your-api-token
```

Commands:

```bash
make install

make run-issue-dry ISSUE=RHAISTRAT-1745
make run-issue ISSUE=RHAISTRAT-1745
make run-dry
make run
```

`--dry-run` evaluates the gate but writes nothing to Jira.

Staged rollouts:

```bash
# Evaluate only the first 25 discovered Features
python -m scripts.quality_gate --limit 25

# Evaluate one project only (must be a configured scope)
python -m scripts.quality_gate --project AIPCC --limit 25
```

`--limit` and `--project` apply to batch runs only and are ignored with
`--issue`. Use them for a first run after a checklist change, since the
fingerprint includes the check configuration and every in-scope Feature is
rewritten once.

QG1 does not contain a scheduler. Production cadence is controlled by the
external GitLab `qg1-batch` runner, currently documented as running daily at
03:27 UTC.

## Gate results

- All seven checks must pass for `rp-qg1-pass` (N/A items count as pass).
- Any active failure applies `rp-qg1-fail`.
- Comments and artifacts show `Score: X/7`.
- Gate labels are swapped with two sequential writes (add then remove), not
  atomically.
- Unchanged bot-authored comments are skipped via the `QG1-FP` fingerprint.
- The fingerprint includes a hash of the active check configuration, so a
  checklist change forces revalidation.

## Failure modes (loud exits)

Two production incidents ran **green while doing nothing**: the stale-calendar window (2026-10-24 → 2026-11-11) and the revoked-credential window (2026-11-15 → 2026-11-16). The second was silent because Jira Cloud's search endpoint degrades invalid Basic credentials to *anonymous* — HTTP 200 with zero rows, not 401 — so an empty search is indistinguishable from an empty backlog. The gate now fails loudly instead:

| Exit code | Condition | Meaning |
|---|---|---|
| 2 | `GET /rest/api/3/myself` rejected the credentials at startup | Dead/rotated token; search would silently return zero issues as anonymous |
| 3 | Discovery returned 0 issues while the release calendar resolves ≥1 target version | Credentials lost visibility, or Jira search is degraded — anomalous with a live calendar |
| 4 | Discovery returned 0 issues because the calendar resolved no target versions | Calendar expired (fail-closed to the never-match sentinel — update `config/release-calendar.json`), the calendar file missing/unreadable (check `jql.calendar_path` and read access), **or** every in-window picklist was dropped by reconciliation: Jira has none of the matching Target Versions (renamed or unsynced — the message names them) |
| 5 | `--issue KEY` not found or not visible to these credentials | Single-issue mode |

Zero-issue `run-data.json` is still written (and pushed to the archive) before exiting, so the audit trail is unchanged — only the exit status and stderr now tell the truth.

**Degraded output (exit 0):** if stdout fails while printing the end-of-run summary — e.g. a non-blocking fd whose pipe buffer fills (the 2026-11-20 → 2026-12-03 crash window) — the run prints one `WARNING: summary output failed (...)` line to stderr, redirects stdout to a discard sink, and continues: `run-data.json` is already on disk and all labels/comments are still applied. The job stays green because the artifact and the Jira writes are the product; the summary can be rebuilt from the artifact. Error-path stderr diagnostics are likewise best-effort and can never abort the write loop.

## Updating the Release Calendar

Discovery only finds Target Versions whose **code freeze is still in the future**, resolved from `config/release-calendar.json`. A release cycle missing from that file falls out of discovery: issues targeting it are invisible to the gate, and once no in-window cycle remains at all, discovery fail-closes to a never-match Target Version clause, every run reports `No issues found to evaluate.`, and the batch exits 4 (see [Failure modes](#failure-modes-loud-exits)). The nightly reverse-coverage warning names unreleased Jira picklists the calendar does not cover. Re-sync the calendar whenever a new cycle starts planning or dates move:

```bash
uv run python scripts/update_release_calendar.py --dry-run   # preview changes
uv run python scripts/update_release_calendar.py             # write the file
```

The script reads the RHOAI planning-freeze / code-freeze / release milestones straight from [Product Pages](https://productpages.redhat.com) (API v7), the system of record for release schedules. Authentication, in order of precedence (the first that applies wins):

1. `PRODUCTPAGES_TOKEN` — a raw access token sent as a Bearer header.
2. `PRODUCTPAGES_CLIENT_ID` + `PRODUCTPAGES_CLIENT_SECRET` — an EmployeeIDP service account (client_credentials grant), for automation. Request one through IT's SSO service account form (Production environment).
3. **Kerberos ticket** (fallback when no credential env vars are set) — just `kinit` first; the script rides the Product Pages OIDC login flow with SPNEGO via `curl --negotiate`.

`--base-url` must be HTTPS on an approved Product Pages host (default allowlist: `productpages.redhat.com`, `pp.engineering.redhat.com`; extend via `PRODUCTPAGES_ALLOWED_HOSTS`) so credentials are never sent over cleartext or to an unexpected host.

Behavior notes:

- Events are keyed by `(version, event)`; releases fetched from Product Pages are added or updated, and everything else (including hand-adjusted historical rows) is left untouched. A date Product Pages does not carry never overwrites an existing value — and a previously reported milestone that vanishes from the fetch is called out in the output.
- Rows from a release page that belong to a different version (predecessor milestones copied onto later pages) are non-authoritative: they only fill gaps, never override.
- Dates in Product Pages move as schedules slip — the printed change list (and your git diff) is the review surface. Commit the regenerated file like any other config change.
- Draft and invalid schedule rows are ignored; non-ISO dates and malformed rows are skipped with a warning; freeze spans use the last day; release dates come only from the top-level `jira-sync` rows.
- The calendar is written atomically, so an interrupted run cannot truncate it. If nothing at all can be extracted, the script exits 2 (use `--allow-empty` to downgrade) rather than claiming the calendar is current.
- `generatedAt` / `sync.ranAt` record the last run that changed content; a provenance change (different releases or product line) also counts as a change so the sync block converges.
- The calendar refuses to sync a different `--product-line` over one already synced (events are keyed by `(version, event)` only — pass `--force-product-line` to override). `--releases rhai-3.7` syncs a single release.

The gate itself also fails loudly: a zero-issue batch run exits 4 when the calendar resolves no future code freeze (see [Failure modes](#failure-modes-loud-exits)), a CI guard test (`test_release_calendar.py`) requires the committed calendar to always contain a code freeze ≥ 30 days out — so an exhausted calendar turns red instead of silently evaluating nothing — and each nightly batch run prints a stderr warning once the calendar's last future code freeze is within 30 days, so the job trace shows the cliff coming.

## Testing

```bash
make test
make test-unit
make test-integration
```

Integration tests use [jira-emulator](https://github.com/ederign/jira-emulator) — an in-memory Jira server that starts per-session and resets state per-test. No real Jira credentials are needed for tests.

Project layout:

```text
config/pipeline-settings.yaml  Active seven + retired definitions
scripts/quality_gate.py        Orchestrator
scripts/checks/                Check framework and implementations
scripts/release_calendar.py    Target Version resolution
scripts/update_release_calendar.py  Rebuild release-calendar.json from Product Pages
scripts/report.py              JSON + YAML artifacts
tests/                         Unit and integration coverage
```
