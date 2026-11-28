"""Model latency settings preserve task limits and bound the entire retry window."""
import pytest

from code_repair import llm_client, resilience
from code_repair.execution_manifest import _settings_and_mcp
from code_repair.runtime_config import configuration_scope
from tests.test_chat_completions import http_model, reply, TOOL


@pytest.mark.parametrize("tool_mode", [False, True])
def test_text_and_tool_clients_receive_configured_timeout(http_model, monkeypatch, tool_mode):
    settings, sent, replies = http_model
    monkeypatch.delenv("CHAT_REQUEST_TIMEOUT_SECONDS", raising=False)
    settings["CHAT_REQUEST_TIMEOUT_SECONDS"] = "180"
    replies.append(reply())
    factory = llm_client.OpenAI
    received = []
    def client(**kwargs):
        received.append(kwargs["timeout"])
        return factory(**kwargs)
    monkeypatch.setattr(llm_client, "OpenAI", client)
    result = (llm_client.ask_model_with_tools("read source", (TOOL,)) if tool_mode
              else llm_client.ask_model_with_usage("explain the bug"))
    assert received == [180.0] and len(sent) == 1
    assert result.total_tokens == 120


@pytest.mark.parametrize("value", ["0", "-1", "601", "nan", "inf", "not-a-number", True, False])
def test_invalid_model_timeout_rejected_before_network(monkeypatch, value):
    monkeypatch.delenv("CHAT_REQUEST_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setattr(llm_client, "_chat_configuration", lambda _: (
        {"CHAT_REQUEST_TIMEOUT_SECONDS": value}, "fake-key", "https://example.invalid/v1", "model"))
    monkeypatch.setattr(llm_client, "OpenAI", lambda **kwargs: pytest.fail("invalid setting must not send"))
    with pytest.raises(resilience.Fault) as error:
        llm_client.ask_model_with_usage("explain this Python bug")
    assert error.value.code == "model_configuration_invalid"


def test_model_timeout_is_frozen_and_cannot_follow_later_env_change(monkeypatch):
    monkeypatch.setenv("CHAT_REQUEST_TIMEOUT_SECONDS", "180")
    settings, _ = _settings_and_mcp()
    assert settings["values"]["CHAT_REQUEST_TIMEOUT_SECONDS"] == "180"
    monkeypatch.setenv("CHAT_REQUEST_TIMEOUT_SECONDS", "600")
    with configuration_scope({"settings": settings}):
        assert llm_client._chat_request_timeout(settings["values"]) == 180.0
    assert llm_client._chat_request_timeout({}) == 600.0


def test_retry_window_ends_before_extra_request_even_with_long_task(monkeypatch):
    clock, calls = [0.0], []
    monkeypatch.setattr(resilience.time, "monotonic", lambda: clock[0])
    def unavailable(timeout):
        calls.append(timeout)
        clock[0] += timeout
        raise TimeoutError("simulated slow provider")
    with resilience.execution_scope(600, clock=lambda: clock[0]) as context:
        with pytest.raises(resilience.Fault) as error:
            resilience.call_with_retry("model.slow", unavailable, replay_safe=True,
                classify=lambda _: resilience.Fault("upstream_timeout", "timeout", category="transient", retryable=True),
                attempt_timeout=180, total_timeout=360, max_retries=5,
                jitter=lambda *_: 0, sleep=lambda _: None)
        assert calls == [180, 180]
        assert context.remaining() == 240
        assert error.value.code == "upstream_timeout"
        assert not context.usage_known


def test_model_attempt_is_capped_by_remaining_task_time(monkeypatch):
    clock, calls = [0.0], []
    monkeypatch.setattr(resilience.time, "monotonic", lambda: clock[0])
    def respond(timeout):
        calls.append(timeout)
        clock[0] += 30
        return "completed"
    with resilience.execution_scope(90, clock=lambda: clock[0]) as context:
        assert resilience.call_with_retry("model.slow", respond, replay_safe=True,
            classify=lambda _: pytest.fail("no failure"), attempt_timeout=180, total_timeout=360) == "completed"
        assert calls == [90] and context.remaining() == 60
