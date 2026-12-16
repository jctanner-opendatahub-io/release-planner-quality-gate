"""Release Quality Gate 1: Feature Definition of Ready for Planning.

Main orchestrator: discovers issues, evaluates checks, manages labels.
"""
import argparse
import hashlib
import json
import os
import re
import sys
import urllib.error
from datetime import date, datetime, timezone

import yaml

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from scripts.checks import (
    instantiate_checks,
    compute_verdict,
    compute_fpdor_score,
    FPDOR_TOTAL_COUNT,
    CheckResult,
)
import scripts.checks.hard_checks  # noqa: F401 — registers check types
from scripts.jira_utils import (
    require_env,
    verify_credentials,
    search_issues,
    get_issue,
    add_labels,
    remove_labels,
    add_comment,
    markdown_to_adf,
    fetch_child_epics_by_parent,
    api_call,
    api_call_with_retry,
    DEFAULT_ENGINEERING_PROJECTS,
)
from scripts.checks.hard_checks import (
    CHILD_EPICS_ATTR,
    preview_child_keys,
)
from scripts.fpdor_severity import check_severity_label, sort_checks_for_display
from scripts.release_calendar import (
    resolve_calendar_expiry,
    resolve_discovery_target_versions,
)


CONFIG_PATH = os.path.join(
    os.path.dirname(__file__), "..", "config", "pipeline-settings.yaml"
)


def load_config(path=None):
    """Load pipeline settings from YAML."""
    path = path or CONFIG_PATH
    with open(path) as f:
        return yaml.safe_load(f)


ACTIVE_CHECK_NAMES = (
    "has_pm",
    "has_target_version",
    "has_release_type",
    "has_delivery_owner",
    "has_sign_off",
    "has_docs_impact",
    "has_fix_version",
)


def validate_active_checks(config):
    """Fail fast unless the active gate exactly matches the agreed seven."""
    active = config.get("checks", {}).get("hard_checks") or []
    names = [c.get("name") for c in active]
    if len(active) != FPDOR_TOTAL_COUNT:
        raise ValueError(
            f"QG1 requires exactly {FPDOR_TOTAL_COUNT} active checks; "
            f"found {len(active)}"
        )
    if len(set(names)) != len(names):
        raise ValueError("QG1 active check names must be unique")
    if set(names) != set(ACTIVE_CHECK_NAMES):
        missing = sorted(set(ACTIVE_CHECK_NAMES) - set(names))
        unexpected = sorted(set(names) - set(ACTIVE_CHECK_NAMES))
        raise ValueError(
            "QG1 active check set does not match the agreed seven "
            f"(missing={missing}, unexpected={unexpected})"
        )


def _scope_clause(scope: dict) -> str:
    """Build one project + issuetype scope clause."""
    project = scope["project"]
    types = scope.get("issuetypes") or ["Feature"]
    if len(types) == 1:
        type_clause = f'issuetype = {types[0]}'
    else:
        type_list = ", ".join(types)
        type_clause = f"issuetype in ({type_list})"
    return f"(project = {project} AND {type_clause})"


# Sentinel so empty calendar/TV resolution cannot scan the whole backlog.
_NO_TV_SENTINEL = "__qg1-no-discovery-target-versions__"


def _requires_target_version_clause(jql_cfg: dict) -> bool:
    """True when discovery must constrain Target Version (fail closed)."""
    if jql_cfg.get("target_versions"):
        return True
    return bool(jql_cfg.get("target_versions_from_calendar", True))


def _configured_projects(jql_cfg: dict) -> list:
    """Return the project keys named by the discovery configuration."""
    scopes = jql_cfg.get("scopes")
    if scopes:
        return [scope["project"] for scope in scopes]
    return [jql_cfg["project"]] if jql_cfg.get("project") else []


def _extract_versions(rows) -> dict[str, dict]:
    """Map name -> version dict for well-formed rows; others skipped."""
    out: dict[str, dict] = {}
    for version in rows or []:
        if isinstance(version, dict):
            name = str(version.get("name") or "").strip()
            if name:
                out[name] = version
    return out


def _fetch_project_versions_one(server, user, token, project) -> dict[str, dict]:
    """Version dicts for one project, from the versions endpoint.

    ``GET /rest/api/3/project/{key}/versions`` returns every version of
    the project. Jira Cloud serves it as a plain JSON array on this
    instance (verified live against a 225-version project) but may serve
    the paged shape (``values`` / ``maxResults`` / ``isLast``) elsewhere;
    both are handled. Uses ``api_call_with_retry`` so a transient 429/5xx
    does not silently skip validation for a night.
    """
    collected: dict[str, dict] = {}
    start_at = 0
    first = True
    while True:
        path = f"/project/{project}/versions"
        if not first:
            path += f"?startAt={start_at}&maxResults=50"
        payload = api_call_with_retry(server, path, user, token)
        first = False
        if isinstance(payload, list):
            # Plain-array shape: the complete list in one response.
            collected.update(_extract_versions(payload))
            return collected
        if isinstance(payload, dict) and "values" in payload:
            values = payload.get("values") or []
            collected.update(_extract_versions(values))
            page_size = payload.get("maxResults") or 50
            if payload.get("isLast") or len(values) < page_size:
                return collected
            start_at += len(values)
            continue
        raise ValueError(
            f"unexpected versions payload for {project}: "
            f"{type(payload).__name__}"
        )


def fetch_project_versions(server, user, token, projects):
    """Map name -> version dict across the given projects.

    Prefers the versions endpoint (complete on Jira Cloud); when it is
    not implemented (jira-emulator), falls back to the versions embedded
    in the project payload. A payload without a ``versions`` key is a
    fetch error (raising, so the caller degrades), never an empty
    inventory: treating a shape change as "project has no picklists"
    would falsely drop every name.
    """
    versions: dict[str, dict] = {}
    for project in projects:
        # Archived picklists are never the intended live target of an
        # in-window calendar event, and keeping them would let a renamed-
        # then-archived old name silently suppress its replacement. They
        # are dropped per project BEFORE merging, so an archived entry
        # from one project cannot shadow an active entry of the same
        # name from another.
        try:
            one = _fetch_project_versions_one(server, user, token, project)
        except urllib.error.HTTPError as exc:
            if exc.code != 404:
                raise
            payload = api_call_with_retry(
                server, f"/project/{project}", user, token)
            if not isinstance(payload, dict) or "versions" not in payload:
                raise ValueError(
                    f"project payload for {project} has no 'versions' "
                    "key — cannot validate Target Version names")
            one = _extract_versions(payload.get("versions"))
        for name, version in one.items():
            if not version.get("archived"):
                versions[name] = version
    return versions


# Picklist naming convention: "3.8 EA1 RHOAI RELEASE", optionally with a
# trailing bracket tag ("3.8 GA RHOAI RELEASE - [SUMMIT]"). [Fast-N]
# RHAII trains are deliberately out of scope (own schedule, no calendar
# EA/GA shape).
_PICKLIST_NAME_RE = re.compile(
    r"^(\d+\.\d+)\s+(EA\d+|GA)\s+"
    r"(RHOAI|RHAII|RHELAI|AIPCC)\s+RELEASE"
    r"(?:\s+-\s+\[[^\]]+\])?$",
    re.IGNORECASE,
)

# Bracket-tag charset a Jira-supplied variant may carry. Jira picklist
# names reach the discovery JQL verbatim, so anything outside this safe
# set (quotes, backslashes, parentheses, ...) is a JQL injection attempt
# or a corrupt name (CWE-89/CWE-943) and must never be adopted.
_PICKLIST_TAG_CHARS = r"[A-Za-z0-9 ._-]+"


def _warn_uncovered_picklists(available, constructed):
    """Reverse-coverage: Jira picklists the calendar window does not cover.

    The near-expiry warning fires only when the calendar runs dry; the
    failure class that actually bit (99 3.8-targeted Features dark while
    the calendar was still valid until 2027-01-29) starts when Jira gains
    next-cycle picklists that the calendar has no events for. Warn on
    unreleased, non-archived picklists naming a cycle no in-window
    calendar event covers.
    """
    covered = {name.split()[0] for name in constructed}
    uncovered = sorted(
        name for name, version in available.items()
        if not version.get("released") and not version.get("archived")
        and (match := _PICKLIST_NAME_RE.match(name))
        and match.group(1) not in covered
    )
    if uncovered:
        _eprint(
            "WARNING: Jira has unreleased Target Version picklists for "
            "cycle(s) the release calendar does not cover: "
            f"{', '.join(uncovered)}. Issues targeting them are invisible "
            "to QG1 — run scripts/update_release_calendar.py and commit "
            "the refreshed calendar."
        )


def reconcile_target_versions(server, user, token, config, constructed,
                              project_filter=None):
    """Validate calendar-expanded Target Version names against Jira.

    Jira silently ignores unknown version names in a ``cf[...] IN (...)``
    clause, so a picklist rename darkens discovery without any error —
    the same failure class strat-creator issue #128 / PR #130 fixed by
    deriving versions from the API instead of quoting names. Product
    Pages named the 3.8 GA RHOAI picklist ``3.8 GA RHOAI RELEASE -
    [SUMMIT]``, so the calendar-expanded ``3.8 GA RHOAI RELEASE`` matches
    nothing and 59 3.8-targeted Features would be invisible again.

    For each constructed name:

    - kept as-is when Jira has that exact picklist;
    - augmented with the Jira picklists that extend it with the bracket
      tag suffix ``name + " - [...]"`` (both are kept when they coexist,
      so issues holding either spelling stay discoverable);
    - dropped (with a loud warning) when nothing matches, because the
      never-matching name contributes nothing but silence;
    - malformed bracket-prefixed variants (bad tag charset, unclosed
      tag, trailing text) are never adopted but always warned about,
      even when an exact or valid-tagged sibling exists.

    Also warns (reverse-coverage) when Jira holds unreleased picklists
    for cycles the calendar does not cover.

    Never raises: any fetch failure degrades to the constructed names
    (the pre-reconciliation behavior) with a warning. The explicit
    ``target_versions`` override is kept literal — it is the emergency
    scope-narrowing control.

    Returns ``(reconciled_names, info)`` where ``info`` carries the
    counts and deltas for the run artifact.
    """
    constructed = list(constructed or [])
    info = {
        "constructed": len(constructed), "resolved": 0,
        "substituted": [], "dropped": [], "degraded": False,
        "available": None,
    }
    if not constructed:
        return constructed, info
    jql_cfg = config.get("jql") or {}
    if jql_cfg.get("target_versions"):
        info["resolved"] = len(constructed)
        return constructed, info
    projects = _configured_projects(jql_cfg)
    if project_filter:
        projects = [p for p in projects if p == project_filter]
    if not projects:
        info["resolved"] = len(constructed)
        return constructed, info
    try:
        available = fetch_project_versions(server, user, token, projects)
    except Exception as exc:  # noqa: BLE001 — advisory, never blocks discovery
        info["degraded"] = True
        info["resolved"] = len(constructed)
        _eprint(
            "WARNING: could not list Jira Target Version picklists "
            f"({type(exc).__name__}: {exc}); using calendar-expanded "
            "names without validation."
        )
        return constructed, info
    # Defense in depth: fetch_project_versions already drops archived
    # entries per project, but reconciliation must never let one satisfy
    # a match even if a caller bypasses that filter (a renamed-then-
    # archived old name would silently suppress its replacement).
    available = {
        name: version for name, version in available.items()
        if not version.get("archived")
    }
    if not available:
        info["degraded"] = True
        info["resolved"] = len(constructed)
        _eprint(
            "WARNING: Jira reported no Target Version picklists for "
            f"{', '.join(projects)}; using calendar-expanded names "
            "without validation."
        )
        return constructed, info
    info["available"] = len(available)

    constructed_set = set(constructed)
    reconciled: list[str] = []
    seen: set[str] = set()
    for name in constructed:
        candidates = []
        if name in available:
            candidates.append(name)
        # A Jira-supplied variant is adopted only with the strict
        # "name - [tag]" shape and a restricted tag charset: the variant
        # name is interpolated into the discovery JQL, and a Jira
        # project admin controls picklist names (CWE-89/CWE-943). A tag
        # like [x") OR (labels = "y] must be rejected, not quoted.
        strict_variant = re.compile(
            re.escape(name) + r" - \[" + _PICKLIST_TAG_CHARS + r"\]")
        variants = sorted(
            v for v in available
            if v != name and strict_variant.fullmatch(v))
        # Malformed variants are detected separately from adoption:
        # anything bracket-prefixed that the strict matcher rejects
        # (bad tag charset, unclosed tag, trailing text after the tag)
        # must be warned about even when an exact or valid-tagged
        # sibling exists — the exact match suppresses the no-match
        # warning, so without this the drop is silent (CodeRabbit PR
        # #16 round 3).
        rejected = sorted(
            v for v in available
            if v != name and v.startswith(f"{name} - [")
            and not strict_variant.fullmatch(v))
        if rejected:
            # Jira controls these names; escape line breaks so a
            # crafted picklist name cannot forge extra log lines
            # (CWE-117). The prefix test newly lets newlines through:
            # the old endswith-"]" regex could not match across them.
            rejected_display = ", ".join(
                v.replace("\n", "\\n").replace("\r", "\\r")
                for v in rejected)
            _eprint(
                f"WARNING: ignoring malformed Jira picklist variant(s) "
                f"of {name!r}: {rejected_display}. Issues targeting "
                "them are invisible to QG1. Only 'name - [tag]' variants "
                "whose tag uses letters, digits, spaces, dots, "
                "underscores and dashes, with nothing after the closing "
                "bracket, are adopted (strict shape + JQL injection "
                "guard)."
            )
        if variants:
            _eprint(
                f"NOTE: including Jira picklist variant(s) of {name!r}: "
                f"{', '.join(variants)}."
            )
            candidates.extend(variants)
        if not candidates:
            _eprint(
                f"WARNING: no Jira Target Version matches {name!r} "
                "— dropping it from discovery (Jira silently ignores "
                "unknown names in the JQL IN clause)."
            )
            info["dropped"].append(name)
            continue
        for candidate in candidates:
            if candidate not in seen:
                seen.add(candidate)
                reconciled.append(candidate)
    info["resolved"] = len(reconciled)
    info["substituted"] = [n for n in reconciled if n not in constructed_set]
    _warn_uncovered_picklists(available, constructed)
    return reconciled, info


def _jql_quote(value: str) -> str:
    """Quote a value as a single JQL string literal.

    Backslash and double quote are escaped, so no value — including a
    Jira-supplied picklist name — can terminate the literal and splice
    extra JQL into the query (CWE-89/CWE-943).
    """
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _target_version_clause(jql_cfg: dict, versions: list):
    """Build the Target Version filter clause, or None when unconstrained.

    ``include_blank_target_version`` keeps Features whose Target Version is
    still empty in scope, so the gate can report the missing field instead
    of silently skipping the Feature. It is ignored when no versions
    resolve: scanning blank-TV Features without the calendar would widen
    discovery to the whole backlog, so that case still fails closed.
    """
    if not versions:
        if _requires_target_version_clause(jql_cfg):
            return f"cf[10855] = {_jql_quote(_NO_TV_SENTINEL)}"
        return None
    version_list = ", ".join(_jql_quote(v) for v in versions)
    clause = f"cf[10855] IN ({version_list})"
    if jql_cfg.get("include_blank_target_version"):
        clause = f"({clause} OR cf[10855] IS EMPTY)"
    return clause


def build_jql(config, as_of=None, project_filter=None, resolved_versions=None):
    """Build discovery JQL from pipeline-settings config.

    Supports either legacy ``jql.project`` or multi-scope ``jql.scopes``.
    Target versions come from explicit ``target_versions`` or the release
    calendar (per-event future ``codeFreeze``).

    When calendar/explicit TV resolution is enabled but yields no names,
    JQL uses a never-match Target Version clause (fail closed) instead of
    omitting the filter and scanning the whole backlog.

    ``project_filter`` narrows discovery to a single configured project
    (used by ``--project`` for staged rollouts). ``resolved_versions``
    (from ``reconcile_target_versions``) overrides offline resolution, so
    the JQL uses exactly the names that were validated against Jira.
    """
    jql_cfg = config["jql"]
    scopes = jql_cfg.get("scopes")
    if project_filter:
        configured = _configured_projects(jql_cfg)
        if project_filter not in configured:
            raise ValueError(
                f"project {project_filter} is not a configured discovery "
                f"scope (configured: {', '.join(configured) or 'none'})"
            )
        if scopes:
            scopes = [s for s in scopes if s["project"] == project_filter]
    if scopes:
        scope_jql = " OR ".join(_scope_clause(s) for s in scopes)
        clauses = [f"({scope_jql})"]
    else:
        project = project_filter or jql_cfg["project"]
        clauses = [f"project = {project}"]

    for label in jql_cfg.get("required_labels") or []:
        clauses.append(f'labels = "{label}"')

    if resolved_versions is None:
        versions = resolve_discovery_target_versions(config, as_of=as_of)
    else:
        versions = resolved_versions
    tv_clause = _target_version_clause(jql_cfg, versions)
    if tv_clause:
        clauses.append(tv_clause)

    excluded = jql_cfg.get("excluded_statuses") or []
    if excluded:
        if len(excluded) == 1:
            clauses.append(f'status != "{excluded[0]}"')
        else:
            status_list = ", ".join(f'"{s}"' for s in excluded)
            clauses.append(f"status NOT IN ({status_list})")

    for label in jql_cfg.get("skip_labels") or []:
        clauses.append(f'labels != "{label}"')

    jql = " AND ".join(clauses)
    order = jql_cfg.get("order_by", "key ASC")
    return f"{jql} ORDER BY {order}"


def collect_required_fields(config):
    """Gather all Jira field names needed by the configured checks."""
    fields = {"key", "summary", "labels", "assignee"}
    for check_cfg in config.get("checks", {}).get("hard_checks", []):
        for f in check_cfg.get("fields", []):
            fields.add(f)
        for _ in check_cfg.get("labels", []):
            fields.add("labels")
        docs_field = check_cfg.get("docs_required_field")
        if docs_field:
            fields.add(docs_field)
            fields.add("components")
        if check_cfg.get("type") == "description_criterion":
            fields.add("labels")
            fields.add("components")
            fields.add("description")
    return sorted(fields)


def discover_issues(config, server, user, token, issue_key=None, limit=None,
                    project_filter=None, resolved_versions=None):
    """Discover issues to evaluate — single key or JQL batch.

    ``limit`` caps a batch run (sorted by the configured order) so a first
    post-merge run can be staged; ``project_filter`` narrows discovery to
    one configured project. ``resolved_versions`` (from
    ``reconcile_target_versions``) overrides the offline calendar
    resolution so the executed JQL uses exactly the validated names.
    """
    fields = collect_required_fields(config)
    if issue_key:
        try:
            issue = get_issue(server, user, token, issue_key, fields=fields)
        except urllib.error.HTTPError as exc:
            # A missing/invisible key is a 404, not a crash: surface it
            # through the empty-discovery path (which exits 5 loudly).
            # Everything else (including auth failures on the issue read)
            # propagates as before.
            if exc.code != 404:
                raise
            return []
        return [issue] if issue else []
    jql = build_jql(config, project_filter=project_filter,
                    resolved_versions=resolved_versions)
    issues = search_issues(server, user, token, jql, fields=fields)
    if limit is not None and len(issues) > limit:
        _eprint(
            f"Limiting run to {limit} of {len(issues)} discovered issue(s)."
        )
        issues = issues[:limit]
    return issues


def _child_epics_check_config(config):
    """Return the has_child_epics hard-check config, or None."""
    for check_cfg in config.get("checks", {}).get("hard_checks", []):
        if check_cfg.get("type") == "has_child_epics":
            return check_cfg
    return None


def enrich_issues_with_child_epics(issues, config, server, user, token):
    """Attach child Epic summaries for has_child_epics evaluation.

    On success, sets ``issue["_child_epics"]`` to a list (possibly empty).
    On transport / server lookup failure, sets ``_child_epics`` to ``None``
    for every issue and returns False so callers can suppress gate
    label/comment writes (infra errors must not flip Features to
    ``rp-qg1-fail``). Client HTTP errors (4xx except 429) propagate.

    Returns True when enrichment succeeded or was a no-op (check not
    configured / empty issue list).
    """
    check_cfg = _child_epics_check_config(config)
    if not check_cfg or not issues:
        return True
    projects = check_cfg.get("engineering_projects") or list(
        DEFAULT_ENGINEERING_PROJECTS)
    keys = [issue["key"] for issue in issues]
    try:
        by_parent = fetch_child_epics_by_parent(
            server, user, token, keys, projects=projects)
    except urllib.error.HTTPError as exc:
        # HTTPError subclasses URLError — handle first.
        # 4xx (except rate-limit) are client/config bugs and must propagate.
        if exc.code < 500 and exc.code != 429:
            raise
        _eprint(f"Child Epic lookup failed: {exc}")
        for issue in issues:
            issue[CHILD_EPICS_ATTR] = None
        return False
    except urllib.error.URLError as exc:
        # Network / DNS / connection failures after retries.
        _eprint(f"Child Epic lookup failed: {exc}")
        for issue in issues:
            issue[CHILD_EPICS_ATTR] = None
        return False
    for issue in issues:
        issue[CHILD_EPICS_ATTR] = by_parent.get(issue["key"], [])
    return True


def should_suppress_gate_write(issue, config):
    """True when required enrichment failed (infra) — leave Jira labels alone.

    Empty child-epic list is a content failure and must still write.
    Missing / None enrichment data is an infrastructure gap.
    """
    if _child_epics_check_config(config) and issue.get(CHILD_EPICS_ATTR) is None:
        return True
    return False


def evaluate_issue(issue, checks):
    """Run all checks against a single issue, return list of CheckResult."""
    return [check.evaluate(issue) for check in checks]


def apply_verdict_label(server, user, token, issue_key, current_labels,
                        verdict, label_config):
    """Apply pass/fail label based on verdict. Atomic swap.

    Infrastructure ``error`` verdicts leave labels unchanged.
    """
    if verdict == "error":
        return

    pass_label = label_config["gate_pass"]
    fail_label = label_config["gate_fail"]

    new_label = pass_label if verdict == "pass" else fail_label
    old_label = fail_label if verdict == "pass" else pass_label

    has_new = new_label in current_labels
    has_old = old_label in current_labels

    if has_new and not has_old:
        return  # already correct

    labels_to_add = [] if has_new else [new_label]
    labels_to_remove = [old_label] if has_old else []

    if labels_to_add:
        add_labels(server, user, token, issue_key, labels_to_add)
    if labels_to_remove:
        remove_labels(server, user, token, issue_key, labels_to_remove)


CHECK_LABELS = {
    # Active seven
    "has_pm": "Product Manager",
    "has_target_version": "Target Version",
    "has_release_type": "Release Type",
    "has_delivery_owner": "Assignee (Delivery Owner)",
    "has_sign_off": "Feature Human Signoff",
    "has_docs_impact": "Product Documentation Required",
    "has_fix_version": "Fix Version",
    # Retired checks retained for reference/restoration
    "has_rice": "RICE Score",
    "has_priority": "Priority",
    "has_rubric_pass": "Strategy Rubric Pass",
    "has_components": "Components",
    "has_docs_required": "Product Docs Required",  # legacy alias
    "has_child_epics": "Child Epics",
    "has_requirements_clarity": "Requirements Clarity",
    "has_acceptance_criteria": "Acceptance Criteria",
    "has_risks_assumptions": "Risks & Assumptions",
    "has_architectural_alignment": "Architectural Alignment",
    "has_uxd_description": "UXD (description)",
    "has_cross_team_deps": "Cross-team Dependencies",
}

FIELD_FRIENDLY_NAMES = {
    "customfield_10862": "Reach",
    "customfield_10836": "Impact",
    "customfield_10838": "Confidence",
    "customfield_10637": "Effort",
    "customfield_10851": "Release Type",
    "customfield_10665": "Product Documentation Required",
    "customfield_10855": "Target Version",
    "customfield_10469": "Product Manager",
    "fixVersions": "Fix Version",
    "priority": "Priority",
    "assignee": "Assignee",
    "components": "Components",
}


def _extract_field_detail(issue, check_name):
    """Extract a human-readable value for a check from the issue fields."""
    f = issue.get("fields", {})
    if check_name == "has_rice":
        r = f.get("customfield_10862", "?")
        i = f.get("customfield_10836", "?")
        c_obj = f.get("customfield_10838")
        c = c_obj.get("value", "?") if isinstance(c_obj, dict) else "?"
        e = f.get("customfield_10637", "?")
        return f"R={r}, I={i}, C={c}, E={e}"
    if check_name == "has_priority":
        p = f.get("priority")
        return p.get("name", "?") if isinstance(p, dict) else str(p or "?")
    if check_name == "has_pm":
        pm = f.get("customfield_10469")
        return pm.get("displayName", "?") if isinstance(pm, dict) else str(pm or "?")
    if check_name == "has_delivery_owner":
        a = f.get("assignee")
        return a.get("displayName", "?") if isinstance(a, dict) else str(a or "?")
    if check_name == "has_sign_off":
        return "strat-creator-human-sign-off label present"
    if check_name == "has_rubric_pass":
        return "strat-creator-rubric-pass label present"
    if check_name == "has_components":
        comps = f.get("components", [])
        return ", ".join(c.get("name", "?") for c in comps) if comps else "?"
    if check_name == "has_release_type":
        rt = f.get("customfield_10851")
        return rt.get("value", "?") if isinstance(rt, dict) else str(rt or "?")
    if check_name in ("has_docs_impact", "has_docs_required"):
        dr = f.get("customfield_10665")
        docs = dr.get("value", "?") if isinstance(dr, dict) else str(dr or "?")
        comps = f.get("components", [])
        names = ", ".join(c.get("name", "?") for c in comps) if comps else "none"
        return f"{docs}; components: {names}"
    if check_name in ("has_target_version", "has_fix_version"):
        field_name = (
            "customfield_10855" if check_name == "has_target_version"
            else "fixVersions"
        )
        versions = f.get(field_name, [])
        if isinstance(versions, list):
            return (
                ", ".join(v.get("name", "?") for v in versions)
                if versions else "?"
            )
        if isinstance(versions, dict):
            return versions.get("name", "?")
        return str(versions or "?")
    if check_name == "has_child_epics":
        children = issue.get(CHILD_EPICS_ATTR) or []
        if not children:
            return "none"
        return preview_child_keys(children)
    return "?"


def _friendly_fail_details(details):
    """Replace custom field IDs with human-readable names in failure details."""
    result = details
    for field_id, name in FIELD_FRIENDLY_NAMES.items():
        result = result.replace(field_id, name)
    return result


def compute_checks_version(hard_checks_config):
    """Stable short hash of the configured hard-check set.

    Changing check names, types, or parameters invalidates stored
    fingerprints so prior pass/fail labels are revalidated.
    """
    payload = json.dumps(
        hard_checks_config or [], sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:8]


def _format_fpdor_score_line(check_results, verdict):
    """Build Org Pulse–aligned score summary for gate comments."""
    score = compute_fpdor_score(check_results)
    # N/A items are counted as passing, so say so when any exist to keep the
    # arithmetic readable ("6/7 (1 N/A counted as pass, 1 FAIL)").
    na_note = (
        f"{score['na_count']} N/A counted as pass"
        if score["na_count"] else "0 N/A"
    )
    if score["error_count"]:
        return (
            f"**Score: {score['passed_count']}/{score['total_count']}** "
            f"({na_note}, {score['fail_count']} FAIL, "
            f"{score['error_count']} ERROR)"
        )
    return (
        f"**Score: {score['passed_count']}/{score['total_count']}** "
        f"({na_note}, {score['fail_count']} FAIL)"
    )


def build_gate_comment(issue, check_results, verdict, label_config,
                       checks_version="", observed_only=False):
    """Build a deterministic gate result comment in markdown."""
    if observed_only:
        status = "INCOMPLETE"
    else:
        status = {"pass": "PASS", "fail": "FAIL", "error": "ERROR"}.get(
            verdict, "FAIL")
    if observed_only:
        label = "none (observation only — Target Version not set)"
    elif verdict == "pass":
        label = label_config["gate_pass"]
    elif verdict == "fail":
        label = label_config["gate_fail"]
    else:
        label = "unchanged (infrastructure error)"

    lines = [
        f"**Release Quality Gate 1: Feature Definition of Ready for Planning — {status}**",
        "",
        _format_fpdor_score_line(check_results, verdict),
        "",
    ]

    if verdict == "pass":
        lines.append("All hard checks passed for this feature.")
    elif verdict == "error":
        lines.append("Evaluation incomplete due to infrastructure errors.")
    else:
        failed = [
            r for r in check_results
            if not r.passed and not r.not_applicable and not r.infra_error
        ]
        if observed_only:
            lines.append(f"{len(failed)} check(s) not yet satisfied.")
        else:
            lines.append(f"{len(failed)} check(s) failed.")
    lines.append("")

    lines.append("Checks ordered by importance (critical first).")
    lines.append("")

    lines.append("| Check | Importance | Status | Details |")
    lines.append("|-------|------------|--------|---------|")
    for r in sort_checks_for_display(check_results):
        check_label = CHECK_LABELS.get(r.name, r.name)
        if r.not_applicable:
            status_icon = "N/A"
            detail = r.details
        elif r.infra_error:
            status_icon = "ERROR"
            detail = r.details
        elif r.passed:
            status_icon = "PASS"
            detail = _extract_field_detail(issue, r.name)
            if detail == "?" and r.details:
                detail = r.details
        else:
            status_icon = "FAIL"
            detail = _friendly_fail_details(r.details)
        importance = check_severity_label(r.name)
        lines.append(
            f"| {check_label} | {importance} | {status_icon} | {detail} |")

    lines.append("")
    lines.append(f"Label applied: {label}")
    lines.append(
        f"QG1-FP: {compute_result_fingerprint(check_results, verdict, checks_version)}"
    )

    if verdict == "fail" and not observed_only:
        lines.append("")
        lines.append(
            "To resolve: fix the failing checks above in Jira. "
            "The next pipeline run will re-evaluate automatically and "
            "update this comment and labels only if the result changes or "
            "the gate labels don't match yet."
        )

    if observed_only:
        lines.append("")
        lines.append(
            "This Feature has no Target Version, so QG1 is reporting the "
            "gaps above without applying a readiness label. It will be "
            "scored normally once a Target Version is set."
        )

    return "\n".join(lines)


GATE_COMMENT_MARKER = "Release Quality Gate 1: Feature Definition of Ready for Planning"
FINGERPRINT_RE = re.compile(r"QG1-FP:\s*([a-f0-9]{16,64})", re.IGNORECASE)


def compute_result_fingerprint(check_results, verdict, checks_version=""):
    """Stable hash of checks version + verdict + per-check outcomes.

    checks_version must change when hard-check criteria change so prior
    gate comments no longer match and stale pass/fail labels are rewritten.
    """
    data = {
        "checks_version": checks_version or "",
        "verdict": verdict,
        "checks": [
            {
                "name": r.name,
                "status": (
                    "na" if r.not_applicable
                    else "error" if r.infra_error
                    else "pass" if r.passed
                    else "fail"
                ),
                # Verdict only — do not hash free-text evidence/details.
                "detail": (
                    "na" if r.not_applicable
                    else "error" if r.infra_error
                    else "ok" if r.passed
                    else "fail"
                ),
            }
            for r in check_results
        ],
    }
    payload = json.dumps(data, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def extract_fingerprint(comment_text):
    """Pull QG1-FP hash from a gate comment body, if present.

    Returns None when missing, malformed, or ambiguous (multiple QG1-FP
    tokens) so should_skip_jira_write() forces a rewrite.
    """
    matches = FINGERPRINT_RE.findall(comment_text or "")
    if len(matches) != 1:
        return None
    return matches[0].lower()


def labels_match_verdict(current_labels, verdict, label_config):
    """True when pass/fail labels already match the verdict (no swap needed).

    ``error`` never matches — callers must not treat infra errors as fail.
    """
    if verdict == "error":
        return False
    pass_label = label_config["gate_pass"]
    fail_label = label_config["gate_fail"]
    labels = current_labels or []
    if verdict == "pass":
        return pass_label in labels and fail_label not in labels
    return fail_label in labels and pass_label not in labels


_current_account_id = None


def _get_current_account_id(server, user, token):
    """Resolve the authenticated Jira accountId (cached for the process)."""
    global _current_account_id
    if _current_account_id is not None:
        return _current_account_id
    from scripts.jira_utils import api_call_with_retry
    me = api_call_with_retry(server, "/myself", user, token)
    _current_account_id = (me or {}).get("accountId")
    return _current_account_id


def _comment_authored_by_current_user(comment, server, user, token):
    """True when the comment author is the authenticated API user."""
    author = comment.get("author") or {}
    account_id = _get_current_account_id(server, user, token)
    if account_id and author.get("accountId") == account_id:
        return True
    # Fallback for environments where /myself is unavailable in tests.
    email = (author.get("emailAddress") or "").lower()
    return bool(email and email == (user or "").lower())


_UNSET = object()


def _find_gate_comment(server, user, token, issue_key, owned_by_self=False,
                       comments=None):
    """Find an existing gate comment (latest match).

    When owned_by_self is True, only comments authored by the authenticated
    user are considered — required because Jira rejects edits to other users'
    comments even when they contain the gate marker.

    Pass comments= to reuse a single get_comments() fetch across filters.

    Returns (comment_id, markdown_text) or (None, None).
    """
    from scripts.jira_utils import get_comments, adf_to_markdown
    if comments is None:
        comments = get_comments(server, user, token, issue_key)
    matches = []
    for comment in comments:
        body = comment.get("body", {})
        text = adf_to_markdown(body) if isinstance(body, dict) else str(body)
        if GATE_COMMENT_MARKER not in text:
            continue
        if owned_by_self and not _comment_authored_by_current_user(
                comment, server, user, token):
            continue
        matches.append((comment.get("id"), text))
    if not matches:
        return None, None
    return matches[-1]


def _update_comment(server, user, token, issue_key, comment_id, body_adf):
    """PUT to update an existing comment."""
    from scripts.jira_utils import api_call_with_retry
    path = f"/issue/{issue_key}/comment/{comment_id}"
    return api_call_with_retry(server, path, user, token,
                               body={"body": body_adf}, method="PUT")


def post_gate_comment(server, user, token, issue_key, comment_md,
                      existing_id=_UNSET):
    """Post or update the gate result comment on Jira.

    Only updates comments authored by the authenticated user. Marker-matching
    comments from humans/other bots are left alone and a new comment is added.
    If an owned-comment update still fails with 400/403, fall back to add.

    Pass existing_id=None when the caller already confirmed there is no
    bot-authored gate comment (avoids a redundant comment-list fetch).
    """
    comment_adf = markdown_to_adf(comment_md)
    if existing_id is _UNSET:
        existing_id, _ = _find_gate_comment(
            server, user, token, issue_key, owned_by_self=True)
    if existing_id:
        try:
            _update_comment(server, user, token, issue_key, existing_id,
                            comment_adf)
        except urllib.error.HTTPError as e:
            if e.code not in (400, 403):
                raise
            _eprint(
                f"  {issue_key}: cannot edit comment {existing_id} "
                f"(HTTP {e.code}); posting a new comment instead"
            )
            add_comment(server, user, token, issue_key, comment_adf)
    else:
        add_comment(server, user, token, issue_key, comment_adf)


def _blank_field_value(value) -> bool:
    """True when a Jira field value is absent or empty."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    if isinstance(value, (list, tuple, dict)):
        return not value
    return False


def is_observation_only(issue, config) -> bool:
    """True when the issue should be reported without a readiness label.

    A Feature with no Target Version has not entered planning. It is still
    evaluated and its gap table posted, but scoring it as failed readiness
    would flood the first run with labels for Features nobody has scheduled.
    """
    jql_cfg = (config or {}).get("jql") or {}
    if not jql_cfg.get("observation_only_when_no_target_version"):
        return False
    fields = (issue or {}).get("fields") or {}
    return _blank_field_value(fields.get("customfield_10855"))


def write_issue_gate_result(server, user, token, issue, results, label_config,
                            checks_version="", observed_only=False):
    """Apply labels + gate comment for one issue.

    Returns "skipped" when fingerprint/labels are unchanged or when the
    verdict is an infrastructure ``error`` (labels must stay unchanged),
    else "written". ``observed_only`` posts the comment but applies no
    readiness label.
    """
    from scripts.jira_utils import get_comments

    key = issue["key"]
    verdict = compute_verdict(results)
    if verdict == "error":
        return "skipped"
    current_labels = issue.get("fields", {}).get("labels", [])
    new_fp = compute_result_fingerprint(results, verdict, checks_version)
    # One comment-list fetch; only trust fingerprints from bot-authored comments.
    comments = get_comments(server, user, token, key)
    own_id, own_text = _find_gate_comment(
        server, user, token, key, owned_by_self=True, comments=comments)
    existing_fp = extract_fingerprint(own_text)
    gate_labels = [
        label for label in (label_config["gate_pass"], label_config["gate_fail"])
        if label in current_labels
    ]
    if observed_only:
        # Observation-only issues carry no readiness verdict, so a stale
        # pass/fail label contradicts the comment. Clear it, and only skip
        # once the fingerprint matches and no gate label remains.
        if existing_fp and existing_fp.lower() == new_fp.lower() \
                and not gate_labels:
            return "skipped"
        if gate_labels:
            remove_labels(server, user, token, key, gate_labels)
    elif should_skip_jira_write(
            existing_fp, new_fp, current_labels, verdict, label_config):
        return "skipped"
    if not observed_only:
        apply_verdict_label(
            server, user, token, key, current_labels, verdict, label_config)
    comment_md = build_gate_comment(
        issue, results, verdict, label_config, checks_version=checks_version,
        observed_only=observed_only)
    post_gate_comment(
        server, user, token, key, comment_md, existing_id=own_id)
    return "written"


def should_skip_jira_write(existing_fingerprint, new_fingerprint,
                           current_labels, verdict, label_config):
    """Skip comment/label writes when result fingerprint and labels are unchanged."""
    if not existing_fingerprint:
        return False
    if existing_fingerprint.lower() != new_fingerprint.lower():
        return False
    return labels_match_verdict(current_labels, verdict, label_config)


def _checklist_marker(config):
    """Identify which checklist produced a run, for archive continuity."""
    checks_cfg = ((config or {}).get("checks") or {}).get("hard_checks") or []
    return {
        "version": compute_checks_version(checks_cfg),
        "active_checks": [c.get("name") for c in checks_cfg],
    }


def build_run_data(results_by_issue, config, dry_run, mode, issue_key=None,
                   observed_keys=None, discovery=None):
    """Build the run-data.json structure.

    Observation-only issues (no Target Version) are reported as
    ``incomplete`` rather than ``fail``: they were never judged on readiness.
    ``discovery`` (from ``reconcile_target_versions``) is recorded so a
    partial picklist mismatch or a degraded validation is in the archived
    artifact, not only in the job's stderr.
    """
    observed_keys = observed_keys or set()
    issues_data = []
    pass_count = 0
    fail_count = 0
    error_count = 0
    incomplete_count = 0

    for key, results in results_by_issue.items():
        verdict = compute_verdict(results)
        observed = key in observed_keys
        if observed:
            incomplete_count += 1
        elif verdict == "pass":
            pass_count += 1
        elif verdict == "error":
            error_count += 1
        else:
            fail_count += 1
        issues_data.append({
            "key": key,
            "verdict": verdict,
            "result": "incomplete" if observed else verdict,
            "observed_only": observed,
            "fpdor": compute_fpdor_score(results),
            "checks": {
                r.name: {
                    "passed": r.passed,
                    "details": r.details,
                    "auto_fixable": r.auto_fixable,
                    "infra_error": r.infra_error,
                    "not_applicable": r.not_applicable,
                }
                for r in results
            },
        })

    data = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "dry_run": dry_run,
        "mode": mode,
        "summary": {
            "total": len(results_by_issue),
            "pass": pass_count,
            "fail": fail_count,
            "incomplete": incomplete_count,
            "error": error_count,
        },
        "checklist": _checklist_marker(config),
        "issues": issues_data,
    }
    if discovery is not None:
        data["discovery"] = discovery
    if issue_key:
        data["issue_key"] = issue_key
    return data


def write_artifacts(run_data):
    """Write run-data.json to artifacts/."""
    art_dir = os.path.join(os.path.dirname(__file__), "..", "artifacts")
    os.makedirs(art_dir, exist_ok=True)
    path = os.path.join(art_dir, "run-data.json")
    with open(path, "w") as f:
        json.dump(run_data, f, indent=2)
    return path


def print_summary(results_by_issue, observed_keys=None):
    """Print a human-readable summary table."""
    observed_keys = observed_keys or set()
    print(f"\n{'='*70}")
    print(f"{'Key':<20} {'Verdict':<10} {'Details'}")
    print(f"{'-'*70}")
    for key, results in results_by_issue.items():
        verdict = compute_verdict(results)
        failed = [
            r for r in results
            if not r.passed and not r.not_applicable
        ]
        if failed:
            details = "; ".join(f"{r.name}: {r.details}" for r in failed)
        elif any(r.not_applicable for r in results):
            details = "all applicable checks passed"
        else:
            details = "all checks passed"
        if key in observed_keys:
            status = "INCOMPLETE"
        else:
            status = {"pass": "PASS", "fail": "FAIL", "error": "ERROR"}.get(
                verdict, verdict.upper())
        print(f"{key:<20} {status:<10} {details}")

    total = len(results_by_issue)
    passed = sum(1 for k, r in results_by_issue.items()
                 if k not in observed_keys and compute_verdict(r) == "pass")
    errored = sum(1 for k, r in results_by_issue.items()
                  if k not in observed_keys and compute_verdict(r) == "error")
    incomplete = sum(1 for k in results_by_issue if k in observed_keys)
    failed = total - passed - errored - incomplete
    print(f"{'-'*70}")
    print(
        f"Total: {total}  |  Pass: {passed}  |  Fail: {failed}"
        f"  |  Incomplete: {incomplete}  |  Error: {errored}"
    )
    print(f"{'='*70}\n")


def _restore_blocking_stdio():
    """Best-effort restore of blocking mode on inherited stdio fds.

    In CI the gate inherits stdout/stderr that an earlier subprocess in
    the same job may have left in O_NONBLOCK. Python then raises
    BlockingIOError on EAGAIN instead of blocking when the runner's log
    drain falls behind, and an unhandled one in print_summary() killed
    eight nightly runs after evaluation but before run-data.json and the
    Jira gate writes (2026-11-20 → 2026-12-03, CC-149). Restoring
    blocking mode makes a slow log consumer slow the job instead of
    failing it.
    """
    for stream in (sys.stdout, sys.stderr):
        try:
            os.set_blocking(stream.fileno(), True)
        except (AttributeError, NotImplementedError, OSError, ValueError):
            # Replaced streams (test capture, redirections) or platforms
            # without os.set_blocking: best effort only.
            pass


class _NullSink:
    """Minimal discard stream: no fd, no encoding — cannot fail."""

    def write(self, _s):
        return len(_s)

    def flush(self):
        pass


def _discard_stream():
    """A stdout/stderr replacement that drops output without failing.

    Prefers /dev/null (real fd semantics); falls back to an in-process
    null sink when the open itself fails (e.g. fd exhaustion) so the
    neutralization can never reintroduce the abort it exists to prevent.
    """
    try:
        return open(os.devnull, "w", encoding="utf-8")
    except OSError:
        return _NullSink()


def _eprint(msg):
    """Best-effort stderr print: a broken stderr must never abort the run.

    Error-path diagnostics are worthless if printing them can kill the
    batch. If stderr is failing, neutralize it (so its own shutdown
    flush cannot re-produce the exit-120 signature on fd 2) — those
    bytes were already undeliverable.
    """
    try:
        print(msg, file=sys.stderr)
    except (OSError, ValueError):
        sys.stderr = _discard_stream()


def main(argv=None):
    _restore_blocking_stdio()
    parser = argparse.ArgumentParser(
        description="Release Quality Gate 1: Feature Definition of Ready for Planning"
    )
    parser.add_argument(
        "--issue", metavar="KEY",
        help="Evaluate a single issue (e.g., RHAISTRAT-1745)")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Evaluate the gate but write NOTHING to Jira")
    parser.add_argument(
        "--config", metavar="PATH",
        help="Path to pipeline-settings.yaml (default: config/pipeline-settings.yaml)")
    parser.add_argument(
        "--limit", metavar="N", type=int,
        help="Evaluate at most N discovered issues (staged rollout aid)")
    parser.add_argument(
        "--project", metavar="KEY",
        help="Restrict batch discovery to one configured project (e.g. AIPCC)")
    args = parser.parse_args(argv)
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be a positive integer")
    if args.issue and args.limit:
        _eprint("Note: --limit is ignored when --issue is given.")

    config = load_config(args.config)
    validate_active_checks(config)
    server, user, token = require_env()
    verify_credentials(server, user, token)

    mode = "single" if args.issue else "batch"
    print(f"Release Quality Gate 1 — mode={mode}, dry_run={args.dry_run}")

    # Reconcile calendar-expanded Target Version names against the
    # picklists Jira actually has (single-issue mode bypasses discovery
    # JQL, so there is nothing to reconcile).
    resolved_versions = None
    discovery_info = None
    # One clock read per run: discovery, the expiry warning, and the
    # zero-issue guards must agree on "today" even if the run crosses
    # midnight (a freeze dated today is in scope; a warning computed a
    # day later must not disagree).
    today = date.today()
    if not args.issue:
        try:
            constructed_versions = resolve_discovery_target_versions(
                config, as_of=today)
        except OSError as exc:
            # A missing/unreadable calendar is a designed failure, not a
            # traceback: discovery would fail-closed to the never-match
            # sentinel, so exit loudly with the artifacts still written.
            _eprint(
                "CALENDAR UNREADABLE: the release calendar could not be "
                f"loaded ({exc}). Discovery would fail-closed to the "
                "never-match sentinel — exiting instead of no-op'ing "
                "green. Check config/release-calendar.json / the "
                "configured jql.calendar_path."
            )
            run_data = build_run_data({}, config, args.dry_run, mode)
            write_artifacts(run_data)
            sys.exit(4)
        resolved_versions, discovery_info = reconcile_target_versions(
            server, user, token, config, constructed_versions,
            project_filter=args.project)
        # Warn before the calendar runs dry, not just after: discovery
        # fail-closes on the far side of the last future code freeze, and
        # the CI-side 30-day guard only fires on a push, not on the
        # nightly run.
        expiry = resolve_calendar_expiry(config, as_of=today)
        if expiry is not None:
            remaining = (expiry - today).days
            if remaining <= 30:
                _eprint(
                    "WARNING: the release calendar's last future code "
                    f"freeze is {expiry.isoformat()} ({remaining} day(s) "
                    "out). Run scripts/update_release_calendar.py and "
                    "commit the refreshed calendar — past that date QG1 "
                    "discovery fail-closes and evaluates nothing."
                )

    issues = discover_issues(config, server, user, token,
                             issue_key=args.issue,
                             limit=None if args.issue else args.limit,
                             project_filter=args.project,
                             resolved_versions=resolved_versions)
    if not issues:
        # Loud zero-discovery guards: a silent green no-op hid both the
        # 2026-11 stale-calendar window and the 2026-11-15/16 revoked-
        # credential window (search degrades to anonymous, returning
        # HTTP 200 with zero rows). Artifacts are still written so the
        # archive keeps its trail, then the run exits non-zero.
        print("No issues found to evaluate.")
        run_data = build_run_data({}, config, args.dry_run, mode, args.issue,
                                  discovery=discovery_info)
        write_artifacts(run_data)
        if args.issue:
            _eprint(
                f"ISSUE NOT FOUND: {args.issue} is not visible to these "
                f"credentials (or does not exist)."
            )
            sys.exit(5)
        versions = (resolved_versions if resolved_versions is not None
                    else resolve_discovery_target_versions(config,
                                                        as_of=today))
        constructed = (constructed_versions if not args.issue
                       and resolved_versions is not None
                       else versions)
        if versions:
            _eprint(
                "ANOMALY: discovery returned 0 issues while the release "
                f"calendar resolves {len(versions)} target version(s) "
                "(e.g. "
                f"{versions[0]}). Either the credentials lost visibility "
                "(Jira serves anonymous search results as HTTP 200 with "
                "zero rows) or Jira search is degraded — this should not "
                "happen with a live calendar."
            )
            sys.exit(3)
        if constructed:
            dropped = ", ".join(constructed)
            _eprint(
                "PICKLIST MISMATCH: the release calendar resolves "
                f"{len(constructed)} in-window Target Version name(s), "
                "but Jira has no picklist matching any of them "
                f"({dropped}; Jira holds "
                f"{discovery_info['available'] if discovery_info else '?'} "
                "picklist name(s) for the configured projects), so "
                "discovery fail-closed to the never-match "
                "sentinel and matched nothing. Check the Jira-side "
                "jira-sync for those events (renamed picklists are "
                "substituted automatically when they exist)."
            )
            sys.exit(4)
        _eprint(
            "CALENDAR EXPIRED: the release calendar resolved no target "
            "versions, so discovery fail-closed to the never-match "
            "sentinel and matched nothing. Update "
            "config/release-calendar.json with the next cycle's events "
            "(run scripts/update_release_calendar.py)."
        )
        sys.exit(4)

    print(f"Found {len(issues)} issue(s) to evaluate.")

    checks = instantiate_checks(config["checks"]["hard_checks"])
    results_by_issue = {}

    for issue in issues:
        key = issue["key"]
        results = evaluate_issue(issue, checks)
        results_by_issue[key] = results

    # Emit artifacts before the summary print and the gate label/comment
    # writes so CI still gets run-data.json even if a later output or
    # write crashes the process.
    observed_keys = {
        issue["key"] for issue in issues
        if is_observation_only(issue, config)
    }
    run_data = build_run_data(
        results_by_issue, config, args.dry_run, mode, args.issue,
        observed_keys=observed_keys, discovery=discovery_info)
    artifact_path = write_artifacts(run_data)

    # The summary print is the job's largest output burst. Keep a failed
    # stdout from aborting the run before gate labels are applied.
    try:
        print(f"Artifacts written to {artifact_path}")
        print_summary(results_by_issue, observed_keys)
        sys.stdout.flush()
    except (OSError, ValueError) as exc:
        _eprint(
            f"WARNING: summary output failed ({exc!r}); "
            "continuing with gate writes"
        )
        sys.stdout = _discard_stream()

    # Apply verdict labels and post gate comment (full run only).
    # Skip Jira writes when the result fingerprint is unchanged and labels
    # already match — avoids daily comment churn on sticky fails.
    # Isolate per-issue failures so one HTTP error cannot abort the batch.
    if not args.dry_run:
        label_config = config["labels"]
        checks_version = compute_checks_version(
            config.get("checks", {}).get("hard_checks", []))
        for issue in issues:
            key = issue["key"]
            results = results_by_issue[key]
            verdict = compute_verdict(results)
            suppress = should_suppress_gate_write(issue, config)
            if suppress or verdict == "error":
                reason = (
                    "child Epic enrichment failed" if suppress
                    else "infrastructure error"
                )
                _eprint(
                    f"  {key}: skip write ({reason}; labels unchanged)"
                )
                continue
            observed_only = is_observation_only(issue, config)
            try:
                outcome = write_issue_gate_result(
                    server, user, token, issue, results, label_config,
                    checks_version=checks_version,
                    observed_only=observed_only)
                status = "INCOMPLETE" if observed_only else verdict.upper()
                if outcome == "skipped":
                    print(f"  {key}: {status}"
                          f" (unchanged, skip write)")
                elif observed_only:
                    print(f"  {key}: {status}"
                          f" → comment applied (observation only, no label)")
                else:
                    print(f"  {key}: {status}"
                          f" → label + comment applied")
            except Exception as exc:
                _eprint(f"  {key}: Jira write failed: {exc}")
    else:
        for key, results in results_by_issue.items():
            verdict = compute_verdict(results)
            status = "INCOMPLETE" if key in observed_keys else verdict.upper()
            print(f"  {key}: {status} (dry-run, no Jira writes)")


if __name__ == "__main__":
    main()
