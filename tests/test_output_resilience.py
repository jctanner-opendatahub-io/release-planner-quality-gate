"""Output resilience: stdout failures must not abort the gate run.

Background: eight nightly QG1 batch runs (2026-11-20 → 2026-12-03,
CC-149) crashed in print_summary() with ``BlockingIOError: [Errno 11]
write could not complete without blocking`` — the job's stdout was left
non-blocking by an unidentified process earlier in the CI job (setter
unidentified, per CC-149), and the ~250 KB summary burst can outrun the
runner's log drain. The crash landed after evaluation but before
write_artifacts() and the Jira gate writes, so each failed night
silently lost the whole label sync.

These tests pin the guards: blocking stdio is restored at startup (and
main() actually invokes it), a summary-print failure no longer precedes
the artifact write and the gate label/comment writes, a *persistent*
stdout failure is neutralized for the rest of the run, and error-path
stderr diagnostics (including a broken stderr) cannot abort the Jira
write loop.
"""
import fcntl
import io
import os
from unittest.mock import patch

import scripts.quality_gate as qg


def _write_config(tmp_path):
    """Minimal pipeline-settings.yaml with no hard checks."""
    settings = {
        "jql": {
            "scopes": [
                {"project": "RHAISTRAT", "issuetypes": ["Feature"]},
            ],
            "excluded_statuses": ["Closed", "Resolved", "Cancelled"],
            "skip_labels": [],
            "target_versions": ["3.9 EA1 RHOAI RELEASE"],
        },
        "labels": {
            "gate_pass": "rp-qg1-pass",
            "gate_fail": "rp-qg1-fail",
            "auto_rice": "rp-qg1-auto-rice",
        },
        "checks": {
            "hard_checks": [
                {
                    "name": "has_pm",
                    "type": "field_present",
                    "fields": ["customfield_10469"],
                },
                {
                    "name": "has_target_version",
                    "type": "field_present",
                    "fields": ["customfield_10855"],
                },
                {
                    "name": "has_release_type",
                    "type": "field_present",
                    "fields": ["customfield_10851"],
                },
                {
                    "name": "has_delivery_owner",
                    "type": "field_present",
                    "fields": ["assignee"],
                },
                {
                    "name": "has_sign_off",
                    "type": "label_present",
                    "ai_first_only": True,
                    "labels": ["strat-creator-human-sign-off"],
                },
                {
                    "name": "has_docs_impact",
                    "type": "docs_impact",
                    "docs_required_field": "customfield_10665",
                    "documentation_component": "Documentation",
                },
                {
                    "name": "has_fix_version",
                    "type": "field_present",
                    "fields": ["fixVersions"],
                    "requires_field": "customfield_10855",
                },
            ]
        },
    }
    cfg = tmp_path / "pipeline-settings.yaml"
    cfg.write_text(
        __import__("yaml").safe_dump(settings), encoding="utf-8"
    )
    return str(cfg)


def _patched_main_mocks(issues):
    """Common main() harness: patched Jira I/O, discovery, artifacts."""
    return (
        patch.object(qg, "verify_credentials"),
        patch.object(qg, "discover_issues", return_value=issues),
        patch.object(qg, "enrich_issues_with_child_epics"),
        patch.object(
            qg,
            "write_artifacts",
            return_value="/tmp/artifacts/run-data.json",
        ),
        patch.object(qg, "write_issue_gate_result"),
    )


def _issues(n):
    return [
        {"key": f"RHAISTRAT-{i}", "fields": {"labels": []}}
        for i in range(1, n + 1)
    ]


class _BrokenStream:
    """Stream whose writes/flushes raise like a full O_NONBLOCK fd.

    ``broken``      — every write and flush raises (persistent failure).
    ``broken_flush`` — writes succeed (buffered), only flush raises
                       (deferred-failure mode: pins sys.stdout.flush()
                       inside the guarded block).
    """

    def __init__(self, real):
        self._real = real
        self.broken = False
        self.broken_flush = False

    def _raise(self):
        raise BlockingIOError(
            11, "write could not complete without blocking"
        )

    def write(self, s):
        if self.broken:
            self._raise()
        return self._real.write(s)

    def flush(self):
        if self.broken or self.broken_flush:
            self._raise()
        return self._real.flush()

    def fileno(self):
        return self._real.fileno()


class TestRestoreBlockingStdio:
    def test_clears_nonblocking_flag_on_both_streams(self, monkeypatch):
        # Two separate pipes: the helper must handle stdout and stderr
        # independently, not just whichever stream shares a fd.
        read_out, write_out = os.pipe()
        read_err, write_err = os.pipe()
        out_stream = os.fdopen(write_out, "w")
        err_stream = os.fdopen(write_err, "w")
        os.set_blocking(write_out, False)
        os.set_blocking(write_err, False)
        monkeypatch.setattr(qg.sys, "stdout", out_stream)
        monkeypatch.setattr(qg.sys, "stderr", err_stream)
        try:
            qg._restore_blocking_stdio()
            assert fcntl.fcntl(write_out, fcntl.F_GETFL) & os.O_NONBLOCK == 0
            assert fcntl.fcntl(write_err, fcntl.F_GETFL) & os.O_NONBLOCK == 0
        finally:
            os.close(read_out)
            os.close(read_err)
            out_stream.close()
            err_stream.close()

    def test_tolerates_replaced_streams(self, monkeypatch):
        # Streams without a real fileno (test capture, redirections) must
        # not crash startup.
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())
        monkeypatch.setattr(qg.sys, "stderr", io.StringIO())
        qg._restore_blocking_stdio()  # must not raise


class TestSummaryPrintDoesNotAbortRun:
    def test_writes_survive_summary_print_crash(
        self, monkeypatch, tmp_path, capsys
    ):
        """A BlockingIOError mid-summary must not kill artifacts or writes.

        Regression test for the CC-149 crash: print_summary() ran before
        write_artifacts() and the Jira write loop, so an EAGAIN on stdout
        lost the whole night's label sync.
        """
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())
        mocks = _patched_main_mocks(_issues(2))
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg,
            "print_summary",
            side_effect=BlockingIOError(
                11, "write could not complete without blocking"
            ),
        ), mocks[3] as mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])

        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 2
        err = capsys.readouterr().err
        assert "summary output failed" in err
        assert "BlockingIOError" in err  # exception named for diagnosis

    def test_artifacts_written_before_summary_print(
        self, monkeypatch, tmp_path
    ):
        """Ordering guard: run-data.json is on disk before the big print."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        order = []

        def fake_write_artifacts(_run_data):
            order.append("artifacts")
            return "/tmp/artifacts/run-data.json"

        def fake_print_summary(_results, _observed_keys=None):
            order.append("summary")

        with patch.object(qg, "verify_credentials"), patch.object(
            qg, "discover_issues", return_value=_issues(1)
        ), patch.object(qg, "enrich_issues_with_child_epics"), patch.object(
            qg, "write_artifacts", side_effect=fake_write_artifacts
        ), patch.object(
            qg, "print_summary", side_effect=fake_print_summary
        ), patch.object(qg, "write_issue_gate_result"):
            qg.main(["--config", cfg])

        assert order == ["artifacts", "summary"]

    def test_main_invokes_restore_blocking_stdio(
        self, monkeypatch, tmp_path
    ):
        """Wiring guard: deleting the call in main() must fail a test.

        The main() tests run under capsys, where the helper silently
        no-ops — without this test nothing pins that main() calls it at
        all.
        """
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        mocks = _patched_main_mocks(_issues(1))
        with patch.object(
            qg, "_restore_blocking_stdio"
        ) as mock_restore, mocks[0], mocks[1], mocks[2], mocks[3], mocks[4]:
            qg.main(["--config", cfg])
        assert mock_restore.called


class TestPersistentStreamFailure:
    """A stream that keeps failing after the guarded summary print.

    The guard must neutralize stdout (redirect) so later prints in the
    Jira write loop cannot re-raise — a re-raise inside the loop's
    per-issue except would mislabel successful writes as failures, and
    an unguarded stderr print there could abort the remaining issues.
    """

    def test_stdout_keeps_failing_through_write_loop(
        self, monkeypatch, tmp_path, capsys
    ):
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        flaky = _BrokenStream(io.StringIO())

        def break_and_raise(_results, _observed_keys=None):
            flaky.broken = True  # stdout stays broken from here on
            raise BlockingIOError(
                11, "write could not complete without blocking"
            )

        monkeypatch.setattr(qg.sys, "stdout", flaky)
        mocks = _patched_main_mocks(_issues(3))
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg, "print_summary", side_effect=break_and_raise
        ), mocks[3] as mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])  # must not raise

        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 3
        err = capsys.readouterr().err
        assert "summary output failed" in err
        # No successful write may be reported as a Jira failure.
        assert "Jira write failed" not in err

    def test_broken_stderr_does_not_abort_writes(
        self, monkeypatch, tmp_path
    ):
        """The recovery warning itself failing must not stop the writes."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        # Give main() a monkeypatch-managed stdout so the handler's
        # devnull redirect is undone at teardown (no fd leak under -s).
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())
        monkeypatch.setattr(
            qg.sys, "stderr", _BrokenStream(io.StringIO())
        )
        # Break stderr for good before main() starts.
        qg.sys.stderr.broken = True
        mocks = _patched_main_mocks(_issues(2))
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg,
            "print_summary",
            side_effect=BlockingIOError(
                11, "write could not complete without blocking"
            ),
        ), mocks[3] as mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])  # must not raise

        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 2


class TestDeferredAndShutdownFailures:
    """Failures that surface only at flush time, not at print time."""

    def test_flush_only_failure_is_caught_by_the_guard(
        self, monkeypatch, tmp_path, capsys
    ):
        """Writes succeed, the buffer fills, only the flush raises.

        Pins sys.stdout.flush() as the last statement inside the guarded
        block: deleting it leaves this failure to surface in the write
        loop or at shutdown instead.
        """
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        flaky = _BrokenStream(io.StringIO())
        flaky.broken_flush = True  # writes OK, flush raises
        monkeypatch.setattr(qg.sys, "stdout", flaky)

        mocks = _patched_main_mocks(_issues(2))
        with mocks[0], mocks[1], mocks[2], mocks[3] as \
                mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])  # real print_summary runs

        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 2
        err = capsys.readouterr().err
        assert "summary output failed" in err
        assert "Jira write failed" not in err

    def test_valueerror_from_summary_is_caught(
        self, monkeypatch, tmp_path, capsys
    ):
        """A ValueError from the summary path (closed stream mid-run,
        UnicodeEncodeError) is caught by the (OSError, ValueError) guard."""
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())

        mocks = _patched_main_mocks(_issues(2))
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg,
            "print_summary",
            side_effect=ValueError("I/O operation on closed file"),
        ), mocks[3] as mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])  # must not raise

        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 2
        err = capsys.readouterr().err
        assert "summary output failed" in err
        assert "ValueError" in err

    def test_devnull_open_failure_falls_back_to_null_sink(
        self, monkeypatch, tmp_path, capsys
    ):
        """If opening /dev/null fails, an in-process sink keeps the run alive."""
        import builtins

        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())

        real_open = builtins.open

        def no_devnull(file, *args, **kwargs):
            if os.devnull in str(file):
                raise OSError(24, "Too many open files")
            return real_open(file, *args, **kwargs)

        monkeypatch.setattr(builtins, "open", no_devnull)
        mocks = _patched_main_mocks(_issues(2))
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg,
            "print_summary",
            side_effect=BlockingIOError(
                11, "write could not complete without blocking"
            ),
        ), mocks[3] as mock_write_artifacts, mocks[4] as mock_write_gate:
            qg.main(["--config", cfg])  # must not raise

        # The fallback sink is in place and accepted further output.
        assert isinstance(qg.sys.stdout, qg._NullSink)
        assert mock_write_artifacts.called
        assert mock_write_gate.call_count == 2


class TestBrokenStderrInWriteLoop:
    """Error-path stderr diagnostics on a broken stderr.

    The loop's skip-write and Jira-write-failed diagnostics go through
    _eprint: on a broken stderr they must be swallowed (and the stream
    neutralized) rather than abort the remaining issues.
    """

    def test_skip_and_failure_diagnostics_do_not_abort_loop(
        self, monkeypatch, tmp_path
    ):
        monkeypatch.setenv("JIRA_SERVER", "https://jira.example")
        monkeypatch.setenv("JIRA_USER", "bot@example.com")
        monkeypatch.setenv("JIRA_TOKEN", "token-value")
        cfg = _write_config(tmp_path)
        monkeypatch.setattr(qg.sys, "stdout", io.StringIO())
        monkeypatch.setattr(
            qg.sys, "stderr", _BrokenStream(io.StringIO())
        )
        qg.sys.stderr.broken = True

        issues = _issues(3)
        written = []

        def fake_suppress(issue, _config):
            return issue["key"] == "RHAISTRAT-1"  # skip-write path

        def flaky_write(server, user, token, issue, results,
                        label_config, **kwargs):
            if issue["key"] == "RHAISTRAT-2":
                raise RuntimeError("jira 503")  # write-failed path
            written.append(issue["key"])
            return "written"

        mocks = _patched_main_mocks(issues)
        with mocks[0], mocks[1], mocks[2], patch.object(
            qg,
            "print_summary",
            side_effect=BlockingIOError(
                11, "write could not complete without blocking"
            ),
        ), patch.object(
            qg, "should_suppress_gate_write", side_effect=fake_suppress
        ), mocks[3], patch.object(
            qg, "write_issue_gate_result", side_effect=flaky_write
        ) as mock_write_gate:
            qg.main(["--config", cfg])  # must not raise

        # Issues 2 and 3 were attempted (issue 1 is suppressed before
        # the write call — that is the skip-write path working); the
        # broken stderr did not abort the loop at either diagnostic.
        # Issue 3's write genuinely completed after issue 2's simulated
        # Jira failure — the loop continues past a write failure.
        assert mock_write_gate.call_count == 2
        assert written == ["RHAISTRAT-3"]

        # stderr was neutralized by _eprint after its first failure.
        assert not isinstance(qg.sys.stderr, _BrokenStream)
