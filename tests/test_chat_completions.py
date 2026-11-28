"""Real SDK serialization against an in-memory HTTP transport; no live credentials."""
from copy import deepcopy
import json

import httpx
from openai import OpenAI
import pytest

from code_repair import llm_client
from code_repair.chat_completions import chat_request
from code_repair.input_protection import MODEL_BOUNDARY
from code_repair.resilience import Fault, execution_scope, output_schema
from code_repair.runtime_config import configuration_scope, load_settings


TOOL = {"type": "function", "name": "read_code", "description": "read source",
        "parameters": {"type": "object", "properties": {"path": {"type": "string"}},
                       "required": ["path"], "additionalProperties": False}, "strict": True}
SCHEMA = {"name": "Answer", "schema": {"type": "object", "properties": {"answer": {"type": "string"}},
                                        "required": ["answer"], "additionalProperties": False}}


def reply(content="OK", *, calls=None, reason="stop", usage=None, **message_fields):
    return {"id": "chat-test", "object": "chat.completion", "created": 1, "model": "test-model",
            "choices": [{"index": 0, "finish_reason": reason,
                         "message": {"role": "assistant", "content": content, "tool_calls": calls, **message_fields}}],
            "usage": usage if usage is not None else {"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120}}


def call(identifier="call-1", name="read_code"):
    return {"id": identifier, "type": "function", "function": {"name": name, "arguments": '{"path":"target.py"}'}}


@pytest.fixture
def http_model(monkeypatch):
    settings = {"CHAT_API_STYLE": "chat_completions", "CHAT_PRICE_PER_1K_TOKENS": "0.5",
                "CHAT_COMPLETIONS_SCHEMA_MODE": "json_object"}
    for key in (*settings, "CHAT_STRUCTURED_OUTPUT", "CHAT_CACHED_INPUT_PRICE_PER_1K_TOKENS",
                "CHAT_CONTEXT_WINDOW_TOKENS", "CHAT_CONTEXT_OUTPUT_RESERVE_TOKENS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(llm_client, "_chat_configuration", lambda _: (settings, "test-only-credential",
                                                                    "https://model.invalid/v1", "test-model"))
    requests, replies = [], []

    def handle(request):
        requests.append({"path": request.url.path, "body": json.loads(request.content)})
        assert request.url.path == "/v1/chat/completions"
        response = replies.pop(0)
        status, body = response if isinstance(response, tuple) else (200, response)
        return httpx.Response(status, json=body)

    monkeypatch.setattr(llm_client, "OpenAI", lambda **kwargs: OpenAI(
        **kwargs, http_client=httpx.Client(transport=httpx.MockTransport(handle))))
    return settings, requests, replies


def test_plain_text_and_usage_use_chat_endpoint(http_model):
    _, sent, received = http_model
    received.append(reply())
    with execution_scope(10) as context:
        result = llm_client.ask_model_with_usage("hello")
        assert context.tokens == 120 and context.active_request is None
    assert result.text == "OK" and result.cost_yuan == .06
    body = sent[0]["body"]
    assert body["messages"] == [{"role": "system", "content": MODEL_BOUNDARY + "\n"},
                                {"role": "user", "content": "hello"}]
    assert body["max_tokens"] == 40960 and body["store"] is False and body["stream"] is False
    assert not {"input", "instructions", "max_output_tokens", "text"} & body.keys()


@pytest.mark.parametrize("mode", ["json_object", "json_schema"])
def test_structured_output_preserves_contract(http_model, mode):
    settings, sent, received = http_model
    settings["CHAT_COMPLETIONS_SCHEMA_MODE"] = mode
    received.append(reply('{"answer":"ok"}'))
    with output_schema(SCHEMA):
        result = llm_client.ask_model_with_usage("answer as JSON")
    body = sent[0]["body"]
    assert json.loads(result.text) == {"answer": "ok"}
    assert body["response_format"]["type"] == mode
    if mode == "json_object":
        assert json.dumps(SCHEMA["schema"], ensure_ascii=False) in body["messages"][1]["content"]
        assert "本次未提供工具" in body["messages"][1]["content"]
    else:
        assert body["response_format"]["json_schema"] == {**SCHEMA, "strict": True}


def test_explicitly_disabled_server_schema_keeps_local_contract(http_model):
    settings, sent, received = http_model
    settings["CHAT_STRUCTURED_OUTPUT"] = "false"
    received.append(reply('{"answer":"ok"}'))
    with output_schema(SCHEMA):
        llm_client.ask_model_with_usage("answer as JSON")
    assert "response_format" not in sent[0]["body"]


def test_parallel_tool_roundtrip_preserves_ids_reasoning_and_output_roles(http_model):
    _, sent, received = http_model
    received.extend([reply(None, calls=[call(), call("call-2", "search_code")], reason="tool_calls",
                           reasoning_content="inspect both sources"), reply('{"answer":"fixed"}')])
    with execution_scope(10) as context, output_schema(SCHEMA):
        first = llm_client.ask_model_with_tools("inspect", [TOOL])
        history = [{"role": "user", "content": "inspect"}, *first.output_items,
                   {"type": "function_call_output", "call_id": "call-2", "output": '{"hits":[1]}'},
                   {"type": "function_call_output", "call_id": "call-1", "output": '{"content":"x=1"}'}]
        original = deepcopy(history)
        last = llm_client.ask_model_with_tools(history, [TOOL])
        assert context.tokens == 240
    assert history == original and json.loads(last.text) == {"answer": "fixed"}
    assert [item.call_id for item in first.tool_calls] == ["call-1", "call-2"]
    messages = sent[1]["body"]["messages"]
    assert messages[-3]["reasoning_content"] == "inspect both sources"
    assert [item["id"] for item in messages[-3]["tool_calls"]] == ["call-1", "call-2"]
    assert [(item["role"], item["tool_call_id"]) for item in messages[-2:]] == [
        ("tool", "call-2"), ("tool", "call-1")]
    assert sent[0]["body"]["tools"] == [{"type": "function", "function": {k: v for k, v in TOOL.items() if k != "type"}}]
    assert sent[0]["body"]["messages"][:2] == messages[:2]


@pytest.mark.parametrize("data,code", [
    (reply("partial", reason="length"), "model_incomplete"),
    (reply(None, refusal="denied"), "model_refused"),
    (reply(None, reason="content_filter"), "model_refused"),
    (reply(None, calls=[], reason="tool_calls"), "model_tool_invalid"),
    (reply(None, calls=[call("" )], reason="tool_calls"), "model_tool_invalid"),
    (reply(None, calls=[call(), call()], reason="tool_calls"), "model_tool_invalid"),
    (reply(None, reasoning_content=123), "upstream_protocol"),
    (reply("partial", reason=["invalid"]), "model_incomplete"),
    (reply(""), "model_empty"),
    ({**reply(), "choices": []}, "upstream_protocol"),
])
def test_invalid_replies_are_charged_before_rejection(http_model, data, code):
    _, sent, received = http_model
    received.append(data)
    with execution_scope(10) as context, pytest.raises(Fault) as caught:
        try:
            llm_client.ask_model_with_tools("inspect", [TOOL])
        finally:
            assert context.tokens == 120 and context.active_request is None
    assert caught.value.code == code and len(sent) == 1


@pytest.mark.parametrize("status", [402, 404, 401])
def test_definite_http_failures_do_not_switch_endpoints_or_retry(http_model, status):
    _, sent, received = http_model
    received.append((status, {"error": {"code": "unavailable", "message": "unavailable"}}))
    with pytest.raises(Fault) as caught:
        llm_client.ask_model_with_usage("hello")
    assert caught.value.code == f"upstream_http_{status}" and len(sent) == 1


def test_partial_and_cached_chat_usage_share_existing_accounting(http_model):
    settings, _, received = http_model
    settings["CHAT_CACHED_INPUT_PRICE_PER_1K_TOKENS"] = "0.1"
    received.extend([reply(usage={"prompt_tokens": 100, "completion_tokens": 20, "total_tokens": 120,
                                 "prompt_tokens_details": {"cached_tokens": 40}}),
                     reply(usage={"prompt_tokens": 100, "total_tokens": 130})])
    with execution_scope(10) as context:
        first = llm_client.ask_model_with_usage("hello")
        assert first.cost_yuan == pytest.approx(.044)
        second = llm_client.ask_model_with_usage("hello")
        assert second.cost_yuan is None
        assert context.tokens == 250 and not context.usage_known and not context.cost_known


def test_context_rejection_compacts_once_without_tool_execution(http_model):
    settings, sent, received = http_model
    received.extend([(400, {"error": {"code": "context_length_exceeded", "message": "context length exceeded"}}), reply()])
    history = [{"role": "user", "content": "inspect source"}]
    for i in range(4):
        history.extend([{"type": "function_call", "call_id": f"c{i}", "name": "read_code", "arguments": "{}"},
                        {"type": "function_call_output", "call_id": f"c{i}", "output": "x" * 12000}])
    result = llm_client.ask_model_with_tools(history, [TOOL])
    assert result.text == "OK" and len(sent) == 2
    assert len(json.dumps(sent[1]["body"])) < len(json.dumps(sent[0]["body"]))
    assert sent[0]["body"]["messages"][:2] == sent[1]["body"]["messages"][:2]
    assert settings["CHAT_API_STYLE"] == "chat_completions"


def test_unknown_content_is_rejected_instead_of_silently_dropped():
    for item in ({"type": "reasoning", "summary": []},
                 {"role": "user", "content": [{"type": "input_image", "image_url": "ignored"}]}):
        with pytest.raises(Fault):
            chat_request({"model": "test", "max_output_tokens": 30, "input": [item]})


def test_frozen_protocol_ignores_later_environment_changes(tmp_path, monkeypatch):
    from code_repair.chat_completions import api_style, schema_mode
    from code_repair.execution_manifest import _settings_and_mcp
    monkeypatch.setenv("CHAT_API_STYLE", "chat_completions")
    monkeypatch.setenv("CHAT_COMPLETIONS_SCHEMA_MODE", "json_object")
    settings, _ = _settings_and_mcp()
    monkeypatch.setenv("CHAT_API_STYLE", "responses")
    monkeypatch.setenv("CHAT_COMPLETIONS_SCHEMA_MODE", "json_schema")
    with configuration_scope({"settings": settings}):
        assert api_style(load_settings()) == "chat_completions"
        assert schema_mode(load_settings()) == "json_object"


def test_actual_wire_schema_is_included_in_token_preflight(http_model):
    _, sent, received = http_model
    schema = {**SCHEMA, "schema": {**SCHEMA["schema"], "description": "a long schema " * 2000}}
    received.append(reply())
    with execution_scope(10, max_tokens=1000), output_schema(schema), pytest.raises(Fault):
        llm_client.ask_model_with_usage("hello")
    assert sent == []


@pytest.mark.parametrize("key,value", [("CHAT_API_STYLE", "auto"), ("CHAT_COMPLETIONS_SCHEMA_MODE", "unknown")])
def test_invalid_protocol_configuration_fails_before_http(http_model, key, value):
    settings, sent, _ = http_model
    settings[key] = value
    with pytest.raises(Fault) as caught:
        llm_client.ask_model_with_usage("hello")
    assert caught.value.code == "model_configuration_invalid" and sent == []
