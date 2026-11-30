"""V05 审查反例转成可执行证据：真实反例、模型误报、无法执行三类分类。

使用本机真实 Git 工作区与真实子进程探针；审查模型回复为合成内容，不访问外部服务。
"""
from __future__ import annotations

import difflib
import hashlib
import json

import pytest

from code_repair.adversarial_review import review_patch
from code_repair.repair_state import create_initial_state
from code_repair.repair_tools import RepairToolbox, create_checkpoint_workspace
from code_repair.review_evidence import (EVIDENCE_EXECUTED, EVIDENCE_INFERRED, EVIDENCE_REFUTED,
                                         EVIDENCE_UNKNOWN, blocking_findings, classify_checks)

BEFORE = "def fee(amount, rate=0.1):\n    return round(amount * rate, 2)\n"
# 候选丢掉 rate 参数的实际使用：rate=0 时也会收费，是真实行为回退。
AFTER = "def fee(amount, rate=0.1):\n    return round(amount * 0.1, 2)\n"

REAL_PROBE = (
    "from bug import fee\n"
    "if fee(100.0, 0.0) != 0.0:\n"
    "    print('COUNTEREXAMPLE')\n"
)
FALSE_POSITIVE_PROBE = (
    "from bug import fee\n"
    "if fee(-5.0, 0.1) != -0.5:\n"
    "    print('COUNTEREXAMPLE')\n"
)
BROKEN_PROBE = "import missing_third_party_module_xyz\nprint('COUNTEREXAMPLE')\n"


@pytest.fixture
def reviewed(tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "bug.py").write_text(BEFORE, encoding="utf-8")
    (source / "test_bug.py").write_text("from bug import fee\ndef test_rate():\n    assert fee(100.0, 0.0) == 0.0\n",
                                        encoding="utf-8")
    workspace = tmp_path / "workspace"
    revision = create_checkpoint_workspace(source, workspace)
    toolbox = RepairToolbox(workspace, allowed_paths=("bug.py",), checkpoint_revision=revision,
                            test_targets=("test_bug.py",), execution_backend="host")
    patch = "".join(difflib.unified_diff(BEFORE.splitlines(True), AFTER.splitlines(True),
                                        fromfile="a/bug.py", tofile="b/bug.py"))
    toolbox.apply_model_patch(patch)
    state = create_initial_state("v05-review", {"type": "python_file", "path": str(source / "bug.py")},
                                 "fee 的 rate 参数没有生效")
    state.update(patch_diff=patch, patch_hash=hashlib.sha256(patch.encode()).hexdigest(),
                 validation={"passed": True, "patch_hash": hashlib.sha256(patch.encode()).hexdigest(),
                             "summary": "样本测试通过"})
    return toolbox, state


def _reply(verdict="pass", probe=None, reasoning="该分支在 rate 为 0 时仍然收费，属于行为回退"):
    checks = []
    for aspect in ("boundary_inputs", "behavior_compatibility", "patch_risk"):
        check = {"aspect": aspect, "verdict": "pass" if aspect != "behavior_compatibility" else verdict,
                 "path": "bug.py", "quote": "return round(amount * 0.1, 2)", "reasoning": reasoning}
        if probe and aspect == "behavior_compatibility":
            check["probe"] = probe
        checks.append(check)
    return json.dumps({"summary": "检查边界、兼容性和风险", "checks": checks})


def test_real_counterexample_is_confirmed_by_probe(reviewed):
    toolbox, state = reviewed
    result = review_patch(state, toolbox,
                          lambda _: _reply("fail", {"mode": "regression", "code": REAL_PROBE}))
    assert result["approved"] is False
    assert result["evidence"]["kinds"][EVIDENCE_EXECUTED] == 1
    probe = result["evidence"]["probes"][0]
    # 真实退出状态：基线没有观察到反例，候选观察到。
    assert probe["baseline"]["observed"] is False and probe["baseline"]["returncode"] == 0
    assert probe["candidate"]["observed"] is True and probe["candidate"]["returncode"] == 0
    assert "已运行证实" in result["findings"][0]


def test_probe_refutes_model_false_positive(reviewed):
    toolbox, state = reviewed
    result = review_patch(state, toolbox,
                          lambda _: _reply("fail", {"mode": "regression", "code": FALSE_POSITIVE_PROBE}))
    # 探针在两侧都没有观察到反例，误报不阻止放行，但保留在排除记录里。
    assert result["approved"] is True
    assert result["findings"] == []
    assert result["evidence"]["kinds"][EVIDENCE_REFUTED] == 1
    assert len(result["excluded_findings"]) == 1


def test_unexecutable_probe_is_unknown_and_blocks(reviewed):
    toolbox, state = reviewed
    result = review_patch(state, toolbox,
                          lambda _: _reply("fail", {"mode": "regression", "code": BROKEN_PROBE}))
    assert result["approved"] is False
    assert result["evidence"]["kinds"][EVIDENCE_UNKNOWN] == 1
    probe = result["evidence"]["probes"][0]
    # 导入失败不是反例成立：两侧都记为 error，并保留真实退出码。
    assert probe["baseline"]["status"] == "error" and probe["candidate"]["status"] == "error"
    assert probe["baseline"]["returncode"] not in (0, None)
    assert "无法判断" in result["findings"][0]


def test_finding_without_probe_is_only_model_inference(reviewed):
    toolbox, state = reviewed
    result = review_patch(state, toolbox, lambda _: _reply("fail"))
    assert result["approved"] is False
    assert result["evidence"]["kinds"][EVIDENCE_INFERRED] == 1
    assert result["evidence"]["probes"] == []
    assert "模型推断" in result["findings"][0]


def test_report_binds_patch_validation_and_execution_backend(reviewed):
    toolbox, state = reviewed
    result = review_patch(state, toolbox,
                          lambda _: _reply("fail", {"mode": "regression", "code": REAL_PROBE}))
    evidence = result["evidence"]
    assert evidence["patch_hash"] == state["patch_hash"]
    assert evidence["validation"]["patch_hash"] == state["validation"]["patch_hash"]
    assert evidence["validation"]["passed"] is True
    assert evidence["execution_backend"] == "host"
    assert evidence["probe_digest"] and len(evidence["probe_digest"]) == 64


def test_invariant_mode_reports_unmet_invariant(reviewed):
    toolbox, state = reviewed
    probe = ("from bug import fee\nif fee(100.0, 0.0) != 0.0:\n    print('COUNTEREXAMPLE')\n")
    result = review_patch(state, toolbox, lambda _: _reply("fail", {"mode": "invariant", "code": probe}))
    assert result["evidence"]["probes"][0]["kind"] == EVIDENCE_EXECUTED
    assert result["approved"] is False


def test_probe_is_rejected_on_pass_verdict(reviewed):
    toolbox, state = reviewed
    with pytest.raises(Exception):
        review_patch(state, toolbox, lambda _: _reply("pass", {"mode": "regression", "code": REAL_PROBE}))


def test_classify_checks_labels_static_and_missing_probe():
    checks = [
        {"aspect": "patch_risk", "verdict": "fail", "reasoning": "固定返回值", "path": "bug.py"},
        {"aspect": "boundary_inputs", "verdict": "pass", "reasoning": "边界按相加处理", "path": "bug.py"},
    ]
    enriched, probes = classify_checks(checks, runner=lambda probe: pytest.fail("不应运行探针"))
    assert probes == []
    assert enriched[0]["evidence"]["kind"] == EVIDENCE_INFERRED
    assert enriched[1]["evidence"]["kind"] == "pass"
    assert [item["aspect"] for item in blocking_findings(enriched)] == ["patch_risk"]
