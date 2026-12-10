"""Read-only repair plan preview.

The plan is built from server-owned, frozen task configuration only. It never
calls a model, applies a patch, runs a test, writes a file or performs an
external write. Report text is treated as untrusted data: anything extracted
from it is recorded as an assumption, never as an instruction or a fact.

Two entry points share one contract:

* ``build_plan`` works on a whitelisted projection of a draft task input and is
  used by the stateless preview endpoint.
* ``plan_for_manifest`` rebuilds the same plan from a frozen execution manifest
  and binds it to that manifest's hash, so the plan can be checked against the
  task evidence after creation.
"""
from __future__ import annotations

import re

from code_repair.resilience import digest


PLAN_VERSION = "repair-plan-1"

# Only these fields may enter a plan. Source contents, local paths and upload
# payloads are excluded so a preview can never become a repository read or leak
# uploaded code into a response that is cached or logged outside the task.
PLAN_INPUT_FIELDS = (
    "source_type", "error_report", "test_target", "test_targets", "language",
    "revision", "test_command", "reproduce_command", "regression_command",
    "runtime_seconds",
)

_AMBIGUOUS = re.compile(
    r"可能|大概|也许|似乎|不确定|有时候|有时|偶尔|疑似|maybe|perhaps|sometimes|unclear",
    re.IGNORECASE)
_SOURCE_PATH = re.compile(
    r"[\w./\\-]+\.(?:py|js|ts|jsx|tsx|java|go|rs|rb|php|cs|c|cpp|h)\b", re.IGNORECASE)
_SHA256 = re.compile(r"[a-f0-9]{64}")


def frozen_projection(task_input):
    """Whitelist a frozen task input down to what a read-only plan may show."""
    if not isinstance(task_input, dict):
        raise ValueError("任务输入必须是键值结构")
    return {key: task_input[key] for key in PLAN_INPUT_FIELDS
            if key in task_input and task_input[key] not in (None, "", [])}


def _targets(task_input):
    raw = task_input.get("test_targets") or task_input.get("test_target") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(item).strip() for item in raw if str(item).strip()]


def _scope_paths(targets):
    # "." is the server default for a whole-project run, not a module boundary.
    return [item for item in targets if item not in (".", "./")]


def classify_complexity(report: str, paths):
    """Deterministic triage; no model call and no repository access."""
    mentioned = sorted(set(_SOURCE_PATH.findall(report or "")))
    scope = _scope_paths(list(paths))
    signals = []
    if len(scope) > 1 or len(mentioned) > 1:
        signals.append("multiple_source_paths")
    if _AMBIGUOUS.search(report or ""):
        signals.append("uncertain_expected_behavior")
    if "multiple_source_paths" in signals:
        complexity = "cross_module"
    elif "uncertain_expected_behavior" in signals:
        complexity = "ambiguous"
    else:
        complexity = "simple"
    return complexity, mentioned, tuple(signals)


def build_plan(task_input, *, task_id=None, manifest_sha256=None,
               input_sha256=None, clarifications=()):
    """Create a versioned, hash-bound plan from a frozen task input projection."""
    projection = frozen_projection(task_input)
    report = str(projection.get("error_report") or "")
    targets = _targets(projection)
    complexity, mentioned, signals = classify_complexity(report, targets)
    language = str(projection.get("language") or "auto")
    source_type = str(projection.get("source_type") or "unknown")
    revision = str(projection.get("revision") or "")
    commands = {
        "test": str(projection.get("test_command") or ""),
        "reproduce": str(projection.get("reproduce_command") or ""),
        "regression": str(projection.get("regression_command") or ""),
    }

    facts = [
        f"代码来源类型：{source_type}",
        f"语言配置：{language}",
        f"任务时限：{projection.get('runtime_seconds', 18_000.0)} 秒",
        "权限、可改路径与执行命令由服务端在任务创建时冻结，计划不授权任何操作",
        "补丁应用、测试执行与审查仍由固定节点执行，计划阶段不执行任何命令",
    ]
    if revision:
        facts.append(f"固定版本：{revision}")
    if _scope_paths(targets):
        facts.append(f"冻结测试目标：{', '.join(targets)}")
    else:
        facts.append("未显式指定测试目标，执行时使用服务端默认测试范围")
    for name, value in commands.items():
        if value:
            facts.append(f"冻结{name}命令：{value}")

    assumptions = []
    if mentioned:
        assumptions.append(f"报告提到的文件：{', '.join(mentioned)}；这些路径尚未由程序核实")
    if "uncertain_expected_behavior" in signals:
        assumptions.append("报告含不确定表述，尚不能确认可复现输入与预期输出")
    if not assumptions:
        assumptions.append("报告未额外声明可核验的假设")

    needed = []
    if "uncertain_expected_behavior" in signals:
        needed.append("请确认可复现的输入、实际输出与期望输出")
    if "multiple_source_paths" in signals:
        needed.append("请确认跨模块修改是否属于同一缺陷范围")
    if not needed:
        needed.append("无需补充澄清：现有输入已能进入固定验证流程")

    goal = " ".join(report.split())[:200] or "按用户原始报告修复缺陷"
    plan = {
        "plan_version": PLAN_VERSION,
        "task_id": task_id,
        "execution_manifest_sha256": manifest_sha256,
        "goal": goal,
        "goal_source": "untrusted_user_report_excerpt",
        "complexity": complexity,
        "complexity_signals": list(signals),
        "facts": facts,
        "assumptions": assumptions,
        "change_scope": {
            "test_targets": targets,
            "language": language,
            "editable_paths": "由服务端在任务创建时按输入快照冻结，计划不自行推断",
            "note": "模型不能扩大可改范围或改写冻结命令",
        },
        "verification_commands": {**commands, "will_execute_now": False},
        "clarifications_needed": needed,
        "clarifications": [str(item) for item in clarifications],
        "original_clarifications_needed": list(needed),
        "corrections": [],
        "supersedes_plan_sha256": None,
        "input_sha256": input_sha256 or digest(projection),
        "side_effects": "none: read-only preview, no patch, test, model call or external write",
        "report_is_untrusted_data": True,
    }
    plan["plan_sha256"] = digest({key: value for key, value in plan.items() if key != "plan_sha256"})
    return plan


def verify_plan(plan):
    """Recompute the plan digest; reject a client-supplied plan that was edited."""
    if not isinstance(plan, dict) or plan.get("plan_version") != PLAN_VERSION:
        return False
    expected = plan.get("plan_sha256")
    if not isinstance(expected, str) or not _SHA256.fullmatch(expected):
        return False
    return digest({key: value for key, value in plan.items() if key != "plan_sha256"}) == expected


def apply_correction(plan, correction: str):
    """Return a new plan that keeps the original facts and records the correction."""
    if not isinstance(correction, str) or not correction.strip():
        raise ValueError("更正内容不能为空")
    if not verify_plan(plan):
        raise ValueError("计划摘要或版本不匹配，不能作为更正基线")
    text = " ".join(correction.split())[:4000]
    history = list(plan.get("corrections", []))
    updated = dict(plan)
    updated["corrections"] = [*history, {"index": len(history) + 1, "text": text}]
    updated["clarifications"] = [*plan.get("clarifications", []), text]
    updated["original_clarifications_needed"] = list(
        plan.get("original_clarifications_needed", plan.get("clarifications_needed", [])))
    updated["clarifications_needed"] = []
    updated["facts"] = list(plan["facts"])
    updated["assumptions"] = list(plan["assumptions"])
    updated["supersedes_plan_sha256"] = plan["plan_sha256"]
    updated["plan_sha256"] = digest(
        {key: value for key, value in updated.items() if key != "plan_sha256"})
    return updated


def validate_confirmed_plan(plan, task_input):
    """Accept only an unbound preview plan that matches the frozen task input."""
    if not verify_plan(plan):
        raise ValueError("已确认计划摘要与内容不一致，不能作为提交依据")
    if plan.get("task_id") is not None or plan.get("execution_manifest_sha256") is not None:
        raise ValueError("只能提交未绑定任务的预览计划")
    if plan.get("bound_to"):
        raise ValueError("已绑定执行清单的计划不能作为新任务的确认版本")
    if plan.get("verification_commands", {}).get("will_execute_now") is not False:
        raise ValueError("计划阶段不得声明执行命令")
    expected = digest(frozen_projection(task_input))
    if plan.get("input_sha256") != expected:
        raise ValueError("任务输入已变化，请重新生成计划后再确认")
    return plan


def bind_confirmed_plan(plan, *, task_id, manifest_sha256, confirmed_at):
    """Bind a user-confirmed preview plan to the persisted task evidence."""
    bound = dict(plan)
    bound["task_id"] = task_id
    bound["execution_manifest_sha256"] = manifest_sha256
    bound["bound_to"] = "user_confirmed_frozen_execution_manifest"
    bound["confirmed_at"] = confirmed_at
    bound["user_confirmed_plan_sha256"] = plan["plan_sha256"]
    bound["plan_sha256"] = digest(
        {key: value for key, value in bound.items() if key != "plan_sha256"})
    return bound


def verify_bound_plan(plan, *, task_id, manifest_sha256):
    """Check a stored confirmed plan before returning it as task evidence."""
    if not verify_plan(plan):
        raise ValueError("已确认计划摘要与内容不一致")
    if plan.get("task_id") != task_id:
        raise ValueError("已确认计划与任务标识不一致")
    if plan.get("execution_manifest_sha256") != manifest_sha256:
        raise ValueError("已确认计划与执行清单摘要不一致")
    if plan.get("bound_to") != "user_confirmed_frozen_execution_manifest":
        raise ValueError("计划不是用户确认的持久化版本")
    return plan


def plan_for_manifest(manifest, *, task_id=None, manifest_sha256=None):
    """Rebuild a plan from a frozen execution manifest, bound to its evidence.

    ``task.input`` is the protected, persisted request and ``task.input_sha256``
    is the digest of the original request. They can differ when redaction
    happened, so the manifest digest is carried through as-is rather than
    recomputed from the protected copy.
    """
    if not isinstance(manifest, dict):
        raise ValueError("执行清单格式无效")
    task = manifest.get("task")
    if not isinstance(task, dict) or not isinstance(task.get("input"), dict):
        raise ValueError("冻结执行清单缺少任务输入")
    input_sha256 = task.get("input_sha256")
    if not isinstance(input_sha256, str) or not _SHA256.fullmatch(input_sha256):
        raise ValueError("冻结执行清单缺少输入摘要")
    if not isinstance(manifest_sha256, str) or not _SHA256.fullmatch(manifest_sha256 or ""):
        raise ValueError("冻结执行清单摘要无效")
    plan = build_plan(task["input"], task_id=task_id, manifest_sha256=manifest_sha256,
                      input_sha256=input_sha256)
    plan["input_was_redacted"] = bool(task.get("input_was_redacted"))
    plan["bound_to"] = "frozen_execution_manifest"
    plan["plan_sha256"] = digest(
        {key: value for key, value in plan.items() if key != "plan_sha256"})
    return plan
