"""Candidate-bound checks. Diagnostic variants never touch the worker's live copy."""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from time import monotonic

from code_repair.patch_correction import split_patch, CorrectionRejected
from code_repair.resilience import Fault, digest
from code_repair.verification import VerificationPlan, public_cases, design_cases, fresh_cases, smaller_order
from code_repair.contract_checks import PROPERTIES, mutation_suite
from code_repair.runtime_config import setting
from code_repair.verification_runner import check_batch, module_checks


def diagnostic_variants(patch, targets):
    sections = split_patch(patch).files
    paths = {target.path for target in targets}
    groups = set()
    for section in sections:
        if section.path in paths:
            groups.add(section.path)
    for path in sorted(groups):
        yield "仅保留 " + path, "".join(s.text() for s in sections if s.path == path)
    for section in sections:
        yield "移除 " + section.path, "".join(s.text() for s in sections if s is not section)
        if len(section.hunks) > 1:
            for index in range(len(section.hunks)):
                reduced = "".join(section.header) + "".join(
                    h.text() for i, h in enumerate(section.hunks) if i != index)
                yield f"移除 {section.path} 第 {index+1} 块", "".join(
                    reduced if s is section else s.text() for s in sections)


def diagnose(toolbox, state, plan, inputs, deadline):
    from code_repair.repair_tools import apply_patch, create_checkpoint_workspace, RepairToolError
    current = state["patch_diff"]
    seen = {current}
    rows = []
    best = current
    targets = list(plan.targets) + ([plan.service] if plan.service else [])
    variants = diagnostic_variants(current, targets)
    for label, patch in [("原始基线", "")] + list_limited(variants):
        if patch in seen or len(rows) >= 8:
            continue
        seen.add(patch)
        row = {"label": label, "hash": hashlib.sha256(patch.encode()).hexdigest()}
        rows.append(row)
        if monotonic() + 5 > deadline:
            row["status"] = "timeout"
            continue
        try:
            with tempfile.TemporaryDirectory(dir=toolbox.workspace_root.parent) as temp:
                root = Path(temp) / "probe"
                create_checkpoint_workspace(toolbox.workspace_root, root, revision=toolbox.checkpoint_revision)
                if patch:
                    apply_patch(patch, workspace_root=root, allowed_paths=toolbox.allowed_paths,
                                protected_test_targets=toolbox.test_targets,
                                protected_test_files=tuple(toolbox.protected_test_hashes))
                result = check_batch(toolbox, root, plan, inputs, deadline)
                row.update(status=result["status"], targets=result["targets"])
                if patch and result["status"] == "passed" and len(patch) < len(best):
                    best = patch
        except (RepairToolError, ValueError, OSError):
            row["status"] = "incomplete"
    return rows, best if best != current and plan.simplify else None


def list_limited(variants):
    from itertools import islice
    try:
        return list(islice(variants, 14))
    except CorrectionRejected:
        return []


def verify_candidate(state, toolbox, call, *, independent=True, seed_key=None):
    from code_repair.runtime_config import active_manifest
    plan = VerificationPlan.model_validate(state["verification"])
    if plan.rule == "ask_discount":
        plan.rule = state["confirmed_discount"]
    history = state.get("verification_history", [])
    known = list(state.get("known_cases", []))
    inputs = public_cases(plan) + known
    deadline = monotonic() + min(120, state["remaining_budget"]["seconds"])
    report = {"task_id": state["task_id"], "backend": toolbox.execution_backend, "version": 2,
              "environment": digest(active_manifest() or {"backend": toolbox.execution_backend}),
              "patch_hash": state["patch_hash"], "contract": digest(plan.model_dump()),
              "baseline": toolbox.checkpoint_revision, "rule": plan.rule, "known_cases": known}
    root = toolbox.workspace_root
    report["modules"] = module_checks(toolbox, root, plan, deadline)
    check = check_batch(toolbox, root, plan, inputs, deadline)
    report["regression"] = check
    report["size"] = patch_size(state["patch_diff"])
    usage = {}
    if any(row["status"] != "passed" for row in report["modules"]):
        report["status"] = "failed" if any(r["status"] == "failed" for r in report["modules"]) else "incomplete"
        report["reason"] = "module_check"
        return report, usage
    if check["status"] == "passed" and independent:
        design = state.get("test_design")
        if not design:
            mode = setting("REPAIR_TEST_DESIGN", default="model")
            local = plan.rule in PROPERTIES or mode == "local"
            if mode == "auto" and (state["remaining_budget"]["tokens"] < 8192
                                   or deadline - monotonic() < 35):
                local = True
            if not local:
                try:
                    design, usage = design_cases(state, plan, call)
                except Fault as error:
                    if (mode != "auto" or error.code != "upstream_http_429" or error.outcome_unknown
                            or error.details.get("quota_exhausted")):
                        raise
                    local = True
                    report["design_fallback"] = error.code
            if local:
                design = {"rule": plan.rule, "boundary": "contract", "focus": "wide",
                          "rationale": "按已确认契约独立生成，未使用模型设计", "engine": "local"}
        report["design"] = design
        # Only digests and released failures survive.
        excluded = {h for item in history for h in item.get("input_hashes", [])}
        # Derived per task and completed round, so recovery repeats the uncommitted round.
        seed = digest([seed_key or state["task_id"], report["contract"], len(history), report["version"]])
        excluded.update(h for row in state.get("competition", []) for h in row.get("input_hashes", []))
        batch = fresh_cases(plan, seed, inputs, design["focus"], excluded_hashes=excluded)
        batch, report["mutation"] = mutation_suite(plan, inputs, batch, seed, excluded)
        report["input_hashes"] = [digest(args) for args in batch]
        if not batch or report["mutation"]["survivors"]:
            report["reason"] = "insufficient_coverage"
            report["status"] = "incomplete"
            return report, usage
        check = check_batch(toolbox, root, plan, batch, deadline)
        report["independent"] = check
    report["status"] = check["status"]
    failure = check.get("failure")
    if failure:
        args = failure["args"]
        identity = digest([report["contract"], failure["path"], failure["function"], failure["http"], args])
        first = next((old for old in history if old.get("violation", {}).get("id") == identity), None)
        report["violation"] = {"id": identity, "source": "independent" if "independent" in report else "regression",
                               "first_patch": (first or report)["patch_hash"], "repeated": bool(first),
                               "expected_by": plan.rule, **failure}
        if monotonic() + 2 < deadline:
            from code_repair.repair_tools import create_checkpoint_workspace, RepairToolError
            try:
                with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
                    base = Path(tmp) / "baseline"
                    create_checkpoint_workspace(root, base, revision=toolbox.checkpoint_revision)
                    target = next(t for t in plan.targets if (t.path, t.function, t.via_http) ==
                                  (failure["path"], failure["function"], failure["http"]))
                    prior = check_batch(toolbox, base, plan.model_copy(update={"targets": [target]}), [args], deadline)
                    report["violation"]["baseline"] = prior["status"]
                    if prior["failure"]:
                        report["violation"]["baseline_actual"] = prior["failure"]["actual"]
            except (OSError, ValueError, RepairToolError):
                report["violation"]["baseline"] = "unavailable"
        if args not in known:
            known.append(args)
        if plan.rule in ("item_discount", "order_discount") and len(args[0]) > 2:
            def reproduces(trial):
                probe = check_batch(toolbox, root, plan, [[trial]], deadline)
                observed = probe.get("failure") or {}
                return all(observed.get(k) == failure[k] for k in ("path", "function", "http"))
            reduced = smaller_order(args[0], reproduces)
            if [reduced] not in known:
                known.append([reduced])
            report["reduced"] = reduced
    elif check["status"] == "passed" and not state.get("original_candidate") and not state.get("fixed_candidate"):
        rows, reduced = diagnose(toolbox, state, plan, inputs, deadline)
        report["variants"] = rows
        if (reduced and state["remaining_budget"]["attempts"] > 1
                and state["remaining_budget"]["tokens"] > 0 and monotonic() + 15 < deadline):
            report["reduced_patch"] = reduced
    return report, usage


def patch_size(patch):
    try:
        files = split_patch(patch).files
    except CorrectionRejected:
        return None
    lines = [row for section in files for hunk in section.hunks for row in hunk.lines]
    return {"files": len(files), "added": sum(row.startswith("+") for row in lines),
            "removed": sum(row.startswith("-") for row in lines)}


def matches_candidate(state, report, *, environment=None, baseline=None):
    if not report or report.get("status") != "passed" or report.get("task_id") != state["task_id"]:
        return False
    plan = VerificationPlan.model_validate(state["verification"])
    if plan.rule == "ask_discount":
        plan.rule = state.get("confirmed_discount", "ask_discount")
    review = state.get("adversarial_review") or {}
    if plan.neutral_insertions:
        evidence = report.get("neutral_insertions", [])
        if len(evidence) != len(plan.neutral_insertions) or any(
            row.get("status") != "passed" or row.get("batch") != digest(check.inputs())
            or row.get("patch_hash") != state.get("patch_hash")
            or row.get("check") != digest(check.model_dump())
            for row, check in zip(evidence, plan.neutral_insertions)
        ):
            return False
    return (report.get("contract") == digest(plan.model_dump())
            and (not review or report.get("review_digest") == digest(review.get("checks", [])))
            and report.get("version") == 2
            and len(report.get("modules", [])) == int(plan.compile_typescript) + bool(plan.node_tests)
            and all(r["status"] == "passed" for r in report.get("modules", []))
            and (environment is None or report.get("environment") == environment)
            and (baseline is None or report.get("baseline") == baseline)
            and report.get("known_cases") == state.get("known_cases", [])
            and all([(t.get("path"), t.get("function"), t.get("http")) for t in report.get(key, {}).get("targets", [])
                     if t.get("status") == "passed"] == [(t.path, t.function, t.via_http) for t in plan.targets]
                    for key in ("regression", "independent"))
            and report.get("patch_hash") == state.get("patch_hash")
            and report.get("patch_hash") == hashlib.sha256((state.get("patch_diff") or "").encode()).hexdigest()
            and all((report.get(key) or {}).get("status") == "passed" for key in ("regression", "independent")))


def _insertion_checks(state, toolbox):
    from code_repair.adversarial_review import checked_review_paths
    from code_repair.resilience import trace
    checked_review_paths(state, toolbox)
    plan = VerificationPlan.model_validate(state["verification"])
    deadline = monotonic() + min(60, state["remaining_budget"]["seconds"])
    evidence = []
    for check in plan.neutral_insertions:
        target = plan.targets[check.target_index].model_copy(update={"function": check.function})
        # The business function may have a different arity from the property adapter.
        raw = plan.model_copy(update={"targets": [target], "rule": "json_roundtrip"})
        row = check_batch(toolbox, toolbox.workspace_root, raw, check.inputs(), deadline, compare_first=True)
        row.update(check=digest(check.model_dump()), patch_hash=state["patch_hash"])
        evidence.append(row)
        trace("validation.check", "recorded", details={"stage": "neutral_insertion",
              "status": row["status"], "patch_hash": state["patch_hash"], "batch": row["batch"]})
        if row["status"] == "passed":
            continue
        report = {"status": row["status"], "rule": plan.rule, "contract": digest(plan.model_dump()),
                  "patch_hash": state["patch_hash"], "known_cases": state.get("known_cases", []),
                  "neutral_insertions": evidence, "reason": "neutral_insertion"}
        message = "业务入口的中性元素检查未能完成"
        if row["failure"]:
            message = "插入已确认的中性元素后，业务入口返回值发生变化"
            identity = digest([report["contract"], row["check"], row["failure"]["args"]])
            first = next((r for r in state.get("verification_history", [])
                          if r.get("violation", {}).get("id") == identity), None)
            report["violation"] = {"id": identity, "source": "regression", "expected_by": "neutral_insertion",
                                   "first_patch": (first or report)["patch_hash"], "repeated": bool(first),
                                   **row["failure"]}
        return evidence, {"approved": False, "summary": message, "findings": [message],
                          "checks": [], "patch_hash": state["patch_hash"], "joint": report}
    return evidence, None


def joint_review(state, toolbox, call=None, *, independent=True, seed_key=None):
    from code_repair.adversarial_review import review_patch, _probe_runner
    from code_repair.llm_client import ask_model_with_usage
    from code_repair.resilience import trace
    progress = {}
    state = {**state, "_review_progress": progress}
    insertions = []
    if (state.get("verification") or {}).get("neutral_insertions") and toolbox.checkpoint_revision:
        started = monotonic()
        insertions, rejection = _insertion_checks(state, toolbox)
        if rejection:
            return rejection
        budget = state["remaining_budget"]
        state["remaining_budget"] = {**budget, "seconds": max(0, budget["seconds"] - (monotonic() - started))}
    result = review_patch(state, toolbox, call) if call else review_patch(state, toolbox)
    if result["approved"] and progress.get("checks"):
        result["resume_checks"] = progress
    rule = (state.get("verification") or {}).get("rule", "patch_review")
    probes = list(state.get("required_probes", []))
    for item in result.get("checks", []):
        if (item.get("evidence") or {}).get("kind") == "executed" and item.get("probe") and item["probe"] not in probes:
            probes.append(item["probe"])
    result["required_probes"] = probes
    if not result["approved"]:
        checks = result.get("checks", [])
        if checks and not any((c.get("evidence") or {}).get("kind") in {"executed", "static"} for c in checks):
            result["joint"] = {"status": "incomplete", "reason": "unconfirmed_review",
                               "rule": rule, "patch_hash": state["patch_hash"],
                               "known_cases": state.get("known_cases", [])}
        return result
    receipts = []
    runner = _probe_runner(state, toolbox)
    for probe in probes:
        receipt = runner(probe)
        receipts.append({"id": digest(probe), "kind": receipt["kind"]})
        if receipt["kind"] != "refuted":
            status = "failed" if receipt["kind"] == "executed" else "incomplete"
            message = "已确认的审查反例再次出现" if status == "failed" else "无法完成历史反例复验"
            result.update(approved=False, summary=message, findings=[message],
                          joint={"status": status, "rule": rule,
                                 "patch_hash": state["patch_hash"], "known_cases": state.get("known_cases", []),
                                 "probes": receipts})
            return result
    if not state.get("verification"):
        if receipts:
            result["regression_probes"] = receipts
        return result
    try:
        report, usage = verify_candidate(state, toolbox, call or ask_model_with_usage,
                                         independent=independent, seed_key=seed_key)
    except Fault as error:
        error.review_checkpoint = progress
        raise
    report["review_digest"] = digest(result.get("checks", []))
    if insertions:
        report["neutral_insertions"] = insertions
    report["probes"] = receipts
    trace("validation.check", "recorded", details={"stage": "joint", "patch_hash": state["patch_hash"],
          "status": report["status"], "contract": report["contract"],
          "batch": report.get("independent", {}).get("batch"), "backend": report["backend"]})
    if usage:
        previous = result.get("token_usage") or {}
        result["token_usage"] = {key: count + previous.get(key, 0)
                                 for key, count in usage["token_usage"].items()}
        if "estimated_cost" in usage and "estimated_cost" in result:
            result["estimated_cost"] += usage["estimated_cost"]
        else:
            result.pop("estimated_cost", None)
    result["joint"] = report
    if report["status"] != "passed":
        result["approved"] = False
        result["summary"] = "缺少联合验证条件" if report["status"] == "incomplete" else "已确认的业务规则验证失败"
        result["findings"] = [result["summary"]]
    return result
