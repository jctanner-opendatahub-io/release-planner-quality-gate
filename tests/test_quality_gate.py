"""Tests for the quality gate orchestrator."""
import json
import os
import urllib.error
from unittest.mock import patch

import pytest

from scripts.quality_gate import (
    build_jql,
    build_gate_comment,
    collect_required_fields,
    load_config,
    build_run_data,
    evaluate_issue,
    enrich_issues_with_child_epics,
    validate_active_checks,
    ACTIVE_CHECK_NAMES,
)
import scripts.quality_gate as qg
from scripts.jira_utils import fetch_child_epics_by_parent
from scripts.checks import (
    CheckResult,
    compute_verdict,
    compute_fpdor_score,
    FPDOR_TOTAL_COUNT,
    instantiate_checks,
)
import scripts.checks.hard_checks  # noqa: F401
import scripts.quality_gate as qg


# --- JQL Builder ---

class TestBuildJql:
    def test_legacy_single_project_config(self):
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "required_labels": ["some-label"],
                "excluded_statuses": ["Closed", "Resolved"],
                "skip_labels": ["rp-qg1-pass"],
                "target_versions_from_calendar": False,
                "order_by": "key ASC",
            }
        }
        jql = build_jql(config)
        assert 'project = RHAISTRAT' in jql
        assert 'labels = "some-label"' in jql
        assert "cf[10855]" not in jql
        assert 'status NOT IN ("Closed", "Resolved")' in jql
        assert 'labels != "rp-qg1-pass"' in jql
        assert jql.endswith("ORDER BY key ASC")

    def test_minimal_config(self):
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": False,
            }
        }
        jql = build_jql(config)
        assert jql == "project = RHAISTRAT ORDER BY key ASC"

    def test_no_target_versions(self):
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "required_labels": ["some-label"],
                "target_versions_from_calendar": False,
            }
        }
        jql = build_jql(config)
        assert "cf[10855]" not in jql
        assert 'labels = "some-label"' in jql

    def test_multiple_skip_labels(self):
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "skip_labels": ["rp-qg1-pass", "rp-qg1-skip"],
                "target_versions_from_calendar": False,
            }
        }
        jql = build_jql(config)
        assert 'labels != "rp-qg1-pass"' in jql
        assert 'labels != "rp-qg1-skip"' in jql

    def test_multi_scope_population_and_calendar_versions(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text(
            '{"events":[{"version":"3.6","event":"EA1","codeFreeze":"2026-08-21"},'
            '{"version":"3.5","event":"GA","codeFreeze":"2026-07-24"}]}'
        )
        from datetime import date

        config = {
            "jql": {
                "scopes": [
                    {"project": "RHAISTRAT", "issuetypes": ["Feature", "Initiative"]},
                    {"project": "AIPCC", "issuetypes": ["Feature"]},
                ],
                "required_labels": [],
                "excluded_statuses": ["Closed", "Resolved", "Cancelled"],
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
                "order_by": "key ASC",
            }
        }
        jql = build_jql(config, as_of=date(2026, 8, 14))
        assert (
            "((project = RHAISTRAT AND issuetype in (Feature, Initiative)) "
            "OR (project = AIPCC AND issuetype = Feature))"
        ) in jql
        assert 'labels = "strat-creator-human-sign-off"' not in jql
        assert 'cf[10855] IN (' in jql
        assert '"3.6 EA1 RHOAI RELEASE"' in jql
        assert '"3.6"' not in jql.split("cf[10855]")[1].split(")")[0]
        assert 'status NOT IN ("Closed", "Resolved", "Cancelled")' in jql

    def test_explicit_target_versions(self):
        config = {
            "jql": {
                "scopes": [
                    {"project": "RHAISTRAT", "issuetypes": ["Feature"]},
                ],
                "target_versions": [
                    "3.6 EA1 RHOAI RELEASE",
                    "3.7 GA RHOAI RELEASE",
                ],
                "target_versions_from_calendar": True,
            }
        }
        jql = build_jql(config)
        assert (
            'cf[10855] IN ("3.6 EA1 RHOAI RELEASE", "3.7 GA RHOAI RELEASE")'
            in jql
        )

    def test_target_version_clause_escapes_jql_metacharacters(self):
        # CodeRabbit pre-merge check (CWE-89/CWE-943) defense in depth:
        # even if a hostile name ever reached the clause, backslash and
        # double quote are escaped so each value stays one quoted JQL
        # literal and cannot splice extra clauses into the query. The
        # escaping is JSON-string style, so json.dumps is the oracle.
        clause = qg._target_version_clause({}, ['a"b\\c'])
        assert clause == 'cf[10855] IN (' + json.dumps('a"b\\c') + ')'
        evil = '3.8 GA RHOAI RELEASE - [x") OR (labels = "y]'
        clause = qg._target_version_clause({}, [evil])
        assert clause == 'cf[10855] IN (' + json.dumps(evil) + ')'
        # Structural: every double quote inside the literal is escaped,
        # so the injected boolean clause cannot terminate the string.
        body = clause[len('cf[10855] IN ('):-1]
        assert body[0] == '"' and body[-1] == '"'
        inner = body[1:-1]
        for i, ch in enumerate(inner):
            if ch == '"':
                assert inner[i - 1] == '\\'

    def test_real_names_are_quoted_unchanged(self):
        # Ordinary names (including the bracket tag) must survive the
        # escaping untouched.
        clause = qg._target_version_clause(
            {}, ["3.8 GA RHOAI RELEASE - [SUMMIT]"])
        assert clause == (
            'cf[10855] IN ("3.8 GA RHOAI RELEASE - [SUMMIT]")'
        )

    def test_blank_target_version_included_when_enabled(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text(
            '{"events":[{"version":"3.6","event":"EA1","codeFreeze":"2026-08-21"}]}'
        )
        from datetime import date

        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
                "include_blank_target_version": True,
            }
        }
        jql = build_jql(config, as_of=date(2026, 8, 14))
        assert "(cf[10855] IN (" in jql
        assert "cf[10855] IS EMPTY" in jql

    def test_blank_target_version_excluded_by_default(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text(
            '{"events":[{"version":"3.6","event":"EA1","codeFreeze":"2026-08-21"}]}'
        )
        from datetime import date

        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
            }
        }
        jql = build_jql(config, as_of=date(2026, 8, 14))
        assert "cf[10855] IS EMPTY" not in jql

    def test_blank_target_version_still_fails_closed_without_calendar(
            self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text('{"events":[]}')
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
                "include_blank_target_version": True,
            }
        }
        jql = build_jql(config)
        assert "cf[10855] IS EMPTY" not in jql
        assert "__qg1-no-discovery-target-versions__" in jql

    def test_project_filter_narrows_scopes(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text(
            '{"events":[{"version":"3.6","event":"EA1","codeFreeze":"2026-08-21"}]}'
        )
        from datetime import date

        config = {
            "jql": {
                "scopes": [
                    {"project": "RHAISTRAT", "issuetypes": ["Feature", "Initiative"]},
                    {"project": "AIPCC", "issuetypes": ["Feature"]},
                ],
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
            }
        }
        jql = build_jql(config, as_of=date(2026, 8, 14),
                        project_filter="AIPCC")
        assert "RHAISTRAT" not in jql
        assert "(project = AIPCC AND issuetype = Feature)" in jql

    def test_project_filter_rejects_unknown_project(self):
        config = load_config()
        with pytest.raises(ValueError, match="not a configured discovery scope"):
            build_jql(config, project_filter="NOTAPROJECT")

    def test_resolved_versions_override_offline_resolution(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text('{"events":[]}')
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
            }
        }
        # The reconciled names win even though the calendar resolves none.
        jql = build_jql(
            config,
            resolved_versions=["3.8 GA RHOAI RELEASE - [SUMMIT]"],
        )
        assert 'cf[10855] IN ("3.8 GA RHOAI RELEASE - [SUMMIT]")' in jql

    def test_empty_resolved_versions_fail_closed(self, tmp_path):
        calendar_path = tmp_path / "cal.json"
        calendar_path.write_text(
            '{"events":[{"version":"3.8","event":"GA",'
            '"codeFreeze":"2027-04-23"}]}'
        )
        config = {
            "jql": {
                "project": "RHAISTRAT",
                "target_versions_from_calendar": True,
                "calendar_path": str(calendar_path),
            }
        }
        # Reconciliation dropped every name (no matching Jira picklist):
        # the JQL must fail closed to the sentinel, never scan the backlog.
        jql = build_jql(config, resolved_versions=[])
        assert "__qg1-no-discovery-target-versions__" in jql


class TestReconcileTargetVersions:
    """Runtime validation of calendar-expanded names against Jira.

    Jira silently ignores unknown names in a ``cf[...] IN (...)`` clause,
    so a picklist rename (3.8 GA RHOAI RELEASE → 3.8 GA RHOAI RELEASE -
    [SUMMIT]) darkens discovery without an error — the strat-creator
    #128 failure class, applied to QG1.
    """

    def _config(self, tmp_path, explicit=None):
        settings = {
            "jql": {
                "scopes": [
                    {"project": "RHAISTRAT", "issuetypes": ["Feature"]},
                ],
                "target_versions_from_calendar": True,
                "calendar_path": str(tmp_path / "cal.json"),
            }
        }
        if explicit is not None:
            settings["jql"]["target_versions"] = explicit
        return settings

    def _versions(self, *names, released=False, archived=False):
        return {
            n: {"name": n, "released": released, "archived": archived,
                "releaseDate": None}
            for n in names
        }

    def test_exact_names_are_kept(self, tmp_path):
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 EA1 RHOAI RELEASE", "3.8 GA RHAII RELEASE"),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config,
                ["3.8 EA1 RHOAI RELEASE", "3.8 GA RHAII RELEASE"],
            )
        assert got == ["3.8 EA1 RHOAI RELEASE", "3.8 GA RHAII RELEASE"]
        assert info["dropped"] == []
        assert info["substituted"] == []
        assert info["degraded"] is False

    def test_tagged_variant_is_substituted_when_exact_missing(
            self, tmp_path, capsys):
        # 3.8 GA RHOAI exists in Jira only as the "- [SUMMIT]" variant.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 EA1 RHOAI RELEASE",
                "3.8 GA RHOAI RELEASE - [SUMMIT]",
                "3.8 GA RHAII RELEASE",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config,
                ["3.8 EA1 RHOAI RELEASE", "3.8 GA RHOAI RELEASE"],
            )
        assert got == [
            "3.8 EA1 RHOAI RELEASE",
            "3.8 GA RHOAI RELEASE - [SUMMIT]",
        ]
        assert "3.8 GA RHOAI RELEASE - [SUMMIT]" in info["substituted"]
        err = capsys.readouterr().err
        assert "variant(s)" in err
        assert "3.8 GA RHOAI RELEASE" in err

    def test_exact_and_variant_coexist_both_kept(self, tmp_path, capsys):
        # Review round-1 should-fix: when the plain picklist is (re)added
        # next to the [SUMMIT] one, holders of either spelling must stay
        # discoverable — the exact match must not silently suppress the
        # variant.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE",
                "3.8 GA RHOAI RELEASE - [SUMMIT]",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == [
            "3.8 GA RHOAI RELEASE",
            "3.8 GA RHOAI RELEASE - [SUMMIT]",
        ]
        assert "variant(s)" in capsys.readouterr().err

    def test_non_tag_suffixed_names_are_dropped_loudly(
            self, tmp_path, capsys):
        # Only the documented "- [tag]" suffix shape is substituted; any
        # other extension is dropped with a warning rather than guessed.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE EXTRA",
                "3.8 GA RHOAI RELEASE-SUMMIT",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == []
        assert info["dropped"] == ["3.8 GA RHOAI RELEASE"]
        assert "dropping it from discovery" in capsys.readouterr().err

    def test_archived_picklists_never_satisfy_a_match(self, tmp_path):
        # A renamed-then-archived old name must not silently suppress its
        # replacement (review round-1: the one silent path left).
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE", archived=True) | self._versions(
                "3.8 GA RHOAI RELEASE - [SUMMIT]"),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == ["3.8 GA RHOAI RELEASE - [SUMMIT]"]

    def test_archived_entry_cannot_shadow_active_name_across_projects(self):
        # CodeRabbit Major: the same picklist name in two projects was
        # last-writer-wins; an archived AIPCC entry would overwrite an
        # active RHAISTRAT entry and the archived filter would then drop
        # the valid name entirely. Archived entries are excluded per
        # project BEFORE the merge now.
        payloads = {
            "/project/RHAISTRAT/versions": [
                {"name": "3.8 GA RHOAI RELEASE", "archived": False},
            ],
            "/project/AIPCC/versions": [
                {"name": "3.8 GA RHOAI RELEASE", "archived": True},
            ],
        }

        def fake_api_call(server, path, user, token):
            assert path in payloads, path
            return payloads[path]

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call):
            got = qg.fetch_project_versions(
                "https://jira.example", "u", "t",
                ["RHAISTRAT", "AIPCC"])
        assert got == {"3.8 GA RHOAI RELEASE":
                       {"name": "3.8 GA RHOAI RELEASE", "archived": False}}

    def test_variant_match_requires_complete_bracket_tag(
            self, tmp_path, capsys):
        # CodeRabbit: unclosed or trailing-text tags must not be adopted.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE - [SUMMIT",
                "3.8 GA RHOAI RELEASE - [SUMMIT] EXTRA",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == []
        assert info["dropped"] == ["3.8 GA RHOAI RELEASE"]
        err = capsys.readouterr().err
        assert "dropping it from discovery" in err
        # unclosed/trailing shapes are named in the malformed warning,
        # as distinct rejected-list entries (CodeRabbit round 3). The
        # unclosed string is a prefix of the trailing one, so assert
        # the exact joined list rather than loose substring checks.
        expected_rejected = ", ".join(sorted([
            "3.8 GA RHOAI RELEASE - [SUMMIT",
            "3.8 GA RHOAI RELEASE - [SUMMIT] EXTRA",
        ]))
        assert f": {expected_rejected}. Issues" in err

    def test_jql_injection_variant_is_rejected_not_adopted(
            self, tmp_path, capsys):
        # CodeRabbit pre-merge check (CWE-89/CWE-943): a Jira project
        # admin controls picklist names, and the adopted variant is
        # interpolated into the discovery JQL. A tag like
        # [x") OR (labels = "y] must be rejected loudly, never adopted;
        # only the strict "name - [tag]" shape with a restricted tag
        # charset passes.
        malicious = '3.8 GA RHOAI RELEASE - [x") OR (labels = "y]'
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                malicious,
                "3.8 GA RHOAI RELEASE - [SUMMIT]",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == ["3.8 GA RHOAI RELEASE - [SUMMIT]"]
        assert malicious not in got
        assert malicious not in info["substituted"]
        err = capsys.readouterr().err
        assert "JQL injection guard" in err
        assert "malformed" in err

    def test_malformed_variant_warned_when_exact_sibling_exists(
            self, tmp_path, capsys):
        # CodeRabbit round 3 (PR #16): an exact picklist name must not
        # silence the malformed-variant warning — the exact match
        # suppresses the no-match warning, and the trailing-text shape
        # fell outside the old endswith-"]" rejected pattern, so
        # "3.8 GA RHOAI RELEASE - [SUMMIT] EXTRA" was dropped silently.
        malformed = "3.8 GA RHOAI RELEASE - [SUMMIT] EXTRA"
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE",
                malformed,
                "3.8 GA RHOAI RELEASE - []",
                "3.8 GA RHOAI RELEASE - [",
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == ["3.8 GA RHOAI RELEASE"]
        assert malformed not in got
        assert info["substituted"] == []
        err = capsys.readouterr().err
        assert "malformed Jira picklist variant" in err
        # the empty-tag and bare-bracket shapes are rejected too
        # (squad review E2); the bare-bracket name is a prefix of the
        # trailing-text one, so assert the exact joined list
        expected_rejected = ", ".join(sorted([
            malformed,
            "3.8 GA RHOAI RELEASE - []",
            "3.8 GA RHOAI RELEASE - [",
        ]))
        assert f": {expected_rejected}. Issues" in err
        # the exact match must keep the no-match warning from firing
        assert "dropping it from discovery" not in err
        # one malformed warning line; the trailing-text name appears
        # exactly once
        assert err.count("ignoring malformed Jira picklist variant") == 1
        assert err.count(malformed) == 1

    def test_malformed_variant_warned_when_valid_tagged_sibling_exists(
            self, tmp_path, capsys):
        # Same gap with a valid sibling: unclosed tags and trailing
        # text are warned alongside the adopted valid variant, and the
        # valid adoption is unchanged.
        unclosed = "3.8 GA RHOAI RELEASE - [SUMMIT"
        trailing = "3.8 GA RHOAI RELEASE - [Fast-2] PILOT"
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE - [SUMMIT]",
                unclosed,
                trailing,
            ),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == ["3.8 GA RHOAI RELEASE - [SUMMIT]"]
        assert info["substituted"] == ["3.8 GA RHOAI RELEASE - [SUMMIT]"]
        err = capsys.readouterr().err
        assert "malformed Jira picklist variant" in err
        # pin the unclosed shape inside the rejected list: the NOTE
        # line for the valid sibling contains the unclosed string as a
        # substring, so assert the exact joined list instead (squad
        # review E1 — a loose "unclosed in err" would pass even if
        # unclosed tags stopped being reported)
        expected_rejected = ", ".join(sorted([unclosed, trailing]))
        assert f": {expected_rejected}. Issues" in err
        assert "dropping it from discovery" not in err
        # one malformed-variant warning (no duplicate warnings); the
        # valid sibling still gets its NOTE line
        assert err.count("ignoring malformed Jira picklist variant") == 1
        assert err.count(trailing) == 1
        assert "NOTE: including Jira picklist variant(s)" in err
        assert "3.8 GA RHOAI RELEASE - [SUMMIT]" in err

    def test_prefix_sharing_neighbor_is_not_warned_as_malformed(
            self, tmp_path, capsys):
        # Squad review E3: a picklist whose stem merely extends the
        # constructed name (RELEASEX, no " - [" separator) is not a
        # bracket-prefixed variant of it and must not be warned about.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE",
                "3.8 GA RHOAI RELEASEX - [SUMMIT]",
            ),
        ):
            got, _ = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == ["3.8 GA RHOAI RELEASE"]
        assert "malformed" not in capsys.readouterr().err

    def test_real_world_tag_charsets_still_pass(self, tmp_path, capsys):
        # The restricted charset must not narrow real tags: [SUMMIT],
        # [Fast-2], dots and underscores are all in the safe set.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 GA RHOAI RELEASE - [SUMMIT]",
                "3.8 GA RHOAI RELEASE - [Fast-2]",
                "3.8 GA RHOAI RELEASE - [Z.Stream_v2]",
            ),
        ):
            got, _ = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 GA RHOAI RELEASE"],
            )
        assert got == [
            "3.8 GA RHOAI RELEASE - [Fast-2]",
            "3.8 GA RHOAI RELEASE - [SUMMIT]",
            "3.8 GA RHOAI RELEASE - [Z.Stream_v2]",
        ]
        # squad review E4: none of the real-world tags may trip the
        # malformed warning
        assert "malformed" not in capsys.readouterr().err

    def test_uncovered_cycle_excludes_fast_trains(self, tmp_path, capsys):
        # CodeRabbit: a Fast-N train for an uncovered cycle must not trip
        # the reverse-coverage warning; only the calendar EA/GA grammar
        # counts.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.8 EA1 RHOAI RELEASE",
                "3.9 EA1 RHOAI RELEASE",
                "3.9 [Fast-2] RHAII RELEASE",
                "3.9 [Fast-1] RHAII RELEASE - [SUMMIT]",
            ),
        ):
            got, _ = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 EA1 RHOAI RELEASE"],
            )
        err = capsys.readouterr().err
        assert "3.9 EA1 RHOAI RELEASE" in err
        assert "Fast" not in err

    def test_degraded_paths_report_resolved_count(self, tmp_path):
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            side_effect=urllib.error.URLError("dns"),
        ):
            _, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 EA1 RHOAI RELEASE"],
            )
        assert info["degraded"] is True
        assert info["resolved"] == 1

    def test_uncovered_cycle_picklists_warn(self, tmp_path, capsys):
        # Reverse coverage: Jira gains 3.9 picklists while the calendar
        # has no 3.9 events — the actual CC-93 failure shape.
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions(
                "3.7 EA1 RHOAI RELEASE",
                "3.8 EA1 RHOAI RELEASE",
                "3.9 EA1 RHOAI RELEASE",
                "3.9 GA RHOAI RELEASE - [SUMMIT]",
                "3.7 [Fast-2] RHAII RELEASE",   # covered cycle: no warn
                "2.25.14 GA RHOAI",             # not a RELEASE picklist
                "rhai-3.9",                     # obsolete prefix
            ),
        ):
            got, _ = qg.reconcile_target_versions(
                None, None, None, config,
                ["3.7 EA1 RHOAI RELEASE", "3.8 EA1 RHOAI RELEASE"],
            )
        assert got == ["3.7 EA1 RHOAI RELEASE", "3.8 EA1 RHOAI RELEASE"]
        err = capsys.readouterr().err
        assert "unreleased Target Version picklists" in err
        assert "3.9 EA1 RHOAI RELEASE" in err
        assert "3.9 GA RHOAI RELEASE - [SUMMIT]" in err
        assert "Fast-2" not in err
        assert "2.25.14" not in err

    def test_missing_name_is_dropped_with_warning(self, tmp_path, capsys):
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions("3.9 EA1 RHOAI RELEASE"),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config,
                ["3.8 EA1 RHOAI RELEASE", "3.9 EA1 RHOAI RELEASE"],
            )
        assert got == ["3.9 EA1 RHOAI RELEASE"]
        assert info["dropped"] == ["3.8 EA1 RHOAI RELEASE"]
        err = capsys.readouterr().err
        assert "dropping it from discovery" in err
        assert "3.8 EA1 RHOAI RELEASE" in err

    def test_fetch_failure_degrades_to_constructed(self, tmp_path, capsys):
        config = self._config(tmp_path)
        with patch.object(
            qg, "fetch_project_versions",
            side_effect=urllib.error.URLError("dns"),
        ):
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.8 EA1 RHOAI RELEASE"],
            )
        assert got == ["3.8 EA1 RHOAI RELEASE"]
        assert info["degraded"] is True
        assert "without validation" in capsys.readouterr().err

    def test_explicit_target_versions_kept_literal(self, tmp_path):
        config = self._config(
            tmp_path, explicit=["3.9 EA1 RHOAI RELEASE"])
        with patch.object(qg, "fetch_project_versions") as fetch:
            got, info = qg.reconcile_target_versions(
                None, None, None, config, ["3.9 EA1 RHOAI RELEASE"],
            )
        assert got == ["3.9 EA1 RHOAI RELEASE"]
        assert info["resolved"] == 1
        fetch.assert_not_called()

    def test_empty_constructed_short_circuits(self, tmp_path):
        config = self._config(tmp_path)
        with patch.object(qg, "fetch_project_versions") as fetch:
            got, info = qg.reconcile_target_versions(
                None, None, None, config, [])
        assert got == []
        assert info["constructed"] == 0
        fetch.assert_not_called()

    def test_project_filter_narrows_fetch(self, tmp_path):
        # CodeRabbit: the old shape configured only RHAISTRAT, so the
        # AIPCC filter emptied the project list and returned before the
        # fetch ever ran (the fake_fetch assertion was unreachable);
        # even when the fetch ran, reconcile_target_versions' broad
        # except swallowed its AssertionError. Two scopes plus the
        # mock's recorded call make missing narrowing fail loudly.
        config = self._config(tmp_path)
        config["jql"]["scopes"].append(
            {"project": "AIPCC", "issuetypes": ["Feature"]})

        with patch.object(
            qg, "fetch_project_versions",
            return_value=self._versions("3.8 EA1 RHOAI RELEASE"),
        ) as fetch:
            qg.reconcile_target_versions(
                None, None, None, config, ["3.8 EA1 RHOAI RELEASE"],
                project_filter="AIPCC")
        fetch.assert_called_once_with(None, None, None, ["AIPCC"])

    def test_fetch_project_versions_reads_versions_endpoint(self):
        # Jira Cloud serves the versions endpoint as a plain array —
        # verified live against a 225-version project.
        def fake_api_call(server, path, user, token):
            assert path == "/project/RHAISTRAT/versions", path
            return [{"name": "3.8 GA RHOAI RELEASE - [SUMMIT]"},
                    {"name": "  "}, {"name": None}]

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call):
            got = qg.fetch_project_versions(
                "https://jira.example", "u", "t", ["RHAISTRAT"])
        assert "3.8 GA RHOAI RELEASE - [SUMMIT]" in got
        assert len(got) == 1

    def test_fetch_project_versions_pages_paged_shape(self):
        pages = [
            {"values": [{"name": f"v{i}"} for i in range(50)],
             "maxResults": 50, "startAt": 0, "isLast": False},
            {"values": [{"name": "v50"}],
             "maxResults": 50, "startAt": 50, "isLast": True},
        ]
        calls = []

        def fake_api_call(server, path, user, token):
            calls.append(path)
            return pages[len(calls) - 1]

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call):
            got = qg.fetch_project_versions(
                "https://jira.example", "u", "t", ["RHAISTRAT"])
        assert "v0" in got and "v50" in got and len(got) == 51
        assert calls[1] == "/project/RHAISTRAT/versions?startAt=50&maxResults=50"

    def test_fetch_project_versions_falls_back_to_project_payload(self):
        # jira-emulator has no /project/{key}/versions route (404); the
        # versions embedded in the project payload are used instead.
        payloads = {
            "/project/RHAISTRAT": {
                "versions": [
                    {"name": "3.8 GA RHOAI RELEASE - [SUMMIT]"},
                    {"name": "  "},
                    {"name": None},
                ],
            },
            "/project/AIPCC": {"versions": []},
        }

        def fake_api_call(server, path, user, token):
            if path.endswith("/versions"):
                raise urllib.error.HTTPError(
                    f"https://jira.example/rest/api/3{path}", 404,
                    "err", {}, None)
            assert path in payloads, path
            return payloads[path]

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call):
            got = qg.fetch_project_versions(
                "https://jira.example", "u", "t",
                ["RHAISTRAT", "AIPCC"])
        assert "3.8 GA RHOAI RELEASE - [SUMMIT]" in got
        assert len(got) == 1

    def test_missing_versions_key_is_a_fetch_error_not_an_empty_project(
            self):
        # Review round-1 should-fix: a payload without "versions" must
        # degrade (warning + constructed names), never read as "project
        # has no picklists" and silently drop every name.
        def fake_api_call(server, path, user, token):
            if path.endswith("/versions"):
                raise urllib.error.HTTPError(
                    f"https://jira.example/rest/api/3{path}", 404,
                    "err", {}, None)
            return {"key": "RHAISTRAT"}  # no "versions" member

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call):
            with pytest.raises(ValueError):
                qg.fetch_project_versions(
                    "https://jira.example", "u", "t", ["RHAISTRAT"])

    def test_fetch_project_versions_propagates_auth_errors(self):
        def fake_api_call(server, path, user, token):
            raise urllib.error.HTTPError(
                f"https://jira.example/rest/api/3{path}", 403,
                "err", {}, None)

        with patch.object(qg, "api_call_with_retry",
                          side_effect=fake_api_call), \
                pytest.raises(urllib.error.HTTPError):
            qg.fetch_project_versions(
                "https://jira.example", "u", "t", ["RHAISTRAT"])


class TestDiscoveryLimits:
    def test_limit_caps_batch(self):
        config = load_config()
        fake = [{"key": f"RHAISTRAT-{i}"} for i in range(10)]
        with patch.object(qg, "search_issues", return_value=fake):
            got = qg.discover_issues(config, None, None, None, limit=3)
        assert [i["key"] for i in got] == ["RHAISTRAT-0", "RHAISTRAT-1",
                                           "RHAISTRAT-2"]

    def test_limit_not_applied_when_batch_is_smaller(self):
        config = load_config()
        fake = [{"key": "RHAISTRAT-1"}]
        with patch.object(qg, "search_issues", return_value=fake):
            got = qg.discover_issues(config, None, None, None, limit=50)
        assert len(got) == 1

    def test_single_issue_bypasses_discovery_filters(self):
        config = load_config()
        with patch.object(qg, "search_issues") as search, \
                patch.object(qg, "get_issue", return_value={"key": "RHAISTRAT-9"}):
            got = qg.discover_issues(config, None, None, None,
                                     issue_key="RHAISTRAT-9")
        assert got == [{"key": "RHAISTRAT-9"}]
        search.assert_not_called()

    def test_non_positive_limit_is_rejected(self, monkeypatch):
        with pytest.raises(SystemExit):
            qg.main(["--limit", "0"])


# --- Config Loading ---

class TestLoadConfig:
    def test_load_pipeline_settings(self):
        config = load_config()
        scopes = config["jql"]["scopes"]
        assert {"project": "RHAISTRAT", "issuetypes": ["Feature", "Initiative"]} in scopes
        assert {"project": "AIPCC", "issuetypes": ["Feature"]} in scopes
        assert config["jql"].get("required_labels") in ([], None)
        assert "Cancelled" in config["jql"]["excluded_statuses"]
        assert config["jql"].get("target_versions_from_calendar") is True
        assert "labels" in config
        assert "checks" in config

    def test_retired_rice_config_is_preserved(self):
        config = load_config()
        rice = config["retired_rice_config"]
        assert rice["fields"]["reach"] == "customfield_10862"
        assert rice["fields"]["impact"] == "customfield_10836"
        assert rice["fields"]["confidence"] == "customfield_10838"
        assert rice["fields"]["effort"] == "customfield_10637"
        assert rice["fields"]["score"] == "customfield_10864"
        assert rice["scorer"]["max_auto_fix"] == 25

    def test_label_names(self):
        config = load_config()
        labels = config["labels"]
        assert labels["gate_pass"] == "rp-qg1-pass"
        assert labels["gate_fail"] == "rp-qg1-fail"
        assert labels["auto_rice"] == "rp-qg1-auto-rice"

    def test_exactly_seven_active_checks(self):
        config = load_config()
        hard = config["checks"]["hard_checks"]
        assert len(hard) == FPDOR_TOTAL_COUNT == 7
        assert [c["name"] for c in hard] == list(ACTIVE_CHECK_NAMES)
        validate_active_checks(config)

    def test_active_check_shapes(self):
        """Pin name -> type (and key args) for every active check.

        Name-set validation alone lets a type swap through CI, e.g.
        ``{"name": "has_fix_version", "type": "has_child_epics"}``.
        """
        config = load_config()
        by_name = {c["name"]: c for c in config["checks"]["hard_checks"]}
        expected_types = {
            "has_pm": "field_present",
            "has_target_version": "field_present",
            "has_release_type": "field_present",
            "has_delivery_owner": "field_present",
            "has_sign_off": "label_present",
            "has_docs_impact": "docs_impact",
            "has_fix_version": "field_present",
        }
        assert {n: c["type"] for n, c in by_name.items()} == expected_types
        assert by_name["has_pm"]["fields"] == ["customfield_10469"]
        assert by_name["has_target_version"]["fields"] == ["customfield_10855"]
        assert by_name["has_release_type"]["fields"] == ["customfield_10851"]
        assert by_name["has_delivery_owner"]["fields"] == ["assignee"]
        assert by_name["has_sign_off"]["labels"] == [
            "strat-creator-human-sign-off"]
        # Legacy Features must stay exempt: the label predates them.
        assert by_name["has_sign_off"]["ai_first_only"] is True
        assert by_name["has_fix_version"]["fields"] == ["fixVersions"]
        assert by_name["has_fix_version"]["requires_field"] == "customfield_10855"

    def test_retired_checks_are_preserved_but_inactive(self):
        config = load_config()
        retired = config["checks"]["retired_hard_checks"]
        assert len(retired) == 11
        names = {c["name"] for c in retired}
        assert names == {
            "has_rice", "has_priority", "has_components",
            "has_rubric_pass", "has_child_epics",
            "has_requirements_clarity", "has_acceptance_criteria",
            "has_risks_assumptions", "has_architectural_alignment",
            "has_uxd_description", "has_cross_team_deps",
        }
        assert names.isdisjoint(ACTIVE_CHECK_NAMES)

    def test_validation_rejects_retired_check_in_active_set(self):
        config = load_config()
        config["checks"]["hard_checks"][-1] = {
            "name": "has_child_epics",
            "type": "has_child_epics",
        }
        with pytest.raises(ValueError, match="does not match"):
            validate_active_checks(config)

    def test_discovery_does_not_skip_prior_passes(self):
        """rp-qg1-pass must stay in scope so criteria changes revalidate."""
        config = load_config()
        skip = config["jql"].get("skip_labels") or []
        assert "rp-qg1-pass" not in skip
        jql = build_jql(config)
        assert 'labels != "rp-qg1-pass"' not in jql


# --- collect_required_fields ---

class TestCollectRequiredFields:
    def test_returns_list(self):
        config = load_config()
        fields = collect_required_fields(config)
        assert isinstance(fields, list)

    def test_excludes_retired_rice_fields(self):
        config = load_config()
        fields = collect_required_fields(config)
        assert "customfield_10862" not in fields
        assert "customfield_10836" not in fields
        assert "customfield_10838" not in fields
        assert "customfield_10637" not in fields

    def test_includes_active_fields(self):
        config = load_config()
        fields = collect_required_fields(config)
        assert "customfield_10469" in fields  # Product Manager
        assert "customfield_10855" in fields  # Target Version
        assert "customfield_10851" in fields  # Release Type
        assert "assignee" in fields
        assert "fixVersions" in fields
        assert "customfield_10665" in fields  # Product Documentation Required
        assert "components" in fields
        assert "labels" in fields

    def test_description_not_requested_for_retired_checks(self):
        config = load_config()
        fields = collect_required_fields(config)
        assert "description" not in fields


# --- evaluate_issue ---

class TestEvaluateIssue:
    def _checks(self):
        return instantiate_checks([
            {"name": "has_pm", "type": "field_present",
             "fields": ["customfield_10469"]},
            {"name": "has_target_version", "type": "field_present",
             "fields": ["customfield_10855"]},
            {"name": "has_release_type", "type": "field_present",
             "fields": ["customfield_10851"]},
            {"name": "has_delivery_owner", "type": "field_present",
             "fields": ["assignee"]},
            {"name": "has_sign_off", "type": "label_present",
             "ai_first_only": True,
             "labels": ["strat-creator-human-sign-off"]},
            {"name": "has_docs_impact", "type": "docs_impact",
             "docs_required_field": "customfield_10665",
             "documentation_component": "Documentation"},
            {"name": "has_fix_version", "type": "field_present",
             "fields": ["fixVersions"],
             "requires_field": "customfield_10855"},
        ])

    def _issue(self):
        return {"key": "RHAISTRAT-100", "fields": {
            "customfield_10469": {"accountId": "pm", "displayName": "PM"},
            "customfield_10855": [{"name": "3.7 EA1 RHOAI RELEASE"}],
            "customfield_10851": {"value": "GA"},
            "assignee": {"accountId": "eng", "displayName": "Owner"},
            "labels": ["strat-creator-human-sign-off"],
            "customfield_10665": {"value": "No"},
            "components": [],
            "fixVersions": [{"name": "3.7 EA1 RHOAI RELEASE"}],
        }}

    def test_full_pass(self):
        results = evaluate_issue(self._issue(), self._checks())
        assert compute_verdict(results) == "pass"

    def test_legacy_sign_off_is_not_applicable(self):
        """Legacy Features never carried the label; they must not fail for it."""
        issue = self._issue()
        issue["fields"]["labels"] = []
        results = evaluate_issue(issue, self._checks())
        assert compute_verdict(results) == "pass"
        sign_off = [r for r in results if r.name == "has_sign_off"][0]
        assert sign_off.passed
        assert sign_off.not_applicable

    def test_ai_first_missing_sign_off_fails(self):
        issue = self._issue()
        issue["fields"]["labels"] = ["strat-creator-draft"]
        results = evaluate_issue(issue, self._checks())
        assert compute_verdict(results) == "fail"
        sign_off = [r for r in results if r.name == "has_sign_off"][0]
        assert not sign_off.passed
        assert not sign_off.not_applicable

    def test_missing_fix_version_fails(self):
        issue = self._issue()
        issue["fields"]["fixVersions"] = []
        results = evaluate_issue(issue, self._checks())
        assert compute_verdict(results) == "fail"

    def test_no_rice_autofix_check(self):
        results = evaluate_issue(self._issue(), self._checks())
        assert not any(r.name == "has_rice" for r in results)
        assert not any(r.auto_fixable for r in results)

    def test_manual_rice_fields_are_ignored(self):
        """Manual RICE entry remains valid for human prioritization work."""
        issue = self._issue()
        issue["fields"].update({
            "customfield_10862": 13,
            "customfield_10836": 8,
            "customfield_10838": {"id": "16145", "value": "75%"},
            "customfield_10637": 5,
            "customfield_10864": 15.6,
        })
        results = evaluate_issue(issue, self._checks())
        assert compute_verdict(results) == "pass"
        assert not any(r.infra_error for r in results)
        assert not any(r.name == "has_rice" for r in results)


# --- build_run_data ---

class TestBuildRunData:
    def test_structure(self):
        results = {
            "RHAISTRAT-100": [
                CheckResult("has_rice", True, "ok"),
                CheckResult("has_priority", True, "ok"),
            ],
            "RHAISTRAT-101": [
                CheckResult("has_rice", False, "missing", True, "rice_scorer"),
                CheckResult("has_priority", True, "ok"),
            ],
        }
        data = build_run_data(results, {}, dry_run=True, mode="batch")
        assert data["dry_run"] is True
        assert data["mode"] == "batch"
        assert data["summary"]["total"] == 2
        assert data["summary"]["pass"] == 1
        assert data["summary"]["fail"] == 1
        assert data["summary"]["error"] == 0
        assert len(data["issues"]) == 2
        assert "generated_at" in data

    def test_infra_error_excluded_from_fail_tally(self):
        results = {
            "RHAISTRAT-100": [
                CheckResult("has_rice", True, "ok"),
            ],
            "RHAISTRAT-101": [
                CheckResult(
                    "has_child_epics", False, "not loaded",
                    infra_error=True,
                ),
            ],
        }
        data = build_run_data(results, {}, dry_run=True, mode="batch")
        assert data["summary"]["pass"] == 1
        assert data["summary"]["fail"] == 0
        assert data["summary"]["error"] == 1
        assert data["issues"][1]["verdict"] == "error"

    def test_single_mode_includes_key(self):
        results = {
            "RHAISTRAT-100": [
                CheckResult("has_rice", True, "ok"),
            ],
        }
        data = build_run_data(
            results, {}, dry_run=False, mode="single",
            issue_key="RHAISTRAT-100")
        assert data["mode"] == "single"
        assert data["issue_key"] == "RHAISTRAT-100"

    def test_empty_results(self):
        data = build_run_data({}, {}, dry_run=True, mode="batch")
        assert data["summary"]["total"] == 0
        assert data["summary"]["pass"] == 0
        assert data["summary"]["fail"] == 0
        assert data["summary"]["error"] == 0
        assert data["issues"] == []


# --- child epic enrichment ---

class TestFetchChildEpicsByParent:
    def test_groups_epics_by_parent(self):
        fake_issues = [
            {
                "key": "RHOAIENG-1",
                "fields": {
                    "parent": {"key": "RHAISTRAT-100"},
                    "project": {"key": "RHOAIENG"},
                    "summary": "Epic A",
                },
            },
            {
                "key": "RHAIENG-2",
                "fields": {
                    "parent": {"key": "RHAISTRAT-200"},
                    "project": {"key": "RHAIENG"},
                    "summary": "Epic B",
                },
            },
        ]
        with patch(
            "scripts.jira_utils.search_issues", return_value=fake_issues
        ) as mock_search:
            by_parent = fetch_child_epics_by_parent(
                "https://example.atlassian.net", "u", "t",
                ["RHAISTRAT-100", "RHAISTRAT-200", "RHAISTRAT-300"],
                projects=["RHOAIENG", "RHAIENG"],
            )
        assert mock_search.called
        jql = mock_search.call_args[0][3]
        assert "issuetype = Epic" in jql
        assert 'parent in ("RHAISTRAT-100", "RHAISTRAT-200", "RHAISTRAT-300")' in jql
        assert 'project in ("RHOAIENG", "RHAIENG")' in jql
        assert mock_search.call_args.kwargs.get("max_results") == 100
        assert [c["key"] for c in by_parent["RHAISTRAT-100"]] == ["RHOAIENG-1"]
        assert [c["key"] for c in by_parent["RHAISTRAT-200"]] == ["RHAIENG-2"]
        assert by_parent["RHAISTRAT-300"] == []

    def test_batches_parent_keys_and_passes_max_results(self):
        """Parent keys above batch_size must issue separate quoted JQL pages."""
        parents = [f"RHAISTRAT-{i}" for i in range(1, 6)]
        calls = []

        def fake_search(server, user, token, jql, fields=None, max_results=50):
            calls.append({"jql": jql, "max_results": max_results})
            # Return one epic for the first parent in each batch.
            if "RHAISTRAT-1" in jql:
                return [{
                    "key": "RHOAIENG-1",
                    "fields": {
                        "parent": {"key": "RHAISTRAT-1"},
                        "project": {"key": "RHOAIENG"},
                        "summary": "Epic 1",
                    },
                }]
            if "RHAISTRAT-4" in jql:
                return [{
                    "key": "RHOAIENG-4",
                    "fields": {
                        "parent": {"key": "RHAISTRAT-4"},
                        "project": {"key": "RHOAIENG"},
                        "summary": "Epic 4",
                    },
                }]
            return []

        with patch(
            "scripts.jira_utils.search_issues", side_effect=fake_search
        ):
            by_parent = fetch_child_epics_by_parent(
                "https://example.atlassian.net", "u", "t",
                parents,
                projects=["RHOAIENG"],
                batch_size=3,
            )

        assert len(calls) == 2
        assert all(c["max_results"] == 100 for c in calls)
        assert (
            'parent in ("RHAISTRAT-1", "RHAISTRAT-2", "RHAISTRAT-3")'
            in calls[0]["jql"]
        )
        assert (
            'parent in ("RHAISTRAT-4", "RHAISTRAT-5")' in calls[1]["jql"]
        )
        assert 'project in ("RHOAIENG")' in calls[0]["jql"]
        assert [c["key"] for c in by_parent["RHAISTRAT-1"]] == ["RHOAIENG-1"]
        assert [c["key"] for c in by_parent["RHAISTRAT-4"]] == ["RHOAIENG-4"]
        assert by_parent["RHAISTRAT-2"] == []
        assert by_parent["RHAISTRAT-5"] == []

    def test_empty_parents_returns_empty(self):
        assert fetch_child_epics_by_parent(
            "s", "u", "t", [], projects=["RHOAIENG"]) == {}


class TestEnrichIssuesWithChildEpics:
    def _child_config(self):
        return {
            "checks": {
                "hard_checks": [
                    {
                        "name": "has_child_epics",
                        "type": "has_child_epics",
                        "engineering_projects": ["RHOAIENG"],
                    }
                ]
            }
        }

    def test_attaches_child_epics(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        with patch(
            "scripts.quality_gate.fetch_child_epics_by_parent",
            return_value={
                "RHAISTRAT-100": [{"key": "RHOAIENG-9", "project": "RHOAIENG"}],
            },
        ):
            ok = enrich_issues_with_child_epics(
                issues, self._child_config(), "s", "u", "t")
        assert ok is True
        assert issues[0]["_child_epics"][0]["key"] == "RHOAIENG-9"

    def test_noop_when_check_not_configured(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        ok = enrich_issues_with_child_epics(
            issues, {"checks": {"hard_checks": []}}, "s", "u", "t")
        assert ok is True
        assert "_child_epics" not in issues[0]

    def test_lookup_failure_sets_none_and_returns_false(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        with patch(
            "scripts.quality_gate.fetch_child_epics_by_parent",
            side_effect=urllib.error.URLError("jira down"),
        ):
            ok = enrich_issues_with_child_epics(
                issues, self._child_config(), "s", "u", "t")
        assert ok is False
        assert issues[0]["_child_epics"] is None

    def test_lookup_http_5xx_sets_none_and_returns_false(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        err = urllib.error.HTTPError(
            "https://jira.example/rest", 503, "Unavailable",
            hdrs=None, fp=None)
        with patch(
            "scripts.quality_gate.fetch_child_epics_by_parent",
            side_effect=err,
        ):
            ok = enrich_issues_with_child_epics(
                issues, self._child_config(), "s", "u", "t")
        assert ok is False
        assert issues[0]["_child_epics"] is None

    def test_lookup_http_4xx_propagates(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        err = urllib.error.HTTPError(
            "https://jira.example/rest", 400, "Bad Request",
            hdrs=None, fp=None)
        with patch(
            "scripts.quality_gate.fetch_child_epics_by_parent",
            side_effect=err,
        ):
            with pytest.raises(urllib.error.HTTPError) as exc_info:
                enrich_issues_with_child_epics(
                    issues, self._child_config(), "s", "u", "t")
        assert exc_info.value.code == 400
        assert "_child_epics" not in issues[0]

    def test_lookup_programming_error_propagates(self):
        issues = [{"key": "RHAISTRAT-100", "fields": {}}]
        with patch(
            "scripts.quality_gate.fetch_child_epics_by_parent",
            side_effect=RuntimeError("bug"),
        ):
            with pytest.raises(RuntimeError, match="bug"):
                enrich_issues_with_child_epics(
                    issues, self._child_config(), "s", "u", "t")

    def test_suppress_write_only_when_enrichment_missing(self):
        from scripts.quality_gate import should_suppress_gate_write
        cfg = self._child_config()
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": None}, cfg) is True
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": []}, cfg) is False
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": [{"key": "E-1"}]}, cfg) is False
        assert should_suppress_gate_write(
            {"key": "X"}, {"checks": {"hard_checks": []}}) is False

    def test_description_failures_do_not_suppress_writes(self):
        """Description criteria use the scanner; content fails are not infra."""
        from scripts.quality_gate import should_suppress_gate_write
        cfg = {
            "checks": {
                "hard_checks": [
                    {
                        "name": "has_acceptance_criteria",
                        "type": "description_criterion",
                        "criterion": "acceptance_criteria",
                    },
                    *self._child_config()["checks"]["hard_checks"],
                ],
            },
        }
        # Child epics loaded; empty/missing description is a normal fail path.
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": [{"key": "E-1"}],
             "fields": {"description": ""}},
            cfg,
        ) is False
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": [{"key": "E-1"}],
             "fields": {"description": "AC: must work"}},
            cfg,
        ) is False
        # Jira may omit description entirely from fields.
        assert should_suppress_gate_write(
            {"key": "X", "_child_epics": [{"key": "E-1"}], "fields": {}},
            cfg,
        ) is False


class TestBuildGateComment:
    LABEL_CONFIG = {
        "gate_pass": "rp-qg1-pass",
        "gate_fail": "rp-qg1-fail",
        "auto_rice": "rp-qg1-auto-rice",
    }

    ACTIVE_NAMES = [
        "has_pm", "has_target_version", "has_release_type",
        "has_delivery_owner", "has_sign_off", "has_docs_impact",
        "has_fix_version",
    ]

    def _results(self, *, fail="has_fix_version"):
        return [
            CheckResult(
                name=name,
                passed=name != fail,
                details="ok" if name != fail else "Missing fields: fixVersions",
            )
            for name in self.ACTIVE_NAMES
        ]

    def test_score_line_shows_seven_with_fail(self):
        issue = {"fields": {"labels": []}}
        md = build_gate_comment(
            issue, self._results(fail="has_fix_version"),
            "fail", self.LABEL_CONFIG,
        )
        assert "**Score: 6/7** (0 N/A, 1 FAIL)" in md
        assert "| Product Manager | Critical | PASS |" in md
        assert "| Target Version | Critical | PASS |" in md
        assert "| Release Type | Critical | PASS |" in md
        assert "| Assignee (Delivery Owner) | Critical | PASS |" in md
        assert "| Feature Human Signoff | Critical | PASS |" in md
        assert "| Product Documentation Required | Critical | PASS |" in md
        assert "| Fix Version | Critical | FAIL | Missing fields: Fix Version |" in md

    def test_score_line_all_pass(self):
        issue = {"fields": {"labels": []}}
        md = build_gate_comment(
            issue, self._results(fail=None),
            "pass", self.LABEL_CONFIG,
        )
        assert "**Score: 7/7** (0 N/A, 0 FAIL)" in md

    def test_build_run_data_includes_seven_item_score(self):
        results = self._results(fail=None)
        data = build_run_data(
            {"RHAISTRAT-1": results},
            {"labels": self.LABEL_CONFIG},
            dry_run=True,
            mode="single",
        )
        assert data["issues"][0]["fpdor"]["passed_count"] == 7
        assert data["issues"][0]["fpdor"]["total_count"] == FPDOR_TOTAL_COUNT


# --- observation-only visibility (run data + summary) ---

class TestObservationOnlyRunData:
    def test_incomplete_counted_separately_from_fail(self):
        results = {
            "RHAISTRAT-1": [CheckResult("has_target_version", False, "missing")],
            "RHAISTRAT-2": [CheckResult("has_target_version", False, "missing")],
        }
        data = build_run_data(
            results, {}, dry_run=True, mode="batch",
            observed_keys={"RHAISTRAT-1"})
        assert data["summary"] == {
            "total": 2, "pass": 0, "fail": 1, "incomplete": 1, "error": 0,
        }
        by_key = {i["key"]: i for i in data["issues"]}
        assert by_key["RHAISTRAT-1"]["observed_only"] is True
        assert by_key["RHAISTRAT-1"]["result"] == "incomplete"
        assert by_key["RHAISTRAT-2"]["observed_only"] is False
        assert by_key["RHAISTRAT-2"]["result"] == "fail"

    def test_run_data_carries_checklist_marker(self):
        config = load_config()
        data = build_run_data({}, config, dry_run=True, mode="batch")
        marker = data["checklist"]
        assert marker["active_checks"] == list(ACTIVE_CHECK_NAMES)
        assert len(marker["version"]) == 8


class TestObservationOnlyComment:
    def test_incomplete_header_and_no_label(self):
        issue = {"key": "RHAISTRAT-1", "fields": {}}
        results = [CheckResult(
            "has_target_version", False, "Missing fields: Target Version")]
        md = build_gate_comment(
            issue, results, "fail",
            {"gate_pass": "rp-qg1-pass", "gate_fail": "rp-qg1-fail"},
            observed_only=True)
        assert "— INCOMPLETE" in md
        assert "1 check(s) not yet satisfied." in md
        assert "Label applied: none" in md
        assert "rp-qg1-fail" not in md

    def test_legacy_plus_blank_target_version_has_two_na(self):
        """Legacy exempt from sign-off AND blank TV -> two N/A items."""
        checks = instantiate_checks(load_config()["checks"]["hard_checks"])
        issue = {"key": "AIPCC-1", "fields": {
            "customfield_10469": {"accountId": "pm"},
            "assignee": {"accountId": "eng"},
            "customfield_10851": {"value": "GA"},
            "customfield_10665": {"value": "No"},
            "labels": [],
        }}
        results = evaluate_issue(issue, checks)
        score = compute_fpdor_score(results)
        assert score["na_count"] == 2
        assert score["fail_count"] == 1
        tv = [r for r in results if r.name == "has_target_version"][0]
        assert not tv.passed


class TestMainObservationSeam:
    """Guard the merge seam: main() must pass observed_only through."""

    def test_main_passes_observed_only_flag(self, monkeypatch):
        config = load_config()
        config["jql"]["observation_only_when_no_target_version"] = True
        issue = {
            "key": "RHAISTRAT-1",
            "fields": {"labels": [], "customfield_10855": []},
        }
        captured = {}

        monkeypatch.setattr(qg, "load_config", lambda *a, **k: config)
        monkeypatch.setattr(qg, "validate_active_checks", lambda *a, **k: None)
        monkeypatch.setattr(qg, "require_env", lambda: ("s", "u", "t"))
        monkeypatch.setattr(qg, "verify_credentials", lambda *a, **k: None)
        # Batch mode reconciles picklists before discovery; the server
        # here is the placeholder "s", so stub the fetch (and keep the
        # test network-free).
        monkeypatch.setattr(
            qg, "fetch_project_versions",
            lambda *a, **k: {"3.9 EA1 RHOAI RELEASE": {"name": "x"}})
        monkeypatch.setattr(qg, "discover_issues", lambda *a, **k: [issue])
        monkeypatch.setattr(
            qg, "evaluate_issue",
            lambda *a, **k: [CheckResult("has_target_version", False, "missing")])
        monkeypatch.setattr(qg, "print_summary", lambda *a, **k: None)
        monkeypatch.setattr(qg, "write_artifacts", lambda *a, **k: "unused")
        monkeypatch.setattr(
            qg, "should_suppress_gate_write", lambda *a, **k: False)

        def fake_write(*_a, **kwargs):
            captured.update(kwargs)
            return "skipped"

        monkeypatch.setattr(qg, "write_issue_gate_result", fake_write)

        qg.main([])

        assert captured.get("observed_only") is True
