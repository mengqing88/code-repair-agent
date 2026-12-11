"""工具政策前置裁决：在执行任何工具之前给出稳定拒绝码和可读理由。

把原本散落在 allowlist、角色检查、Schema 校验和审批状态里的判定集中到一处，
统一固化工具、调用主体、任务路径、风险与策略版本。裁决只读服务端已确定的事实，
提示词与 UI 不能成为权限源；本模块不改变任何既有拒绝行为，只提供可核对的解释层。
"""
from __future__ import annotations

from dataclasses import dataclass, asdict
from typing import Mapping, Sequence

from code_repair.resilience import Fault, digest, trace

TOOL_POLICY_VERSION = 2


def tool_group(name: str) -> str | None:
    from code_repair.model_contracts import MODEL_TOOL_ALLOWLIST

    if name in MODEL_TOOL_ALLOWLIST:
        return "inspect"
    if name == "apply_patch":
        return "edit"
    if name == "run_tests":
        return "execute"
    if name.startswith("mcp__"):
        return "external"
    return None

# 稳定决策码：允许 / 禁用 / Schema 错误 / 角色越权 / 审批过期，以及其余已有类别。
ALLOW = "allow"
TOOL_DISABLED = "tool_disabled"
SCHEMA_INVALID = "schema_invalid"
ROLE_FORBIDDEN = "role_forbidden"
APPROVAL_EXPIRED = "approval_expired"
APPROVAL_REQUIRED = "approval_required"
APPROVAL_REJECTED = "approval_rejected"
SENSITIVE_INPUT = "sensitive_input"
NOT_AUTHORIZED = "not_authorized"
NO_PROGRESS = "no_progress"

# 决策码 -> (类别, 默认可读理由)。理由来自服务端策略，不由模型生成。
_DECISIONS: dict[str, tuple[str, str]] = {
    ALLOW: ("ok", "工具、用户、任务路径和风险均通过服务端政策检查，允许执行。"),
    TOOL_DISABLED: ("permission", "工具未连接或未列入服务端 allowlist，已禁用。"),
    SCHEMA_INVALID: ("validation", "工具参数未通过服务端 Schema 或本地业务约束。"),
    ROLE_FORBIDDEN: ("permission", "当前代理角色未被授予调用该工具的权限。"),
    APPROVAL_EXPIRED: ("permission", "外部写操作的审批已过期，请刷新任务后重新申请。"),
    APPROVAL_REQUIRED: ("permission", "外部写操作尚未获得针对本次具体动作的审批。"),
    APPROVAL_REJECTED: ("permission", "用户已拒绝此项外部写操作。"),
    SENSITIVE_INPUT: ("permission", "工具参数或目标路径包含敏感信息，已阻止发送。"),
    NOT_AUTHORIZED: ("permission", "调用主体与任务归属不匹配，或缺少有效外部操作授权。"),
    NO_PROGRESS: ("validation", "工具动作与结果反复重复且没有新证据，已暂停以避免无进展循环。"),
}

# 每个稳定码对应的既有 Fault code，保证裁决层不改变既有拒绝语义。
_FAULT_CODES: dict[str, str] = {
    TOOL_DISABLED: "permission_denied",
    SCHEMA_INVALID: "mcp_arguments_invalid",
    ROLE_FORBIDDEN: "agent_tool_forbidden",
    APPROVAL_EXPIRED: "tool_authorization_stale",
    APPROVAL_REQUIRED: "tool_authorization_required",
    APPROVAL_REJECTED: "tool_authorization_rejected",
    SENSITIVE_INPUT: "sensitive_external_input",
    NOT_AUTHORIZED: "permission_denied",
    NO_PROGRESS: "agent_no_progress",
}

# 冻结进裁决的字段顺序固定，便于逐字比对。
_CONTEXT_FIELDS = ("tool", "principal", "task_id", "task_path", "risk", "policy_version")


@dataclass(frozen=True)
class ToolPolicyContext:
    """一次裁决所固化的服务端事实，全部来自调用方传入的已确定状态。"""

    tool: str
    principal: str
    task_id: str
    task_path: str
    risk: str
    policy_version: int = TOOL_POLICY_VERSION

    def as_dict(self) -> dict[str, object]:
        return asdict(self)


@dataclass(frozen=True)
class ToolPolicyDecision:
    """前置裁决结果：稳定码、可读理由与固化上下文摘要。"""

    code: str
    reason: str
    category: str
    allowed: bool
    context: ToolPolicyContext
    context_fingerprint: str

    @property
    def action(self) -> str:
        if self.allowed:
            return "allow"
        return "ask" if self.code == APPROVAL_REQUIRED else "deny"

    def as_dict(self) -> dict[str, object]:
        return {
            "action": self.action,
            "code": self.code,
            "reason": self.reason,
            "category": self.category,
            "allowed": self.allowed,
            "context": self.context.as_dict(),
            "context_fingerprint": self.context_fingerprint,
        }


def build_context(*, tool: str, principal: str, task_id: str, task_path: str,
                  risk: str, policy_version: int = TOOL_POLICY_VERSION) -> ToolPolicyContext:
    return ToolPolicyContext(str(tool), str(principal), str(task_id), str(task_path),
                             str(risk), int(policy_version))


def context_fingerprint(context: ToolPolicyContext) -> str:
    return digest({field: getattr(context, field) for field in _CONTEXT_FIELDS})


def decide(context: ToolPolicyContext, *, enabled: bool = True, role_allowed: bool = True,
           schema_valid: bool = True, sensitive: bool = False,
           authorization: str = "none", next_action: str = "") -> ToolPolicyDecision:
    """按固定优先级裁决，先于任何工具副作用。

    优先级：禁用 > 角色越权 > 敏感输入 > Schema 错误 > 审批状态 > 允许。
    审批只在需要外部写的工具上要求；只读工具不受 approval 参数影响。
    """
    if not enabled:
        code = TOOL_DISABLED
    elif not role_allowed:
        code = ROLE_FORBIDDEN
    elif sensitive:
        code = SENSITIVE_INPUT
    elif not schema_valid:
        code = SCHEMA_INVALID
    elif context.risk == "external_write" and authorization in ("expired", "stale"):
        code = APPROVAL_EXPIRED
    elif context.risk == "external_write" and authorization == "rejected":
        code = APPROVAL_REJECTED
    elif context.risk == "external_write" and authorization in ("none", "pending"):
        code = APPROVAL_REQUIRED
    elif context.risk == "external_write" and authorization != "approved":
        code = NOT_AUTHORIZED
    else:
        code = ALLOW
    category, default_reason = _DECISIONS[code]
    fingerprint = context_fingerprint(context)
    decision = ToolPolicyDecision(code, default_reason, category, code == ALLOW,
                                  context, fingerprint)
    record_decision(decision, next_action=next_action)
    return decision


def record_decision(decision, *, next_action=""):
    context = decision.context
    trace("tool.policy", "decided", decision=decision.code,
          details={"action": decision.action, "group": tool_group(context.tool),
                   "reason": decision.reason, "next_action": next_action or _next_action(decision.code),
                   "policy_version": context.policy_version, "risk": context.risk,
                   "context_fingerprint": decision.context_fingerprint})


def _next_action(code: str) -> str:
    return {
        ALLOW: "无需操作。",
        TOOL_DISABLED: "请检查 MCP 配置中的 allowlist 与服务连接状态。",
        SCHEMA_INVALID: "请按工具 Schema 修正参数后重试。",
        ROLE_FORBIDDEN: "请改用具备相应角色的节点，或由服务端调整角色白名单。",
        APPROVAL_EXPIRED: "请在任务界面刷新并重新批准本次外部写操作。",
        APPROVAL_REQUIRED: "请核对工具、目标与完整参数后批准本次操作。",
        APPROVAL_REJECTED: "本次操作已被拒绝；如仍需执行，请新建任务。",
        SENSITIVE_INPUT: "请移除凭据或敏感路径后重试。",
        NOT_AUTHORIZED: "请由任务所有者重新发起该操作。",
        NO_PROGRESS: "请补充新线索，或说明需要改变的排查方向。",
    }.get(code, "检查任务记录后重试")


def raise_for(decision: ToolPolicyDecision, *, next_action: str = "", issues: Sequence | None = None,
              operation_id: str | None = None) -> None:
    """把非允许裁决转成既有 Fault，保持调用方与既有测试的错误码不变。"""
    if decision.allowed:
        return
    fault_code = _FAULT_CODES.get(decision.code, "permission_denied")
    raise Fault(fault_code, decision.reason, category=decision.category,
                next_action=next_action or _next_action(decision.code),
                operation_id=operation_id, issues=list(issues or []),
                details={"policy_code": decision.code,
                         "policy_version": decision.context.policy_version,
                         "policy_reason": decision.reason,
                         "context_fingerprint": decision.context_fingerprint})


def from_fault(fault: Fault, context: ToolPolicyContext) -> ToolPolicyDecision:
    """为已有拒绝路径补出稳定码，避免在多个入口重复维护解释。"""
    code = getattr(fault, "code", "")
    mapping = {
        "permission_denied": NOT_AUTHORIZED,
        "sensitive_external_path": SENSITIVE_INPUT,
        "sensitive_external_input": SENSITIVE_INPUT,
        "mcp_arguments_invalid": SCHEMA_INVALID,
        "agent_tool_forbidden": ROLE_FORBIDDEN,
        "tool_authorization_stale": APPROVAL_EXPIRED,
        "tool_authorization_required": APPROVAL_REQUIRED,
        "tool_authorization_rejected": APPROVAL_REJECTED,
        "tool_authorization_missing": NOT_AUTHORIZED,
        "agent_no_progress": NO_PROGRESS,
    }
    stable = mapping.get(code, NOT_AUTHORIZED)
    # 保留既有可读理由；稳定码与固化上下文来自服务端，不覆盖原始 message。
    category, _ = _DECISIONS[stable]
    return ToolPolicyDecision(stable, str(fault), category, False, context,
                              context_fingerprint(context))


def authorization_status(record: Mapping | None, *, now: float) -> str:
    """把审批记录归一为裁决层可判定的状态，过期一律按 expired 处理。"""
    if not record:
        return "none"
    status = str(record.get("status") or "none")
    if status in ("pending", "approved") and float(record.get("expires_at", 0)) <= now:
        return "expired"
    return status
