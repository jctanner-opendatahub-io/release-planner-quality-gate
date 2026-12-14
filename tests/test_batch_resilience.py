"""Tests for batch write resilience (edit-denied fallback + per-issue isolation)."""
import urllib.error

import pytest

from scripts.checks import CheckResult
from scripts import quality_gate
from scripts.quality_gate import (
    post_gate_comment,
    write_issue_gate_result,
    _find_gate_comment,
    GATE_COMMENT_MARKER,
)


LABEL_CONFIG = {
    "gate_pass": "rp-qg1-pass",
    "gate_fail": "rp-qg1-fail",
}


def _http_error(code, body="permission denied"):
    return urllib.error.HTTPError(
        url="https://example.test/rest/api/3/issue/X/comment/1",
        code=code,
        msg="error",
        hdrs=None,
        fp=None,
    )


class TestPostGateCommentFallback:
    def test_update_success_no_add(self, monkeypatch):
        calls = {"update": 0, "add": 0}

        def fake_update(*_a, **_k):
            calls["update"] += 1

        def fake_add(*_a, **_k):
            calls["add"] += 1

        monkeypatch.setattr(
            "scripts.quality_gate._update_comment", fake_update)
        monkeypatch.setattr("scripts.quality_gate.add_comment", fake_add)
        monkeypatch.setattr(
            "scripts.quality_gate.markdown_to_adf", lambda md: {"md": md})

        post_gate_comment("s", "u", "t", "RHAISTRAT-1", "body", existing_id="99")
        assert calls == {"update": 1, "add": 0}

    @pytest.mark.parametrize("code", [400, 403])
    def test_edit_denied_falls_back_to_add(self, monkeypatch, code):
        calls = {"update": 0, "add": 0}

        def fake_update(*_a, **_k):
            calls["update"] += 1
            raise _http_error(code)

        def fake_add(*_a, **_k):
            calls["add"] += 1

        monkeypatch.setattr(
            "scripts.quality_gate._update_comment", fake_update)
        monkeypatch.setattr("scripts.quality_gate.add_comment", fake_add)
        monkeypatch.setattr(
            "scripts.quality_gate.markdown_to_adf", lambda md: {"md": md})

        post_gate_comment("s", "u", "t", "RHAISTRAT-1", "body", existing_id="99")
        assert calls == {"update": 1, "add": 1}

    def test_other_http_errors_propagate(self, monkeypatch):
        monkeypatch.setattr(
            "scripts.quality_gate._update_comment",
            lambda *_a, **_k: (_ for _ in ()).throw(_http_error(500)),
        )
        monkeypatch.setattr(
            "scripts.quality_gate.markdown_to_adf", lambda md: {"md": md})

        with pytest.raises(urllib.error.HTTPError) as exc:
            post_gate_comment(
                "s", "u", "t", "RHAISTRAT-1", "body", existing_id="99")
        assert exc.value.code == 500


class TestWriteIssueGateResult:
    def test_skipped_when_unchanged(self, monkeypatch):
        results = [CheckResult("has_rice", False, "Missing fields: x")]
        issue = {
            "key": "RHAISTRAT-1",
            "fields": {"labels": ["rp-qg1-fail"]},
        }

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            "scripts.quality_gate.compute_verdict", lambda _r: "fail")
        monkeypatch.setattr(
            "scripts.quality_gate.compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234",
        )
        monkeypatch.setattr(
            "scripts.quality_gate._find_gate_comment",
            lambda *_a, **k: ("1", "QG1-FP: abcd1234abcd1234"),
        )
        monkeypatch.setattr(
            "scripts.quality_gate.should_skip_jira_write",
            lambda *_a, **_k: True,
        )

        assert write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG) == "skipped"


    def test_error_verdict_skips_without_label_or_comment(self, monkeypatch):
        results = [
            CheckResult(
                "has_child_epics", False, "lookup failed", infra_error=True),
        ]
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": ["rp-qg1-pass"]}}
        calls = {"label": 0, "comment": 0}

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments",
            lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("should not fetch comments on error")),
        )

        def boom_label(*_a, **_k):
            calls["label"] += 1

        def boom_comment(*_a, **_k):
            calls["comment"] += 1

        monkeypatch.setattr(
            "scripts.quality_gate.apply_verdict_label", boom_label)
        monkeypatch.setattr(
            "scripts.quality_gate.post_gate_comment", boom_comment)

        assert write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG) == "skipped"
        assert calls == {"label": 0, "comment": 0}

    def test_written_applies_label_and_comment(self, monkeypatch):
        calls = []
        results = [CheckResult("has_rice", True, "ok")]
        issue = {
            "key": "RHAISTRAT-1",
            "fields": {"labels": []},
        }

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            "scripts.quality_gate.compute_verdict", lambda _r: "pass")
        monkeypatch.setattr(
            "scripts.quality_gate.compute_result_fingerprint",
            lambda *_a, **_k: "ffff0000ffff0000",
        )
        monkeypatch.setattr(
            "scripts.quality_gate._find_gate_comment",
            lambda *_a, **k: (None, None),
        )
        monkeypatch.setattr(
            "scripts.quality_gate.should_skip_jira_write",
            lambda *_a, **_k: False,
        )
        monkeypatch.setattr(
            "scripts.quality_gate.apply_verdict_label",
            lambda *a, **k: calls.append(("label", a[3])),
        )
        monkeypatch.setattr(
            "scripts.quality_gate.build_gate_comment",
            lambda *_a, **_k: "comment body",
        )
        monkeypatch.setattr(
            "scripts.quality_gate.post_gate_comment",
            lambda *a, **k: calls.append(("comment", a[3], k.get("existing_id"))),
        )

        assert write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG) == "written"
        assert calls == [
            ("label", "RHAISTRAT-1"),
            ("comment", "RHAISTRAT-1", None),
        ]

    def test_updates_only_own_comment_id(self, monkeypatch):
        """Human-authored marker comments must not be passed as existing_id."""
        posted = {}
        results = [CheckResult("has_rice", True, "ok")]
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [{"id": "x"}])
        monkeypatch.setattr(
            "scripts.quality_gate.compute_verdict", lambda _r: "pass")
        monkeypatch.setattr(
            "scripts.quality_gate.compute_result_fingerprint",
            lambda *_a, **_k: "cafe0000cafe0000",
        )
        monkeypatch.setattr(
            "scripts.quality_gate._find_gate_comment",
            lambda *_a, **k: (None, None),
        )
        monkeypatch.setattr(
            "scripts.quality_gate.should_skip_jira_write",
            lambda *_a, **_k: False,
        )
        monkeypatch.setattr(
            "scripts.quality_gate.apply_verdict_label", lambda *_a, **_k: None)
        monkeypatch.setattr(
            "scripts.quality_gate.build_gate_comment",
            lambda *_a, **_k: "new body",
        )
        monkeypatch.setattr(
            "scripts.quality_gate.post_gate_comment",
            lambda *a, **k: posted.update(
                {"key": a[3], "existing_id": k.get("existing_id")}),
        )

        assert write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG) == "written"
        assert posted == {"key": "RHAISTRAT-1", "existing_id": None}

    def test_human_fingerprint_does_not_skip(self, monkeypatch):
        """Skip only when a bot-authored comment carries the matching FP."""
        calls = {"find": 0, "get_comments": 0}
        results = [CheckResult("has_rice", False, "Missing fields: x")]
        issue = {
            "key": "RHAISTRAT-499",
            "fields": {"labels": ["rp-qg1-fail"]},
        }
        human_comments = [{"id": "17758731"}]

        def fake_get_comments(*_a, **_k):
            calls["get_comments"] += 1
            return human_comments

        def fake_find(*_a, **k):
            calls["find"] += 1
            assert k.get("comments") is human_comments
            assert k.get("owned_by_self") is True
            return None, None  # no bot-authored gate comment

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", fake_get_comments)
        monkeypatch.setattr(
            "scripts.quality_gate.compute_verdict", lambda _r: "fail")
        monkeypatch.setattr(
            "scripts.quality_gate.compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234",
        )
        monkeypatch.setattr(
            "scripts.quality_gate._find_gate_comment", fake_find)
        monkeypatch.setattr(
            "scripts.quality_gate.apply_verdict_label", lambda *_a, **_k: None)
        monkeypatch.setattr(
            "scripts.quality_gate.build_gate_comment",
            lambda *_a, **_k: "body",
        )
        monkeypatch.setattr(
            "scripts.quality_gate.post_gate_comment", lambda *_a, **_k: None)

        assert write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG) == "written"
        assert calls == {"find": 1, "get_comments": 1}


class TestFindGateCommentOwnership:
    def test_skips_other_authors_when_owned_by_self(self, monkeypatch):
        monkeypatch.setattr(quality_gate, "_current_account_id", "bot-account")

        comments = [
            {
                "id": "111",
                "author": {"accountId": "human-account",
                           "emailAddress": "human@redhat.com"},
                "body": GATE_COMMENT_MARKER + "\nold",
            },
            {
                "id": "222",
                "author": {"accountId": "bot-account",
                           "emailAddress": "bot@redhat.com"},
                "body": GATE_COMMENT_MARKER + "\nbot",
            },
        ]
        monkeypatch.setattr(
            "scripts.jira_utils.get_comments",
            lambda *_a, **_k: comments,
        )
        monkeypatch.setattr(
            "scripts.jira_utils.adf_to_markdown",
            lambda body: body if isinstance(body, str) else "",
        )

        own_id, own_text = _find_gate_comment(
            "s", "bot@redhat.com", "t", "RHAISTRAT-1",
            owned_by_self=True, comments=comments)
        any_id, _ = _find_gate_comment(
            "s", "bot@redhat.com", "t", "RHAISTRAT-1",
            owned_by_self=False, comments=comments)

        assert own_id == "222"
        assert "bot" in own_text
        assert any_id == "222"

    def test_no_owned_comment_when_only_human_authored(self, monkeypatch):
        monkeypatch.setattr(quality_gate, "_current_account_id", "bot-account")
        comments = [
            {
                "id": "17758731",
                "author": {"accountId": "human-account",
                           "emailAddress": "emarion@redhat.com"},
                "body": GATE_COMMENT_MARKER + "\nfail",
            },
        ]
        monkeypatch.setattr(
            "scripts.jira_utils.adf_to_markdown",
            lambda body: body if isinstance(body, str) else "",
        )

        own_id, own_text = _find_gate_comment(
            "s", "bot@redhat.com", "t", "RHAISTRAT-499",
            owned_by_self=True, comments=comments)
        assert own_id is None and own_text is None


class TestObservationOnly:
    """Features with no Target Version get a comment but no readiness label."""

    def _config(self):
        return {"jql": {"observation_only_when_no_target_version": True}}

    def test_helper_true_for_blank_target_version(self):
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}
        assert quality_gate.is_observation_only(issue, self._config())

    def test_helper_false_when_target_version_set(self):
        issue = {
            "key": "RHAISTRAT-1",
            "fields": {
                "labels": [],
                "customfield_10855": [{"name": "3.7 GA RHOAI RELEASE"}],
            },
        }
        assert not quality_gate.is_observation_only(issue, self._config())

    def test_helper_false_when_policy_disabled(self):
        issue = {"key": "RHAISTRAT-1", "fields": {}}
        assert not quality_gate.is_observation_only(issue, {"jql": {}})

    def test_writes_comment_without_label(self, monkeypatch):
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}
        results = [CheckResult(
            "has_target_version", False,
            "Missing fields: customfield_10855")]
        posted = {}

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            quality_gate, "compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234")

        def boom_label(*_a, **_k):
            raise AssertionError("observation-only must not write labels")

        def capture_comment(_s, _u, _t, _k, body, existing_id=None):
            posted["body"] = body

        monkeypatch.setattr(quality_gate, "apply_verdict_label", boom_label)
        monkeypatch.setattr(quality_gate, "post_gate_comment", capture_comment)

        outcome = write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG, observed_only=True)

        assert outcome == "written"
        assert "observation only" in posted["body"]
        assert "Label applied: none" in posted["body"]

    def test_skips_when_fingerprint_unchanged(self, monkeypatch):
        issue = {"key": "RHAISTRAT-1", "fields": {"labels": []}}
        results = [CheckResult(
            "has_target_version", False,
            "Missing fields: customfield_10855")]
        calls = {"comment": 0}

        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            quality_gate, "compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234")
        monkeypatch.setattr(
            quality_gate, "_find_gate_comment",
            lambda *_a, **k: ("1", "QG1-FP: abcd1234abcd1234"))

        def count_comment(*_a, **_k):
            calls["comment"] += 1

        monkeypatch.setattr(quality_gate, "post_gate_comment", count_comment)

        outcome = write_issue_gate_result(
            "s", "u", "t", issue, results, LABEL_CONFIG, observed_only=True)

        assert outcome == "skipped"
        assert calls["comment"] == 0

    def test_observation_flag_changes_comment_label_line(self):
        issue = {"key": "RHAISTRAT-1", "fields": {}}
        results = [CheckResult(
            "has_target_version", False,
            "Missing fields: customfield_10855")]
        body = quality_gate.build_gate_comment(
            issue, results, "fail", LABEL_CONFIG, observed_only=True)
        assert "observation only" in body
        assert "rp-qg1-fail" not in body


class TestObservationOnlyLabelCleanup:
    """A stale pass/fail label contradicts an observation-only comment."""

    def _issue(self, labels):
        return {"key": "RHAISTRAT-1", "fields": {"labels": labels}}

    def _results(self):
        return [CheckResult(
            "has_target_version", False, "Missing fields: Target Version")]

    def test_removes_stale_gate_labels(self, monkeypatch):
        removed = []
        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            quality_gate, "compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234")
        monkeypatch.setattr(
            quality_gate, "remove_labels",
            lambda _s, _u, _t, _k, labels: removed.extend(labels))
        monkeypatch.setattr(
            quality_gate, "post_gate_comment", lambda *_a, **_k: None)

        outcome = write_issue_gate_result(
            "s", "u", "t", self._issue(["rp-qg1-fail", "other"]),
            self._results(), LABEL_CONFIG, observed_only=True)

        assert outcome == "written"
        assert removed == ["rp-qg1-fail"]

    def test_matching_fingerprint_with_stale_label_still_cleans_up(
            self, monkeypatch):
        removed = []
        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            quality_gate, "compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234")
        monkeypatch.setattr(
            quality_gate, "_find_gate_comment",
            lambda *_a, **k: ("1", "QG1-FP: abcd1234abcd1234"))
        monkeypatch.setattr(
            quality_gate, "remove_labels",
            lambda _s, _u, _t, _k, labels: removed.extend(labels))
        posted = {"n": 0}
        monkeypatch.setattr(
            quality_gate, "post_gate_comment",
            lambda *_a, **_k: posted.__setitem__("n", posted["n"] + 1))

        outcome = write_issue_gate_result(
            "s", "u", "t", self._issue(["rp-qg1-pass"]),
            self._results(), LABEL_CONFIG, observed_only=True)

        assert outcome == "written"
        assert removed == ["rp-qg1-pass"]
        assert posted["n"] == 1

    def test_matching_fingerprint_and_no_gate_label_skips(self, monkeypatch):
        monkeypatch.setattr(
            "scripts.jira_utils.get_comments", lambda *_a, **_k: [])
        monkeypatch.setattr(
            quality_gate, "compute_result_fingerprint",
            lambda *_a, **_k: "abcd1234abcd1234")
        monkeypatch.setattr(
            quality_gate, "_find_gate_comment",
            lambda *_a, **k: ("1", "QG1-FP: abcd1234abcd1234"))
        monkeypatch.setattr(
            quality_gate, "remove_labels",
            lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("no label to remove")))
        monkeypatch.setattr(
            quality_gate, "post_gate_comment",
            lambda *_a, **_k: (_ for _ in ()).throw(
                AssertionError("nothing changed")))

        outcome = write_issue_gate_result(
            "s", "u", "t", self._issue(["other"]),
            self._results(), LABEL_CONFIG, observed_only=True)

        assert outcome == "skipped"
