"""Bounded supervisor policy and isolated preliminary comparison of proposed diffs."""
from __future__ import annotations

import hashlib
from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
import subprocess
from pathlib import Path
import tempfile
from time import monotonic

from code_repair.resilience import digest, trace
from code_repair.runtime_config import setting
from code_repair.candidate_history import blocked, fingerprint


def decide(state):
    plan = state.get("verification") or {}
    targets = plan.get("targets", [])
    previous = (state.get("verification_history") or [{}])[-1]
    violation = previous.get("violation") or {}
    graph = state.get("repository_graph") or {}
    scores = state.get("remaining_budget") or {}
    tokens, seconds = scores.get("tokens", 0), scores.get("seconds", 0)
    scarce = tokens < 16000 or seconds < 75
    conflict = any(item.get("decision") == "rejected" for item in state.get("case_matches", []))
    complex_task = len(targets) > 1 or bool(plan.get("service"))
    if scarce:
        action, reason = "conserve", "预留完整验证所需时间和输出额度"
    elif ((state.get("error_info") or {}).get("code") == "repeated_candidate"
          or violation.get("repeated") or state.get("attempt_count", 0) >= 2):
        action, reason = "change_hypothesis", "已有修复未消除错误，改查其他根因"
    elif state.get("retrieval_failures") or conflict:
        action, reason = "reconsider", "依据失败证据重新评估历史经验"
    elif complex_task:
        action, reason = "trace_dependencies", "联合入口涉及多个模块，核对调用及数据传递"
    elif not state.get("code_evidence") or state.get("last_error"):
        action, reason = "expand_context", "现有证据不足，扩大相关源码范围"
    else:
        action, reason = "direct", "单入口且已有源码证据"
    limit = setting("REPAIR_CANDIDATES", default="1") or "1"
    width = int(limit) if limit in ("1", "2", "3") else 1
    if (not plan or scarce or state.get("patch_correction_scope") or
            not (complex_task or state.get("attempt_count") or conflict)):
        width = 1
    reserve = min(tokens//3, 12000)
    return {"action": action, "reason": reason, "round": state.get("attempt_count", 0)+1,
            "width": width, "review_reserve": reserve, "graph_paths": len(graph.get("paths", [])),
            "violation": violation.get("id"), "previous_hash": state.get("patch_hash"),
            "retrieval": state.get("retrieval_profile") or {}}


def expand(box, state, evidence):
    policy = state.get("strategy") or {}
    if policy.get("action") not in ("expand_context", "change_hypothesis", "reconsider", "trace_dependencies"):
        return evidence
    from code_repair.repair_tools import RepairToolError
    paths = (state.get("repository_graph") or {}).get("paths", [])
    by_path = {row["path"]: row for row in evidence if "path" in row}
    failures = (state.get("verification_history") or [{}])[-1].get("violation") or {}
    priority = [failures.get("path"), *paths]
    added = []
    for path in priority:
        if not path or path in by_path or len(added) >= 3:
            continue
        try:
            row = box.read_code_prefix(path, max_bytes=3500, max_lines=90)
        except (OSError, ValueError, RepairToolError):
            continue
        if row.get("content"):
            added.append(dict(path=path, start_line=1, end_line=row["end_line"],
                              quote=row["content"], reason="失败后补充关联源码"))
            by_path[path] = added[-1]
    return added + sorted(evidence, key=lambda row: row.get("path") != failures.get("path"))


def compete(box, state, result, seconds):
    from code_repair.patch_format import terminate_diff, recount_hunks
    from code_repair.patch_correction import CorrectionRejected
    from code_repair.repair_tools import create_checkpoint_workspace, apply_patch, RepairToolError
    from code_repair.verification import public_cases, VerificationPlan, fresh_cases, expected
    from code_repair.verification_runner import run_target
    from code_repair.joint_review import patch_size

    extras = result.pop("alternatives", [])
    width = state.get("strategy", {}).get("width", 1)
    if (not extras or width < 2 or not box.checkpoint_revision or not state.get("verification")
            or not result.get("patch_diff") or seconds < 45):
        return result
    plan = VerificationPlan.model_validate(state["verification"])
    if plan.rule == "ask_discount":
        plan.rule = state["confirmed_discount"]
    deadline = monotonic() + min(40., seconds/3)
    known = public_cases(plan) + list(state.get("known_cases", []))
    seed = digest(["comparison", state["task_id"], state["attempt_count"]])
    probes = fresh_cases(plan, seed, known)
    inputs = known + probes
    seen = set()
    box._ensure_test_protection(seconds)
    rows, eligible, outputs = [], [], []
    jobs = []
    for index, candidate in enumerate([result, *extras[:width-1]]):
        row = {"index": index+1, "status": "invalid"}
        rows.append(row)
        try:
            patch = recount_hunks(terminate_diff(candidate["patch_diff"]))[0]
        except (ValueError, CorrectionRejected):
            continue
        key = hashlib.sha256(patch.encode()).hexdigest()
        row["hash"] = key
        signature = fingerprint(patch)
        if signature in seen or blocked(state, patch, key):
            row["status"] = "duplicate"
            continue
        seen.add(signature)
        jobs.append((index, patch, key))

    def screen(patch):
        try:
            if monotonic() >= deadline:
                return {"status": "timeout"}, []
            with tempfile.TemporaryDirectory(dir=box.workspace_root.parent) as temp:
                root = Path(temp) / "trial"
                create_checkpoint_workspace(box.workspace_root, root, revision=box.checkpoint_revision)
                apply_patch(patch, workspace_root=root, allowed_paths=box.allowed_paths,
                            protected_test_targets=box.test_targets,
                            protected_test_files=tuple(box.protected_test_hashes))
                values = []
                for target in plan.targets:
                    remaining = deadline-monotonic()
                    if remaining <= 0:
                        return {"status": "timeout"}, []
                    values.extend(run_target(box, root, plan, target, inputs, min(8., remaining)))
                hashes = [digest(v) for v in values]
                misses = sum(value != digest(expected(plan, args))
                             for value, args in zip(hashes, inputs*len(plan.targets), strict=True))
                size = patch_size(patch) or {}
                lines = size.get("added",0) + size.get("removed",0)
                return {"status":"failed" if misses else "passed", "misses":misses, "lines":lines}, hashes
        except (TimeoutError, subprocess.TimeoutExpired):
            return {"status": "timeout"}, []
        except (ValueError, OSError, RepairToolError, CorrectionRejected):
            return {"status": "invalid"}, []

    # Separate checkouts and process contexts. Deterministic reduction in original order.
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(copy_context().run, screen, patch) for _, patch, _ in jobs]
        for (index, patch, key), future in zip(jobs, futures):
            info, hashes = future.result()
            rows[index].update(info)
            if hashes:
                outputs.append(hashes)
            if info["status"] == "passed":
                eligible.append((info["lines"], len(patch), index, patch, key))
    winner = 0
    if eligible:
        _, _, winner, patch, key = min(eligible)
        if winner:
            result.update(patch_diff=patch, patch_hash=key,
                          diagnosis=extras[winner-1]["diagnosis"])
    elif rows[0]["status"] == "duplicate":
        viable = [(rows[index].get("misses", float("inf")), index, patch, key)
                  for index, patch, key in jobs if rows[index]["status"] not in ("invalid", "timeout")]
        if viable:
            _, winner, patch, key = min(viable)
            result.update(patch_diff=patch, patch_hash=key, diagnosis=extras[winner-1]["diagnosis"])
    report = {"candidates": rows, "selected": winner+1, "round": state["attempt_count"]+1,
              "qualified": bool(eligible), "input_hashes": [digest(a) for a in probes],
              "differences": sum(len(set(group)) > 1 for group in zip(*outputs)) if outputs else 0}
    trace("repair.competition", "completed", details=report)
    return {**result, "competition": [*state.get("competition", []), report]}
