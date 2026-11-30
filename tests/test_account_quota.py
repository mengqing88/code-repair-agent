"""S07：账号级活跃与排队配额，占位来自持久化任务。"""
import json

from fastapi.testclient import TestClient
import pytest

from code_repair import account_quota
from code_repair.account_quota import (
    ACTIVE_QUOTA_EXCEEDED, QUEUED_QUOTA_EXCEEDED, AccountQuota,
    configured_quota, decide, occupies, usage,
)
from code_repair.knowledge_base import KnowledgeBase
from code_repair.repair_api import create_app
from code_repair.user_accounts import password_hash, csrf_token
import time
import uuid

PASSWORD = "test-account-password-123"
TASK = {"source_type": "pasted_code", "language": "python",
        "code_text": "value = 1\n", "error_report": "Expected value 2"}


@pytest.fixture
def app(tmp_path, monkeypatch):
    application = create_app(tmp_path / "data")
    runner = application.state.runner
    monkeypatch.setattr(runner, "submit", lambda *args: None)
    runner.knowledge = KnowledgeBase(runner.knowledge.path, embedder=lambda _: [1.0, 0.0])
    # 缩小上限便于测试；上限只影响配额，不改总 Token/上传限制。
    monkeypatch.setattr(account_quota, "configured_quota",
                        lambda: AccountQuota(active_limit=2, queued_limit=3))
    yield application
    runner.pool.shutdown(wait=True)


def seed_user(application, username):
    accounts = application.state.runner.accounts
    uid = uuid.uuid4().hex
    with accounts.connect() as db:
        db.execute("INSERT INTO users VALUES (?,?,?,?)",
                   (uid, username, password_hash(PASSWORD), time.time()))
    return uid


def session_client(application, username):
    user_id = seed_user(application, username)
    client = TestClient(application)
    response = client.post("/api/auth/login", json={"username": username, "password": PASSWORD})
    assert response.status_code == 200, response.text
    token = client.cookies.get("repair_session")
    client.headers.update({"X-Account-ID": user_id, "X-CSRF-Token": csrf_token(token)})
    return client, user_id


def submit(client, key):
    return client.post("/api/tasks", json=TASK, headers={"Idempotency-Key": key})


def set_status(application, task_id, status, execution="idle"):
    store = application.state.runner.store
    with store.connect() as db:
        row = db.execute("SELECT payload FROM tasks WHERE id=?", (task_id,)).fetchone()
        task = json.loads(row[0])
        task["state"]["status"] = status
        task["execution"] = execution
        db.execute("UPDATE tasks SET payload=? WHERE id=?",
                   (json.dumps(task, ensure_ascii=False), task_id))


def test_usage_and_decide_distinguish_active_and_queued():
    assert usage([{"execution": "queued", "state": {"status": "queued"}}]) == {"active": 0, "queued": 1}
    assert usage([{"execution": "idle", "state": {"status": "reproducing"}}]) == {"active": 1, "queued": 0}
    assert not occupies({"state": {"status": "succeeded"}})
    assert occupies({"state": {"status": "reviewable"}})
    assert not occupies({"state": {"status": "failed"}})
    quota = AccountQuota(active_limit=2, queued_limit=3)
    assert decide({"active": 2, "queued": 0}, quota)["code"] == ACTIVE_QUOTA_EXCEEDED
    assert decide({"active": 0, "queued": 3}, quota)["code"] == QUEUED_QUOTA_EXCEEDED
    assert decide({"active": 1, "queued": 1}, quota)["allowed"] is True


def test_configured_quota_defaults_and_invalid_values(monkeypatch):
    for name in ("REPAIR_ACCOUNT_ACTIVE_LIMIT", "REPAIR_ACCOUNT_QUEUED_LIMIT"):
        monkeypatch.delenv(name, raising=False)
    quota = configured_quota()
    assert quota.active_limit > 0 and quota.queued_limit > 0
    monkeypatch.setenv("REPAIR_ACCOUNT_ACTIVE_LIMIT", "0")
    monkeypatch.setenv("REPAIR_ACCOUNT_QUEUED_LIMIT", "not-a-number")
    adjusted = configured_quota()
    assert adjusted.active_limit > 0 and adjusted.queued_limit > 0


def test_same_account_hits_queued_limit_and_other_account_still_submits(app):
    alice, _ = session_client(app, "alice")
    for index in range(3):
        assert submit(alice, f"alice-q-{index}").status_code == 202
    limited = submit(alice, "alice-q-overflow")
    assert limited.status_code == 429
    assert limited.headers["Retry-After"] == "60"
    assert limited.json()["error"]["code"] == QUEUED_QUOTA_EXCEEDED
    bob, _ = session_client(app, "bob")
    assert submit(bob, "bob-quota-1").status_code == 202


def test_idempotent_replay_does_not_consume_extra_slot(app):
    alice, user_id = session_client(app, "alice")
    first = submit(alice, "idem-slot-1")
    assert first.status_code == 202
    task_id = first.json()["state"]["task_id"]
    store = app.state.runner.store
    with store.connect() as db:
        before = store.account_task_usage(db, user_id)
    replay = submit(alice, "idem-slot-1")
    assert replay.status_code == 202
    assert replay.json()["state"]["task_id"] == task_id
    with store.connect() as db:
        after = store.account_task_usage(db, user_id)
    assert after == before


def test_terminal_task_releases_quota(app):
    alice, user_id = session_client(app, "alice")
    for index in range(3):
        assert submit(alice, f"alice-rel-{index}").status_code == 202
    assert submit(alice, "alice-rel-overflow").status_code == 429
    store = app.state.runner.store
    with store.connect() as db:
        task_ids = [row[0] for row in db.execute(
            "SELECT t.id FROM tasks t JOIN task_owners o ON o.task_id=t.id WHERE o.user_id=?",
            (user_id,)).fetchall()]
    set_status(app, task_ids[0], "succeeded")
    assert submit(alice, "alice-rel-after").status_code == 202


def test_reviewable_and_needs_input_still_occupy(app):
    alice, user_id = session_client(app, "alice")
    for index in range(3):
        assert submit(alice, f"alice-hold-{index}").status_code == 202
    store = app.state.runner.store
    with store.connect() as db:
        task_ids = [row[0] for row in db.execute(
            "SELECT t.id FROM tasks t JOIN task_owners o ON o.task_id=t.id WHERE o.user_id=?",
            (user_id,)).fetchall()]
    # reviewable 与 needs_input 均非终态：把两个任务改成这两态后 active 达到上限 2。
    set_status(app, task_ids[0], "reviewable")
    set_status(app, task_ids[1], "needs_input")
    limited = submit(alice, "alice-hold-overflow")
    assert limited.status_code == 429
    assert limited.json()["error"]["code"] == ACTIVE_QUOTA_EXCEEDED


def test_active_limit_distinct_from_queued(app):
    alice, _ = session_client(app, "alice")
    # 把前两个任务改为活跃态（reproducing/validating），queued 名额空出但 active 达上限。
    store = app.state.runner.store
    ids = []
    for index in range(2):
        response = submit(alice, f"alice-active-{index}")
        assert response.status_code == 202
        ids.append(response.json()["state"]["task_id"])
    set_status(app, ids[0], "reproducing")
    set_status(app, ids[1], "validating")
    assert submit(alice, "alice-active-overflow").status_code == 429
    assert submit(alice, "alice-active-overflow").json()["error"]["code"] == ACTIVE_QUOTA_EXCEEDED


def test_usage_survives_new_store_instance(tmp_path, monkeypatch):
    """重启核对：同一 root 新建 TaskStore 仍从持久化任务得出相同占位。"""
    from pathlib import Path
    from code_repair.repair_api import TaskStore
    root = Path(tmp_path) / "data"
    store = TaskStore(root)
    with store.connect() as db:
        # 手动构造两条占用任务与 owner，绕过 worker。
        for index in range(2):
            task_id = uuid.uuid4().hex
            payload = {"state": {"task_id": task_id, "status": "queued"}, "execution": "queued"}
            db.execute("INSERT INTO tasks VALUES (?,?)", (task_id, json.dumps(payload)))
            db.execute("INSERT OR IGNORE INTO task_owners VALUES (?,?)", (task_id, "owner-1"))
        usage_before = store.account_task_usage(db, "owner-1")
    # 重新打开连接模拟进程重启。
    restarted = TaskStore(root)
    with restarted.connect() as db:
        usage_after = restarted.account_task_usage(db, "owner-1")
    assert usage_before == usage_after == {"active": 0, "queued": 2}
