"""Tests for the check framework and hard check implementations."""
import pytest

from scripts.checks import (
    CheckResult,
    instantiate_checks,
    compute_verdict,
    compute_fpdor_score,
    FPDOR_TOTAL_COUNT,
    CHECK_REGISTRY,
)
# Importing hard_checks registers the check types
import scripts.checks.hard_checks  # noqa: F401


# --- CheckResult ---

class TestCheckResult:
    def test_passing_result(self):
        r = CheckResult(name="test", passed=True, details="ok")
        assert r.passed
        assert r.auto_fixable is False
        assert r.auto_fix_action is None

    def test_failing_result_with_auto_fix(self):
        r = CheckResult(
            name="test", passed=False, details="missing",
            auto_fixable=True, auto_fix_action="rice_scorer",
        )
        assert not r.passed
        assert r.auto_fixable
        assert r.auto_fix_action == "rice_scorer"


# --- Registry ---

class TestRegistry:
    def test_field_present_registered(self):
        assert "field_present" in CHECK_REGISTRY

    def test_label_present_registered(self):
        assert "label_present" in CHECK_REGISTRY

    def test_unknown_type_raises(self):
        with pytest.raises(ValueError, match="Unknown check type"):
            instantiate_checks([{"name": "bad", "type": "nonexistent"}])


# --- compute_verdict ---

class TestComputeVerdict:
    def test_all_pass(self):
        results = [
            CheckResult(name="a", passed=True, details="ok"),
            CheckResult(name="b", passed=True, details="ok"),
            CheckResult(name="c", passed=True, details="ok"),
        ]
        assert compute_verdict(results) == "pass"

    def test_one_fail(self):
        results = [
            CheckResult(name="a", passed=True, details="ok"),
            CheckResult(name="b", passed=False, details="missing"),
            CheckResult(name="c", passed=True, details="ok"),
        ]
        assert compute_verdict(results) == "fail"

    def test_all_fail(self):
        results = [
            CheckResult(name="a", passed=False, details="missing"),
            CheckResult(name="b", passed=False, details="missing"),
        ]
        assert compute_verdict(results) == "fail"

    def test_empty_results_pass(self):
        assert compute_verdict([]) == "pass"

    def test_infra_error_is_error_not_fail(self):
        results = [
            CheckResult(name="a", passed=True, details="ok"),
            CheckResult(
                name="has_child_epics", passed=False, details="not loaded",
                infra_error=True,
            ),
        ]
        assert compute_verdict(results) == "error"

    def test_not_applicable_does_not_fail(self):
        results = [
            CheckResult(name="a", passed=True, details="ok"),
            CheckResult(
                name="arch", passed=True, details="n/a",
                not_applicable=True,
            ),
        ]
        assert compute_verdict(results) == "pass"


class TestComputeFpdorScore:
    def test_na_counts_as_pass_toward_seven(self):
        results = [
            CheckResult(name=f"c{i}", passed=True, details="ok")
            for i in range(6)
        ] + [
            CheckResult(
                name="has_sign_off", passed=True, details="N/A",
                not_applicable=True,
            ),
        ]
        score = compute_fpdor_score(results)
        assert score["passed_count"] == 7
        assert score["total_count"] == FPDOR_TOTAL_COUNT
        assert score["na_count"] == 1
        assert score["fail_count"] == 0

    def test_failures_do_not_count_as_passed(self):
        results = [
            CheckResult(name=f"c{i}", passed=True, details="ok")
            for i in range(6)
        ] + [
            CheckResult(name="has_fix_version", passed=False, details="missing"),
        ]
        score = compute_fpdor_score(results)
        assert score["passed_count"] == 6
        assert score["fail_count"] == 1


# --- FieldPresentCheck ---

class TestRequiredFieldDependency:
    def _check(self):
        return instantiate_checks([{
            "name": "has_fix_version",
            "type": "field_present",
            "fields": ["fixVersions"],
            "requires_field": "customfield_10855",
        }])[0]

    def test_na_when_required_field_missing(self):
        result = self._check().evaluate({"fields": {}})
        assert result.passed
        assert result.not_applicable
        assert "requires Target Version" in result.details

    def test_fails_when_required_field_present_and_target_missing(self):
        result = self._check().evaluate({
            "fields": {"customfield_10855": [{"name": "3.7 GA RHOAI RELEASE"}]},
        })
        assert not result.passed
        assert not result.not_applicable
        assert "fixVersions" in result.details

    def test_passes_when_both_present(self):
        result = self._check().evaluate({
            "fields": {
                "customfield_10855": [{"name": "3.7 GA RHOAI RELEASE"}],
                "fixVersions": [{"name": "3.7 GA RHOAI RELEASE"}],
            },
        })
        assert result.passed
        assert not result.not_applicable




class TestFieldPresentCheck:
    def _make_config(self, fields, auto_fix=None):
        cfg = {"name": "has_rice", "type": "field_present", "fields": fields}
        if auto_fix:
            cfg["auto_fix"] = auto_fix
        return cfg

    def test_all_fields_present(self):
        checks = instantiate_checks([
            self._make_config(["customfield_10862", "customfield_10836"]),
        ])
        issue = {"fields": {
            "customfield_10862": 8,
            "customfield_10836": 5,
        }}
        result = checks[0].evaluate(issue)
        assert result.passed
        assert "2 fields present" in result.details

    def test_some_fields_missing(self):
        checks = instantiate_checks([
            self._make_config(
                ["customfield_10862", "customfield_10836"],
                auto_fix="rice_scorer",
            ),
        ])
        issue = {"fields": {"customfield_10862": 8}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "customfield_10836" in result.details
        assert result.auto_fixable
        assert result.auto_fix_action == "rice_scorer"

    def test_all_fields_missing(self):
        checks = instantiate_checks([
            self._make_config(["customfield_10862", "customfield_10836"]),
        ])
        issue = {"fields": {}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "customfield_10862" in result.details
        assert "customfield_10836" in result.details

    def test_null_field_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {"priority": None}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_empty_string_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {"priority": ""}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_empty_list_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["labels"]),
        ])
        issue = {"fields": {"labels": []}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_empty_dict_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {"priority": {}}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_user_picker_requires_account_id(self):
        """Assignee / Product Manager must have a non-empty accountId."""
        for field in ("assignee", "customfield_10469"):
            checks = instantiate_checks([self._make_config([field])])
            issue = {"fields": {field: {"displayName": "Someone"}}}
            result = checks[0].evaluate(issue)
            assert not result.passed, f"{field} without accountId should fail"

            issue = {"fields": {field: {
                "displayName": "Someone",
                "accountId": "",
            }}}
            result = checks[0].evaluate(issue)
            assert not result.passed, f"{field} with blank accountId should fail"

            issue = {"fields": {field: {
                "displayName": "Someone",
                "accountId": "abc123",
            }}}
            result = checks[0].evaluate(issue)
            assert result.passed, f"{field} with accountId should pass"

    def test_zero_is_present(self):
        """Zero is a valid value (e.g., a score of 0)."""
        checks = instantiate_checks([
            self._make_config(["customfield_10862"]),
        ])
        issue = {"fields": {"customfield_10862": 0}}
        result = checks[0].evaluate(issue)
        assert result.passed

    def test_no_auto_fix_by_default(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {}}
        result = checks[0].evaluate(issue)
        assert not result.auto_fixable
        assert result.auto_fix_action is None

    def test_undefined_priority_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {"priority": {"name": "Undefined", "id": "10005"}}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_valid_priority_passes(self):
        checks = instantiate_checks([
            self._make_config(["priority"]),
        ])
        issue = {"fields": {"priority": {"name": "Major", "id": "10002"}}}
        result = checks[0].evaluate(issue)
        assert result.passed

    def test_undefined_value_in_dropdown_counts_as_missing(self):
        checks = instantiate_checks([
            self._make_config(["customfield_10665"]),
        ])
        issue = {"fields": {"customfield_10665": {"value": "Undefined"}}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_rice_fields_all_present(self):
        """Full RICE check: all 4 custom fields populated."""
        rice_fields = [
            "customfield_10862", "customfield_10836",
            "customfield_10838", "customfield_10637",
        ]
        checks = instantiate_checks([
            self._make_config(rice_fields, auto_fix="rice_scorer"),
        ])
        issue = {"fields": {
            "customfield_10862": 8,
            "customfield_10836": 5,
            "customfield_10838": {"id": "16144"},
            "customfield_10637": 3,
        }}
        result = checks[0].evaluate(issue)
        assert result.passed

    def test_rice_fields_partial(self):
        """RICE check fails if any of the 4 fields is missing."""
        rice_fields = [
            "customfield_10862", "customfield_10836",
            "customfield_10838", "customfield_10637",
        ]
        checks = instantiate_checks([
            self._make_config(rice_fields, auto_fix="rice_scorer"),
        ])
        issue = {"fields": {
            "customfield_10862": 8,
            "customfield_10836": 5,
            # confidence and effort missing
        }}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert result.auto_fixable


# --- LabelPresentCheck ---

class TestLabelPresentCheck:
    def _make_config(self, labels):
        return {"name": "has_sign_off", "type": "label_present",
                "labels": labels}

    def test_label_present(self):
        checks = instantiate_checks([
            self._make_config(["strat-creator-human-sign-off"]),
        ])
        issue = {"fields": {
            "labels": ["strat-creator-human-sign-off", "other-label"],
        }}
        result = checks[0].evaluate(issue)
        assert result.passed

    def test_label_missing(self):
        checks = instantiate_checks([
            self._make_config(["strat-creator-human-sign-off"]),
        ])
        issue = {"fields": {"labels": ["other-label"]}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "strat-creator-human-sign-off" in result.details

    def test_no_labels_at_all(self):
        checks = instantiate_checks([
            self._make_config(["strat-creator-human-sign-off"]),
        ])
        issue = {"fields": {"labels": []}}
        result = checks[0].evaluate(issue)
        assert not result.passed

    def test_multiple_required_labels_all_present(self):
        checks = instantiate_checks([
            self._make_config(["label-a", "label-b"]),
        ])
        issue = {"fields": {"labels": ["label-a", "label-b", "label-c"]}}
        result = checks[0].evaluate(issue)
        assert result.passed

    def test_multiple_required_labels_one_missing(self):
        checks = instantiate_checks([
            self._make_config(["label-a", "label-b"]),
        ])
        issue = {"fields": {"labels": ["label-a"]}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "label-b" in result.details

    def test_ai_first_only_na_for_legacy_without_strat_creator(self):
        checks = instantiate_checks([{
            "name": "has_sign_off",
            "type": "label_present",
            "ai_first_only": True,
            "labels": ["strat-creator-human-sign-off"],
        }])
        issue = {"fields": {"labels": ["some-other-label"]}}
        result = checks[0].evaluate(issue)
        assert result.passed
        assert result.not_applicable is True
        assert "N/A" in result.details

    def test_ai_first_only_still_requires_label_for_ai_first(self):
        checks = instantiate_checks([{
            "name": "has_sign_off",
            "type": "label_present",
            "ai_first_only": True,
            "labels": ["strat-creator-human-sign-off"],
        }])
        issue = {"fields": {"labels": ["strat-creator-draft"]}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert not result.not_applicable
        assert "strat-creator-human-sign-off" in result.details

    def test_ai_first_only_passes_when_required_label_present(self):
        checks = instantiate_checks([{
            "name": "has_rubric_pass",
            "type": "label_present",
            "ai_first_only": True,
            "labels": ["strat-creator-rubric-pass"],
        }])
        issue = {"fields": {
            "labels": ["strat-creator-rubric-pass", "strat-creator-human-sign-off"],
        }}
        result = checks[0].evaluate(issue)
        assert result.passed
        assert not result.not_applicable


# --- New hard checks: components, release type, docs required, target version ---

class TestNewHardChecks:
    def test_components_present(self):
        checks = instantiate_checks([
            {"name": "has_components", "type": "field_present",
             "fields": ["components"]},
        ])
        issue = {"fields": {"components": [{"name": "Dashboard"}]}}
        assert checks[0].evaluate(issue).passed

    def test_components_empty_list_fails(self):
        checks = instantiate_checks([
            {"name": "has_components", "type": "field_present",
             "fields": ["components"]},
        ])
        issue = {"fields": {"components": []}}
        assert not checks[0].evaluate(issue).passed

    def test_release_type_present(self):
        checks = instantiate_checks([
            {"name": "has_release_type", "type": "field_present",
             "fields": ["customfield_10851"]},
        ])
        issue = {"fields": {"customfield_10851": {"value": "Tech Preview"}}}
        assert checks[0].evaluate(issue).passed

    def test_release_type_missing(self):
        checks = instantiate_checks([
            {"name": "has_release_type", "type": "field_present",
             "fields": ["customfield_10851"]},
        ])
        issue = {"fields": {}}
        assert not checks[0].evaluate(issue).passed

    def test_docs_impact_yes_with_documentation_component(self):
        checks = instantiate_checks([
            {"name": "has_docs_impact", "type": "docs_impact",
             "docs_required_field": "customfield_10665",
             "documentation_component": "Documentation"},
        ])
        issue = {"fields": {
            "customfield_10665": {"value": "Yes"},
            "components": [{"name": "Documentation"}, {"name": "Dashboard"}],
        }}
        assert checks[0].evaluate(issue).passed

    def test_docs_impact_yes_without_documentation_component_fails(self):
        checks = instantiate_checks([
            {"name": "has_docs_impact", "type": "docs_impact",
             "docs_required_field": "customfield_10665",
             "documentation_component": "Documentation"},
        ])
        issue = {"fields": {
            "customfield_10665": {"value": "Yes"},
            "components": [{"name": "Dashboard"}],
        }}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "Documentation" in result.details

    def test_docs_impact_no_passes_without_documentation_component(self):
        checks = instantiate_checks([
            {"name": "has_docs_impact", "type": "docs_impact",
             "docs_required_field": "customfield_10665",
             "documentation_component": "Documentation"},
        ])
        issue = {"fields": {
            "customfield_10665": {"value": "No"},
            "components": [{"name": "Dashboard"}],
        }}
        assert checks[0].evaluate(issue).passed

    def test_docs_impact_missing_field_fails(self):
        checks = instantiate_checks([
            {"name": "has_docs_impact", "type": "docs_impact",
             "docs_required_field": "customfield_10665",
             "documentation_component": "Documentation"},
        ])
        issue = {"fields": {"components": [{"name": "Documentation"}]}}
        assert not checks[0].evaluate(issue).passed

    def test_target_version_present(self):
        checks = instantiate_checks([
            {"name": "has_target_version", "type": "field_present",
             "fields": ["customfield_10855"]},
        ])
        issue = {"fields": {"customfield_10855": [{"name": "rhoai-3.5"}]}}
        assert checks[0].evaluate(issue).passed

    def test_target_version_empty_fails(self):
        checks = instantiate_checks([
            {"name": "has_target_version", "type": "field_present",
             "fields": ["customfield_10855"]},
        ])
        issue = {"fields": {"customfield_10855": []}}
        assert not checks[0].evaluate(issue).passed

    def test_child_epics_present_passes(self):
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics",
             "engineering_projects": ["RHOAIENG", "RHAIENG"]},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {},
            "_child_epics": [
                {"key": "RHOAIENG-1", "project": "RHOAIENG"},
                {"key": "RHAIENG-2", "project": "RHAIENG"},
            ],
        }
        result = checks[0].evaluate(issue)
        assert result.passed
        assert "2 child epic" in result.details
        assert "RHOAIENG-1" in result.details

    def test_child_epics_preview_truncates(self):
        from scripts.checks.hard_checks import preview_child_keys

        children = [{"key": f"RHOAIENG-{i}"} for i in range(1, 8)]
        preview = preview_child_keys(children)
        assert preview == (
            "RHOAIENG-1, RHOAIENG-2, RHOAIENG-3, RHOAIENG-4, RHOAIENG-5, "
            "… (+2 more)"
        )
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics"},
        ])
        result = checks[0].evaluate({
            "key": "RHAISTRAT-100",
            "fields": {},
            "_child_epics": children,
        })
        assert result.passed
        assert "7 child epic" in result.details
        assert "… (+2 more)" in result.details

    def test_child_epics_empty_fails(self):
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics",
             "engineering_projects": [
                 "RHOAIENG", "RHAIENG", "AIPCC", "INFERENG", "RHAI", "RHELAI",
             ]},
        ])
        issue = {"key": "RHAISTRAT-100", "fields": {}, "_child_epics": []}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "No child Epics found" in result.details
        assert "RHOAIENG" in result.details

    def test_rhai_child_epic_passes(self):
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics",
             "engineering_projects": ["RHAI"]},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {},
            "_child_epics": [{"key": "RHAI-1", "project": "RHAI"}],
        }
        assert checks[0].evaluate(issue).passed

    def test_rhelai_child_epic_passes(self):
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics",
             "engineering_projects": ["RHELAI"]},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {},
            "_child_epics": [{"key": "RHELAI-1", "project": "RHELAI"}],
        }
        assert checks[0].evaluate(issue).passed

    def test_child_epics_missing_enrichment_fails(self):
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics"},
        ])
        issue = {"key": "RHAISTRAT-100", "fields": {}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert result.infra_error is True
        assert "not loaded" in result.details
        assert "labels left unchanged" in result.details
        assert compute_verdict([result]) == "error"

    def test_child_epics_label_alone_does_not_pass(self):
        """epic-creator-auto-decomposed is not a substitute for real children."""
        checks = instantiate_checks([
            {"name": "has_child_epics", "type": "has_child_epics"},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {"labels": ["epic-creator-auto-decomposed"]},
            "_child_epics": [],
        }
        assert not checks[0].evaluate(issue).passed


class TestDescriptionCriterionCheck:
    def test_rubric_label_shortcut(self):
        checks = instantiate_checks([
            {"name": "has_requirements_clarity", "type": "description_criterion",
             "criterion": "requirements_clarity",
             "label_shortcuts": ["strat-creator-rubric-pass"]},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {"labels": ["strat-creator-rubric-pass"]},
        }
        result = checks[0].evaluate(issue)
        assert result.passed
        assert "shortcut" in result.details

    def test_human_sign_off_shortcut(self):
        checks = instantiate_checks([
            {"name": "has_risks_assumptions", "type": "description_criterion",
             "criterion": "risks_assumptions",
             "label_shortcuts": [
                 "strat-creator-rubric-pass",
                 "strat-creator-human-sign-off",
             ]},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {"labels": ["strat-creator-human-sign-off"]},
        }
        assert checks[0].evaluate(issue).passed

    def test_multi_eng_components_shortcut(self):
        checks = instantiate_checks([
            {"name": "has_cross_team_deps", "type": "description_criterion",
             "criterion": "cross_team_deps_language",
             "accept_multi_eng_components": True},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "components": [{"name": "Dashboard"}, {"name": "Serving"}],
            },
        }
        result = checks[0].evaluate(issue)
        assert result.passed
        assert "2 engineering" in result.details

    def test_single_eng_component_fails_cross_team_deps(self):
        """Blast-radius path: one eng component, no epic label, no deps language."""
        checks = instantiate_checks([
            {"name": "has_cross_team_deps", "type": "description_criterion",
             "criterion": "cross_team_deps_language",
             "accept_epic_creator_label": True,
             "accept_multi_eng_components": True},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "components": [{"name": "Dashboard"}],
                "description": "Plain feature narrative with no dependency language.",
            },
        }
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "found 1 eng component" in result.details

    def test_non_eng_components_do_not_count_toward_cross_team_shortcut(self):
        """UXD / Documentation / Docs must not inflate eng count for ≥2 shortcut."""
        checks = instantiate_checks([
            {"name": "has_cross_team_deps", "type": "description_criterion",
             "criterion": "cross_team_deps_language",
             "accept_epic_creator_label": True,
             "accept_multi_eng_components": True},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "components": [
                    {"name": "Dashboard"},
                    {"name": "UXD"},
                    {"name": "Documentation"},
                ],
                "description": "Plain feature narrative with no dependency language.",
            },
        }
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert "found 1 eng component" in result.details

    def test_epic_creator_shortcut(self):
        checks = instantiate_checks([
            {"name": "has_cross_team_deps", "type": "description_criterion",
             "criterion": "cross_team_deps_language",
             "accept_epic_creator_label": True},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": ["epic-creator-auto-decomposed"],
                "components": [{"name": "Dashboard"}],
            },
        }
        assert checks[0].evaluate(issue).passed

    def test_description_signals_pass_architecture_na(self):
        checks = instantiate_checks([
            {"name": "has_architectural_alignment",
             "type": "description_criterion",
             "criterion": "architectural_alignment"},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "description": (
                    "Plain narrative with no architecture section or "
                    "not-required phrase, long enough to count as content."
                ),
            },
        }
        result = checks[0].evaluate(issue)
        assert result.passed
        assert result.not_applicable is True

    def test_description_signals_fail_acceptance(self):
        checks = instantiate_checks([
            {"name": "has_acceptance_criteria", "type": "description_criterion",
             "criterion": "acceptance_criteria"},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "description": "This feature adds a new button to the toolbar",
            },
        }
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert not result.not_applicable
        assert not result.infra_error

    def test_description_signals_pass_acceptance(self):
        checks = instantiate_checks([
            {"name": "has_acceptance_criteria", "type": "description_criterion",
             "criterion": "acceptance_criteria"},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {
                "labels": [],
                "description": "AC: The feature must support dark mode",
            },
        }
        result = checks[0].evaluate(issue)
        assert result.passed
        assert "description" in result.details.lower()

    def test_empty_description_fails_hard_criteria(self):
        checks = instantiate_checks([
            {"name": "has_acceptance_criteria", "type": "description_criterion",
             "criterion": "acceptance_criteria"},
        ])
        issue = {"key": "RHAISTRAT-100", "fields": {"labels": []}}
        result = checks[0].evaluate(issue)
        assert not result.passed
        assert result.infra_error is False

    def test_uxd_component_shortcut(self):
        checks = instantiate_checks([
            {"name": "has_uxd_description", "type": "description_criterion",
             "criterion": "uxd_description",
             "accept_uxd_component": True},
        ])
        issue = {
            "key": "RHAISTRAT-100",
            "fields": {"labels": [], "components": [{"name": "UXD"}]},
        }
        assert checks[0].evaluate(issue).passed

    def test_legacy_feature_passes_via_description_without_strat_labels(self):
        """Legacy Features (no strat-creator-*) can pass via description signals."""
        rich = """
## Problem Statement
Operators need a clearer way to manage model endpoints at scale.

## Acceptance Criteria
- Users can list endpoints
- Users can filter by status

## Risks and Assumptions
- API may change upstream
- Team capacity is limited

## Technical Approach
Event-driven control plane with documented ADR-12 boundaries.

N/A – no UX for this API-only feature.

This feature depends on Serving API v2 and is cross-team with Model Mesh.
"""
        checks = instantiate_checks([
            {"name": "has_requirements_clarity", "type": "description_criterion",
             "criterion": "requirements_clarity"},
            {"name": "has_acceptance_criteria", "type": "description_criterion",
             "criterion": "acceptance_criteria"},
            {"name": "has_risks_assumptions", "type": "description_criterion",
             "criterion": "risks_assumptions"},
            {"name": "has_architectural_alignment",
             "type": "description_criterion",
             "criterion": "architectural_alignment"},
            {"name": "has_uxd_description", "type": "description_criterion",
             "criterion": "uxd_description",
             "accept_uxd_component": True},
            {"name": "has_cross_team_deps", "type": "description_criterion",
             "criterion": "cross_team_deps_language",
             "accept_epic_creator_label": True,
             "accept_multi_eng_components": True},
        ])
        issue = {
            "key": "RHAISTRAT-LEGACY",
            "fields": {
                "labels": [],
                "components": [{"name": "Dashboard"}],
                "description": rich,
            },
        }
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "pass"
        assert all(r.passed for r in results)


# --- instantiate_checks with the active seven-check config ---

ACTIVE_HARD_CHECKS = [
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
]

FULL_PASSING_ISSUE = {
    "key": "RHAISTRAT-100",
    "fields": {
        "customfield_10469": {
            "accountId": "pm-1", "displayName": "Pat Product"},
        "assignee": {
            "accountId": "eng-1", "displayName": "Dev Owner"},
        "labels": ["strat-creator-human-sign-off"],
        "components": [{"name": "Documentation"}],
        "customfield_10851": {"value": "Tech Preview"},
        "customfield_10665": {"value": "Yes"},
        "customfield_10855": [{"name": "3.7 EA1 RHOAI RELEASE"}],
        "fixVersions": [{"name": "3.7 EA1 RHOAI RELEASE"}],
    },
}

LEGACY_PASSING_ISSUE = {
    "key": "AIPCC-LEGACY",
    "fields": {
        **FULL_PASSING_ISSUE["fields"],
        "labels": ["strat-creator-human-sign-off"],
    },
}


class TestInstantiateChecks:
    def test_active_check_set_instantiates(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        assert [c.name for c in checks] == [
            "has_pm", "has_target_version", "has_release_type",
            "has_delivery_owner", "has_sign_off", "has_docs_impact",
            "has_fix_version",
        ]

    def test_full_pass_scenario(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        results = [c.evaluate(FULL_PASSING_ISSUE) for c in checks]
        assert len(results) == 7
        assert compute_verdict(results) == "pass"
        assert all(r.passed for r in results)

    def test_legacy_feature_sign_off_is_not_applicable(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {
            "key": "AIPCC-LEGACY",
            "fields": {
                **LEGACY_PASSING_ISSUE["fields"],
                "labels": [],
            },
        }
        results = [c.evaluate(issue) for c in checks]
        sign_off = [r for r in results if r.name == "has_sign_off"][0]
        assert sign_off.passed
        assert sign_off.not_applicable
        assert compute_verdict(results) == "pass"

    def test_ai_first_feature_requires_sign_off_label(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {
            "key": "RHAISTRAT-200",
            "fields": {
                **LEGACY_PASSING_ISSUE["fields"],
                "labels": ["strat-creator-draft"],
            },
        }
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"
        sign_off = [r for r in results if r.name == "has_sign_off"][0]
        assert not sign_off.passed
        assert not sign_off.not_applicable

    def test_missing_fix_version_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            k: v for k, v in FULL_PASSING_ISSUE["fields"].items()
            if k != "fixVersions"
        }}
        results = [c.evaluate(issue) for c in checks]
        fix = [r for r in results if r.name == "has_fix_version"][0]
        assert not fix.passed
        assert compute_verdict(results) == "fail"

    def test_target_version_does_not_satisfy_fix_version(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            **FULL_PASSING_ISSUE["fields"],
            "fixVersions": [],
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"
        fix = [r for r in results if r.name == "has_fix_version"][0]
        assert not fix.passed

    def test_missing_pm_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            k: v for k, v in FULL_PASSING_ISSUE["fields"].items()
            if k != "customfield_10469"
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"

    def test_missing_assignee_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            k: v for k, v in FULL_PASSING_ISSUE["fields"].items()
            if k != "assignee"
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"

    def test_missing_release_type_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            k: v for k, v in FULL_PASSING_ISSUE["fields"].items()
            if k != "customfield_10851"
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"

    def test_missing_docs_impact_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            k: v for k, v in FULL_PASSING_ISSUE["fields"].items()
            if k != "customfield_10665"
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"

    def test_docs_yes_requires_documentation_component(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            **FULL_PASSING_ISSUE["fields"],
            "components": [{"name": "Dashboard"}],
        }}
        results = [c.evaluate(issue) for c in checks]
        docs = [r for r in results if r.name == "has_docs_impact"][0]
        assert not docs.passed
        assert compute_verdict(results) == "fail"

    def test_missing_target_version_fails(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        issue = {**FULL_PASSING_ISSUE, "fields": {
            **FULL_PASSING_ISSUE["fields"],
            "customfield_10855": [],
        }}
        results = [c.evaluate(issue) for c in checks]
        assert compute_verdict(results) == "fail"

    def test_score_is_out_of_seven(self):
        checks = instantiate_checks(ACTIVE_HARD_CHECKS)
        results = [c.evaluate(FULL_PASSING_ISSUE) for c in checks]
        score = compute_fpdor_score(results)
        assert score["passed_count"] == 7
        assert score["total_count"] == 7
        assert score["na_count"] == 0
        assert score["fail_count"] == 0
