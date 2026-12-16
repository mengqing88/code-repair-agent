"""Executable, operator-confirmed rules shared by all verification targets."""
from __future__ import annotations

import json
import random
from pathlib import PurePosixPath
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator, model_serializer, model_validator

from code_repair.contract_checks import PROPERTIES, oracle, property_cases, sample
from code_repair.model_contracts import Contract, generate_object
from code_repair.multi_agent import AgentRole, agent_turn
from code_repair.resilience import digest


class Target(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    language: Literal["python", "javascript", "typescript"]
    path: str = Field(max_length=240, pattern=r"^[\w ./-]+$")
    function: str = Field(pattern=r"^[a-zA-Z_]\w{0,79}$")
    via_http: bool = False

    @field_validator("path")
    @classmethod
    def relative(cls, value):
        path = PurePosixPath(value)
        if (path.is_absolute() or str(path) != value
                or any(part.startswith(".") or part != part.strip() for part in path.parts)):
            raise ValueError("目标必须是仓库内的相对路径")
        return value

    @model_validator(mode="after")
    def validate_runtime(self):
        suffixes = {"python": (".py",), "javascript": (".js", ".mjs", ".cjs"),
                    "typescript": (".ts", ".mts", ".cts")}
        if not self.path.endswith(suffixes[self.language]):
            raise ValueError("模块路径与运行语言不匹配")
        if self.via_http and self.language == "python":
            raise ValueError("HTTP 客户端需使用 JavaScript 或 TypeScript")
        return self


class NeutralInsertion(BaseModel):
    """An operator-confirmed list element that must not affect a function's return value."""
    model_config = ConfigDict(extra="forbid", strict=True)
    target_index: int = Field(ge=0, lt=8)
    function: str = Field(pattern=r"^[a-zA-Z_]\w{0,79}$")
    args: list[JsonValue] = Field(min_length=1, max_length=12)
    argument_index: int = Field(ge=0, lt=12)
    item: JsonValue

    def inputs(self):
        index = self.argument_index
        if index >= len(self.args) or not isinstance(self.args[index], list):
            raise ValueError("中性元素只能插入列表参数")
        items = self.args[index]
        batch = [self.args]
        for pos in sorted({0, len(items) // 2, len(items)}):
            args = self.args.copy()
            args[index] = items[:pos] + [self.item] + items[pos:]
            if args not in batch:
                batch.append(args)
        return batch


class VerificationPlan(BaseModel):
    """The API caller supplies the contract. Repository text cannot enable a runner."""
    model_config = ConfigDict(extra="forbid", strict=True)
    targets: list[Target] = Field(min_length=1, max_length=8)
    rule: Literal["less_equal", "integer_range", "order_discount", "item_discount", "ask_discount",
                  "sort_ascending", "unique_stable", "json_roundtrip", "idempotent_int", "monotone_int", "reject_negative"]
    lower: int = Field(default=1, ge=-1000000000, le=1000000000)
    upper: int = Field(default=100000000, ge=-1000000000, le=1000000000)
    example: list[int] = Field(default_factory=list, max_length=100)
    service: Target | None = None
    simplify: bool = True
    compile_typescript: bool = False
    node_tests: list[str] = Field(default_factory=list, max_length=8)
    neutral_insertions: list[NeutralInsertion] = Field(default_factory=list, max_length=8)

    @model_serializer(mode="wrap")
    def serialize_plan(self, handler):
        data = handler(self)
        if not self.neutral_insertions:
            data.pop("neutral_insertions", None)  # Preserve previously frozen contract digests.
        return data

    @model_validator(mode="after")
    def valid(self):
        for check in self.neutral_insertions:
            if check.target_index >= len(self.targets):
                raise ValueError("中性元素检查必须引用已授权的目标")
            if len(json.dumps(check.inputs(), allow_nan=False)) > 8192:
                raise ValueError("中性元素检查输入过大")
        if self.compile_typescript and not any(t.language == "typescript" for t in self.targets):
            raise ValueError("编译需要 TypeScript 入口")
        for name in self.node_tests:
            path = PurePosixPath(name)
            if (path.is_absolute() or str(path) != name or any(part.startswith((".", "-")) for part in path.parts)
                    or not name.endswith((".test.js", ".test.mjs", ".test.cjs", ".test.ts"))
                    or "\\" in name or ":" in name or len(name) > 240):
                raise ValueError("Node 测试需使用仓库内的 .test.js / .test.ts 文件")
        if self.lower >= self.upper:
            raise ValueError("下界必须小于上界")
        if len({(t.path, t.function, t.via_http) for t in self.targets}) != len(self.targets):
            raise ValueError("验证目标重复")
        if any(t.via_http for t in self.targets) != bool(self.service):
            raise ValueError("HTTP 客户端和服务必须成对提供")
        if self.service and self.service.language != "python":
            raise ValueError("服务入口应为 Python HTTPServer 工厂函数")
        if any(x < 0 or x > 100000000 for x in self.example):
            raise ValueError("订单金额须以非负整数分表示")
        return self


class Design(Contract):
    focus: Literal["near", "wide"]
    rule: str
    boundary: Literal["equality", "limits", "rounding"]
    rationale: str = Field(min_length=1, max_length=500)


def design_cases(state, plan, call):
    boundary = {"less_equal": "equality", "integer_range": "limits"}.get(plan.rule, "rounding")
    def validate(value):
        if value["rule"] != plan.rule or value["boundary"] != boundary:
            raise ValueError("设计必须匹配已确认的规则和边界")
    prompt = (
        "你是独立测试设计员。根据操作者确认的契约选择边界并说明理由。"
        "less_equal 对应 equality，integer_range 对应 limits，折扣对应 rounding。"
        "返回 rule、boundary、focus、rationale。选择 near 对小数值和边界附近加密，"
        "或 wide 检查大跨度输入，解释选择，不生成脚本或具体答案。\n"
        + plan.model_dump_json(exclude={"targets", "service", "neutral_insertions"})
    )
    with agent_turn(AgentRole.TEST_DESIGNER, state, node="test_design"):
        budget = state.get("remaining_budget") or {}
        roomy = budget.get("tokens", 0) >= 65536 and budget.get("seconds", 0) >= 180
        return generate_object(prompt, call, Design, validate=validate, max_corrections=1,
                               max_output_tokens=8192 if roomy else 4096)


def expected(plan, args):
    if plan.rule in PROPERTIES:
        return oracle(plan.rule, args)
    if plan.rule == "less_equal":
        return args[0] <= args[1]
    if plan.rule == "integer_range":
        return plan.lower <= args[0] <= plan.upper
    if plan.rule == "item_discount":
        return sum((price + 5) // 10 for price in args[0])
    if plan.rule == "order_discount":
        return (sum(args[0]) + 5) // 10
    raise ValueError("折扣取整规则待确认")


def public_cases(plan):
    if plan.rule in PROPERTIES:
        return property_cases(plan.rule, 2) + ([[0]] if plan.rule in ("reject_negative", "idempotent_int") else [])
    if plan.rule == "less_equal":
        return [[2, 2], [1, 2], [3, 2]]
    if plan.rule == "integer_range":
        return [[x] for x in (plan.lower - 1, plan.lower, plan.upper, plan.upper + 1)]
    return [[plan.example], [[5, 5]]] if plan.example and plan.example != [5, 5] else [[[5, 5]], [[10, 20]]]


def fresh_cases(plan, seed, excluded, focus="wide", *, excluded_hashes=()):
    rng = random.Random(seed)
    cases = []
    seen = set(excluded_hashes) | {digest(row) for row in excluded}
    for index in range(64):
        args = sample(plan, rng, index, focus)
        if digest(args) not in seen:
            cases.append(args)
            seen.add(digest(args))
        if len(cases) == 9:
            break
    return cases


def smaller_order(prices, reproduces, limit=12):
    """Bounded delta debugging. Only keep deletions preserving the original failure."""
    current = list(prices)
    width = len(current) // 2
    while width and limit:
        for start in range(0, len(current), width):
            trial = current[:start] + current[start + width:]
            if not trial:
                continue
            limit -= 1
            if reproduces(trial):
                current = trial
                break
            if not limit:
                break
        else:
            width //= 2
    return current
