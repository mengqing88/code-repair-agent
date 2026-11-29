"""阶段预算：模拟时钟早停、预注册窗口、真实统计默认值与清单冻结一致性。

这些用例全部使用注入的模拟时钟和本地假模型，不访问真实服务、不产生费用。
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from code_repair.llm_client import DEFAULT_MAX_OUTPUT_TOKENS
from code_repair.model_contracts import Contract, generate_object
from code_repair.repair_state import (DEFAULT_MAX_MODEL_TOKENS, DEFAULT_MAX_REPAIR_ATTEMPTS,
                                      DEFAULT_MAX_RUNTIME_SECONDS)
from code_repair.resilience import (StageWindow, current_stage, execution_scope, output_schema,
                                    stage_correction_limit, stage_output_token_limit,
                                    stage_remaining_seconds, stage_scope, stage_window)
from code_repair.stage_budget import (STAGE_REPRODUCTION, STAGE_REVIEW, STAGE_SOURCE_SUMMARY,
                                      STAGE_TARGETED_TEST, StageBudgetPolicy, build_policy,
                                      policy_from_dict, reserved_for)


class Clock:
    """可手动推进的模拟时钟，用于证明早停不会多发请求。"""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class Answer(Contract):
    value: int


def _usage():
    class Result:
        # 故意返回非法契约输出，让调用进入纠错分支，才能验证"阶段耗尽后不再多发请求"。
        text = '{"value": "not-an-int"}'
        input_tokens = 10
        output_tokens = 5
        total_tokens = 15
        cost_yuan = 0.0
    return Result()


def test_default_policy_keeps_user_budget_and_dataset_derived_limits():
    # 真实统计：acceptance-20261114 单次运行 baseline_reproduction 53.6s / 7504 Token，
    # validate_patch（含定向测试与审查）136.5s / 8776 Token。
    policy = build_policy(DEFAULT_MAX_RUNTIME_SECONDS)
    assert policy.total_seconds == DEFAULT_MAX_RUNTIME_SECONDS
    reproduction = policy.stage(STAGE_REPRODUCTION)
    assert reproduction.max_seconds >= 53.6
    assert reproduction.max_output_tokens >= 7504
    assert policy.stage(STAGE_SOURCE_SUMMARY).max_output_tokens == 512
    assert policy.stage(STAGE_TARGETED_TEST).max_seconds >= 60
    assert policy.stage(STAGE_REVIEW).max_output_tokens >= 8776
    # 用户设定的总时间、Token 与修复次数默认值不得被阶段策略改写。
    assert DEFAULT_MAX_RUNTIME_SECONDS == 1200.0
    assert DEFAULT_MAX_MODEL_TOKENS == 100_000_000
    assert DEFAULT_MAX_REPAIR_ATTEMPTS == 10
    assert DEFAULT_MAX_OUTPUT_TOKENS == 40960


def test_policy_roundtrip_and_rejects_unknown_or_oversized_overrides():
    policy = build_policy(600, {STAGE_REVIEW: {"max_output_tokens": 2048, "max_corrections": 1}})
    restored = policy_from_dict(json.loads(json.dumps(policy.to_dict())))
    assert restored.to_dict() == policy.to_dict()
    assert restored.stage(STAGE_REVIEW).max_output_tokens == 2048
    assert restored.stage(STAGE_REVIEW).max_corrections == 1
    # 覆盖项不能抬高总预算，也不能写入未知阶段。
    assert build_policy(600, {STAGE_REVIEW: {"max_seconds": 10_000}}).stage(STAGE_REVIEW).max_seconds == 600
    with pytest.raises(ValueError):
        build_policy(600, {"unknown_stage": {"max_seconds": 1}})
    with pytest.raises(ValueError):
        build_policy(600, {STAGE_REVIEW: {"total_seconds": 9999}})
    with pytest.raises(ValueError):
        build_policy(0)


def test_reserved_window_blocks_earlier_stage_from_spending_later_time():
    policy = build_policy(DEFAULT_MAX_RUNTIME_SECONDS)
    # 复现核对开始时，源码摘要、定向测试与审查都还没开始，它们的窗口全部需保留。
    assert reserved_for(policy, STAGE_REPRODUCTION, {}) == pytest.approx(
        policy.stage(STAGE_SOURCE_SUMMARY).reserved_seconds
        + policy.stage(STAGE_TARGETED_TEST).reserved_seconds
        + policy.stage(STAGE_REVIEW).reserved_seconds)
    # 已开始的阶段不再计入保留窗口。
    assert reserved_for(policy, STAGE_REPRODUCTION, {STAGE_TARGETED_TEST: True}) == pytest.approx(
        policy.stage(STAGE_SOURCE_SUMMARY).reserved_seconds + policy.stage(STAGE_REVIEW).reserved_seconds)
    # 最后一个阶段没有更靠后的阶段可保留。
    assert reserved_for(policy, STAGE_REVIEW, {}) == 0.0


def test_stage_gate_stops_before_sending_when_window_is_exhausted():
    clock = Clock()
    with execution_scope(60, clock=clock):
        calls = []

        def fake_call(prompt):
            calls.append(prompt)
            clock.advance(50)          # 每次请求消耗 50 秒，第一次就会越过 30 秒的阶段窗口
            return _usage()

        with stage_scope(STAGE_TARGETED_TEST, max_seconds=30, max_output_tokens=512, max_corrections=5):
            with pytest.raises(Exception) as info:
                generate_object("prompt", fake_call, Answer)
        assert "预算" in str(info.value), str(info.value)
        # 第一次请求已经发出，但阶段耗尽后不再发第二次纠错请求。
        assert len(calls) == 1


def test_stage_window_reserves_later_phase_time_from_task_budget():
    clock = Clock()
    policy = build_policy(300)
    reserve = policy.stage(STAGE_REVIEW).reserved_seconds
    with execution_scope(300, clock=clock, stage_policy=policy, stages_started={STAGE_REPRODUCTION: True}) as context:
        context.reserved_seconds = reserve
        case_calls = []

        def fake_call(prompt):
            case_calls.append(prompt)
            clock.advance(300 - reserve - 5)   # 只差 5 秒就触及保留窗口边界
            return _usage()

        with stage_window(STAGE_REPRODUCTION):
            with pytest.raises(Exception) as info:
                generate_object("prompt", fake_call, Answer)
        # 剩余时间已经会被保留窗口吃掉，第二次请求被拦住，审查时间得到保障。
        assert len(case_calls) == 1
        assert "保留" in str(info.value) or "预算" in str(info.value)


def test_stage_correction_and_output_limits_only_tighten_caller_values():
    with execution_scope(60):
        assert stage_correction_limit(10) == 10
        assert stage_output_token_limit() is None
        with stage_scope(STAGE_REVIEW, max_seconds=30, max_output_tokens=1024, max_corrections=2):
            assert current_stage().name == STAGE_REVIEW
            assert stage_correction_limit(10) == 2
            assert stage_correction_limit(1) == 1
            assert stage_output_token_limit() == 1024
            with output_schema({"name": "x", "schema": {}}):
                # 调用方显式上限与阶段上限取更小值，阶段上限不会被调用方放大。
                assert stage_output_token_limit() == 1024
        assert stage_correction_limit(10) == 10


def test_corrections_exhausted_records_real_failure_with_reason():
    with execution_scope(60):
        with stage_scope(STAGE_TARGETED_TEST, max_seconds=60, max_output_tokens=512, max_corrections=2):
            attempts = []

            def bad_call(prompt):
                attempts.append(prompt)
                return '{"value": "not-an-int"}'

            with pytest.raises(Exception) as info:
                generate_object("prompt", bad_call, Answer)
        fault = info.value
        assert getattr(fault, "code", "") == "schema_invalid"
        assert fault.details["exhausted_by"] == "correction_limit"
        assert fault.details["rejected_count"] == 3      # 首次 + 2 次纠错
        assert len(attempts) == 3
        assert fault.issues and fault.issues[0]["type"]


def test_stage_skips_entirely_without_policy():
    clock = Clock()
    with execution_scope(60, clock=clock):
        with stage_window(STAGE_REPRODUCTION) as window:
            assert window is None
        assert stage_remaining_seconds() is None


def test_stage_remaining_is_bounded_by_both_window_and_task_budget():
    clock = Clock()
    with execution_scope(100, clock=clock):
        with stage_scope(STAGE_REVIEW, max_seconds=30, max_output_tokens=1024, max_corrections=1):
            assert stage_remaining_seconds() == pytest.approx(30)
            clock.advance(10)
            assert stage_remaining_seconds() == pytest.approx(20)
            clock.advance(15)
            assert stage_remaining_seconds() == pytest.approx(5)


def test_manifest_freezes_stage_policy_and_rejects_drift(tmp_path):
    from code_repair.execution_manifest import _stage_budget_snapshot, verify_stage_budget

    task = {"config": {"runtime_seconds": 600}, "state": {"remaining_budget": {"seconds": 600}}}
    frozen = _stage_budget_snapshot(task)
    assert frozen["total_seconds"] == 600
    manifest = {"stage_budget": frozen}
    policy = verify_stage_budget(task, manifest)
    assert policy.stage(STAGE_REVIEW) is not None

    # 配置被改过（新增覆盖项）时必须拒绝继续执行，而不是静默采用新策略。
    drifted = {"config": {"runtime_seconds": 600,
                          "stage_budget": {STAGE_REVIEW: {"max_output_tokens": 256}},
                          "stage_budget_snapshot": frozen},
               "state": {"remaining_budget": {"seconds": 600}}}
    with pytest.raises(Exception) as info:
        verify_stage_budget(drifted, manifest)
    assert getattr(info.value, "code", "") == "configuration_changed"

    # 清单里的快照被篡改时同样拒绝。
    tampered = json.loads(json.dumps(manifest))
    tampered["stage_budget"]["stages"][STAGE_REVIEW]["max_output_tokens"] = 1
    with pytest.raises(Exception) as info:
        verify_stage_budget(task, tampered)
    assert getattr(info.value, "code", "").startswith("configuration_changed")


def test_manifest_without_stage_budget_keeps_legacy_behavior():
    from code_repair.execution_manifest import verify_stage_budget

    task = {"config": {}, "state": {"remaining_budget": {"seconds": 100}}}
    assert verify_stage_budget(task, {}) is None


def test_stage_window_counts_requests_for_early_stop_evidence():
    clock = Clock()
    with execution_scope(60, clock=clock):
        with stage_scope(STAGE_SOURCE_SUMMARY, max_seconds=10, max_output_tokens=64, max_corrections=0) as window:
            assert isinstance(window, StageWindow)
            assert stage_remaining_seconds() == pytest.approx(10)
            clock.advance(10)
            assert stage_remaining_seconds() == 0.0
