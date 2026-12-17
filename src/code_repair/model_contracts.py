"""Strict model contracts; syntax/schema corrections are distinct from transport retries."""
from __future__ import annotations

import ast
import json
import re
import textwrap
from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from code_repair.resilience import (Fault, current, output_schema, trace, error_info,
                                    stage_correction_limit, stage_remaining_seconds)


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ClarifiableContract(Contract):
    clarification_required: bool
    clarification_reasons: list[str]
    # 本地小模型经常省略 question；空字符串与“无需澄清”语义一致。
    question: str = ""

    @model_validator(mode="after")
    def validate_clarification(self):
        reasons = [reason.strip() for reason in self.clarification_reasons]
        if self.clarification_required:
            if not self.question.strip() or not reasons or any(not reason for reason in reasons):
                raise ValueError("需要澄清时必须提供问题和具体未知项")
        elif self.question.strip() or reasons:
            raise ValueError("信息充分时 question 和 clarification_reasons 必须为空")
        return self


class ReproductionPlan(ClarifiableContract):
    revised_report: str
    steps: str
    reproduction_code: str

    @model_validator(mode="after")
    def validate_plan(self):
        if self.clarification_required == bool(self.reproduction_code.strip()):
            raise ValueError("需要澄清时复现脚本必须为空；否则必须提供脚本")
        return self


class FixedCommandReproductionPlan(ClarifiableContract):
    revised_report: str
    steps: str
    reproduction_code: str

    @model_validator(mode="after")
    def validate_fixed_command_plan(self):
        if self.reproduction_code.strip():
            raise ValueError("固定复现命令或非 Python 代码不能生成 Python 复现脚本")
        return self


class ReproductionComparison(ClarifiableContract):
    comparison: Literal["matched", "mismatch", "inconclusive"]
    conclusion: str
    evidence: str

    @model_validator(mode="after")
    def validate_comparison(self):
        if (self.comparison == "matched") == self.clarification_required:
            raise ValueError("仅无法确认或与报告不符时需要澄清")
        return self


class RegressionPlan(ClarifiableContract):
    test_body: str

    @model_validator(mode="after")
    def validate_test_body(self):
        if self.clarification_required == bool(self.test_body.strip()):
            raise ValueError("需要澄清时 test_body 必须为空；否则必须提供测试")
        return self


class AmbiguousTestWrapper(ValueError):
    """模型返回了测试函数外壳，但形态不属于可安全归一的受限子集。"""


def normalize_single_test_function(text):
    """只做 AST 识别，返回 (函数体, 是否从包装提取)；绝不执行输入字符串。

    仅接受单个无参数、无装饰器、无返回注解的顶层同步 test 函数。
    任何含糊形态抛 AmbiguousTestWrapper，交回原有有限纠错，不猜语义。
    """
    if not isinstance(text, str):
        raise AmbiguousTestWrapper("测试内容必须是字符串")
    source = textwrap.dedent(text).strip()
    if not source:
        raise AmbiguousTestWrapper("测试函数体为空")
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError) as error:
        # 语法错误仍由后续 compile 给出原有诊断，不在这里吞掉。
        raise SyntaxError(str(error)) from None
    leading_imports = []
    index = 0
    while index < len(tree.body) and isinstance(tree.body[index], (ast.Import, ast.ImportFrom)):
        leading_imports.append(tree.body[index])
        index += 1
    remaining = tree.body[index:]
    wrapper = len(remaining) == 1 and isinstance(remaining[0], ast.FunctionDef)
    nested_tests = [node for node in tree.body
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                    and node.name.startswith("test")]
    if not wrapper:
        if nested_tests:
            raise AmbiguousTestWrapper("只提供测试函数体，不要返回带额外顶层语句的完整测试定义")
        return source, False
    function = remaining[0]
    if not function.name.startswith("test"):
        raise AmbiguousTestWrapper("顶层函数不是测试函数")
    if function.decorator_list:
        raise AmbiguousTestWrapper("带装饰器的测试函数不能归一")
    arguments = function.args
    if (arguments.posonlyargs or arguments.args or arguments.vararg or arguments.kwonlyargs
            or arguments.kwarg or arguments.defaults
            or any(item is not None for item in arguments.kw_defaults)):
        raise AmbiguousTestWrapper("带 fixture 参数或默认值的测试函数不能归一")
    if function.returns is not None:
        raise AmbiguousTestWrapper("带返回注解的测试函数不能归一")
    if not function.body:
        raise AmbiguousTestWrapper("测试函数没有函数体")
    if any(isinstance(node, ast.AsyncFunctionDef) for node in ast.walk(function)):
        raise AmbiguousTestWrapper("含异步定义的测试函数不能归一")
    lines = source.splitlines()
    imports = ["\n".join(lines[node.lineno - 1:getattr(node, "end_lineno", node.lineno)])
               for node in leading_imports]
    first = function.body[0].lineno
    last = getattr(function.body[-1], "end_lineno", None) or function.body[-1].lineno
    function_body = textwrap.dedent("\n".join(lines[first - 1:last])).strip()
    body = "\n".join([*imports, function_body]).strip()
    if not body:
        raise AmbiguousTestWrapper("无法从测试函数提取函数体")
    return body, True


class CaseAssessment(Contract):
    case_id: str
    revision: int
    decision: Literal["applicable", "rejected", "inconclusive"]
    matched_conditions: list[str]
    conflicts: list[str]
    unknowns: list[str]


class SourceReplacement(Contract):
    path: str = Field(min_length=1, max_length=4096)
    old: str = Field(min_length=1, max_length=16_000)
    new: str = Field(min_length=1, max_length=16_000)

    @model_validator(mode="after")
    def validate_change(self):
        if not self.old.strip() or self.old == self.new:
            raise ValueError("替换必须包含原始代码和实际变更")
        return self


class AlternativePatch(Contract):
    diagnosis: str = Field(min_length=1, max_length=2000)
    patch_diff: str = Field(min_length=1, max_length=100000)


class PatchProposal(ClarifiableContract):
    alternatives: list[AlternativePatch] = Field(default_factory=list, max_length=2)
    diagnosis: str
    patch_diff: str = ""
    # 仅当服务端已定位到具体失败文件时允许；由程序在固定基线上重建完整候选。
    fragment_patch: str = ""
    replacement: SourceReplacement | None = None

    @model_validator(mode="after")
    def validate_proposal(self):
        representations = sum((bool(self.patch_diff.strip()), bool(self.fragment_patch.strip()),
                               self.replacement is not None))
        if self.clarification_required:
            if self.diagnosis.strip() or representations or self.alternatives:
                raise ValueError("需要澄清时诊断和补丁必须为空")
        elif not self.diagnosis.strip() or representations != 1:
            raise ValueError("须提供诊断，并从完整补丁、片段更正和精确替换中选择一种")
        return self


class RagPatchProposal(PatchProposal):
    case_assessments: list[CaseAssessment]


class ReadArguments(Contract):
    path: str = Field(min_length=1, max_length=4096)
    start_line: int | None = Field(default=None, ge=1)
    end_line: int | None = Field(default=None, ge=1)

    @field_validator("path")
    @classmethod
    def path_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("path 不能为空白字符串")
        return value

    @model_validator(mode="after")
    def validate_line_range(self):
        if (self.start_line is None) != (self.end_line is None):
            raise ValueError("start_line 和 end_line 必须同时提供")
        if self.start_line is not None and not 0 <= self.end_line - self.start_line <= 299:
            raise ValueError("行范围必须有效，单次 read_code 最多读取 300 行")
        return self


class SearchArguments(Contract):
    query: str = Field(min_length=1, max_length=2000)
    path: str = "."
    max_results: int = Field(default=50, ge=1, le=500)

    @field_validator("query", "path")
    @classmethod
    def strings_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("文本参数不能为空白字符串")
        return value


class RetrieveArguments(Contract):
    query: str = Field(min_length=1, max_length=10_000)
    limit: int = Field(default=5, ge=1, le=20)
    outcome: Literal["accepted", "rejected"] = "accepted"
    file_paths: list[str] = Field(default_factory=list, max_length=10)

    @field_validator("query")
    @classmethod
    def query_must_not_be_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("query 不能为空白字符串")
        return value

    @field_validator("file_paths")
    @classmethod
    def file_paths_must_be_relative(cls, value: list[str]) -> list[str]:
        for path in value:
            normalized = path.replace("\\", "/")
            if (not path.strip() or normalized.startswith("/") or re.match(r"^[A-Za-z]:", normalized)
                    or ".." in normalized.split("/")):
                raise ValueError("file_paths 必须是工作区内的相对路径")
        return value


class MemoryQuery(Contract):
    query: str = Field(min_length=1, max_length=240)


TOOL_ARGUMENTS = {
    "search_memory": MemoryQuery,
    "read_code": ReadArguments,
    "search_code": SearchArguments,
    "retrieve_repair_experience": RetrieveArguments,
}

FIXED_NODE_TOOLS = frozenset({"apply_patch", "run_tests"})
MODEL_TOOL_ALLOWLIST = frozenset(TOOL_ARGUMENTS)


class ToolObservation(Contract):
    schema_version: Literal[2] = 2
    tool: str
    group: Literal["inspect", "edit", "execute", "external"] | None = None
    access: Literal["read_only", "external_write", "fixed_node", "unavailable"]
    status: Literal["succeeded", "failed", "rejected"]
    executed: bool | None
    data: object = None
    error: dict | None = None
    progress_warning: dict | None = None
    truncated: bool = False

    @model_validator(mode="after")
    def classify_tool(self):
        from code_repair.tool_policy import tool_group

        self.group = tool_group(self.tool)
        return self


def tool_access(name, offered, external_write=None):
    if name in FIXED_NODE_TOOLS:
        return "fixed_node"
    if name not in offered:
        return "unavailable"
    return "external_write" if external_write and external_write(name) else "read_only"


def validate_tool_arguments(name, arguments, additional_names=()):
    """Validate one decoded tool call and return normalized arguments or safe field errors."""
    if name in FIXED_NODE_TOOLS:
        return None, {"code": "tool_fixed_execution_only", "category": "permission",
                      "message": "本地补丁和测试仅由固定工作流执行；请返回候选补丁，等待程序验证结果"}
    if name not in TOOL_ARGUMENTS and name not in additional_names:
        return None, {"code": "tool_not_allowed", "category": "permission", "message": "工具不在服务端授权列表中"}
    if name not in TOOL_ARGUMENTS:
        return dict(arguments), None
    try:
        return TOOL_ARGUMENTS[name].model_validate(arguments).model_dump(exclude_unset=True), None
    except ValidationError as error:
        issues = [{"path": list(item["loc"]), "type": item["type"], "message": item["msg"]}
                  for item in error.errors(include_input=False, include_url=False)]
        return None, {"code": "tool_arguments_invalid", "category": "validation",
                      "message": "工具参数未通过校验", "issues": issues}

def parse_object(text):
    if not isinstance(text, str):
        raise ValueError("回复必须是字符串")
    text = text.strip()
    match = re.fullmatch(r"(?P<fence>`{3,})(?:json)?\r?\n(?P<body>.*?)\r?\n(?P=fence)", text, re.DOTALL)
    if match:
        text = match.group("body")
    def unique(pairs):
        result = {}
        for k, v in pairs:
            if k in result:
                raise ValueError("JSON 对象包含重复字段")
            result[k] = v
        return result
    try:
        value = json.loads(text, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError("JSON 不允许 NaN 或 Infinity")))
    except json.JSONDecodeError as error:
        raise ValueError(f"未返回有效 JSON：第 {error.lineno} 行，第 {error.colno} 列") from None
    if not isinstance(value, dict):
        raise ValueError("模型回复必须是 JSON 对象")
    return value


def _corrections_exhausted(rejected, *, exhausted_by):
    """纠错用尽时保留真实失败：区分次数用尽与阶段预算不足，不伪装成成功或静默截断。"""
    last = rejected[-1] if rejected else None
    issues = (last or {}).get("issues", [])
    message = ("模型输出未通过校验，阶段时间预算不足，已停止纠错" if exhausted_by == "stage_budget"
               else "模型输出未通过校验，纠错次数已用尽")
    if issues:
        # 只带最后一条格式问题的说明，便于用户看到真实拒收原因。
        message += f"：{str(issues[-1].get('message') or '')[:200]}"
    fault = Fault("schema_invalid", message, category="validation",
                  next_action="检查输入与输出契约，补充信息后重试",
                  issues=issues,
                  causes=[item["cause"] for item in rejected][-3:],
                  details={"exhausted_by": exhausted_by, "rejected_count": len(rejected)})
    trace("model.output", "corrections_exhausted", fault=fault, decision="stop",
          details={"exhausted_by": exhausted_by, "rejected_count": len(rejected), "last_issues": issues})
    return fault


def generate_object(prompt, call, contract, *, validate=None, max_corrections=10,
                    max_output_tokens=None):
    original = prompt
    tokens = cost = 0
    input_tokens = output_tokens = 0
    cost_known = True
    # 阶段策略只能收紧纠错次数；未进入阶段时保持调用方原有默认值。
    max_corrections = stage_correction_limit(max_corrections)
    rejected_records = []
    expanded = False
    for correction in range(max_corrections + 1):
        if current():
            current().check()
        if correction:
            # 每次纠错都是一次额外模型请求，发送前先确认阶段窗口还留有额度。
            remaining = stage_remaining_seconds()
            if remaining is not None and remaining <= 0:
                raise _corrections_exhausted(rejected_records, exhausted_by="stage_budget")
        schema = {"name": contract.__name__, "schema": contract.model_json_schema()}
        ctx = current()
        start = len(ctx.receipts) if ctx else 0
        try:
            with output_schema(schema, max_output_tokens=max_output_tokens):
                response = call(prompt)
        except Fault as exc:
            # Only repeat a text proposal with a confirmed length stop, never a tool execution.
            receipt = ctx.receipts[-1] if ctx and len(ctx.receipts) > start else {}
            if (expanded or contract not in (PatchProposal, RagPatchProposal)
                    or exc.code != "model_incomplete" or not max_output_tokens
                    or receipt.get("finish_reason") not in ("length", "max_output_tokens")
                    or receipt.get("output_limit") != max_output_tokens or not receipt.get("complete")
                    or max_output_tokens >= 32768):
                raise
            expanded = True
            tokens += receipt["tokens"]
            input_tokens += receipt["input"]
            output_tokens += receipt["output"]
            cost_known = cost_known and receipt["cost"] is not None
            cost += receipt["cost"] or 0
            max_output_tokens = min(32768, max_output_tokens * 2)
            trace("model.output", "length_retry", details={"max_output_tokens": max_output_tokens})
            previous = ctx.expand_from
            ctx.expand_from = receipt["output_limit"]
            try:
                with output_schema(schema, max_output_tokens=max_output_tokens):
                    response = call(prompt + "\n上次回复达到长度限制。精简诊断，只返回一份完整、可应用的候选 JSON。")
            finally:
                ctx.expand_from = previous
        text = response if isinstance(response, str) else getattr(response, "text", None)
        tokens += getattr(response, "total_tokens", 0)
        input_tokens += getattr(response, "input_tokens", 0)
        output_tokens += getattr(response, "output_tokens", 0)
        charge = getattr(response, "cost_yuan", None)
        cost_known = cost_known and charge is not None
        cost += charge or 0
        try:
            data = contract.model_validate(parse_object(text)).model_dump()
            if validate:
                validate(data)
        except (ValueError, ValidationError, SyntaxError) as error:
            rejected = Fault("schema_invalid", "模型输出未通过校验", category="validation",
                             causes=[error_info(error, operation="model.output.validate")])
            if isinstance(error, ValidationError):
                issues = [{"path": list(item["loc"]), "type": item["type"], "message": item["msg"]}
                          for item in error.errors(include_input=False, include_url=False)]
            else:
                issues = [{"type": type(error).__name__, "message": str(error)[:500]}]
            trace("model.output", "schema_rejected", parameters={"contract": contract.__name__},
                  attempt=correction, fault=rejected, decision="regenerate" if correction < max_corrections else "stop")
            rejected_records.append({"contract": contract.__name__, "attempt": correction,
                                     "issues": issues, "cause": error_info(rejected)})
            if correction == max_corrections:
                raise _corrections_exhausted(rejected_records, exhausted_by="correction_limit") from None
            # Error fields do not echo invalid raw values; original task remains the source of truth.
            prompt = original + "\n服务端校验未通过。保持原任务不变，修正以下错误后重新返回完整 JSON：\n" + json.dumps(issues, ensure_ascii=False)
            continue
        # A completed transport alone is not a validated structured answer.
        role = getattr(response, "fast_role", None)
        if ctx and role == contract.__name__ and role in ctx.fast_history:
            ctx.fast_history[role]["accepted"] += 1
        return data, {
            "token_usage": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "total_tokens": tokens,
            },
            **({"estimated_cost": cost} if cost_known else {}),
        }
