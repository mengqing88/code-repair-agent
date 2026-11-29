"""Explain real paired outcomes from persisted evidence, without calling services."""
import argparse
import ast
from collections import Counter
import json
from pathlib import Path

from code_repair.repair_state import STAGE_ORDER


LEDGER_VERSION = "stage-ledger-1"
LEDGER_DEFINITION = {
    "unit": "one scheduled (case_id, arm) slot",
    "outcomes": ["passed", "failed", "unknown", "not_run"],
    "denominator_rule": "every scheduled slot stays in the denominator; a missing result is not_run",
    "candidate_pass_rate": ("passed = full_regression outcome passed; tested = slots where "
                            "full_regression is not not_run; scheduled_slots is the total denominator"),
    "evidence": "structured references only, never source, log or patch text",
}


def reproduction_comparison(events):
    for event in reversed(events):
        if event["operation"] != "model.generate" or event["event"] != "succeeded":
            continue
        try:
            value = json.loads(event.get("result", {}).get("text", ""))
        except (TypeError, ValueError):
            continue
        if isinstance(value, dict) and "comparison" in value:
            return value
    return {}


def classify(result, events):
    state = result["state"]
    reproduction = state.get("reproduction") or {}
    comparison = reproduction_comparison(events)
    execution = reproduction.get("execution") or {}
    output = str(execution.get("stdout", "")) + str(execution.get("stderr", ""))
    quote = comparison.get("evidence")
    if (reproduction.get("status") == "需要用户确认" and comparison.get("comparison") == "matched"
            and not comparison.get("question") and isinstance(quote, str) and quote.strip() and quote not in output):
        return "reproduction_exact_quote_rejected"
    if state.get("error_info"):
        return state["error_info"]["code"]
    if reproduction.get("error_info"):
        return "reproduction." + reproduction["error_info"]["code"]
    if (state["status"] == "needs_input" and "FileNotFoundError" in output
            and "/task/target.py" in output):
        return "reproduction_script_wrong_container_path"
    if (state["status"] == "needs_input" and "ValueError: expected ':' after conversion specifier" in output):
        return "reproduction_script_format_error"
    baseline = (reproduction.get("regression") or {}).get("baseline")
    if state["status"] == "needs_input" and baseline:
        if not baseline.get("valid"):
            return "regression_baseline_invalid"
        if baseline.get("return_code") != 1:
            try:
                tree = ast.parse(reproduction["regression"]["test_code"])
                test = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == "test_reported_defect")
                if len(test.body) == 1 and isinstance(test.body[0], (ast.FunctionDef, ast.AsyncFunctionDef)):
                    return "regression_nested_function_not_executed"
            except (KeyError, SyntaxError, StopIteration):
                pass
            return "regression_did_not_fail_on_baseline"
    if state["status"] == "needs_input":
        return "awaiting_clarification_or_evidence"
    return state["status"]


def usage_complete_of(result):
    """Only an explicit boolean counts as known; unknown usage never becomes zero."""
    state = result.get("state") or {}
    accounting = state.get("accounting") or {}
    value = result.get("usage_complete", accounting.get("usage_complete"))
    return value if isinstance(value, bool) else None


def _stage(name, outcome, evidence, usage, attribution=None):
    return {"stage": name, "outcome": outcome, "evidence": evidence,
            "usage_complete": usage, "failure_attribution": attribution}


def _has_code(events, code):
    return any((event.get("error_info") or {}).get("code") == code
               or (event.get("details") or {}).get("code") == code for event in events)


def stage_results(result, events, classification):
    """Derive eight per-stage conclusions from persisted evidence only."""
    state = result.get("state") or {}
    reproduction = state.get("reproduction") or {}
    regression = reproduction.get("regression") or {}
    baseline = regression.get("baseline") or {}
    validation = state.get("validation") or {}
    review = state.get("adversarial_review") or {}
    usage = usage_complete_of(result)
    started = {event.get("operation") for event in events if event.get("event") == "started"}
    candidate = bool(result.get("candidate_sha256"))
    common = ["result.json", "trace.jsonl"]
    reason = classification or "unclassified"
    stages = {}

    if state.get("status") == "failed" and state.get("last_error") == "worker_did_not_finish":
        stages["environment"] = _stage("environment", "failed", common, usage, "worker_did_not_finish")
    elif events:
        stages["environment"] = _stage("environment", "passed", common, usage)
    else:
        stages["environment"] = _stage("environment", "unknown", common, usage, "trace_missing")

    if reproduction.get("status") == "已复现，与报告一致":
        stages["reproduction"] = _stage("reproduction", "passed",
                                        ["result.json:state.reproduction.status"], usage)
    elif reproduction:
        stages["reproduction"] = _stage("reproduction", "failed",
                                        ["result.json:state.reproduction.status"], usage, reason)
    else:
        stages["reproduction"] = _stage("reproduction", "not_run", common, usage, "reproduction_not_executed")

    if candidate:
        stages["generation"] = _stage("generation", "passed", ["result.json:candidate_sha256"], usage)
    elif "propose_patch" in started:
        stages["generation"] = _stage("generation", "failed", ["trace.jsonl:propose_patch"], usage, reason)
    else:
        stages["generation"] = _stage("generation", "not_run", common, usage, "generation_not_reached")

    if state.get("patch_hash") and validation:
        stages["application"] = _stage("application", "passed", ["result.json:state.patch_hash"], usage)
    elif _has_code(events, "patch_invalid"):
        stages["application"] = _stage("application", "failed", ["trace.jsonl:patch_invalid"], usage,
                                       "patch_invalid")
    elif candidate:
        stages["application"] = _stage("application", "not_run", ["result.json:candidate_sha256"], usage,
                                       "candidate_not_applied")
    else:
        stages["application"] = _stage("application", "not_run", common, usage, "no_candidate")

    if baseline.get("valid") is True:
        stages["differential"] = _stage("differential", "passed",
                                        ["result.json:state.reproduction.regression.baseline"], usage)
    elif baseline:
        stages["differential"] = _stage("differential", "failed",
                                        ["result.json:state.reproduction.regression.baseline"], usage,
                                        "regression_baseline_invalid")
    elif regression:
        stages["differential"] = _stage("differential", "unknown",
                                        ["result.json:state.reproduction.regression"], usage,
                                        "baseline_result_missing")
    else:
        stages["differential"] = _stage("differential", "not_run", common, usage, "no_differential_test")

    if validation.get("passed") is True:
        stages["full_regression"] = _stage("full_regression", "passed",
                                           ["result.json:state.validation"], usage)
    elif validation.get("passed") is False:
        stages["full_regression"] = _stage("full_regression", "failed",
                                           ["result.json:state.validation"], usage, reason)
    elif validation:
        stages["full_regression"] = _stage("full_regression", "unknown",
                                           ["result.json:state.validation"], usage, "validation_result_unknown")
    else:
        stages["full_regression"] = _stage("full_regression", "not_run", common, usage,
                                           "full_regression_not_executed")

    if review.get("approved") is True:
        stages["review"] = _stage("review", "passed", ["result.json:state.adversarial_review"], usage)
    elif review.get("approved") is False:
        stages["review"] = _stage("review", "failed", ["result.json:state.adversarial_review"], usage, reason)
    elif review:
        stages["review"] = _stage("review", "unknown", ["result.json:state.adversarial_review"], usage,
                                  "review_result_unknown")
    else:
        stages["review"] = _stage("review", "not_run", common, usage, "review_not_executed")

    decision = state.get("review_decision")
    if decision == "accepted":
        stages["human_decision"] = _stage("human_decision", "passed",
                                          ["result.json:state.review_decision"], usage)
    elif decision == "rejected":
        stages["human_decision"] = _stage("human_decision", "failed",
                                          ["result.json:state.review_decision"], usage, "human_rejected")
    else:
        stages["human_decision"] = _stage("human_decision", "not_run", common, usage,
                                          "awaiting_human_decision")
    return stages


def build_stage_ledger(schedule, cases):
    """Aggregate per-case stages; missing, timed-out and untested slots stay in the denominator."""
    expected = {tuple(slot) for slot in schedule}
    by_slot = {(arm, case_id): (result, events, classification)
               for arm, case_id, result, events, classification in cases}
    case_records = []
    for case_id, arm in sorted(expected):
        key = (arm, case_id)
        if key in by_slot:
            result, events, classification = by_slot[key]
            stages = stage_results(result, events, classification)
            case_records.append({
                "case_id": case_id, "arm": arm, "missing_result": False,
                "status": (result.get("state") or {}).get("status"),
                "classification": classification, "stages": stages,
            })
        else:
            case_records.append({
                "case_id": case_id, "arm": arm, "missing_result": True,
                "status": None, "classification": "no_result_record",
                "stages": {name: _stage(name, "not_run", [], None, "no_result_record") for name in STAGE_ORDER},
            })
    total = len(expected)
    stage_summary = {}
    for name in STAGE_ORDER:
        counts = Counter(item["stages"][name]["outcome"] for item in case_records)
        stage_summary[name] = {**{key: counts.get(key, 0) for key in
                                  ("passed", "failed", "unknown", "not_run")},
                               "denominator": total}
    tested = sum(item["stages"]["full_regression"]["outcome"] != "not_run" for item in case_records)
    passed = sum(item["stages"]["full_regression"]["outcome"] == "passed" for item in case_records)
    attributions = Counter(item["stages"][name]["failure_attribution"] for item in case_records
                           for name in STAGE_ORDER if item["stages"][name]["failure_attribution"])
    usage_values = [item["stages"]["environment"]["usage_complete"] for item in case_records]
    return {
        "ledger_version": LEDGER_VERSION,
        "definition": LEDGER_DEFINITION,
        "denominator": {"scheduled_slots": total,
                        "slots_with_result": sum(not item["missing_result"] for item in case_records),
                        "missing_results": sum(item["missing_result"] for item in case_records)},
        "stages": stage_summary,
        "candidate_pass_rate": {"passed": passed, "tested": tested, "scheduled_slots": total,
                                "not_tested": total - tested},
        "usage_completeness": {"complete": sum(value is True for value in usage_values),
                               "unknown_or_incomplete": sum(value is not True for value in usage_values),
                               "denominator": total},
        "failure_attributions": dict(attributions),
        "cases": case_records,
    }


def analyze(output):
    records = []
    ledger_cases = []
    for arm in ("baseline", "rag"):
        for file in sorted((output / arm).glob("case-*/result.json")):
            result = json.loads(file.read_text(encoding="utf-8"))
            events = [json.loads(line) for line in (file.parent / "trace.jsonl").read_text(encoding="utf-8").splitlines()]
            started = {e["operation"] for e in events if e["event"] == "started"}
            responses = [e for e in events if e["operation"] == "model.response"]
            chat_tokens = sum(e.get("result", {}).get("total_tokens", 0) for e in events
                              if e["operation"] in ("model.generate", "model.tools") and e["event"] == "succeeded")
            embedding_tokens = sum(e.get("result", {}).get("tokens", 0) for e in events
                                   if e["operation"] == "embedding.result")
            reproduction = result["state"].get("reproduction") or {}
            classification = classify(result, events)
            ledger_cases.append((arm, result["case_id"], result, events, classification))
            records.append({"arm": arm, "case_id": result["case_id"], "status": result["state"]["status"],
                "classification": classification, "chat_tokens": chat_tokens,
                "embedding_tokens": embedding_tokens, "observed_total_tokens": result["model_tokens"],
                "charged_tokens_without_success_result": (None if result["model_tokens"] is None else
                    result["model_tokens"] - chat_tokens - embedding_tokens),
                "context_entered": "collect_context" in started, "patch_agent_entered": "propose_patch" in started,
                "validation_entered": "validate_patch" in started, "review_entered": "review_patch" in started,
                "reproduction_confirmed": reproduction.get("status") == "已复现，与报告一致",
                "script_execution_attempts": len(reproduction.get("execution_attempts", [])),
                "patch_model_responses": sum(e["operation"] == "model.tools" and e["event"] == "succeeded" for e in events),
                "tool_calls": sum(e["event"] == "started" and e.get("tool_name") == e["operation"] for e in events),
                "candidate_generated": bool(result.get("candidate_sha256")),
                "retrieved_cases": [{k: match.get(k) for k in ("case_id", "revision", "retrieval_mode", "decision")}
                                    for match in result["state"].get("case_matches", [])],
                "actual_model_ids": sorted({e.get("details", {}).get("model") for e in responses if e.get("details", {}).get("model")}),
                "container_cleanup": result.get("container_cleanup"), "workspace_cleanup": result.get("workspace_cleanup")})
    plan = json.loads((output / "experiment.json").read_text(encoding="utf-8"))
    expected = {tuple(slot) for slot in plan["schedule"]}
    observed = {(record["case_id"], record["arm"]) for record in records}
    expected_per_arm = len(plan["schedule"]) // 2
    return {"complete": observed == expected and len(records) == len(plan["schedule"]),
            "expected_per_arm": expected_per_arm, "arms": {arm: {
        "completed": sum(r["arm"] == arm for r in records),
        "classifications": dict(Counter(r["classification"] for r in records if r["arm"] == arm)),
        **{key: sum(r[key] for r in records if r["arm"] == arm)
           for key in ("chat_tokens", "embedding_tokens", "context_entered", "patch_agent_entered", "validation_entered", "review_entered",
                       "reproduction_confirmed", "script_execution_attempts", "patch_model_responses", "tool_calls", "candidate_generated")},
        "tasks_with_retrieved_cases": sum(bool(r["retrieved_cases"]) for r in records if r["arm"] == arm),
        "cleanup_ok": sum(bool(r["container_cleanup"] and r["workspace_cleanup"]) for r in records if r["arm"] == arm),
        "observed_total_tokens": sum(r["observed_total_tokens"] or 0 for r in records if r["arm"] == arm),
        "charged_tokens_without_success_result": sum(r["charged_tokens_without_success_result"] or 0 for r in records if r["arm"] == arm),
    } for arm in ("baseline", "rag")}, "cases": records,
        "stage_ledger": build_stage_ledger(plan["schedule"], ledger_cases)}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    report = analyze(args.output.resolve())
    ledger = report.pop("stage_ledger", None)
    (args.output / "analysis.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    if ledger is not None:
        (args.output / "stage-ledger.json").write_text(
            json.dumps(ledger, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
