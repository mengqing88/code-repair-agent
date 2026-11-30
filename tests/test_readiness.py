"""O02 存活与就绪分离：有界只读探针、必需/可降级分层、公开信息最小化。"""
from __future__ import annotations

import sqlite3
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient as AnonymousClient

from code_repair import repair_api
from code_repair.repair_api import create_app, readiness_report


@pytest.fixture
def app(tmp_path):
    instance = create_app(tmp_path / "data")
    instance.state.runner.worker_mode = "inline"
    instance.state.runner.execution_backend = "host"
    return instance


def test_health_stays_liveness_only(app):
    with AnonymousClient(app) as client:
        response = client.get("/api/health")
        assert response.status_code == 200
        assert response.json() == {"status": "ok"}
        assert "checks" not in response.json()


def test_ready_anonymous_and_all_checks_ok(app):
    with AnonymousClient(app) as client:
        response = client.get("/api/ready")
        assert response.status_code == 200
        body = response.json()
        assert body["status"] == "ok"
        assert body["checks"] == {
            "database": "ok",
            "scheduler": "ok",
            "docker": "skipped",
            "qdrant": "skipped",
        }


def test_ready_required_database_unavailable(app, monkeypatch):
    def broken_connect(self):
        raise sqlite3.OperationalError("database is locked")

    with AnonymousClient(app) as client:
        #  lifespan 启动后再注入，避免影响 startup 的 recover_interrupted。
        monkeypatch.setattr(type(app.state.runner.store), "connect", broken_connect)
        response = client.get("/api/ready")
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["checks"]["database"] == "unavailable"
    assert "database is locked" not in response.text


def test_ready_required_scheduler_stopped(app):
    with AnonymousClient(app) as client:
        app.state.runner.dispatch_stop.set()
        response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["scheduler"] == "unavailable"


def test_ready_required_docker_docker_unavailable(app, monkeypatch):
    app.state.runner.execution_backend = "docker"
    monkeypatch.setattr("code_repair.docker_executor.docker_readiness", lambda: False)
    with AnonymousClient(app) as client:
        response = client.get("/api/ready")
    assert response.status_code == 503
    assert response.json()["checks"]["docker"] == "unavailable"


def test_ready_required_docker_docker_ok(app, monkeypatch):
    app.state.runner.execution_backend = "docker"
    monkeypatch.setattr("code_repair.docker_executor.docker_readiness", lambda: True)
    with AnonymousClient(app) as client:
        response = client.get("/api/ready")
    assert response.status_code == 200
    assert response.json()["checks"]["docker"] == "ok"


def test_ready_optional_qdrant_offline_degrades_but_stays_ready(app):
    class FailingClient:
        def collection_exists(self, name):
            raise RuntimeError("qdrant http://secret-host:6333 unavailable")

    object.__setattr__(app.state.runner.knowledge, "qdrant_index",
                       SimpleNamespace(client=FailingClient(), collection_name="repair_experiences"))
    with AnonymousClient(app) as client:
        response = client.get("/api/ready")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["checks"]["qdrant"] == "degraded"
    assert "secret-host" not in response.text
    assert "6333" not in response.text
    assert "RuntimeError" not in response.text


def test_ready_probe_is_bounded_and_maps_slow_check(app, monkeypatch):
    def slow(_runner):
        time.sleep(5)
        return "ok"

    monkeypatch.setattr(repair_api, "_check_database", slow)
    started = time.monotonic()
    code, payload = readiness_report(app.state.runner, timeout=0.2)
    elapsed = time.monotonic() - started
    assert code == 503
    assert set(payload["checks"]) == {"database", "scheduler", "docker", "qdrant"}
    # 探针自身有界：慢检查超时后按不可用处理，整体远小于 sleep 时长。
    assert elapsed < 2
    assert payload["checks"]["database"] == "unavailable"


def test_docker_readiness_is_bounded_and_never_raises(monkeypatch):
    from code_repair import docker_executor

    def slow_cli(_command, _timeout, **_kwargs):
        time.sleep(5)

    monkeypatch.setattr(docker_executor, "_docker_binary", lambda: "docker")
    monkeypatch.setattr(docker_executor, "_cli", slow_cli)
    started = time.monotonic()
    assert docker_executor.docker_readiness(timeout=0.05) is False
    assert time.monotonic() - started < 2


def test_ready_response_leaks_no_connection_or_path(app, tmp_path):
    with AnonymousClient(app) as client:
        response = client.get("/api/ready")
        text = response.text
    assert str(tmp_path) not in text
    assert "sqlite3" not in text
    assert "workbench.sqlite3" not in text
    assert "X-Forwarded" not in text
