"""Operator-managed execution profiles for trusted project dependencies.

The profile is a declaration, not a runner: it binds a prebuilt image digest,
the target project's dependency-lock hashes and the frozen test command.
Nothing here installs packages, reaches the network, or runs a command suggested
by a model. The default task container remains offline via docker_executor.
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re

from code_repair.resilience import Fault


PROFILE_VERSION = "execution-profile-1"
_HEX64 = re.compile(r"^[a-f0-9]{64}$")
_DIGEST_TAIL = re.compile(r"([a-f0-9]{64})$")
_FORBIDDEN_COMMAND = re.compile(
    r"(?i)\b(?:pip3?|npm|yarn|pnpm|apt-get|apk|conda|poetry|uv)\s+(?:install|add|sync)\b"
    r"|\b(?:curl|wget)\b|\b(?:sh|bash)\s+-c\b")
_SECRET_FIELD = re.compile(r"(?i)(api[_-]?key|token|password|secret|credential)")


@dataclass(frozen=True)
class ExecutionProfile:
    profile_id: str
    language: str
    image_digest: str
    lockfiles: dict[str, str]
    test_command: list[str]
    reproduce_command: list[str]
    regression_command: list[str]
    prepared_at: str


def _commands(profile_commands):
    if not isinstance(profile_commands, list) or any(not isinstance(item, str) for item in profile_commands):
        raise Fault("execution_profile_invalid", "执行命令必须是字符串数组", category="validation")
    joined = "\n".join(profile_commands)
    if _FORBIDDEN_COMMAND.search(joined):
        raise Fault("execution_profile_invalid", "执行档案不能包含依赖安装或网络下载命令",
                    category="validation",
                    next_action="由操作者在受控准备步骤预装依赖并重建镜像")
    return list(profile_commands)


def load_profile(path):
    """Load an operator-authored profile and return (profile, sha256 of raw bytes)."""
    try:
        raw = Path(path).read_bytes()
        document = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, UnicodeError) as error:
        raise Fault("execution_profile_unreadable", "执行档案不可读或不是 UTF-8 JSON",
                    category="validation") from error
    if not isinstance(document, dict) or document.get("version") != PROFILE_VERSION:
        raise Fault("execution_profile_invalid", "执行档案版本不匹配", category="validation")
    if any(_SECRET_FIELD.search(str(key)) for key in document):
        raise Fault("execution_profile_invalid", "执行档案不得包含凭据字段", category="validation")
    try:
        profile_id, language = document["profile_id"], document["language"]
        image_digest, lockfiles = document["image_digest"], document["lockfiles"]
        prepared_at = document["prepared_at"]
        test_command = _commands(document["test_command"])
        reproduce_command = _commands(document.get("reproduce_command", []))
        regression_command = _commands(document.get("regression_command", []))
    except KeyError as error:
        raise Fault("execution_profile_invalid", f"执行档案缺少字段 {error.args[0]}",
                    category="validation") from None
    if (not isinstance(profile_id, str) or not profile_id.strip()
            or not isinstance(language, str) or not language.strip()
            or not isinstance(prepared_at, str) or not prepared_at.strip()):
        raise Fault("execution_profile_invalid", "档案标识、语言和准备时间必须是非空字符串",
                    category="validation")
    if not isinstance(image_digest, str) or not _DIGEST_TAIL.search(image_digest.strip()):
        raise Fault("execution_profile_invalid", "镜像摘要必须是可核对的 sha256 值",
                    category="validation")
    if (not isinstance(lockfiles, dict) or not lockfiles
            or any(not isinstance(name, str) or not name.strip() or not isinstance(value, str)
                   or not _HEX64.fullmatch(value) for name, value in lockfiles.items())):
        raise Fault("execution_profile_invalid", "锁文件映射必须是文件到 sha256 的非空对象",
                    category="validation")
    profile = ExecutionProfile(
        profile_id=profile_id.strip(), language=language.strip(), image_digest=image_digest.strip(),
        lockfiles=dict(lockfiles), test_command=test_command,
        reproduce_command=reproduce_command, regression_command=regression_command,
        prepared_at=prepared_at.strip())
    return profile, hashlib.sha256(raw).hexdigest()


def _image_tail(value):
    match = _DIGEST_TAIL.search(str(value or ""))
    return match.group(1) if match else None


def bind_profile(profile, task_config, manifest, profile_sha256):
    """Fail closed unless the frozen task and manifest agree with the operator profile."""
    frozen = task_config.get("execution_profile_sha256")
    if not frozen:
        raise Fault("execution_profile_not_frozen", "启用执行档案时必须冻结档案 SHA-256",
                    category="validation")
    if frozen != profile_sha256:
        raise Fault("execution_profile_changed", "执行档案内容已变化", category="validation")

    container = ((manifest.get("program") or {}).get("container") or {})
    image = container.get("digest") or container.get("image_id")
    if not image or _image_tail(image) is None:
        raise Fault("execution_profile_image_unresolved", "冻结清单没有可核对的镜像摘要",
                    category="environment",
                    next_action="由操作者预构建镜像并把摘要写入冻结清单")
    if _image_tail(image) != _image_tail(profile.image_digest):
        raise Fault("execution_profile_image_mismatch", "执行档案与冻结清单的镜像摘要不一致",
                    category="validation")

    observed = task_config.get("execution_profile_lockfiles") or {}
    if not isinstance(observed, dict):
        raise Fault("execution_profile_invalid", "任务锁文件证据格式无效", category="validation")
    for name, expected in profile.lockfiles.items():
        if name not in observed:
            raise Fault("execution_profile_lockfile_missing", f"任务缺少锁文件 {name}",
                        category="environment",
                        next_action="确认受控准备步骤已纳入该依赖锁文件",
                        details={"lockfile": name})
        if observed[name] != expected:
            raise Fault("execution_profile_lockfile_changed", f"锁文件 {name} 与执行档案不符",
                        category="validation", details={"lockfile": name})

    commands = (manifest.get("task") or {}).get("execution_commands") or {}
    frozen_test = commands.get("test_command") or []
    if profile.test_command and list(frozen_test) != profile.test_command:
        raise Fault("execution_profile_command_changed", "执行档案与冻结的测试命令不一致",
                    category="validation")
    frozen_language = commands.get("language")
    if frozen_language not in (None, "auto") and frozen_language != profile.language:
        raise Fault("execution_profile_language_changed", "执行档案与冻结的语言不一致",
                    category="validation")
    return {"verified": True, "profile_id": profile.profile_id,
            "profile_sha256": profile_sha256, "image_digest_tail": _image_tail(image),
            "lockfiles_checked": sorted(profile.lockfiles),
            "test_command_checked": list(profile.test_command)}
