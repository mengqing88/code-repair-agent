"""S06：登录/提交入口的应用级限流、来源维度与脱敏诊断。"""
import time

from fastapi.testclient import TestClient
import pytest

from code_repair.knowledge_base import KnowledgeBase
from code_repair.repair_api import create_app
from code_repair.user_accounts import UserAccounts, password_hash

PASSWORD = "test-account-password-123"


@pytest.fixture
def app(tmp_path, monkeypatch):
    application = create_app(tmp_path / "data")
    runner = application.state.runner
    monkeypatch.setattr(runner, "submit", lambda *args: None)
    runner.knowledge = KnowledgeBase(runner.knowledge.path, embedder=lambda _: [1.0, 0.0])
    yield application
    runner.pool.shutdown(wait=True)


def client_from(app, address):
    return TestClient(app, client=(address, 5000))


def seed_user(app, username="alice"):
    accounts = app.state.runner.accounts
    with accounts.connect() as db:
        import uuid
        user_id = uuid.uuid4().hex
        db.execute("INSERT INTO users VALUES (?,?,?,?)",
                   (user_id, username, password_hash(PASSWORD), time.time()))
    return user_id


def test_limit_key_never_contains_identity():
    key = UserAccounts.limit_key("login", "key", "alice")
    assert len(key) == 64 and int(key, 16) >= 0
    assert "alice" not in key and "login" not in key


def test_repeated_login_from_same_source_is_throttled(app):
    seed_user(app)
    with client_from(app, "10.0.0.1") as client:
        for _ in range(10):
            assert client.post("/api/auth/login",
                               json={"username": "alice", "password": "wrong"}).status_code == 401
        limited = client.post("/api/auth/login",
                              json={"username": "alice", "password": "wrong"})
        assert limited.status_code == 429
        assert limited.headers["Retry-After"] == "60"
        assert limited.json()["error"]["code"] == "rate_limited"
        assert limited.json()["error"]["details"]["retry_after_seconds"] == 60


def test_different_users_sharing_source_share_ip_budget(app):
    for name in ("alice", "bob", "carol", "dave"):
        seed_user(app, name)
    with client_from(app, "10.0.0.2") as client:
        # 每个用户名各 7 次（低于 name 阈值 10），同一 IP 累计 4*7=28。
        for name in ("alice", "bob", "carol", "dave"):
            for _ in range(7):
                assert client.post("/api/auth/login", json={"username": name, "password": "wrong"}).status_code == 401
        # 继续从该来源尝试，IP 累计达到 31 后受限，证明 IP 维度被共享。
        for _ in range(2):
            assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": "bob", "password": "wrong"}).status_code == 429


def test_independent_sources_have_independent_budgets(app):
    seed_user(app, "alice")
    with client_from(app, "10.0.0.3") as first:
        for _ in range(11):
            assert first.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code in (401, 429)
        assert first.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 429
    # 另一个来源、另一个用户名不受前一组失败影响。
    seed_user(app, "carol")
    with client_from(app, "10.0.0.4") as second:
        assert second.post("/api/auth/login", json={"username": "carol", "password": PASSWORD}).status_code == 200


def test_successful_login_releases_failed_counter(app):
    seed_user(app, "alice")
    with client_from(app, "10.0.0.5") as client:
        for _ in range(9):
            assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
        # 成功登录释放累计，正常用户不会被后续尝试误锁。
        assert client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200
        # 释放后计数从零开始，需重新累计到阈值才受限。
        for _ in range(10):
            assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 401
        assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 429


def test_rate_limit_recovers_after_window(app, monkeypatch):
    seed_user(app, "alice")
    accounts = app.state.runner.accounts
    with client_from(app, "10.0.0.6") as client:
        for _ in range(11):
            client.post("/api/auth/login", json={"username": "alice", "password": "wrong"})
        assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}).status_code == 429
        # 把窗口起点前移，模拟时间流逝。
        with accounts.connect() as db:
            db.execute("UPDATE auth_limits SET started=?", (time.time() - 120,))
        assert client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).status_code == 200


def test_proxy_forwarded_header_is_ignored(app):
    seed_user(app, "alice")
    # 伪造转发头不能改变服务端采用的来源：仍按直连地址累计。
    headers = {"X-Forwarded-For": "203.0.113.9", "X-Real-IP": "203.0.113.9"}
    with client_from(app, "10.0.0.7") as client:
        for _ in range(11):
            client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}, headers=headers)
        assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"}, headers=headers).status_code == 429
    # 换一个伪造转发头但相同直连地址，仍受限；证明没有读取转发头。
    with client_from(app, "10.0.0.7") as client:
        assert client.post("/api/auth/login", json={"username": "alice", "password": "wrong"},
                           headers={"X-Forwarded-For": "198.51.100.1"}).status_code == 429


def test_task_submission_is_limited_but_idempotent_replay_is_not(app):
    user_id = seed_user(app, "alice")
    task = {"source_type": "pasted_code", "language": "python",
            "code_text": "value = 1\n", "error_report": "Expected value 2"}
    from code_repair.user_accounts import csrf_token
    with client_from(app, "10.0.0.8") as client:
        token = client.post("/api/auth/login", json={"username": "alice", "password": PASSWORD}).cookies.get("repair_session")
        assert token
        # login 成功释放了失败计数；这里用登录会话提交任务。
        client.headers.update({"X-Account-ID": user_id, "X-CSRF-Token": csrf_token(token)})
        first = client.post("/api/tasks", json=task, headers={"Idempotency-Key": "idem-s06-1"})
        assert first.status_code == 202, first.text
        # 幂等重放不占位：先记下账号计数，重放后计数不变。
        accounts = app.state.runner.accounts
        key = accounts.limit_key("task_create:account", "key", user_id)
        with accounts.connect() as db:
            before = db.execute("SELECT attempts FROM auth_limits WHERE key=?", (key,)).fetchone()[0]
        replay = client.post("/api/tasks", json=task, headers={"Idempotency-Key": "idem-s06-1"})
        assert replay.status_code == 202
        assert replay.json()["state"]["task_id"] == first.json()["state"]["task_id"]
        with accounts.connect() as db:
            after = db.execute("SELECT attempts FROM auth_limits WHERE key=?", (key,)).fetchone()[0]
        assert after == before
