"""S04：隔离契约与实际 docker 命令一致、报告不冒充实测、宿主回退被禁止。"""
from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from code_repair.docker_executor import (
    _CAPABILITY_FLAGS, _ENV_FLAGS, _NETWORK_FLAG, _RESOURCE_FLAGS, _ROOTFS_FLAG,
    isolation_contract, run_in_docker,
)
from code_repair.repair_api import RepairRunner


def test_contract_matches_actual_docker_command_flags(tmp_path):
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls = []

    def fake_cli(command, timeout, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    image = "code-repair-sandbox:py311"
    with patch("code_repair.docker_executor.shutil.which", return_value="docker"), \
         patch("code_repair.docker_executor._cli", side_effect=fake_cli):
        run_in_docker(["python", "-c", "pass"], workspace=workspace, timeout=5, image=image)

    docker_run = next(command for command in calls if len(command) > 1 and command[1] == "run")
    contract = isolation_contract(image)
    assert contract["network"] in docker_run
    assert contract["root_filesystem"] in docker_run
    for flag in contract["capabilities"]:
        assert flag in docker_run
    for flag in contract["resources"]:
        assert flag in docker_run
    assert "--tmpfs" in docker_run
    assert f"{contract['tmpfs']['target']}:{contract['tmpfs']['options']}" in docker_run
    for flag in contract["environment"]:
        assert flag in docker_run
    user_index = docker_run.index("--user")
    assert docker_run[user_index + 1] == contract["container_user"]
    # 常量与契约来自同一事实来源，避免报告与实际命令漂移。
    assert contract["capabilities"] == list(_CAPABILITY_FLAGS)
    assert contract["resources"] == list(_RESOURCE_FLAGS)
    assert contract["environment"] == list(_ENV_FLAGS)
    assert contract["network"] == _NETWORK_FLAG
    assert contract["root_filesystem"] == _ROOTFS_FLAG


def test_contract_documents_windows_root_user_as_known_risk():
    contract = isolation_contract("img")
    assert "container_user" in contract
    assert "container_user_note" in contract
    # Windows 当前以 root 运行绑定挂载，报告必须如实写出这一公网复验风险点。
    if contract["container_user"] == "0:0":
        assert "Linux worker" in contract["container_user_note"]
    assert set(contract["mount_policy"]) == {"workspace", "sensitive_paths", "git_metadata", "extra_mounts"}


def test_expected_isolation_is_marked_not_observed():
    from evaluation.docker_acceptance import _expected_isolation
    expected = _expected_isolation()
    assert expected["kind"] == "expected_not_observed"
    assert expected["observed"] == {}
    assert "contract" in expected
    assert "不得视为通过" in expected["note"]


def test_blocked_report_still_lists_expected_isolation(tmp_path, monkeypatch):
    """daemon 不可用时也要列明允许挂载与隔离约束，且不伪造观察结果。"""
    import evaluation.docker_acceptance as acceptance_module

    def fake_run(*args, **kwargs):
        return SimpleNamespace(returncode=1, stdout="", stderr="cannot connect to the docker daemon")

    monkeypatch.setattr(acceptance_module.subprocess, "run", fake_run)
    report = {"status": "failed", "scope": "test",
              "expected_isolation": acceptance_module._expected_isolation()}
    acceptance_module.acceptance(tmp_path, report)
    assert report["status"] == "blocked"
    assert report["expected_isolation"]["kind"] == "expected_not_observed"
    assert report["expected_isolation"]["observed"] == {}
    assert "observed_isolation" not in report


def test_untrusted_mode_rejects_host_execution():
    """不可信代码禁止回退宿主执行：配置层直接拒绝。"""
    runner = object.__new__(RepairRunner)
    runner.deployment_mode = "untrusted"
    runner.execution_backend = "host"
    with pytest.raises(Exception):
        runner.create(_task_input(), user_id="some-user")


def _task_input():
    from code_repair.repair_api import TaskInput
    return TaskInput(source_type="pasted_code", code_text="def add(a, b): return a + b",
                     file_name="bug.py", error_report="add(2,1) should be 3")
