"""为复现核对、定向测试、源码摘要和审查定义独立的阶段占用与输出需求。

阶段预算只约束各阶段自己的模型交互，不改变用户设定的总时间、Token 和修复次数上限。
阶段策略可以随任务冻结，保证同一任务在恢复执行时使用同一套阶段上限。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
import math


# 四个阶段的稳定名称；顺序即工作流中的先后顺序，越靠后的阶段越受前序阶段影响。
STAGE_REPRODUCTION = "baseline_reproduction"
STAGE_TARGETED_TEST = "targeted_test"
STAGE_SOURCE_SUMMARY = "source_summary"
STAGE_REVIEW = "review"

STAGE_ORDER = (STAGE_REPRODUCTION, STAGE_SOURCE_SUMMARY, STAGE_TARGETED_TEST, STAGE_REVIEW)

# 阶段策略版本；改动默认值或结构时递增，冻结清单据此判断历史任务是否可比较。
STAGE_POLICY_VERSION = 2


@dataclass(frozen=True)
class StageBudget:
    """单个阶段的上限；reserved_seconds 是其他阶段不得侵占的保留窗口。"""

    stage: str
    max_seconds: float
    max_output_tokens: int
    max_corrections: int
    reserved_seconds: float

    def to_dict(self) -> dict[str, object]:
        return {"stage": self.stage, "max_seconds": self.max_seconds,
                "max_output_tokens": self.max_output_tokens, "max_corrections": self.max_corrections,
                "reserved_seconds": self.reserved_seconds}

    @classmethod
    def from_dict(cls, value: dict) -> "StageBudget":
        return cls(stage=str(value["stage"]), max_seconds=float(value["max_seconds"]),
                   max_output_tokens=int(value["max_output_tokens"]),
                   max_corrections=int(value["max_corrections"]),
                   reserved_seconds=float(value["reserved_seconds"]))


@dataclass(frozen=True)
class StageBudgetPolicy:
    """四个阶段的整体策略；总时间预算只是推导基准，不被本策略改写。"""

    total_seconds: float
    stages: dict[str, StageBudget]

    def stage(self, name: str) -> StageBudget | None:
        return self.stages.get(name)

    def reserved_for_later_stages(self, stage: str, started: dict[str, bool]) -> float:
        """返回更靠后且尚未开始的保留阶段窗口总和，这些时间不能被当前阶段用掉。"""
        if stage not in STAGE_ORDER:
            return 0.0
        index = STAGE_ORDER.index(stage)
        total = 0.0
        for later in STAGE_ORDER[index + 1:]:
            if started.get(later):
                continue
            budget = self.stages.get(later)
            if budget is not None:
                total += budget.reserved_seconds
        return total

    def to_dict(self) -> dict[str, object]:
        return {"version": STAGE_POLICY_VERSION, "total_seconds": self.total_seconds,
                "stages": {name: budget.to_dict() for name, budget in self.stages.items()}}

    @classmethod
    def from_dict(cls, value: dict) -> "StageBudgetPolicy":
        return cls(total_seconds=float(value["total_seconds"]),
                   stages={name: StageBudget.from_dict(item) for name, item in value["stages"].items()})


# 默认阶段上限：秒数按总时间的比例推导并保留下限；输出上限按真实运行的观察值留出余量。
# 观察来源：2026-11-14 验收运行中 baseline_reproduction 阶段耗时 53.6 秒、结构化输出最大 7504 Token；
# validate_patch 阶段（含定向测试与审查）耗时 136.5 秒、结构化输出最大 8776 Token。
_DEFAULT_FRACTIONS = {
    STAGE_REPRODUCTION: (0.20, 60.0, 8192, 1, None),
    STAGE_SOURCE_SUMMARY: (0.075, 30.0, 512, 0, None),
    STAGE_TARGETED_TEST: (0.20, 60.0, 4096, 3, 0.0),
    STAGE_REVIEW: (0.20, 60.0, 16384, 3, 0.0),
}


def _positive(value: object, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"{label} 必须是有限数值")
    if float(value) <= 0:
        raise ValueError(f"{label} 必须大于 0")
    return float(value)


def _positive_int(value: object, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{label} 必须是正整数")
    return int(value)


def build_policy(total_seconds: float, overrides: dict | None = None) -> StageBudgetPolicy:
    """按总时间推导阶段上限；overrides 可逐阶段调整，不允许改动总预算本身。"""
    total = _positive(total_seconds, "总时间预算")
    overrides = overrides or {}
    if not isinstance(overrides, dict):
        raise ValueError("阶段预算覆盖必须是字典")
    unknown = sorted(set(overrides) - set(STAGE_ORDER))
    if unknown:
        raise ValueError(f"未知阶段：{'、'.join(unknown)}")
    # 短任务无法同时满足四个阶段的下限时，按比例缩放默认窗口，
    # 而不是让所有窗口都顶到总预算后由保留窗口检查直接失败。
    defaults = {
        name: min(max(_DEFAULT_FRACTIONS[name][1], total * _DEFAULT_FRACTIONS[name][0]), total)
        for name in STAGE_ORDER
    }
    default_sum = sum(defaults.values())
    if default_sum > total:
        scale = total / default_sum
        defaults = {name: seconds * scale for name, seconds in defaults.items()}
    stages: dict[str, StageBudget] = {}
    for name in STAGE_ORDER:
        fraction, floor_seconds, output_tokens, corrections, reserved = _DEFAULT_FRACTIONS[name]
        seconds = defaults[name]
        override = overrides.get(name) or {}
        if not isinstance(override, dict):
            raise ValueError(f"阶段 {name} 的覆盖必须是字典")
        unknown_keys = sorted(set(override) - {"max_seconds", "max_output_tokens", "max_corrections"})
        if unknown_keys:
            raise ValueError(f"阶段 {name} 不支持这些覆盖项：{'、'.join(unknown_keys)}")
        if "max_seconds" in override:
            seconds = min(_positive(override["max_seconds"], f"阶段 {name} 的 max_seconds"), total)
        if "max_output_tokens" in override:
            output_tokens = _positive_int(override["max_output_tokens"], f"阶段 {name} 的 max_output_tokens")
        if "max_corrections" in override:
            raw = override["max_corrections"]
            if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
                raise ValueError(f"阶段 {name} 的 max_corrections 必须是非负整数")
            corrections = int(raw)
        stages[name] = StageBudget(stage=name, max_seconds=seconds, max_output_tokens=output_tokens,
                                   max_corrections=corrections,
                                   reserved_seconds=0.0 if reserved is None else seconds)
    reserved_total = sum(budget.reserved_seconds for budget in stages.values())
    if reserved_total > total:
        # 显式放大某阶段窗口时，保留窗口按比例收缩到总预算以内；
        # 阶段 max_seconds 保持不变，仍由执行时的总时间闸门约束。
        factor = total / reserved_total
        stages = {name: replace(budget, reserved_seconds=budget.reserved_seconds * factor)
                  for name, budget in stages.items()}
    return StageBudgetPolicy(total_seconds=total, stages=stages)


def policy_from_dict(value: dict | None) -> StageBudgetPolicy | None:
    """从冻结清单读回阶段策略；旧任务没有该字段时返回 None，保持原行为。"""
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("阶段策略必须是字典")
    return StageBudgetPolicy.from_dict(value)


def reserved_for(policy: StageBudgetPolicy | None, stage: str, started: dict[str, bool] | None = None) -> float:
    """当前阶段必须让给后序未开始阶段的保留窗口总和；没有策略时为 0。"""
    if policy is None:
        return 0.0
    return policy.reserved_for_later_stages(stage, dict(started or {}))


def remaining_stage_seconds(policy: StageBudgetPolicy | None, stage: str, elapsed: float) -> float | None:
    """阶段窗口的剩余秒数；用于真实计时与模拟时钟共用同一条判断。"""
    if policy is None:
        return None
    budget = policy.stage(stage)
    if budget is None:
        return None
    return max(0.0, budget.max_seconds - elapsed)


def effective_corrections(policy: StageBudgetPolicy | None, stage: str, default: int) -> int:
    """阶段纠错次数上限；只能收紧调用方已有的默认值，不能放宽。"""
    if policy is None:
        return default
    budget = policy.stage(stage)
    return default if budget is None else min(default, budget.max_corrections)
