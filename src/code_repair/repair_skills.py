"""Trusted prompt fragments selected only from task metadata. No repository discovery."""
from dataclasses import dataclass
from typing import Callable

from code_repair.resilience import trace


@dataclass(frozen=True)
class Skill:
    name: str
    applies: Callable[[dict], bool]
    load: Callable[[dict], str]


def _fragment(state):
    scope = state.get("patch_correction_scope") or {}
    if not scope or scope.get("ambiguous") is not False:
        return "仅提交完整修改，不要输出 fragment_patch。"
    return ("已定位失败文件。可把 failed_paths 中一个文件的修改写入 fragment_patch，留空 patch_diff。"
            "程序保留其余文件并从原始基线重建。不得新增、重命名或改动其他文件。范围不确定时提交完整补丁。")


def _contract(plan):
    rule = plan.get("rule")
    guidance = {
        "integer_range": "范围两端均包含，检查上下界及相邻值。",
        "less_equal": "不超过包含相等，核对临界值。",
        "order_discount": "按整单计算 10% 折扣并按分四舍五入。",
        "item_discount": "逐项计算 10% 折扣并按分四舍五入，再求和。",
        "unique_stable": "去重需保留首次出现顺序，核对空输入及零值。",
        "idempotent_int": "核对一次与重复应用的结果是否一致。",
    }
    return guidance.get(rule, "")


def _counterexample(state):
    failure = (state.get("verification_history") or [{}])[-1].get("violation") or {}
    if failure.get("expected_by") == "neutral_insertion":
        return "对照 reference_args 和 args，定位新增元素从哪个分支开始改变结果，保留原有非中性输入的行为。"
    if failure.get("repeated"):
        return "同一反例已再次触发，检查入口之外的共享实现及调用链，避免仅对具体样例特判。"
    return "按 previous_adversarial_review 的 findings 和源码定位问题，保留原有正常行为并复验反例。"


CATALOG = (
    Skill("contract", lambda s: bool(s.get("verification")), lambda s: _contract(s["verification"])),
    Skill("neutral", lambda s: bool((s.get("verification") or {}).get("neutral_insertions")),
          lambda _: "按 neutral_insertions 的参数索引插入 item，逐个核对业务函数返回值不变。"),
    Skill("http", lambda s: bool((s.get("verification") or {}).get("service")),
          lambda _: "核对客户端序列化、路由、服务端状态与响应。保留真实 HTTP 调用，不能用本地计算冒充联调。"),
    Skill("retry", lambda s: bool(s.get("patch_diff") or s.get("last_error")),
          lambda _: "验证后工作区已恢复到同一基线，不能在旧补丁上追加修改。根据失败证据调整方案。"),
    Skill("review", lambda s: bool(s.get("adversarial_review")), _counterexample),
    Skill("git", lambda s: (s.get("error_info") or {}).get("code") == "patch_invalid",
          lambda _: "按 previous_application_error.details.baseline_evidence 逐字核对原始上下文。"),
    Skill("fragment", lambda s: bool(s.get("patch_correction_scope")), _fragment),
)


def proposal_guidance(state):
    """Select trusted metadata before loading the applicable instructions and recovery details."""
    guides = {skill.name: skill.load(state) for skill in CATALOG if skill.applies(state)}
    if "fragment" not in guides:
        guides["patch"] = "仅提交完整修改，不要输出 fragment_patch。"
    selected = {name: text for name, text in guides.items() if text}
    text = "".join(selected.values())
    trace("repair.skills", "selected", details={"guides": list(selected), "chars": len(text)})
    return text
