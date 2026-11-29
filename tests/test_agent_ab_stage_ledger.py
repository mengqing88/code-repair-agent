"""Stage-ledger aggregation: fixed full-success and per-stage-failure samples."""
import json
import sys

from evaluation import agent_ab_analysis as analysis
from code_repair.repair_state import STAGE_ORDER


def _result(case_id, state, *, tokens=100, usage=True, candidate="sha256-candidate"):
    return {
        "case_id": case_id,
        "state": state,
        "model_tokens": tokens,
        "usage_complete": usage,
        "candidate_sha256": candidate,
        "container_cleanup": True,
        "workspace_cleanup": True,
    }


def _event(operation, event="started", **extra):
    return {"operation": operation, "event": event, **extra}


def _success_state():
    return {
        "status": "succeeded",
        "review_decision": "accepted",
        "patch_hash": "sha256-patch",
        "reproduction": {"status": "已复现，与报告一致",
                         "regression": {"baseline": {"valid": True}}},
        "validation": {"passed": True},
        "adversarial_review": {"approved": True},
    }


def test_full_success_sample_marks_every_stage_passed():
    schedule = [["case-1", "baseline"]]
    result = _result("case-1", _success_state())
    cases = [("baseline", "case-1", result, [_event("propose_patch")], "succeeded")]

    ledger = analysis.build_stage_ledger(schedule, cases)

    assert ledger["ledger_version"] == analysis.LEDGER_VERSION
    assert len(STAGE_ORDER) == 8
    case = ledger["cases"][0]
    assert [case["stages"][name]["outcome"] for name in STAGE_ORDER] == ["passed"] * 8
    assert all(case["stages"][name]["usage_complete"] is True for name in STAGE_ORDER)
    assert all(case["stages"][name]["failure_attribution"] is None for name in STAGE_ORDER)
    assert ledger["stages"]["full_regression"] == {
        "passed": 1, "failed": 0, "unknown": 0, "not_run": 0, "denominator": 1}
    assert ledger["candidate_pass_rate"] == {"passed": 1, "tested": 1, "scheduled_slots": 1,
                                             "not_tested": 0}
    assert ledger["usage_completeness"] == {"complete": 1, "unknown_or_incomplete": 0,
                                            "denominator": 1}
    assert ledger["failure_attributions"] == {}


def test_per_stage_failure_sample_keeps_every_slot_in_denominator():
    schedule = [["case-a", "baseline"], ["case-b", "baseline"], ["case-c", "baseline"],
                ["case-d", "baseline"], ["case-e", "rag"]]
    worker_failed = _result("case-a", {"status": "failed", "last_error": "worker_did_not_finish"},
                            tokens=None, usage=False, candidate=None)
    no_candidate = _result("case-b", {"status": "needs_input"}, candidate=None)
    review_rejected = _result("case-c", {**_success_state(), "adversarial_review": {"approved": False}})
    human_rejected = _result("case-d", {**_success_state(), "review_decision": "rejected"})
    cases = [
        ("baseline", "case-a", worker_failed, [_event("model.generate")], "worker_did_not_finish"),
        ("baseline", "case-b", no_candidate, [_event("propose_patch")], "awaiting_clarification_or_evidence"),
        ("baseline", "case-c", review_rejected, [_event("propose_patch")], "review_rejected"),
        ("baseline", "case-d", human_rejected, [_event("propose_patch")], "human_rejected"),
    ]

    ledger = analysis.build_stage_ledger(schedule, cases)

    assert ledger["denominator"] == {"scheduled_slots": 5, "slots_with_result": 4,
                                     "missing_results": 1}
    assert ledger["stages"]["environment"]["failed"] == 1
    assert ledger["stages"]["generation"]["failed"] == 1
    assert ledger["stages"]["review"]["failed"] == 1
    assert ledger["stages"]["human_decision"]["failed"] == 1
    assert all(summary["denominator"] == 5 for summary in ledger["stages"].values())
    assert ledger["failure_attributions"]["human_rejected"] >= 1
    assert ledger["failure_attributions"]["no_result_record"] == 8
    missing = next(case for case in ledger["cases"] if case["missing_result"])
    assert list(missing["stages"]) == list(STAGE_ORDER)
    assert all(stage["outcome"] == "not_run" for stage in missing["stages"].values())
    assert all(stage["usage_complete"] is None for stage in missing["stages"].values())


def test_no_candidate_timeout_and_untested_slots_stay_in_denominator():
    schedule = [["case-1", "baseline"], ["case-1", "rag"], ["case-2", "baseline"], ["case-2", "rag"]]
    timed_out = _result("case-1", {"status": "failed", "error_info": {"code": "upstream_timeout"}},
                        tokens=None, usage=False, candidate=None)
    needs_input = _result("case-2", {"status": "needs_input"}, usage=False, candidate=None)
    cases = [
        ("baseline", "case-1", timed_out, [_event("model.generate")], "upstream_timeout"),
        ("baseline", "case-2", needs_input, [_event("model.generate")], "awaiting_clarification_or_evidence"),
    ]

    ledger = analysis.build_stage_ledger(schedule, cases)

    assert ledger["denominator"]["scheduled_slots"] == 4
    assert ledger["denominator"]["missing_results"] == 2
    assert ledger["stages"]["full_regression"]["not_run"] == 4
    assert ledger["stages"]["generation"]["failed"] == 0
    assert ledger["stages"]["generation"]["not_run"] == 4
    assert ledger["candidate_pass_rate"] == {"passed": 0, "tested": 0, "scheduled_slots": 4,
                                             "not_tested": 4}
    assert ledger["usage_completeness"] == {"complete": 0, "unknown_or_incomplete": 4,
                                            "denominator": 4}


def _write_slot(output, arm, case_id, result, events):
    directory = output / arm / case_id
    directory.mkdir(parents=True)
    (directory / "result.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    (directory / "trace.jsonl").write_text(
        "\n".join(json.dumps(event, ensure_ascii=False) for event in events) + "\n", encoding="utf-8")


def test_analyze_writes_ledger_separately_without_changing_analysis_json(tmp_path, monkeypatch):
    schedule = [["case-1", "baseline"], ["case-1", "rag"]]
    (tmp_path / "experiment.json").write_text(json.dumps({"schedule": schedule}), encoding="utf-8")
    _write_slot(tmp_path, "baseline", "case-1", _result("case-1", _success_state()),
                [_event("propose_patch")])
    monkeypatch.setattr(sys, "argv", ["agent_ab_analysis", "--output", str(tmp_path)])

    analysis.main()

    report = json.loads((tmp_path / "analysis.json").read_text(encoding="utf-8"))
    ledger = json.loads((tmp_path / "stage-ledger.json").read_text(encoding="utf-8"))
    assert "stage_ledger" not in report
    assert report["complete"] is False
    assert len(report["cases"]) == 1
    assert ledger["ledger_version"] == analysis.LEDGER_VERSION
    assert ledger["denominator"] == {"scheduled_slots": 2, "slots_with_result": 1,
                                     "missing_results": 1}
    assert ledger["cases"][0]["stages"]["full_regression"]["outcome"] == "passed"


def test_usage_complete_of_rejects_missing_and_non_boolean_values():
    assert analysis.usage_complete_of({"usage_complete": True}) is True
    assert analysis.usage_complete_of({"usage_complete": False}) is False
    assert analysis.usage_complete_of({"state": {"accounting": {"usage_complete": True}}}) is True
    assert analysis.usage_complete_of({"usage_complete": None}) is None
    assert analysis.usage_complete_of({}) is None
    assert analysis.usage_complete_of({"usage_complete": "true"}) is None
