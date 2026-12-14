"""Translate the workflow's Responses-shaped exchanges at the HTTP boundary."""
from copy import deepcopy
import json
from types import SimpleNamespace

from code_repair.resilience import Fault
from code_repair.runtime_config import setting


def api_style(settings):
    value = (setting("CHAT_API_STYLE", settings) or "responses").strip().lower()
    if value not in {"responses", "chat_completions"}:
        raise Fault("model_configuration_invalid", "CHAT_API_STYLE 必须是 responses 或 chat_completions",
                    category="configuration")
    return value


def schema_mode(settings):
    value = (setting("CHAT_COMPLETIONS_SCHEMA_MODE", settings) or "json_object").strip().lower()
    if value not in {"json_object", "json_schema"}:
        raise Fault("model_configuration_invalid", "CHAT_COMPLETIONS_SCHEMA_MODE 必须是 json_object 或 json_schema",
                    category="configuration")
    return value


def _text(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list) and all(isinstance(part, dict) and part.get("type") in {
            "input_text", "output_text", "text"} and isinstance(part.get("text"), str) for part in content):
        return "".join(part["text"] for part in content)
    raise Fault("context_history_invalid", "Chat Completions 适配仅支持文本消息，不能丢弃未知内容",
                category="protocol")


def chat_request(request, mode="json_object", reasoning_effort=None):
    """Preserve system rules and call IDs; never turn tool evidence into user instructions."""
    messages = []
    if request.get("instructions"):
        messages.append({"role": "system", "content": request["instructions"]})
    items = request["input"]
    if isinstance(items, str):
        items = [{"role": "user", "content": items}]
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            if not all(isinstance(item.get(key), str) and item[key] for key in ("call_id", "name", "arguments")):
                raise Fault("context_history_invalid", "函数调用历史缺少标识、名称或参数", category="protocol")
            if not messages or messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant", "content": None})
            messages[-1].setdefault("tool_calls", []).append({
                "id": item["call_id"], "type": "function", "function": {
                    "name": item["name"], "arguments": item["arguments"]}})
        elif kind == "function_call_output":
            if not isinstance(item.get("call_id"), str) or not item["call_id"]:
                raise Fault("context_history_invalid", "工具结果缺少调用标识", category="protocol")
            output = item.get("output", "")
            messages.append({"role": "tool", "tool_call_id": item["call_id"],
                             "content": output if isinstance(output, str) else json.dumps(output, ensure_ascii=False)})
        elif kind in (None, "message") and item.get("role") in {"system", "developer", "user", "assistant"}:
            message = {"role": "system" if item["role"] == "developer" else item["role"],
                       "content": _text(item.get("content", ""))}
            if item.get("reasoning_content") is not None:
                if item["role"] != "assistant" or not isinstance(item["reasoning_content"], str):
                    raise Fault("context_history_invalid", "模型推理历史格式无效", category="protocol")
                message["reasoning_content"] = item["reasoning_content"]
            messages.append(message)
        else:
            raise Fault("context_history_invalid", "Chat Completions 不能转换未知类型的模型历史", category="protocol")

    wire = {"model": request["model"], "messages": messages, "stream": False, "store": False}
    if "max_output_tokens" in request:
        wire["max_tokens"] = request["max_output_tokens"]
    if "tools" in request:
        tools = []
        for tool in request["tools"]:
            if tool.get("type") != "function":
                raise Fault("model_configuration_invalid", "Chat Completions 仅开放函数工具", category="configuration")
            tools.append({"type": "function", "function": {
                key: deepcopy(tool[key]) for key in ("name", "description", "parameters", "strict") if key in tool}})
        wire["tools"] = tools
    text_format = request.get("text", {}).get("format", {})
    if text_format.get("type") == "json_schema":
        if mode == "json_schema":
            wire["response_format"] = {"type": "json_schema", "json_schema": {
                key: deepcopy(text_format[key]) for key in ("name", "schema", "strict") if key in text_format}}
        else:
            wire["response_format"] = {"type": "json_object"}
            messages.insert(1 if request.get("instructions") else 0, {"role": "system", "content": (
                "最终文字回复必须为符合以下 JSON Schema 的 JSON 对象；"
                + ("需要工具时先返回获准工具调用。\n" if request.get("tools") else
                   "本次未提供工具，只返回最终 JSON，不要生成工具调用对象。\n")
                + json.dumps(text_format["schema"], ensure_ascii=False))})
    if reasoning_effort:
        # Local reasoning models such as Qwen3 otherwise spend the whole output
        # budget on hidden thinking and can return an empty assistant message.
        wire["reasoning_effort"] = str(reasoning_effort)
    return wire


def _field(value, name, default=None):
    return value.get(name, default) if isinstance(value, dict) else getattr(value, name, default)


def responses_view(reply):
    """Keep usage even on malformed, refused or truncated answers; callers charge before rejecting."""
    usage = _field(reply, "usage")
    normalized_usage = {
        "input_tokens": _field(usage, "prompt_tokens"),
        "output_tokens": _field(usage, "completion_tokens"),
        "total_tokens": _field(usage, "total_tokens"),
        "input_tokens_details": _field(usage, "prompt_tokens_details"),
        "prompt_cache_hit_tokens": _field(usage, "prompt_cache_hit_tokens"),
    }
    result = SimpleNamespace(id=_field(reply, "id"), model=_field(reply, "model"),
        system_fingerprint=_field(reply, "system_fingerprint"), status="completed", usage=normalized_usage,
        output_text="", output=[], adapter_error=None)
    choices = _field(reply, "choices")
    if not isinstance(choices, list) or len(choices) != 1 or _field(choices[0], "message") is None:
        result.adapter_error = ("upstream_protocol", "Chat Completions 没有返回唯一的消息")
        return result
    choice = choices[0]
    reason = _field(choice, "finish_reason")
    result.finish_reason = reason if reason in ("stop", "tool_calls", "length", "content_filter") else "other"
    if not isinstance(reason, str) or reason not in {"stop", "tool_calls"}:
        result.status = "incomplete"
    message = _field(choice, "message")
    if _field(message, "refusal") or reason == "content_filter":
        result.adapter_error = ("model_refused", "模型服务拒绝了本次生成")
    content = _field(message, "content")
    result.output_text = "" if content is None else content
    reasoning = _field(message, "reasoning_content")
    if reasoning is not None and not isinstance(reasoning, str):
        result.adapter_error = ("upstream_protocol", "模型推理历史必须是文本")
    if content or reasoning is not None:
        item = {"type": "message", "role": "assistant", "content": [
            {"type": "output_text", "text": content}] if isinstance(content, str) else []}
        if reasoning is not None:
            item["reasoning_content"] = reasoning
        result.output.append(item)
    calls = _field(message, "tool_calls") or []
    if not isinstance(calls, list):
        result.adapter_error = ("model_tool_invalid", "模型返回了无效的工具调用列表")
        return result
    if _field(message, "function_call") or (reason == "tool_calls" and not calls):
        result.adapter_error = ("model_tool_invalid", "模型未返回可关联的函数工具调用")
    for call in calls:
        if _field(call, "type") != "function":
            result.adapter_error = ("model_tool_invalid", "模型返回了不支持的工具类型")
        function = _field(call, "function")
        result.output.append({"type": "function_call", "call_id": _field(call, "id"),
                              "name": _field(function, "name"), "arguments": _field(function, "arguments")})
    return result
