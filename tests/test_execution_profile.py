"""R06: operator-managed execution profiles bound to the frozen manifest."""
import json

import pytest

from code_repair.execution_manifest import digest, sha256, verify
from code_repair.execution_profile import PROFILE_VERSION, bind_profile, load_profile
from code_repair.resilience import Fault


TAIL_A = "a" * 64
TAIL_B = "b" * 64
TEST_COMMAND = ["python", "-m", "pytest", "-q"]


def _profile(image_tail=TAIL_A, lock_tail=TAIL_B, test_command=None):
    return {
        "version": PROFILE_VERSION,
        "profile_id": "py311-trusted-project",
        "language": "python",
        "image_digest": "repo@sha256:" + image_tail,
        "lockfiles": {"requirements.lock": lock_tail},
        "test_command": list(test_command if test_command is not None else TEST_COMMAND),
        "reproduce_command": [],
        "regression_command": [],
        "prepared_at": "2026-11-29T00:00:00Z",
    }


def _write_profile(directory, document):
    path = directory / "execution-profile.json"
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")
    profile, profile_sha = load_profile(path)
    return path, profile, profile_sha


def _manifest(image_tail=TAIL_A):
    return {
        "program": {"container": {"digest": "repo@sha256:" + image_tail,
                                  "image_id": "sha256:" + image_tail}},
        "tools": {"mcp": {"snapshot": "mcp.json", "sha256": digest({"servers": []})}},
        "retrieval": {"snapshot": "knowledge.sqlite3", "sha256": None},
        "task": {
            "task_id": "task-1",
            "test_targets": ["tests/"],
            "execution_backend": "docker",
            "allowed_paths": ["src"],
            "source_fingerprint": "fp",
            "initial_state": {"original_report": "报告"},
            "deployment_mode": "local",
            "memory": [],
            "persistence": None,
            "execution_commands": {"language": "python", "test_command": TEST_COMMAND,
                                   "reproduce_command": [], "regression_command": []},
        },
    }


def _task(config):
    return {"config": config, "state": {"task_id": "task-1", "original_report": "报告"}}


def _config(profile_path, profile_sha, lockfiles=None):
    return {
        "execution_manifest_path": "execution-manifest.json",
        "test_targets": ["tests/"], "execution_backend": "docker", "allowed_paths": ["src"],
        "source_fingerprint": "fp", "language": "python", "test_command": TEST_COMMAND,
        "reproduce_command": [], "regression_command": [], "deployment_mode": "local",
        "user_memory_snapshot": [],
        "execution_profile_path": str(profile_path),
        "execution_profile_sha256": profile_sha,
        "execution_profile_lockfiles": ({"requirements.lock": TAIL_B} if lockfiles is None else lockfiles),
    }


def _prepare(tmp_path, document=None, manifest_image=TAIL_A, lockfiles=None):
    path, profile, profile_sha = _write_profile(tmp_path, document or _profile())
    manifest = _manifest(manifest_image)
    snapshot = tmp_path / "knowledge.sqlite3"
    snapshot.write_bytes(b"frozen-knowledge")
    manifest["retrieval"]["sha256"] = sha256(snapshot)
    (tmp_path / "mcp.json").write_text(json.dumps({"servers": []}), encoding="utf-8")
    (tmp_path / "execution-manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    config = _config(path, profile_sha, lockfiles)
    config["execution_manifest_hash"] = digest(manifest)
    return _task(config), profile, manifest, profile_sha


def test_load_profile_returns_profile_and_raw_sha256(tmp_path):
    path, profile, profile_sha = _write_profile(tmp_path, _profile())
    assert profile.profile_id == "py311-trusted-project"
    assert profile.test_command == TEST_COMMAND
    assert profile_sha == sha256(path)
    assert load_profile(path)[1] == profile_sha


@pytest.mark.parametrize("mutate,code", [
    (lambda doc: doc.update(test_command=["pip", "install", "requests"]), "execution_profile_invalid"),
    (lambda doc: doc.update(reproduce_command=["curl", "https://example.com"]), "execution_profile_invalid"),
    (lambda doc: doc.update(api_key="secret"), "execution_profile_invalid"),
    (lambda doc: doc.update(image_digest="not-a-digest"), "execution_profile_invalid"),
    (lambda doc: doc.update(lockfiles={}), "execution_profile_invalid"),
    (lambda doc: doc.pop("prepared_at"), "execution_profile_invalid"),
    (lambda doc: doc.update(version="old"), "execution_profile_invalid"),
])
def test_load_profile_rejects_install_commands_credentials_and_bad_fields(tmp_path, mutate, code):
    document = _profile()
    mutate(document)
    path = tmp_path / "bad-profile.json"
    path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(Fault) as error:
        load_profile(path)
    assert error.value.code == code


def test_bind_profile_accepts_matching_frozen_task_and_manifest(tmp_path):
    task, profile, manifest, profile_sha = _prepare(tmp_path)
    evidence = bind_profile(profile, task["config"], manifest, profile_sha)
    assert evidence["verified"] is True
    assert evidence["image_digest_tail"] == TAIL_A
    assert evidence["lockfiles_checked"] == ["requirements.lock"]
    assert evidence["test_command_checked"] == TEST_COMMAND


def test_bind_profile_stops_on_image_digest_mismatch(tmp_path):
    task, profile, manifest, profile_sha = _prepare(tmp_path, manifest_image="c" * 64)
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_image_mismatch"


def test_bind_profile_classifies_missing_lockfile_as_environment_error(tmp_path):
    task, profile, manifest, profile_sha = _prepare(tmp_path, lockfiles={})
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_lockfile_missing"
    assert error.value.category == "environment"


def test_bind_profile_rejects_changed_lockfile_and_changed_test_command(tmp_path):
    task, profile, manifest, profile_sha = _prepare(tmp_path, lockfiles={"requirements.lock": "d" * 64})
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_lockfile_changed"

    task, profile, manifest, profile_sha = _prepare(tmp_path)
    manifest["task"]["execution_commands"]["test_command"] = ["python", "-m", "pytest"]
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_command_changed"


def test_bind_profile_requires_frozen_profile_sha256(tmp_path):
    task, profile, manifest, profile_sha = _prepare(tmp_path)
    task["config"].pop("execution_profile_sha256")
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_not_frozen"
    task["config"]["execution_profile_sha256"] = "0" * 64
    with pytest.raises(Fault) as error:
        bind_profile(profile, task["config"], manifest, profile_sha)
    assert error.value.code == "execution_profile_changed"


def test_verify_enforces_profile_binding_end_to_end(tmp_path):
    task, _profile_obj, manifest, _sha = _prepare(tmp_path)
    assert verify(task, tmp_path) == manifest

    task["config"]["execution_profile_lockfiles"] = {}
    with pytest.raises(Fault) as error:
        verify(task, tmp_path)
    assert error.value.code == "execution_profile_lockfile_missing"


def test_verify_keeps_legacy_path_when_no_profile_configured(tmp_path):
    task, _profile_obj, manifest, _sha = _prepare(tmp_path)
    for key in ("execution_profile_path", "execution_profile_sha256", "execution_profile_lockfiles"):
        task["config"].pop(key)
    assert verify(task, tmp_path) == manifest
