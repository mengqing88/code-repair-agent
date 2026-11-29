"""V03: test discovery and real execution evidence, with an explicit evidence gate."""
import subprocess

import pytest

from code_repair.native_regression import junit_evidence
from code_repair.repair_tools import attach_test_evidence, run_tests


NORMAL = ('<testsuites><testsuite tests="1" failures="0" errors="0" skipped="0">'
          '<testcase classname="test_normal" name="test_ok"/></testsuite></testsuites>')
ZERO = '<testsuites><testsuite tests="0"/></testsuites>'
SKIPPED = ('<testsuite tests="1"><testcase classname="test_normal" name="test_ok">'
           '<skipped/></testcase></testsuite>')
BASELINE_FAILURE = ('<testsuite tests="1"><testcase classname="test_normal" name="test_ok">'
                    '<failure message="AssertionError">expected 2</failure></testcase></testsuite>')
ERROR = ('<testsuite tests="1"><testcase classname="test_normal" name="test_ok">'
         '<error message="runtime broken"/></testcase></testsuite>')
NO_IDENTITY = '<testsuite tests="1"><testcase/></testsuite>'


def _report(tmp_path, xml):
    path = tmp_path / "report.xml"
    path.write_text(xml, encoding="utf-8")
    return path


def test_normal_execution_and_baseline_failure_have_complete_evidence(tmp_path):
    for xml in (NORMAL, BASELINE_FAILURE):
        evidence = junit_evidence(_report(tmp_path, xml), ("test_normal.py",))
        assert evidence["evidence_complete"] is True
        assert evidence["report_present"] is True
        assert evidence["discovered"] == 1
        assert evidence["executed_case_ids"] == ["test_normal#test_ok"]
        assert evidence["gaps"] == []


@pytest.mark.parametrize("xml,expected_gap", [
    (ZERO, "no_tests_discovered"),
    (SKIPPED, "unexpected_skips"),
    (ERROR, "execution_errors_present"),
    (NO_IDENTITY, "testcase_identity_missing"),
])
def test_incomplete_results_are_classified(tmp_path, xml, expected_gap):
    evidence = junit_evidence(_report(tmp_path, xml), ("test_normal.py",))
    assert evidence["evidence_complete"] is False
    assert expected_gap in evidence["gaps"]


def test_missing_report_and_untargeted_case_are_gaps(tmp_path):
    missing = junit_evidence(tmp_path / "absent.xml", ("test_normal.py",))
    assert missing["report_present"] is False
    assert missing["gaps"] == ["junit_report_unreadable"]

    unrelated = junit_evidence(_report(tmp_path, NORMAL), ("test_other.py",))
    assert unrelated["evidence_complete"] is False
    assert "frozen_target_not_executed:test_other" in unrelated["gaps"]


def test_discovery_count_mismatch_is_reported(tmp_path):
    evidence = junit_evidence(_report(tmp_path, '<testsuite tests="3"><testcase classname="a" name="b"/></testsuite>'), ())
    assert "discovered_count_mismatch" in evidence["gaps"]


def test_attach_evidence_blocks_auto_release_when_incomplete(tmp_path):
    complete = attach_test_evidence({"passed": True}, _report(tmp_path, NORMAL), ("test_normal.py",))
    assert complete["passed"] is True
    assert complete["test_evidence"]["evidence_complete"] is True

    blocked = attach_test_evidence({"passed": True}, _report(tmp_path, ZERO), ("test_normal.py",))
    assert blocked["passed"] is False
    assert blocked["raw_passed"] is True
    assert "no_tests_discovered" in blocked["evidence_gap"]


def test_run_tests_attaches_evidence_only_when_requested(tmp_path, monkeypatch):
    (tmp_path / "test_normal.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(
        "code_repair.repair_tools.run_execution",
        lambda command, **kwargs: subprocess.CompletedProcess(command, 0),
    )
    kwargs = {"workspace_root": tmp_path, "test_targets": ("test_normal.py",),
              "execution_backend": "host"}

    plain = run_tests(**kwargs)
    assert "test_evidence" not in plain
    assert plain["passed"] is True

    _report(tmp_path, NORMAL)
    with_report = run_tests(**kwargs, evidence_report="report.xml")
    assert with_report["passed"] is True
    assert with_report["test_evidence"]["discovered"] == 1

    _report(tmp_path, ZERO)
    blocked = run_tests(**kwargs, evidence_report="report.xml")
    assert blocked["passed"] is False
    assert blocked["raw_passed"] is True
    assert "no_tests_discovered" in blocked["evidence_gap"]
