"""V01 局部修正可应用性错误：只更正 Git 指出的失败文件，其余文件逐字保留。

全部使用本机真实 Git 工作区与假模型回调，不访问外部服务。
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess

import pytest

from code_repair import repair_workflow as workflow
from code_repair.llm_client import ModelCallResult
from code_repair.operation_store import OperationStore
from code_repair.patch_correction import (CorrectionRejected, identify_failures, rebuild_candidate,
                                          split_patch)
from code_repair.repair_state import create_initial_state
from code_repair.repair_tools import apply_patch, create_checkpoint_workspace, restore_checkpoint_workspace
from code_repair.repair_workflow import RepairServices, build_repair_workflow


GOOD_A = "diff --git a/a.py b/a.py\n--- a/a.py\n+++ b/a.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
BAD_B = ("diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n"
         "-y = 1\n+y = 2\n")            # 上下文写成 y = 1，与真实基线 y = 10 不符
FIXED_B = "diff --git a/b.py b/b.py\n--- a/b.py\n+++ b/b.py\n@@ -1 +1 @@\n-y = 10\n+y = 20\n"


@pytest.fixture
def two_files(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.py").write_text("x = 1\n", encoding="utf-8")
    (source / "b.py").write_text("y = 10\n", encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "add", "a.py", "b.py"], check=True)
    subprocess.run(["git", "-C", str(source), "-c", "user.name=Test", "-c", "user.email=test@localhost",
                    "commit", "-qm", "baseline"], check=True)
    revision = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    root = tmp_path / "task" / "workspace"
    create_checkpoint_workspace(source, root, revision=revision)
    operations = OperationStore(tmp_path / "operations.sqlite3")
    events, observations = [], []

    def services(proposals):
        def propose(state):
            observations.append(dict(state))
            events.append("propose")
            return proposals[min(len(observations) - 1, len(proposals) - 1)](state)

        def apply(state):
            events.append("apply")
            key = f"apply:{state['attempt_count']}:{state['patch_hash']}"
            return operations.execute(key, state["task_id"], "apply_patch", {"patch_hash": state["patch_hash"]},
                lambda: apply_patch(state["patch_diff"], workspace_root=root, allowed_paths=("a.py", "b.py")),
                lambda: (False, None))

        def restore(state):
            events.append("restore")
            restore_checkpoint_workspace(root, revision)

        def validate(state):
            events.append("validate")
            assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
            assert (root / "b.py").read_text(encoding="utf-8") == "y = 20\n"
            return {"passed": True, "patch_hash": state["patch_hash"], "summary": "显式验证回调"}

        return RepairServices(
            reproduce=lambda _: events.append("reproduce") or {"matched": True, "record": {}},
            collect_context=lambda _: events.append("context") or {"code_evidence": [], "case_matches": []},
            propose_patch=propose, apply_patch=apply, validate_patch=validate,
            save_case=lambda _: pytest.fail("不得自动保存经验"), restore_checkpoint=restore,
            adversarial_review=lambda _: {"approved": True, "summary": "显式审查桩", "checks": [], "findings": []})

    state = create_initial_state("v01-fragment", {"type": "python_file", "path": "a.py"},
                                 "两个常量都应加一", remaining_seconds=120, remaining_attempts=1)
    return root, services, state, events, observations


def _proposal(patch, question=""):
    return {"diagnosis": "两个常量各自加一", "patch_diff": patch, "question": question,
            "clarification_required": False, "clarification_reasons": []}


def _fragment(patch):
    return {"diagnosis": "只修正失败文件", "patch_diff": "", "fragment_patch": patch, "question": "",
            "clarification_required": False, "clarification_reasons": []}


def _answer(value):
    return ModelCallResult(json.dumps(value), 2, 1, 3, None)


def test_two_file_candidate_rebuilds_only_failed_file(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    first = GOOD_A + BAD_B
    answers = iter([_answer(_proposal(first)), _answer(_fragment(FIXED_B))])
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))

    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)

    assert result["status"] == "reviewable", result.get("last_error")
    # 两次提案、一次恢复、一次应用成功、一次验证：补丁没有被整份丢弃。
    assert events == ["reproduce", "context", "propose", "apply", "restore", "propose", "apply", "validate"]
    assert result["patch_diff"] == GOOD_A + FIXED_B
    assert result["patch_hash"] == hashlib.sha256((GOOD_A + FIXED_B).encode("utf-8")).hexdigest()
    # 未失败文件的段落与首轮候选逐字一致，没有被模型重写。
    assert split_patch(result["patch_diff"]).section("a.py").text() == split_patch(first).section("a.py").text()
    assert (root / "a.py").read_text(encoding="utf-8") == "x = 2\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "y = 20\n"


def test_failed_scope_is_localized_before_second_proposal(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    first = GOOD_A + BAD_B
    answers = iter([_answer(_proposal(first)), _answer(_fragment(FIXED_B))])
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))
    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)
    assert result["status"] == "reviewable"
    scope = observations[1]["patch_correction_scope"]
    assert scope == {"failed_paths": ["b.py"], "ambiguous": False, "reason": "localized"}


def test_fragment_outside_failed_scope_is_refused(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    first = GOOD_A + BAD_B
    outside = GOOD_A.replace("+x = 2", "+x = 3")          # 只改未失败的 a.py
    answers = iter([_answer(_proposal(first))] + [_answer(_fragment(outside))] * 12)
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))

    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)

    assert result["status"] == "failed"
    # 片段越界时不允许应用补丁，工作区保持基线；只有首轮那次失败的应用。
    assert events.count("apply") == 1 and "validate" not in events
    assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert "未失败的文件" in result["last_error"]


def test_corrupt_diagnostic_yields_no_scope_and_requires_full_patch(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    # hunk 没有文件头，Git 只能报"patch fragment without header"，无法定位到具体文件。
    broken = GOOD_A + "\n@@ -33,10 +33,11 @@\n old\n-old\n+new\n"
    answers = iter([_answer(_proposal(broken)), _answer(_proposal(GOOD_A + FIXED_B))])
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))

    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)

    assert observations[1]["patch_correction_scope"] is None
    assert result["status"] == "reviewable"


def test_fragment_is_refused_without_scope(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    answers = iter([_answer(_fragment(FIXED_B))] * 12)
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))

    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)

    assert result["status"] == "failed"
    assert "apply" not in events
    assert "纠错次数" in result["last_error"]


def test_retry_exhaustion_still_fails_with_scope(two_files, monkeypatch):
    root, services, state, events, observations = two_files
    first = GOOD_A + BAD_B
    answers = iter([_answer(_proposal(first))] + [_answer(_fragment(BAD_B))] * 12)
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *a, **k: next(answers))
    result = build_repair_workflow(services([lambda s: workflow.llm_propose_patch(s)])).invoke(state)
    # 第二轮仍返回同一个坏段落，重试预算用尽后按原有语义失败并恢复基线。
    assert len(observations) == 2
    assert result["status"] == "failed" and result["budget_exhausted"] == "repair_attempts"
    assert (root / "a.py").read_text(encoding="utf-8") == "x = 1\n"
    assert (root / "b.py").read_text(encoding="utf-8") == "y = 10\n"


def test_scope_marks_unknown_path_as_stale_baseline():
    scope = identify_failures("error: patch failed: ghost.py:3\nerror: ghost.py: patch does not apply",
                              GOOD_A + BAD_B)
    assert scope.ambiguous is True and scope.reason == "stale_baseline"
    with pytest.raises(CorrectionRejected) as info:
        rebuild_candidate(GOOD_A + BAD_B, FIXED_B, scope)
    assert info.value.code == "patch_correction_rejected"


def test_unlocalized_and_empty_diagnostics_are_ambiguous():
    assert identify_failures("error: corrupt patch at line 7", GOOD_A + BAD_B).reason == "unlocalized_diagnostic"
    assert identify_failures("", GOOD_A + BAD_B).reason == "no_failed_path"
    assert identify_failures("fatal: not a git repository", GOOD_A + BAD_B).ambiguous is True


def test_fragment_must_cover_all_failed_files_and_be_unique():
    both_failed = identify_failures("error: patch failed: a.py:1\nerror: a.py: patch does not apply",
                                    GOOD_A + BAD_B)
    assert both_failed.failed_paths == ("a.py",)
    missing = identify_failures("error: patch failed: a.py:1\nerror: a.py: patch does not apply\n"
                                "error: patch failed: b.py:1\nerror: b.py: patch does not apply", GOOD_A + BAD_B)
    assert missing.failed_paths == ("a.py", "b.py")
    with pytest.raises(CorrectionRejected) as info:
        rebuild_candidate(GOOD_A + BAD_B, FIXED_B, missing)
    assert info.value.details["reason"] == "fragment_incomplete"
    with pytest.raises(CorrectionRejected) as info:
        rebuild_candidate(GOOD_A + BAD_B, FIXED_B + FIXED_B, both_failed)
    assert info.value.details["reason"] == "fragment_duplicate_path"
