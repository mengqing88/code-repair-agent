"""Budget-driven candidate generation reuses evidence without replaying tools."""
import json

import pytest

from code_repair import repair_workflow as workflow
from code_repair.llm_client import ModelCallResult, ModelToolCall
from code_repair.repair_state import create_initial_state
from code_repair.resilience import Fault


DEFINITIONS = ({"type": "function", "name": "read_code"},)
FINAL = json.dumps({"diagnosis": "修复返回值", "patch_diff": "full diff", "question": "",
                    "clarification_required": False, "clarification_reasons": []})


def tool_reply(index, paths, *, total=3, name="read_code"):
    calls = tuple(ModelToolCall(f"call-{index}-{position}", name, json.dumps({"path": path}))
                  for position, path in enumerate(paths))
    return ModelCallResult("", total - 1, 1, total, None, tool_calls=calls,
        output_items=tuple({"type": "function_call", "call_id": call.call_id,
                           "name": call.name, "arguments": call.arguments} for call in calls))


def initial(**budget):
    return create_initial_state("finish", {"type": "pasted_code"}, "Python 函数返回值错误", **budget)


def check_closed_history(items):
    calls = [item["call_id"] for item in items if item.get("type") == "function_call"]
    outputs = [item for item in items if item.get("type") == "function_call_output"]
    assert calls == [item["call_id"] for item in outputs]
    assert items[-1]["role"] == "developer" and "工具已关闭" in items[-1]["content"]
    return outputs


def test_soft_limit_generates_candidate_before_sixty_calls(monkeypatch):
    calls, executed = [], []
    def investigate(*args):
        calls.append(args)
        return tool_reply(len(calls), [f"module{len(calls)}.py"])
    def finish(items):
        assert len(check_closed_history(items)) == 48
        return ModelCallResult(FINAL, 2, 1, 3, None)
    monkeypatch.setattr(workflow, "ask_model_with_tools", investigate)
    monkeypatch.setattr(workflow, "ask_model_with_usage", finish)
    result = workflow.llm_propose_patch(initial(), tool_definitions=DEFINITIONS,
        tool_executor=lambda name, args: executed.append(args) or {"content": "value = 1"})
    assert len(executed) == len(calls) == 48
    assert result["patch_diff"] == "full diff"
    assert result["token_usage"]["total_tokens"] == 49 * 3
    assert "estimated_cost" not in result


def test_oversized_batch_is_closed_without_any_execution(monkeypatch):
    monkeypatch.setattr(workflow, "MAX_REACT_TOOL_CALLS", 2)
    monkeypatch.setattr(workflow, "ask_model_with_tools", lambda *args: tool_reply(1, ["a.py", "b.py", "c.py"]))
    def finish(items):
        outputs = check_closed_history(items)
        assert len(outputs) == 3
        assert all(json.loads(item["output"])["executed"] is False for item in outputs)
        return ModelCallResult(FINAL, 2, 1, 3, None)
    monkeypatch.setattr(workflow, "ask_model_with_usage", finish)
    result = workflow.llm_propose_patch(initial(), tool_definitions=DEFINITIONS,
        tool_executor=lambda *args: pytest.fail("oversized batch must not execute"))
    assert result["token_usage"]["total_tokens"] == 6


def test_no_progress_finishes_and_skips_rest_of_batch(monkeypatch):
    turns = iter([tool_reply(1, ["a.py"]), tool_reply(2, ["a.py"]), tool_reply(3, ["a.py", "b.py"])])
    executed = []
    monkeypatch.setattr(workflow, "ask_model_with_tools", lambda *args: next(turns))
    def finish(items):
        outputs = check_closed_history(items)
        assert len(outputs) == 4
        assert json.loads(outputs[-1]["output"])["executed"] is False
        return ModelCallResult(FINAL, 2, 1, 3, None)
    monkeypatch.setattr(workflow, "ask_model_with_usage", finish)
    result = workflow.llm_propose_patch(initial(), tool_definitions=DEFINITIONS,
        tool_executor=lambda name, args: executed.append(args["path"]) or {"content": "value = 1"})
    assert executed == ["a.py"] * 3
    assert result["patch_diff"] == "full diff"


@pytest.mark.parametrize("resource", ["time", "tokens"])
def test_reserves_remaining_budget_for_final_candidate(monkeypatch, resource):
    clock, calls = [0.0], []
    monkeypatch.setattr(workflow, "workflow_clock", lambda: clock[0])
    def investigate(*args):
        calls.append(args)
        if resource == "time":
            clock[0] = 95.0
        return tool_reply(1, ["a.py"], total=76 if resource == "tokens" else 3)
    def finish(items):
        assert len(check_closed_history(items)) == 1
        return ModelCallResult(FINAL, 2, 1, 3, None)
    monkeypatch.setattr(workflow, "ask_model_with_tools", investigate)
    monkeypatch.setattr(workflow, "ask_model_with_usage", finish)
    result = workflow.llm_propose_patch(initial(remaining_seconds=120, remaining_tokens=100),
        tool_definitions=DEFINITIONS, tool_executor=lambda *args: {"content": "value = 1"})
    assert len(calls) == 1 and result["patch_diff"] == "full diff"
    assert result["token_usage"]["total_tokens"] == (79 if resource == "tokens" else 6)


def test_final_candidate_still_requires_schema_and_reuses_observations(monkeypatch):
    monkeypatch.setattr(workflow, "MAX_REACT_TOOL_CALLS", 1)
    monkeypatch.setattr(workflow, "ask_model_with_tools", lambda *args: tool_reply(1, ["a.py"]))
    final_inputs, executed = [], []
    def finish(items):
        final_inputs.append(items)
        if len(final_inputs) == 1:
            check_closed_history(items)
            text = "invalid JSON"
        else:
            assert any(item.get("_context_kind") == "recorded_tool_observation" for item in items)
            text = FINAL
        return ModelCallResult(text, 2, 1, 3, None)
    monkeypatch.setattr(workflow, "ask_model_with_usage", finish)
    result = workflow.llm_propose_patch(initial(), tool_definitions=DEFINITIONS,
        tool_executor=lambda *args: executed.append(args) or {"content": "value = 1"})
    assert len(final_inputs) == 2 and len(executed) == 1
    assert result["token_usage"]["total_tokens"] == 9


def test_unknown_external_write_still_pauses_without_finalization(monkeypatch):
    name = "mcp__test__write"
    monkeypatch.setattr(workflow, "ask_model_with_tools", lambda *args: tool_reply(1, ["a.py"], name=name))
    monkeypatch.setattr(workflow, "ask_model_with_usage", lambda *args: pytest.fail("unknown write must pause"))
    def execute(*args):
        raise Fault("external_unknown", "回执不明", category="unknown", outcome_unknown=True)
    with pytest.raises(Fault, match="回执不明"):
        workflow.llm_propose_patch(initial(), tool_definitions=({"type": "function", "name": name},),
            additional_tool_names=(name,), external_write=lambda _: True, tool_executor=execute)
