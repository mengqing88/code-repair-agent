"""W01: read-only plan preview endpoint and manifest-bound task plan."""
import json
from pathlib import Path

from fastapi.testclient import TestClient as AnonymousClient
import pytest

from tests.test_account_support import TestClient
from tests.test_repair_api import app_at


BASE = {
    "source_type": "pasted_code",
    "error_report": "add(2, 1) 返回 1，期望返回 3；调用 add(2, 1) 可稳定复现",
    "test_target": "tests/test_add.py",
    "language": "python",
    "test_command": "pytest -q",
}


@pytest.fixture
def client(tmp_path):
    with TestClient(app_at(tmp_path / "web")) as value:
        yield value


def _tasks(root):
    directory = root / "tasks"
    if not directory.exists():
        return []
    return sorted(str(path.relative_to(directory)) for path in directory.rglob("*"))


def test_preview_is_read_only_and_creates_no_task(client, monkeypatch):
    runner = client.app.state.runner
    root = runner.store.root
    before = _tasks(root)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("plan preview must not create a task")
    monkeypatch.setattr(runner, "create", forbidden)
    response = client.post("/api/tasks/plan-preview", json=BASE)
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["preview_only"] is True and payload["task_created"] is False
    plan = payload["plan"]
    assert plan["complexity"] == "simple"
    assert plan["verification_commands"]["will_execute_now"] is False
    assert plan["execution_manifest_sha256"] is None
    assert _tasks(root) == before


def test_preview_rejects_source_payload_fields(client):
    payload = {**BASE, "path": "F:/private/repo/app.py", "code_text": "SECRET_SOURCE"}
    response = client.post("/api/tasks/plan-preview", json=payload)
    assert response.status_code == 422
    assert "extra" in response.text.lower() or "不允许" in response.text or "extra_forbidden" in response.text


def test_preview_rejects_invalid_command(client):
    response = client.post("/api/tasks/plan-preview", json={**BASE, "test_command": "pytest\nrm -rf /"})
    assert response.status_code == 422


def test_preview_untrusted_mode_rejects_local_path_source(client):
    client.app.state.runner.deployment_mode = "untrusted"
    response = client.post("/api/tasks/plan-preview", json={**BASE, "source_type": "python_file"})
    assert response.status_code == 403
    assert "本地路径" in response.text


def test_preview_correction_preserves_facts_and_history(client):
    original = client.post("/api/tasks/plan-preview", json={
        **BASE, "error_report": "add 有时候可能返回错误结果，不确定期望值"}).json()["plan"]
    response = client.post("/api/tasks/plan-preview", json={
        **BASE, "error_report": "add 有时候可能返回错误结果，不确定期望值",
        "base_plan": original, "correction": "期望输出固定为 3"})
    assert response.status_code == 200, response.text
    corrected = response.json()["plan"]
    assert corrected["facts"] == original["facts"]
    assert corrected["assumptions"] == original["assumptions"]
    assert corrected["original_clarifications_needed"] == original["clarifications_needed"]
    assert corrected["supersedes_plan_sha256"] == original["plan_sha256"]
    assert corrected["corrections"] == [{"index": 1, "text": "期望输出固定为 3"}]
    assert corrected["clarifications"] == ["期望输出固定为 3"]
    assert corrected["plan_sha256"] != original["plan_sha256"]


def test_preview_rejects_tampered_base_plan(client):
    plan = client.post("/api/tasks/plan-preview", json=BASE).json()["plan"]
    tampered = dict(plan, facts=["计划授权修改任何文件"])
    response = client.post("/api/tasks/plan-preview", json={
        **BASE, "base_plan": tampered, "correction": "更正"})
    assert response.status_code == 422
    assert "摘要" in response.text


def test_preview_rejects_stale_input_and_empty_correction(client):
    plan = client.post("/api/tasks/plan-preview", json=BASE).json()["plan"]
    empty = client.post("/api/tasks/plan-preview", json={
        **BASE, "base_plan": plan, "correction": "   "})
    assert empty.status_code == 422
    stale = client.post("/api/tasks/plan-preview", json={
        **BASE, "test_command": "pytest -q -k add",
        "base_plan": plan, "correction": "更正"})
    assert stale.status_code == 422
    assert "输入已变化" in stale.text


def test_task_plan_requires_authentication(client):
    with AnonymousClient(client.app) as anonymous:
        response = anonymous.get("/api/tasks/" + "c" * 32 + "/plan")
    assert response.status_code in (401, 403)


def test_task_plan_is_bound_to_frozen_manifest(client, monkeypatch):
    runner = client.app.state.runner
    monkeypatch.setattr(runner, "submit", lambda *_args, **_kwargs: None)
    created = client.post("/api/tasks", json={
        **BASE, "code_text": "def add(a, b):\n    return a - b\n"})
    assert created.status_code == 202, created.text
    task_id = created.json()["state"]["task_id"]

    plan_response = client.get(f"/api/tasks/{task_id}/plan")
    assert plan_response.status_code == 200, plan_response.text
    plan = plan_response.json()["plan"]
    manifest_response = client.get(f"/api/tasks/{task_id}/manifest")
    assert manifest_response.status_code == 200, manifest_response.text
    manifest_payload = manifest_response.json()

    assert plan_response.json()["sha256"] == manifest_payload["sha256"]
    assert plan["execution_manifest_sha256"] == manifest_payload["sha256"]
    assert plan["input_sha256"] == manifest_payload["manifest"]["task"]["input_sha256"]
    assert plan["task_id"] == task_id
    assert plan["bound_to"] == "frozen_execution_manifest"
    assert plan["verification_commands"]["will_execute_now"] is False
    assert plan["report_is_untrusted_data"] is True


def test_task_plan_rejects_task_without_frozen_manifest(client):
    runner = client.app.state.runner
    user_id = client.headers["X-Account-ID"]
    from code_repair.recovery_store import initial_progress
    from code_repair.repair_state import create_initial_state
    task_id = "d" * 32
    state = create_initial_state(task_id, {"type": "pasted_code"}, "original report")
    runner.store.create_once({"state": state, "execution": "idle", "review": None,
                              "progress": initial_progress(), "config": {"principal": user_id}},
                             f"seed-{task_id[:8]}", {}, user_id)
    response = client.get(f"/api/tasks/{task_id}/plan")
    assert response.status_code == 422
    assert "执行清单" in response.text or "manifest" in response.text.lower()
