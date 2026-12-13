"""Candidate-bound checks. Diagnostic variants never touch the worker's live copy."""
from __future__ import annotations

import hashlib
import tempfile
from pathlib import Path
from time import monotonic

from code_repair.patch_correction import split_patch, CorrectionRejected
from code_repair.resilience import digest
from code_repair.verification import VerificationPlan, public_cases, design_cases, fresh_cases, smaller_order
from code_repair.verification_runner import check_batch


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


def verify_candidate(state, toolbox, call):
    plan = VerificationPlan.model_validate(state["verification"])
    if plan.rule == "ask_discount":
        plan.rule = state["confirmed_discount"]
    history = state.get("verification_history", [])
    known = list(state.get("known_cases", []))
    inputs = public_cases(plan) + known
    deadline = monotonic() + min(120, state["remaining_budget"]["seconds"])
    report = {"task_id": state["task_id"], "backend": toolbox.execution_backend, "version": 1,
              "patch_hash": state["patch_hash"], "contract": digest(plan.model_dump()),
              "baseline": toolbox.checkpoint_revision, "rule": plan.rule, "known_cases": known}
    root = toolbox.workspace_root
    check = check_batch(toolbox, root, plan, inputs, deadline)
    report["regression"] = check
    report["size"] = patch_size(state["patch_diff"])
    usage = {}
    if check["status"] == "passed":
        design = state.get("test_design")
        if not design:
            design, usage = design_cases(state, plan, call)
        report["design"] = design
        # Only digests and released failures survive.
        excluded = {h for item in history for h in item.get("input_hashes", [])}
        # Derived per task and completed round, so recovery repeats the uncommitted round.
        seed = digest([state["task_id"], report["contract"], len(history), report["version"]])
        batch = fresh_cases(plan, seed, inputs, design["focus"])
        batch = [args for args in batch if digest(args) not in excluded]
        report["input_hashes"] = [digest(args) for args in batch]
        if not batch:
            report["status"] = "incomplete"
            return report, usage
        check = check_batch(toolbox, root, plan, batch, deadline)
        report["independent"] = check
    report["status"] = check["status"]
    failure = check.get("failure")
    if failure:
        args = failure["args"]
        if args not in known:
            known.append(args)
        if isinstance(args[0], list) and len(args[0]) > 2:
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


def matches_candidate(state, report):
    if not report or report.get("status") != "passed" or report.get("task_id") != state["task_id"]:
        return False
    plan = VerificationPlan.model_validate(state["verification"])
    if plan.rule == "ask_discount":
        plan.rule = state.get("confirmed_discount", "ask_discount")
    return (report.get("contract") == digest(plan.model_dump())
            and report.get("patch_hash") == state.get("patch_hash")
            and report.get("patch_hash") == hashlib.sha256((state.get("patch_diff") or "").encode()).hexdigest()
            and all((report.get(key) or {}).get("status") == "passed" for key in ("regression", "independent")))


def joint_review(state, toolbox, call=None):
    from code_repair.adversarial_review import review_patch, _probe_runner
    from code_repair.llm_client import ask_model_with_usage
    from code_repair.resilience import trace
    result = review_patch(state, toolbox, call) if call else review_patch(state, toolbox)
    if not state.get("verification"):
        return result
    probes = list(state.get("required_probes", []))
    for item in result.get("checks", []):
        if (item.get("evidence") or {}).get("kind") == "executed" and item.get("probe") and item["probe"] not in probes:
            probes.append(item["probe"])
    result["required_probes"] = probes
    if not result["approved"]:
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
                          joint={"status": status, "rule": state["verification"]["rule"],
                                 "patch_hash": state["patch_hash"], "known_cases": state.get("known_cases", []),
                                 "probes": receipts})
            return result
    report, usage = verify_candidate(state, toolbox, call or ask_model_with_usage)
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
