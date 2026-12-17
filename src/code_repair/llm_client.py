"""Read model configuration and call Responses or Chat Completions; share all workflow guards."""

# math：检查向量中的数字是否为有限值；os：读取进程环境变量；sys：访问标准错误流。
import math
import os
import sys
import json
import time
from functools import lru_cache
from contextlib import contextmanager
from contextvars import ContextVar
# dataclass：定义不可变的模型调用结果，集中保存回复和用量统计。
from dataclasses import dataclass
# Path：表示文件路径；urlsplit：拆分地址，检查 API 地址的协议和主机部分。
from pathlib import Path

from code_repair.paths import PROJECT_ROOT
from typing import Mapping, Sequence
from urllib.parse import urlsplit

# dotenv_values：读取 .env 的键值对，返回字典，不修改当前进程的环境变量。
from code_repair.runtime_config import load_settings, setting
from code_repair.personal_memory import memory_instructions
from code_repair.input_protection import protect_input, model_options
from code_repair.chat_completions import api_style, schema_mode, chat_request, responses_view
# OpenAI：兼容接口客户端；其他三个类分别表示连接失败、HTTP 错误和请求超时。
from openai import APIConnectionError, APIStatusError, APITimeoutError, OpenAI
from code_repair.resilience import (Fault, bounded_timeout, call_with_retry, charge_usage, current,
                        retry_after_seconds, schema_context, output_token_limit, error_info, traced_call, trace,
                        current_stage, stage_before_request, stage_output_token_limit, wait_for_compaction_slot)


DEFAULT_MAX_OUTPUT_TOKENS = 40_960


def _chat_request_timeout(settings, key="CHAT_REQUEST_TIMEOUT_SECONDS"):
    configured = (settings or {}).get(key)
    raw = setting(key, settings, configured)
    if raw is None or raw == "":
        raw = "60"
    try:
        seconds = float(raw)
        if isinstance(raw, bool) or not math.isfinite(seconds) or not 1 <= seconds <= 600:
            raise ValueError()
    except (TypeError, ValueError):
        raise Fault("model_configuration_invalid", f"{key} 必须为 1–600 的有限秒数",
                    category="configuration") from None
    return seconds


def _request_window(settings):
    """Long generations can spend the retry window on a single slow response."""
    base = _chat_request_timeout(settings)
    limit = min(output_token_limit() or 0, stage_output_token_limit() or DEFAULT_MAX_OUTPUT_TOKENS)
    key = "CHAT_LONG_REQUEST_TIMEOUT_SECONDS"
    if limit >= 8192 and setting(key, settings) not in (None, ""):
        attempt = _chat_request_timeout(settings, key)
        return attempt, max(attempt, 2 * base)
    return base, 2 * base


def chat_request_timeout():
    return _chat_request_timeout(load_settings())


def structured_output_mode(settings):
    return (setting("CHAT_STRUCTURED_OUTPUT", settings) or "true").strip().lower()


def _trace_required():
    context = current()
    return bool(context and context.trace_path)


@lru_cache(maxsize=16)
def _budget_encoding(model):
    try:
        import tiktoken
    except ImportError:
        return None, "utf8_bytes_fallback"
    try:
        return tiktoken.encoding_for_model(model), f"tiktoken:{model}:approximate+20%+512"
    except KeyError:
        return tiktoken.get_encoding("cl100k_base"), "tiktoken:cl100k_base:approximate+20%+512"


def _estimate_input_tokens(request, *, framing_tokens):
    serialized = json.dumps({k: v for k, v in request.items() if k not in {"max_output_tokens", "max_tokens"}},
                            ensure_ascii=False, default=str)
    encoding, method = _budget_encoding(str(request.get("model", "")))
    if encoding is None:
        tokens = len(serialized.encode("utf-8"))
        method = "utf8_bytes_fallback"
    else:
        tokens = len(encoding.encode(serialized, disallowed_special=()))
    margin = math.ceil(tokens * 0.2)
    return tokens + margin + framing_tokens, method.replace("+512", f"+{framing_tokens}")


def limit_request_budget(request, settings, *, force_compaction=False, optional_tools=frozenset()):
    """Bound output using an explicitly approximate tokenizer estimate."""
    from code_repair.context_compression import fit_request_context
    context = current()
    if context is not None:
        context.check()
    estimate = lambda candidate, **kwargs: _estimate_input_tokens(_wire_request(candidate, settings), **kwargs)
    request, policy, input_ceiling = fit_request_context(request, settings, estimate,
        force=force_compaction, optional_tools=optional_tools)
    # 阶段策略只能收紧输出上限：先取阶段上限，再与调用方显式上限取更小值。
    stage_limit = stage_output_token_limit()
    requested_output_limit = output_token_limit() or DEFAULT_MAX_OUTPUT_TOKENS
    if stage_limit is not None:
        requested_output_limit = min(requested_output_limit, stage_limit)
    window_output_limit = min(DEFAULT_MAX_OUTPUT_TOKENS, requested_output_limit, policy.window - input_ceiling)
    if force_compaction:
        window_output_limit = min(window_output_limit, policy.reserve)
    request["max_output_tokens"] = window_output_limit
    if context is None:
        return request
    input_ceiling, estimation_method = estimate(request, framing_tokens=512)
    used_tokens = context.tokens + context.held("held_tokens")
    remaining_tokens = (None if context.max_tokens is None else max(0, context.max_tokens - used_tokens))
    output_limit = window_output_limit
    limiting_kind = "tokens"
    if context.max_tokens is not None:
        available_output = context.max_tokens - used_tokens - input_ceiling
        # Reserve review capacity across the entire proposal/tool loop. Do not
        # starve a small request when its input already consumed that reserve.
        reserve = min(context.review_reserve, max(0, available_output - 1024))
        output_limit = min(output_limit, available_output - reserve)
    if context.max_cost is not None:
        available = context.max_cost - context.cost - context.held("held_yuan")
        if context.held("held_yuan") and available <= 0:
            raise Fault("cost_budget_exceeded", "用量待核对，费用已预留", category="budget")
        input_cost = _estimate_cost_yuan(settings, input_ceiling, 0)
        output_unit = _estimate_cost_yuan(settings, 0, 1000)
        if input_cost is not None and output_unit is not None:
            if available < input_cost:
                raise Fault("cost_budget_exceeded", "剩余费用不足以覆盖本次输入估算，未发送模型请求", category="budget")
            if output_unit > 0:
                cost_limit = int((available - input_cost) * 1000 / output_unit)
                if cost_limit < output_limit:
                    limiting_kind = "cost"
                output_limit = min(output_limit, cost_limit)
    if output_limit < 16:
        raise Fault("cost_budget_exceeded" if limiting_kind == "cost" else "token_budget_exceeded",
                    "剩余预算不足以覆盖输入和最小回复，未发送模型请求", category="budget")
    if context.expand_from and output_limit <= context.expand_from:
        if window_output_limit <= context.expand_from:
            raise Fault("model_incomplete", "窗口或阶段限制无法扩大回复，未重发", category="protocol")
        raise Fault("cost_budget_exceeded" if limiting_kind == "cost" else "token_budget_exceeded",
                    "剩余额度无法扩大被截断的回复，未重发", category="budget")
    request["max_output_tokens"] = output_limit
    trace("model.budget", "limited", details={"estimation_method": estimation_method,
        "input_token_estimate": input_ceiling, "reserved_output_tokens": output_limit,
        "used_tokens": used_tokens, "remaining_tokens": remaining_tokens,
        "max_output_tokens": output_limit})
    return request


def _is_context_rejection(error):
    if not isinstance(error, APIStatusError) or error.status_code not in {400, 413, 422}:
        return False
    body = error.body if isinstance(error.body, dict) else {}
    nested = body.get("error") if isinstance(body.get("error"), dict) else body
    code = str(nested.get("code") or nested.get("type") or getattr(error, "code", "")).lower()
    message = str(nested.get("message") or error.message).lower()
    return code in {"context_length_exceeded", "context_window_exceeded", "input_token_limit_exceeded", "prompt_too_long"} or (
        any(term in message for term in ("maximum context length", "context window", "context length", "input is too long"))
        and any(term in message for term in ("exceed", "maximum", "too long")))


def _wire_request(request, settings):
    style = api_style(settings)
    wire = (chat_request(request, schema_mode(settings), setting("CHAT_REASONING_EFFORT", settings))
            if style == "chat_completions" else request)
    ctx = current()
    if ctx and (setting("CHAT_PROMPT_CACHE_KEY_ENABLED", settings) or "").lower() == "true":
        from code_repair.resilience import digest
        # Scope a provider routing hint to this task and the actual static contract.
        # Never store answers, source or tool observations under this key.
        scope = ctx.task_id if ctx.task_id and ctx.task_id != "local" else ctx.cache_scope
        key = digest([scope, style, request["model"], request.get("instructions"),
                      request.get("tools"), request.get("text"), wire.get("reasoning_effort"),
                      wire.get("response_format")])
        wire = {**wire, "prompt_cache_key": key}
    return wire


def _send_context_request(client, request, settings, recovery, *, timeout=60.0, optional_tools=frozenset()):
    """One context correction per logical model request, independent of network retries."""
    deadline = time.monotonic() + timeout
    while True:
        # 阶段闸门放在循环内：每次真正发送前都重新判定，阶段耗尽时不再多发请求。
        stage_before_request()
        prepared = limit_request_budget(request, settings, force_compaction=recovery["forced"],
                                        optional_tools=optional_tools)
        if recovery.get("rejected") is not None:
            previous = recovery.pop("rejected")
            before, _ = _estimate_input_tokens(_wire_request(previous, settings), framing_tokens=512)
            after, _ = _estimate_input_tokens(_wire_request(prepared, settings), framing_tokens=512)
            if after >= before and prepared["max_output_tokens"] >= previous["max_output_tokens"]:
                raise Fault("context_window_exceeded", "模型拒绝上下文后已无可安全压缩空间，停止重发相同请求",
                            category="validation", next_action="缩小输入或核对模型实际上下文容量")
        wire = _wire_request(prepared, settings)
        if "prompt_cache_key" in wire:
            trace("model.cache", "requested", details={"scope_digest": wire["prompt_cache_key"][:16]})
        trace("model.request", "prepared", input_data=wire, required=_trace_required(),
              details={"context_recovery": recovery["forced"], "api_style": api_style(settings)})
        request_remaining = deadline - time.monotonic()
        if request_remaining <= 0:
            raise Fault("deadline_exceeded", "本次模型请求时间预算已耗尽，未继续发送", category="budget")
        remaining = bounded_timeout(min(request_remaining, timeout))
        recovery["offered_tools"] = tuple(tool["name"] for tool in prepared.get("tools", ()))
        context = current()
        if context:
            ceiling, _ = _estimate_input_tokens(wire, framing_tokens=512)
            limit = prepared["max_output_tokens"]
            context.request_meta["output_limit"] = limit
            context.start_wire(ceiling + limit, _estimate_cost_yuan(settings, ceiling, limit))
        try:
            options = {"timeout": remaining} if recovery["forced"] or current_stage() else {}
            if api_style(settings) == "chat_completions":
                return responses_view(client.chat.completions.create(**wire, **options))
            return client.responses.create(**wire, **options)
        except APIStatusError as error:
            if not _is_context_rejection(error):
                raise
            if context:
                context.finish_wire("rejected", error="context_window_exceeded")
            trace("model.context", "provider_rejected", decision="stop" if recovery["forced"] else "compact_once")
            if recovery["forced"]:
                raise Fault("context_window_exceeded", "压缩后模型仍拒绝上下文，已停止；没有重新执行工具",
                            category="validation", next_action="核对实际模型窗口或缩小任务输入") from error
            recovery.update(forced=True, rejected=prepared)
            wait_for_compaction_slot(deadline)


def check_embedding_budget(request, rate):
    context = current()
    if context is None:
        return
    context.check()
    ceiling, method = _estimate_input_tokens(request, framing_tokens=128)
    if context.max_tokens is not None and ceiling > context.max_tokens - context.tokens - context.held("held_tokens"):
        raise Fault("token_budget_exceeded", "剩余 Token 不足以覆盖向量输入估算，未发送请求", category="budget")
    if context.max_cost is not None and ((rate is None and context.held("held_yuan")) or
            (rate is not None and ceiling * rate / 1000 > context.max_cost - context.cost - context.held("held_yuan"))):
        raise Fault("cost_budget_exceeded", "剩余费用不足以覆盖向量输入估算，未发送请求", category="budget")
    trace("embedding.budget", "limited", details={"estimation_method": method,
        "input_token_estimate": ceiling, "used_tokens": context.tokens,
        "remaining_tokens": None if context.max_tokens is None else max(0, context.max_tokens - context.tokens)})


@dataclass(frozen=True)
class ModelToolCall:
    """Responses API 返回的一次函数工具调用。"""

    call_id: str
    name: str
    arguments: str


@dataclass(frozen=True)
class ModelCallResult:
    """模型文字回复及本次调用的用量统计；费用无法估算时使用 None。"""

    # text：模型返回的完整文字；input_tokens、output_tokens：服务端记录的输入和输出 Token 数。
    text: str
    input_tokens: int
    output_tokens: int
    total_tokens: int
    # cost_yuan：按 .env 中的价格配置估算的人民币费用，没有价格配置时为 None。
    cost_yuan: float | None
    # tool_calls、output_items：工具请求及原始响应项，用于继续同一轮模型对话。
    tool_calls: tuple[ModelToolCall, ...] = ()
    output_items: tuple[dict[str, object], ...] = ()
    offered_tools: tuple[str, ...] | None = None
    fast_role: str | None = None


def _read_setting(settings: dict[str, str | None], primary: str, fallback: str | None = None) -> str:
    """按环境变量优先、配置文件其次的顺序读取一个配置项；可选 fallback 用于兼容旧名称。"""
    # names：先查新配置名，再查可选的旧配置名；tuple 保证读取顺序固定。
    names = (primary,) if fallback is None else (primary, fallback)
    for name in names:
        # os.getenv() 读取进程环境变量；settings.get() 读取 .env 字典；or 跳过空值并继续回退。
        value = setting(name, settings)
        if value and value.strip():
            # strip() 去掉配置值两端的空白，返回可以直接交给 SDK 的字符串。
            return value.strip()
    return ""


class _FastSettings(dict):
    """Isolate price reads, including environment overrides, for the selected model."""


def _read_optional_rate(settings: dict[str, str | None], name: str) -> float | None:
    """读取可选的每千 Token 价格；未配置返回 None，配置非法则抛出 ValueError。"""
    # value：从环境变量或 .env 读取价格文字；环境变量优先，便于部署时覆盖本地配置。
    if isinstance(settings, _FastSettings) and name.startswith("CHAT_"):
        if name != "CHAT_PRICE_PER_1K_TOKENS":
            return None
        name = "REPAIR_FAST_PRICE_PER_1K_TOKENS"
    value = setting(name, settings)
    if value is None or not value.strip():
        return None
    try:
        # float() 将配置文字转换成浮点数；价格允许使用小数，但不能是负数或无穷值。
        rate = float(value.strip())
    except ValueError:
        raise ValueError(f"{name} 必须是非负有限数字") from None
    if not math.isfinite(rate) or rate < 0:
        raise ValueError(f"{name} 必须是非负有限数字")
    return rate


def _reported_tokens(usage: object, name: str) -> int | None:
    value = usage.get(name) if isinstance(usage, Mapping) else getattr(usage, name, None)
    return value if type(value) is int and value >= 0 else None


def _usage_value(usage: object, name: str) -> int:
    return _reported_tokens(usage, name) or 0


def _estimate_cost_yuan(
    settings: dict[str, str | None], input_tokens: int, output_tokens: int,
    *, cached_tokens: int = 0,
) -> float | None:
    """按每千 Token 价格估算费用；没有任何价格配置时返回 None。"""
    # input_rate、output_rate：分别读取输入和输出 Token 的人民币价格；单位都是元/千 Token。
    input_rate = _read_optional_rate(settings, "CHAT_INPUT_PRICE_PER_1K_TOKENS")
    output_rate = _read_optional_rate(settings, "CHAT_OUTPUT_PRICE_PER_1K_TOKENS")
    # total_rate：兼容只配置一个总 Token 价格的简化场景。
    total_rate = _read_optional_rate(settings, "CHAT_PRICE_PER_1K_TOKENS")
    cached_rate = _read_optional_rate(settings, "CHAT_CACHED_INPUT_PRICE_PER_1K_TOKENS")
    if total_rate is not None:
        input_rate = output_rate = total_rate
    if cached_rate is not None and (input_rate is None or cached_rate > input_rate):
        raise ValueError("缓存输入价格需要已配置的普通输入价格，且不能高于普通输入价格")
    if input_rate is None and output_rate is None:
        return None
    if (input_tokens and input_rate is None) or (output_tokens and output_rate is None):
        return None
    if cached_rate is not None and cached_tokens:
        return ((input_tokens - cached_tokens) * (input_rate or 0.0)
                + cached_tokens * cached_rate + output_tokens * (output_rate or 0.0)) / 1000
    if total_rate is not None:
        return (input_tokens + output_tokens) / 1000 * total_rate
    return input_tokens / 1000 * (input_rate or 0.0) + output_tokens / 1000 * (output_rate or 0.0)


def _response_usage(response, settings):
    """Account for every observed Responses reply before interpreting its content."""
    usage = getattr(response, "usage", None)
    reported_input = _reported_tokens(usage, "input_tokens")
    reported_output = _reported_tokens(usage, "output_tokens")
    input_tokens = reported_input or 0
    output_tokens = reported_output or 0
    reported_total = _reported_tokens(usage, "total_tokens")
    split_total = input_tokens + output_tokens
    total_tokens = max(reported_total or 0, split_total)
    usage_complete = (
        reported_input is not None and reported_output is not None
        and (reported_total is None or reported_total == split_total)
    )
    details = usage.get("input_tokens_details") if isinstance(usage, Mapping) else getattr(usage, "input_tokens_details", None)
    cached_tokens = _reported_tokens(details, "cached_tokens")
    if cached_tokens is None:
        cached_tokens = _reported_tokens(usage, "prompt_cache_hit_tokens")
    if reported_input is None or (cached_tokens is not None and cached_tokens > input_tokens):
        cached_tokens = None

    uncached_cost = _estimate_cost_yuan(settings, input_tokens, output_tokens) if usage_complete else None
    cost = (_estimate_cost_yuan(settings, input_tokens, output_tokens, cached_tokens=cached_tokens)
            if usage_complete and cached_tokens else uncached_cost)
    issue = ("missing_split" if reported_input is None or reported_output is None else
             "total_mismatch" if not usage_complete else "empty_usage" if not total_tokens else None)
    charge_usage(total_tokens, cost, usage_complete=usage_complete, receipt={
        "finish_reason": (getattr(response, "finish_reason", None) or
                          getattr(getattr(response, "incomplete_details", None), "reason", None)),
        "usage_issue": issue,
        "adapter_error": response.adapter_error[0] if getattr(response, "adapter_error", None) else None,
        "status": getattr(response, "status", None), "input": reported_input,
        "output": reported_output, "reported_total": reported_total,
        "price_known": cost is not None,
    })
    trace("model.response", "observed", details={
        **{name: getattr(response, name, None) for name in ("id", "model", "system_fingerprint", "status")},
        "input_tokens": reported_input,
        "output_tokens": reported_output,
        "cached_input_tokens": cached_tokens,
        "usage_complete": usage_complete,
        "uncached_estimated_cost_yuan": uncached_cost,
        "estimated_cost_yuan": cost,
        "cache_price_configured": _read_optional_rate(settings, "CHAT_CACHED_INPUT_PRICE_PER_1K_TOKENS") is not None,
    })
    return input_tokens, output_tokens, total_tokens, cost


def _response_request(model, model_input, settings, *, tools=None):
    options = memory_instructions()
    schema = schema_context()
    structured = structured_output_mode(settings)
    if schema and structured != "false" and (structured != "final_only" or tools is None):
        options["text"] = {"format": {"type": "json_schema", "name": schema["name"],
            "schema": schema["schema"], "strict": True}}
    request = dict(model=model, **model_options(options, settings=settings), store=False,
                   max_output_tokens=DEFAULT_MAX_OUTPUT_TOKENS)
    if tools is not None:
        request["tools"] = protect_input(list(tools), settings=settings, schema=True)
        if isinstance(model_input, str):
            model_input = [{"role": "user", "content": model_input}]
    request["input"] = protect_input(model_input, settings=settings)
    return request


def _chat_configuration(env_path: Path | None) -> tuple[dict[str, str | None], str, str, str]:
    """读取并校验聊天模型配置；env_path 是可选的 .env 文件路径。"""
    # config_path：默认读取项目根目录的 .env；传入路径时只读取指定文件。
    config_path = env_path if env_path is not None else (PROJECT_ROOT / ".env")
    settings = load_settings(config_path)
    api_key = _read_setting(settings, "CHAT_API_KEY", "API_KEY")
    base_url = _read_setting(settings, "CHAT_BASE_URL", "BASE_URL").rstrip("/")
    model = (setting("MODEL", settings) or "").strip()
    if api_style(settings) == "chat_completions":
        schema_mode(settings)
    if not api_key:
        raise ValueError("请在 .env 或环境变量中填写 CHAT_API_KEY")
    if not base_url:
        raise ValueError("请在 .env 或环境变量中填写 CHAT_BASE_URL")
    if not model:
        raise ValueError("请在 .env 或环境变量中填写 MODEL")
    address = urlsplit(base_url)
    if address.scheme not in ("http", "https") or not address.netloc:
        raise ValueError("CHAT_BASE_URL 必须是包含 http:// 或 https:// 的完整 API 地址")
    return settings, api_key, base_url, model


def _response_item_dict(item: object) -> dict[str, object]:
    """把 SDK 响应项转换成可再次提交给 Responses API 的字典。"""
    if isinstance(item, Mapping):
        return dict(item)
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        return dump(mode="json", exclude_none=True)
    raise RuntimeError("模型返回了无法继续对话的响应项")


def ask_model_with_tools(
    model_input: str | Sequence[Mapping[str, object]],
    tools: Sequence[Mapping[str, object]],
    env_path: Path | None = None,
    *,
    optional_tools: frozenset[str] = frozenset(),
) -> ModelCallResult:
    """调用一轮函数工具模型，并持久记录解析结果与实际用量。"""
    with traced_call("model.tools", parameters={"input": model_input, "tools": tools},
                     input_data={"input": model_input, "tools": tools}) as call:
        result = _ask_model_with_tools(model_input, tools, env_path, optional_tools=optional_tools)
        call["result"] = {"text": result.text, "input_tokens": result.input_tokens,
                          "output_tokens": result.output_tokens, "total_tokens": result.total_tokens,
                          "cost_yuan": result.cost_yuan, "output_items": result.output_items,
                          "offered_tools": result.offered_tools,
                          "tool_calls": [{"call_id": item.call_id, "name": item.name, "arguments": item.arguments}
                                         for item in result.tool_calls]}
        return result


def _ask_model_with_tools(model_input, tools, env_path=None, *, optional_tools=frozenset()):
    """调用 Responses API 一轮并解析文字、函数调用和用量。

    参数：
        model_input：第一轮提示词，或包含此前模型输出及工具结果的对话项。
        tools：允许模型选择的函数工具定义。
        env_path：可选 .env 文件路径；省略时读取当前模块旁的 .env。
    """
    if isinstance(model_input, str):
        if not model_input.strip():
            raise ValueError("发送给模型的内容不能为空")
    elif not model_input:
        raise ValueError("模型对话内容不能为空")
    if not tools:
        raise ValueError("至少需要提供一个模型工具")

    settings, api_key, base_url, model = _chat_configuration(env_path)
    _estimate_cost_yuan(settings, 0, 0)
    request_timeout, request_window = _request_window(settings)
    request = _response_request(model, model_input, settings, tools=tools)
    context_recovery = {"forced": False}

    def send(timeout: float):
        """发送一轮工具调用请求，并沿用普通模型调用的结构化输出设置。"""
        with OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0) as client:
            return _send_context_request(client, request, settings, context_recovery, timeout=timeout,
                                         optional_tools=optional_tools)

    response = call_with_retry(
        "model.chat_completions.tools" if api_style(settings) == "chat_completions" else "model.responses.tools",
        send,
        classify=lambda error: _service_fault(error, "模型工具调用"),
        replay_safe=True,
        parameters={"model": model, "input": model_input, "tools": [tool.get("name") for tool in tools]},
        endpoint=base_url,
        attempt_timeout=request_timeout, total_timeout=request_window,
    )

    input_tokens, output_tokens, total_tokens, cost = _response_usage(response, settings)
    if getattr(response, "adapter_error", None):
        raise Fault(*response.adapter_error, category="protocol")
    if response.status != "completed":
        raise Fault("model_incomplete", "模型未完成本轮回复，请检查服务状态或输出长度限制", category="protocol")
    output_items = tuple(_response_item_dict(item) for item in getattr(response, "output", ()))
    tool_calls: list[ModelToolCall] = []
    call_ids = set()
    for item in output_items:
        if item.get("type") != "function_call":
            continue
        call_id = item.get("call_id")
        name = item.get("name")
        arguments = item.get("arguments")
        if not all(isinstance(value, str) and value for value in (call_id, name, arguments)) or call_id in call_ids:
            raise Fault("model_tool_invalid", "模型返回的函数调用缺少或重复 call_id，或缺少 name/arguments", category="protocol")
        call_ids.add(call_id)
        tool_calls.append(ModelToolCall(call_id, name, arguments))

    text = getattr(response, "output_text", "") or ""
    if not isinstance(text, str) or (not text.strip() and not tool_calls):
        raise Fault("model_empty", "模型没有返回文字或工具调用", category="protocol")
    return ModelCallResult(
        text=text,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_yuan=cost,
        tool_calls=tuple(tool_calls),
        output_items=output_items,
        offered_tools=context_recovery["offered_tools"],
    )


def _rate_limit_response(error):
    """Inspect the original envelope. The SDK may expose only the inner error."""
    try:
        body = error.response.json()
    except ValueError:
        return False, False
    if not isinstance(body, dict):
        return False, False
    detail = body.get("error", body)
    if not isinstance(detail, dict):
        return False, False
    quota = any(detail.get(k) in ("insufficient_quota", "billing_hard_limit_reached")
                for k in ("code", "type"))
    # Only an error-only response releases the estimate. Unrecognized fields
    # may contain partial output, usage or a charge from a gateway.
    keys = {"message", "code", "type", "param", "status", "request_id", "requestId"}
    rejected = (any(isinstance(detail.get(k), str) and detail[k].strip()
                    for k in ("message", "code", "type"))
                and body.keys() <= keys | {"error"} and detail.keys() <= keys)
    return rejected, quota


def _service_fault(error, label):
    if isinstance(error, APITimeoutError):
        return Fault("upstream_timeout", f"{label}请求超时", category="transient", retryable=True,
                     next_action="检查服务状态后重试")
    if isinstance(error, APIConnectionError):
        return Fault("connection_failed", f"无法连接{label}服务", category="transient", retryable=True)
    if isinstance(error, APIStatusError):
        status = error.status_code
        if status == 429:
            rejected, quota = _rate_limit_response(error)
            return Fault("upstream_http_429", f"{label}服务返回 HTTP 429",
                         category="business" if quota else "transient", retryable=not quota,
                         retry_after=retry_after_seconds(error.response.headers),
                         details={"request_rejected": rejected, "quota_exhausted": quota},
                         next_action="检查服务账号额度和计费上限" if quota else "等待限流窗口结束后重试")
        retryable = status in (500, 502, 503, 504)
        uncertain = status == 408 or 500 <= status < 600
        category = "transient" if uncertain else "permission" if status in (401, 403) else "validation" if status in (400, 422) else "business"
        action = {
            401: "检查服务凭据是否有效",
            402: "检查服务账号余额和模型计费权限",
            403: "检查服务账号对该模型的权限",
        }.get(status, "等待服务恢复后重试" if retryable else "检查配置、权限或请求参数")
        return Fault(f"upstream_http_{status}", f"{label}服务返回 HTTP {status}", category=category,
                     retryable=retryable, retry_after=retry_after_seconds(error.response.headers),
                     next_action=action)
    return Fault("upstream_protocol", f"{label}服务调用失败", category="protocol")


def ask_model_with_usage(prompt: str | Sequence[Mapping[str, object]], env_path: Path | None = None) -> ModelCallResult:
    """调用文字模型，记录回复、用量及协议错误。"""
    with traced_call("model.generate", parameters={"prompt": prompt}, input_data={"prompt": prompt}) as call:
        result = _ask_model_with_usage(prompt, env_path)
        call["result"] = {"text": result.text, "input_tokens": result.input_tokens,
                          "output_tokens": result.output_tokens, "total_tokens": result.total_tokens,
                          "cost_yuan": result.cost_yuan}
        return result


def select_chat_model(settings, primary, schema, prompt=""):
    """Only low-risk typed calls can use the secondary model. Never retry here."""
    fast = setting("REPAIR_FAST_MODEL", settings)
    role = (schema or {}).get("name")
    if not fast or fast == primary or role not in {"ReviewCheck", "Design"}:
        return primary
    ctx = current()
    history = ctx.fast_history.get(role, {}) if ctx else {}
    rate = _read_optional_rate(settings, "REPAIR_FAST_PRICE_PER_1K_TOKENS")
    ordinary = [_estimate_cost_yuan(settings, 1000, 0), _estimate_cost_yuan(settings, 0, 1000)]
    reason = "eligible"
    if not isinstance(prompt, str) or len(prompt) > 12000 or (ctx and ctx.expand_from):
        reason = "complex"
    elif (rate is not None or any(x is not None for x in ordinary)) and (
            rate is None or None in ordinary or rate >= min(ordinary)):
        reason = "price"
    elif history and history["accepted"] / history["calls"] < 0.8:
        reason = "quality"
    elif history and history["seconds"] / history["calls"] > min(ctx.remaining(), _chat_request_timeout(settings)) / 2:
        reason = "latency"
    trace("model.route", "selected", decision=reason, details={
        "role": role, "tier": "fast" if reason == "eligible" else "primary", "history": dict(history)})
    return fast if reason == "eligible" else primary


def _ask_model_with_usage(prompt, env_path=None):
    """发送文字并返回模型回复及用量；prompt 是发送内容，env_path 可指定配置文件。"""
    if ((isinstance(prompt, str) and not prompt.strip())
            or (not isinstance(prompt, str) and (not isinstance(prompt, (list, tuple)) or not prompt))):
        raise ValueError("发送给模型的内容不能为空")

    settings, api_key, base_url, model = _chat_configuration(env_path)

    primary = model
    model = select_chat_model(settings, primary, schema_context(), prompt)
    fast_role = None
    if primary != model:
        settings = _FastSettings(settings)
        fast_role = schema_context()["name"]
    _estimate_cost_yuan(settings, 0, 0)  # Reject invalid pricing before sending a billable request.
    request_timeout, request_window = _request_window(settings)
    request = _response_request(model, prompt, settings)
    context_recovery = {"forced": False}
    def send(timeout):
        with OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0) as client:
            return _send_context_request(client, request, settings, context_recovery, timeout=timeout)

    ctx = current()
    started = time.monotonic()
    try:
        response = call_with_retry("model.chat_completions" if api_style(settings) == "chat_completions" else "model.responses",
                                   send, classify=lambda e: _service_fault(e, "模型"),
                                   replay_safe=True, parameters={"model": model, "prompt": prompt}, endpoint=base_url,
                                   attempt_timeout=request_timeout, total_timeout=request_window)
    finally:
        if ctx and fast_role:
            row = ctx.fast_history.setdefault(fast_role, {"calls": 0, "accepted": 0, "seconds": 0.0})
            row["calls"] += 1
            row["seconds"] += time.monotonic() - started
    input_tokens, output_tokens, total_tokens, cost = _response_usage(response, settings)
    if getattr(response, "adapter_error", None):
        raise Fault(*response.adapter_error, category="protocol")
    if response.status != "completed":
        raise Fault("model_incomplete", "模型未完成回复，请检查服务状态或输出长度限制", category="protocol")
    text = response.output_text
    if not isinstance(text, str) or not text.strip():
        raise Fault("model_empty", "模型没有返回文字内容", category="protocol")
    return ModelCallResult(
        text=text,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cost_yuan=cost,
        fast_role=fast_role,
    )


def ask_model(prompt: str, env_path: Path | None = None) -> str:
    """发送文字并只返回模型回复，保持旧调用方的字符串接口。"""
    # ask_model_with_usage() 负责请求、错误处理和统计；这里只取兼容旧接口所需的 text 字段。
    return ask_model_with_usage(prompt, env_path).text


_embedding_window = ContextVar("retrieval_embedding_window", default=None)


@contextmanager
def embedding_window():
    """Share successful queries only between the two scope-filtered reads of this retrieval."""
    token = _embedding_window.set({})
    try:
        yield
    finally:
        _embedding_window.reset(token)


def embed_text(text: str, env_path: Path | None = None) -> list[float]:
    """调用兼容 API 的 embeddings 接口并返回向量；模型名从 EMBEDDING_MODEL 读取。

    参数：
        text：需要转换为向量的知识库文本，不能是空白字符串。
        env_path：可选的配置文件路径；不传时读取当前模块旁的 .env。

    返回：
        非空的浮点数列表；接口错误或返回格式异常时抛出 RuntimeError。
    """
    # strip() 只用于判断输入是否为空，不改变发送给服务的原文。
    if not text.strip():
        raise ValueError("需要向量化的文本不能为空")

    # 配置读取规则与 ask_model 一致：进程环境变量优先于 .env，密钥不会写入错误信息。
    config_path = env_path if env_path is not None else (PROJECT_ROOT / ".env")
    settings = load_settings(config_path)
    # api_key：向量服务的密钥；EMBEDDING_API_KEY 优先，API_KEY 只作为旧配置回退。
    api_key = _read_setting(settings, "EMBEDDING_API_KEY", "API_KEY")
    # base_url：向量服务 API 根地址；EMBEDDING_BASE_URL 优先，BASE_URL 只作为旧配置回退。
    base_url = _read_setting(settings, "EMBEDDING_BASE_URL", "BASE_URL").rstrip("/")
    # model：向量模型 ID；EMBEDDING_MODEL 没有旧的同义配置名，因此只读取这一项。
    model = _read_setting(settings, "EMBEDDING_MODEL")

    if not api_key:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_API_KEY")
    if not base_url:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_BASE_URL")
    if not model:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_MODEL")
    address = urlsplit(base_url)
    if address.scheme not in ("http", "https") or not address.netloc:
        raise ValueError("EMBEDDING_BASE_URL 必须是包含 http:// 或 https:// 的完整 API 地址")

    window = _embedding_window.get()
    key = (base_url, model, api_key, text)
    if window is not None and key in window:
        trace("embedding.reuse", "completed", details={"model": model})
        return list(window[key])
    rate = _read_optional_rate(settings, "EMBEDDING_PRICE_PER_1K_TOKENS")
    def send(timeout):
        with OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0) as client:
            request = dict(model=model, input=protect_input(text, settings=settings))
            check_embedding_budget(request, rate)
            trace("embedding.request", "prepared", input_data=request, required=_trace_required())
            return client.embeddings.create(**request)
    response = call_with_retry("model.embeddings", send, classify=lambda e: _service_fault(e, "向量"),
                               replay_safe=True, parameters={"model": model, "text": text}, endpoint=base_url)
    tokens = _usage_value(getattr(response, "usage", None), "total_tokens")
    charge_usage(tokens, tokens / 1000 * rate if rate is not None else None)
    data = getattr(response, "data", None)
    if not isinstance(data, list) or not data:
        raise Fault("embedding_protocol", "向量服务没有返回 data 数组", category="protocol")
    embedding = getattr(data[0], "embedding", None)
    if not isinstance(embedding, list) or not embedding:
        raise Fault("embedding_protocol", "向量服务没有返回有效 embedding", category="protocol")
    try:
        vector = [float(value) for value in embedding]
    except (TypeError, ValueError):
        raise Fault("embedding_protocol", "向量服务返回了非数字 embedding", category="protocol") from None
    if any(not math.isfinite(value) for value in vector):
        raise Fault("embedding_protocol", "向量服务返回了无效数字", category="protocol")
    trace("embedding.result", "observed", result={"vector": vector, "tokens": tokens, "model": model},
          required=_trace_required())
    if window is not None:
        window[key] = tuple(vector)
    return vector


def embed_texts(texts: Sequence[str], env_path: Path | None = None, *, batch_size: int = 8) -> list[list[float]]:
    """分批调用 embeddings 接口，返回与输入顺序一致的向量列表。"""
    if isinstance(texts, (str, bytes)) or not isinstance(texts, Sequence):
        raise ValueError("texts 必须是字符串序列")
    if any(not isinstance(text, str) or not text.strip() for text in texts):
        raise ValueError("texts 中每一项都必须是非空字符串")
    if isinstance(batch_size, bool) or not isinstance(batch_size, int) or not 1 <= batch_size <= 128:
        raise ValueError("batch_size 必须是 1 到 128 的整数")
    if not texts:
        return []

    config_path = env_path if env_path is not None else (PROJECT_ROOT / ".env")
    settings = load_settings(config_path)
    api_key = _read_setting(settings, "EMBEDDING_API_KEY", "API_KEY")
    base_url = _read_setting(settings, "EMBEDDING_BASE_URL", "BASE_URL").rstrip("/")
    model = _read_setting(settings, "EMBEDDING_MODEL")
    if not api_key:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_API_KEY")
    if not base_url:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_BASE_URL")
    if not model:
        raise ValueError("请在 .env 或环境变量中填写 EMBEDDING_MODEL")
    address = urlsplit(base_url)
    if address.scheme not in ("http", "https") or not address.netloc:
        raise ValueError("EMBEDDING_BASE_URL 必须是包含 http:// 或 https:// 的完整 API 地址")

    rate = _read_optional_rate(settings, "EMBEDDING_PRICE_PER_1K_TOKENS")
    vectors = []
    for start in range(0, len(texts), batch_size):
        batch = list(texts[start:start + batch_size])

        def send(timeout):
            with OpenAI(api_key=api_key, base_url=base_url, timeout=timeout, max_retries=0) as client:
                request = dict(model=model, input=protect_input(batch, settings=settings))
                check_embedding_budget(request, rate)
                trace("embedding.request", "prepared", input_data=request, required=_trace_required())
                return client.embeddings.create(**request)

        response = call_with_retry(
            "model.embeddings.batch", send,
            classify=lambda error: _service_fault(error, "向量"), replay_safe=True,
            parameters={"model": model, "count": len(batch)}, endpoint=base_url,
        )
        tokens = _usage_value(getattr(response, "usage", None), "total_tokens")
        charge_usage(tokens, tokens / 1000 * rate if rate is not None else None)
        data = getattr(response, "data", None)
        if not isinstance(data, list) or len(data) != len(batch):
            raise Fault("embedding_protocol", "向量服务返回的 data 数量与输入不一致", category="protocol")
        indexed = []
        for position, item in enumerate(data):
            index = getattr(item, "index", position)
            embedding = getattr(item, "embedding", None)
            if isinstance(index, bool) or not isinstance(index, int) or not 0 <= index < len(batch):
                raise Fault("embedding_protocol", "向量服务返回了无效输入索引", category="protocol")
            if not isinstance(embedding, list) or not embedding:
                raise Fault("embedding_protocol", "向量服务没有返回有效 embedding", category="protocol")
            try:
                vector = [float(value) for value in embedding]
            except (TypeError, ValueError):
                raise Fault("embedding_protocol", "向量服务返回了非数字 embedding", category="protocol") from None
            if any(not math.isfinite(value) for value in vector):
                raise Fault("embedding_protocol", "向量服务返回了无效数字", category="protocol")
            indexed.append((index, vector))
        indexed.sort(key=lambda item: item[0])
        if [index for index, _ in indexed] != list(range(len(batch))):
            raise Fault("embedding_protocol", "向量服务返回了重复或缺失的输入索引", category="protocol")
        vectors.extend(vector for _, vector in indexed)
        trace("embedding.result", "observed", result={"vectors": [v for _, v in indexed],
                                                       "tokens": tokens, "model": model},
              required=_trace_required())
    return vectors


def main() -> int:
    """发送一句简短问候来测试连通性；成功返回退出码 0，失败返回 1。"""
    # 内置 hasattr(对象, 属性名) 返回 True 或 False；这里检查输出流是否支持 reconfigure()。
    # reconfigure() 设置 UTF-8 编码，便于在 Windows 上输出模型返回的中文文字。
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    # hasattr() 同样检查标准错误流；reconfigure(encoding="utf-8") 改变该流的文本编码，返回 None。
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    try:
        # reply：ask_model(提示词) 读取配置、调用模型并返回回复字符串；此处只发送固定短句。
        reply = ask_model("请只回复：连接成功")
    # error：配置或请求失败时的异常对象，用于输出已经处理过的错误提示。
    except Exception as error:
        info = error_info(error, operation="model.cli")
        # 内置 print() 将提示写入 file 指定的标准错误流并追加换行，返回 None。
        print(f"模型连接失败：{info['message']}（错误编号 {info['error_id']}）", file=sys.stderr)
        return 1
    # print(reply) 将模型回复写入默认的标准输出流，并追加换行；返回 None。
    print(reply)
    return 0


# __name__ 是 Python 设置的模块名；直接运行文件时等于 __main__，导入时不执行此分支。
if __name__ == "__main__":
    # main() 执行连通性检查并返回 0 或 1；SystemExit(退出码) 创建终止进程的异常，raise 将其抛出。
    raise SystemExit(main())
