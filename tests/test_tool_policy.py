"""S02：工具政策前置裁决的统一稳定码、可读理由与账号隔离。"""
import time

import pytest

from code_repair.action_guard import ActionGuard
from code_repair.mcp_tool_client import MCPToolClient, MCPToolBinding, MCPToolPolicy
from code_repair.operation_store import OperationStore
from code_repair.resilience import Fault, digest
from code_repair.tool_authorization import ToolAuthorizations
from code_repair.tool_context import tool_call_scope
from code_repair.tool_policy import (
    ALLOW, APPROVAL_EXPIRED, APPROVAL_REQUIRED, NO_PROGRESS, NOT_AUTHORIZED,
    ROLE_FORBIDDEN, SCHEMA_INVALID, SENSITIVE_INPUT, TOOL_DISABLED,
    TOOL_POLICY_VERSION, authorization_status, build_context, context_fingerprint,
    decide, from_fault, raise_for,
)

NAME = "mcp__shop__create_order"
ARGS = {"order_id": "example-7", "message": "create an example order"}


def make_client(tmp_path, monkeypatch, store=None):
    store = store or OperationStore(tmp_path / "operations.sqlite3")
    client = MCPToolClient(tmp_path / "empty.json", operation_store=store,
                           task_id="task-a", principal="alice")
    client._loop = object()
    client._bindings[NAME] = MCPToolBinding("shop", "create_order", {
        "type": "object",
        "properties": {"order_id": {"type": "string"}, "message": {"type": "string"}},
        "required": ["order_id", "message"], "additionalProperties": False,
    }, MCPToolPolicy(access="external_write", resource_argument="order_id"))
    return client, ToolAuthorizations(store)


def test_allowed_disabled_schema_role_and_expired_are_distinguished(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    base = dict(enabled=True, role_allowed=True, schema_valid=True,
                sensitive=False, authorization="approved")

    assert decide(client.policy_context(NAME), **base).code == ALLOW
    assert decide(client.policy_context(NAME), **{**base, "enabled": False}).code == TOOL_DISABLED
    assert decide(client.policy_context(NAME), **{**base, "schema_valid": False}).code == SCHEMA_INVALID
    assert decide(client.policy_context(NAME), **{**base, "role_allowed": False}).code == ROLE_FORBIDDEN
    assert decide(client.policy_context(NAME), **{**base, "authorization": "expired"}).code == APPROVAL_EXPIRED
    assert decide(client.policy_context(NAME), **{**base, "authorization": "none"}).code == APPROVAL_REQUIRED
    assert decide(client.policy_context(NAME), **{**base, "sensitive": True}).code == SENSITIVE_INPUT


def test_precedence_is_stable_when_multiple_checks_fail(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    decision = decide(client.policy_context(NAME), enabled=False, role_allowed=False,
                      schema_valid=False, sensitive=True, authorization="expired")
    assert decision.code == TOOL_DISABLED


def test_decision_freezes_tool_user_task_path_risk_and_version(tmp_path, monkeypatch):
    from code_repair.tool_policy import build_context
    context = build_context(tool=NAME, principal="alice", task_id="task-a",
                            task_path="task-a/input/project", risk="external_write")
    decision = decide(context, authorization="approved")
    assert decision.context.policy_version == TOOL_POLICY_VERSION
    assert decision.context_fingerprint == context_fingerprint(context)
    assert decision.context_fingerprint == digest({
        "tool": NAME, "principal": "alice", "task_id": "task-a",
        "task_path": "task-a/input/project", "risk": "external_write",
        "policy_version": TOOL_POLICY_VERSION,
    })
    other = build_context(tool=NAME, principal="bob", task_id="task-a",
                          task_path="task-a/input/project", risk="external_write")
    assert decide(other, authorization="approved").context_fingerprint != decision.context_fingerprint


def test_reason_is_readable_and_bound_to_code():
    context = build_context(tool=NAME, principal="alice", task_id="task-a",
                            task_path="", risk="external_write")
    for code in (TOOL_DISABLED, SCHEMA_INVALID, ROLE_FORBIDDEN, APPROVAL_EXPIRED, ALLOW):
        decision = decide(context, enabled=(code != TOOL_DISABLED),
                          role_allowed=(code != ROLE_FORBIDDEN),
                          schema_valid=(code != SCHEMA_INVALID),
                          authorization="expired" if code == APPROVAL_EXPIRED else "approved")
        assert decision.code == code
        assert decision.reason and isinstance(decision.reason, str)
        assert decision.reason != ""


def test_raise_for_keeps_existing_fault_code_but_adds_stable_code(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    decision = decide(client.policy_context(NAME), authorization="expired")
    with pytest.raises(Fault) as raised:
        raise_for(decision)
    assert raised.value.code == "tool_authorization_stale"
    assert raised.value.details["policy_code"] == APPROVAL_EXPIRED
    assert raised.value.details["policy_version"] == TOOL_POLICY_VERSION
    assert raise_for(decide(client.policy_context(NAME), authorization="approved")) is None


def test_from_fault_maps_existing_codes_without_losing_message():
    context = build_context(tool=NAME, principal="alice", task_id="task-a",
                            task_path="", risk="external_write")
    fault = Fault("agent_tool_forbidden", "当前角色无权使用该工具", category="permission")
    decision = from_fault(fault, context)
    assert decision.code == ROLE_FORBIDDEN
    assert decision.reason == "当前角色无权使用该工具"
    unknown = from_fault(Fault("some_new_code", "未分类", category="internal"), context)
    assert unknown.code == NOT_AUTHORIZED


def test_authorization_status_classifies_expiry():
    now = time.time()
    assert authorization_status(None, now=now) == "none"
    assert authorization_status({"status": "approved", "expires_at": now - 1}, now=now) == "expired"
    assert authorization_status({"status": "pending", "expires_at": now + 10}, now=now) == "pending"
    assert authorization_status({"status": "approved", "expires_at": now + 10}, now=now) == "approved"


def test_preflight_reads_server_state_only_and_reports_external_write(tmp_path, monkeypatch):
    client, auth = make_client(tmp_path, monkeypatch)
    decision = client.preflight(NAME, ARGS)
    assert decision.code == APPROVAL_REQUIRED
    assert decision.context.risk == "external_write"
    with tool_call_scope("call-1"):
        with pytest.raises(Fault):
            client.call_tool(NAME, ARGS)
    advanced = client.preflight(NAME, ARGS)
    assert advanced.code == APPROVAL_REQUIRED
    assert client.approval_status(NAME, ARGS) == "pending"
    assert decision.context_fingerprint == advanced.context_fingerprint


def test_preflight_flags_schema_error_before_execution(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    decision = client.preflight(NAME, {"order_id": "only-one"})
    assert decision.code == SCHEMA_INVALID
    assert decision.category == "validation"


def test_preflight_requires_role_when_role_is_active(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    assert client.preflight(NAME, ARGS, role="supervisor").code == ROLE_FORBIDDEN
    assert client.preflight(NAME, ARGS, role="patcher").code == APPROVAL_REQUIRED


def test_disabled_when_tool_not_connected(tmp_path, monkeypatch):
    client, _ = make_client(tmp_path, monkeypatch)
    client._loop = None
    assert client.preflight(NAME, ARGS).code == TOOL_DISABLED
    assert client.policy_context("mcp__shop__unknown").risk == "read_only"


def test_approval_query_requires_matching_task_and_principal(tmp_path, monkeypatch):
    client, auth = make_client(tmp_path, monkeypatch)
    with tool_call_scope("call-1"):
        with pytest.raises(Fault):
            client.call_tool(NAME, ARGS)
    identifier = auth.pending(client.task_id, client.principal)[0]["authorization_id"]
    assert auth.describe(identifier, client.task_id, client.principal)["status"] == "pending"
    assert auth.describe(identifier, client.task_id, "mallory") is None
    assert auth.describe(identifier, "other-task", client.principal) is None
    assert auth.status_for("other-task", "mallory", NAME, ARGS, {}) == {"status": "none", "expires_at": 0}


def test_approval_query_marks_expiry_without_mutating(tmp_path, monkeypatch):
    client, auth = make_client(tmp_path, monkeypatch)
    with tool_call_scope("call-1"):
        with pytest.raises(Fault):
            client.call_tool(NAME, ARGS)
    identifier = auth.pending(client.task_id, client.principal)[0]["authorization_id"]
    with auth.operations.connect() as db:
        db.execute("UPDATE tool_authorizations SET expires_at=? WHERE id=?", (time.time() - 1, identifier))
    assert auth.describe(identifier, client.task_id, client.principal)["status"] == "expired"
    assert client.approval_status(NAME, ARGS) == "expired"
    assert client.preflight(NAME, ARGS).code == APPROVAL_EXPIRED


def test_action_guard_no_progress_carries_stable_code():
    guard = ActionGuard(repetitions=3)
    payload = {"data": "x"}
    guard.observe("read", {"b": 2, "a": 1}, payload)
    guard.observe("read", {"a": 1, "b": 2}, payload)
    with pytest.raises(Fault) as raised:
        guard.observe("read", {"a": 1, "b": 2}, payload)
    assert raised.value.code == "agent_no_progress"
    assert raised.value.details["policy_code"] == NO_PROGRESS
    assert raised.value.next_action
