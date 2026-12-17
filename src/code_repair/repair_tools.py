"""为代码修复工作流提供受限工具。

本地模型工具只允许读取、搜索和检索经验；补丁应用、测试执行与经验保存由固定工作流节点负责。
MCP 工具另按显式白名单与逐项外部写审批执行。
"""

from __future__ import annotations

# json：编码知识库文档和工具参数；math：检查向量中的有限数字。
import json
import hashlib
import math
# os、shutil、subprocess：读取运行环境、查找 rg、执行受限的 git/pytest 子进程。
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from copy import deepcopy
# dataclass：保存工具箱配置；PurePosixPath：按 Git 的斜杠路径解析补丁文件名。
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from code_repair.paths import PROJECT_ROOT
# re：解析 unified diff 的文件头；typing：标注工具输入输出。
import re
from typing import Any, Callable, Mapping, Sequence

from dotenv import dotenv_values

from code_repair.knowledge_base import (
    KnowledgeBaseError, _case_search_text, _normalize_retrieval_filters,
    build_case_document, build_rejection_document,
)
from code_repair.defect_regression import generate_regression_test, reproduction_exit_matches_test
from code_repair.docker_executor import BindMount, get_execution_backend, run_execution
from code_repair.language_support import command_with_targets, split_command
from code_repair.llm_client import embed_text
from code_repair.model_contracts import (TOOL_ARGUMENTS, MODEL_TOOL_ALLOWLIST, FIXED_NODE_TOOLS,
                                         tool_access, validate_tool_arguments)
from code_repair.mcp_tool_client import MCPToolClient
from code_repair.resilience import Fault, cleanup_scope, digest, trace, run_process, error_info, traced_call
from code_repair.reproduction import execute_reproduction, fenced
from code_repair.repair_state import RepairState
from code_repair.input_protection import protected_file, protect_input, sensitive_path


class RepairToolError(Fault):
    """工具输入、权限范围或外部程序执行失败时抛出的错误。"""
    def __init__(self, message, *, category="business"):
        super().__init__("tool_rejected", message, category=category, next_action="检查路径、权限及业务条件，修正后重新规划")


class PatchFormatError(RepairToolError):
    """Git 明确指出补丁语法无效或上下文与基线不匹配。"""
    def __init__(self, message):
        Fault.__init__(self, "patch_invalid", message, category="validation",
                       next_action="根据 Git 补丁诊断修正完整补丁并重新规划")


def _git_patch_error(message: str, detail: str, *, truncated: bool = False,
                     workspace_root: Path | None = None) -> RepairToolError:
    """只把明确的 Git 补丁诊断交回模型；权限、I/O 等不明退出保守停止。"""
    lines = [line.strip() for line in detail.splitlines() if line.strip()]
    known = (
        r"error: corrupt patch at (?:line |<stdin>:)?\d+",
        r"error: patch fragment without header at (?:line \d+|<stdin>:\d+):.*",
        r"error: no valid patches in input.*",
        r"error: patch failed: .+:\d+",
        r"error: .+: patch does not apply",
    )
    correction = not truncated and bool(lines) and all(
        any(re.fullmatch(pattern, line, re.IGNORECASE) for pattern in known) for line in lines)
    fault = (PatchFormatError if correction else RepairToolError)(f"{message}：{detail.strip()}")
    if correction and workspace_root is not None:
        evidence = []
        for path, number in dict.fromkeys(re.findall(r"error: patch failed: ([^\r\n]+):(\d+)", detail)):
            if len(evidence) >= 4:
                break
            line = int(number)
            try:
                excerpt = read_code(path, workspace_root=workspace_root, max_bytes=4096,
                                    start_line=max(1, line - 4), end_line=max(1, line + 16))
            except (RepairToolError, ValueError, OSError):
                continue
            candidate = {key: excerpt[key] for key in ("path", "start_line", "end_line", "content", "content_sha256")}
            if len(json.dumps([*evidence, candidate], ensure_ascii=False)) <= 12_000:
                evidence.append(candidate)
        if evidence:
            fault.details["baseline_evidence"] = evidence
    return fault


EmbeddingFunction = Callable[[str], Sequence[float]]
ConnectionFactory = Callable[[str], Any]


def _task_copy_ignored(directory: str, names: list[str]) -> set[str]:
    """复制非 Git 输入时排除工作目录、缓存和本地凭据文件。"""
    ignored = {
        ".git", ".venv", "venv", "__pycache__", ".idea", "work",
        "node_modules", ".pytest_cache", ".mypy_cache", ".ruff_cache",
        ".ssh", ".aws", ".azure", ".gnupg", ".kube",
    }
    return {
        name for name in names
        if name in ignored or sensitive_path(name)
    }


def create_checkpoint_workspace(
    source_root: Path,
    workspace_root: Path,
    *,
    revision: str | None = None,
    source_file: Path | None = None,
    pasted_code: str | None = None,
    pasted_filename: str = "target.py",
) -> str:
    """从固定 Git commit 或当前文件快照创建隔离工作区，并返回基线 checkpoint。

    参数：
        source_root：原仓库或代码目录；只读取其中的输入，不在其中应用补丁。
        workspace_root：新建的任务工作区路径，必须尚不存在。
        revision：Git 仓库模式使用的完整 commit；省略时复制当前目录快照。
        source_file：单文件模式下需要复制到工作区的源码路径。
        pasted_code：粘贴代码模式下写入工作区的源码。
        pasted_filename：粘贴代码在工作区中的文件名，默认 target.py 兼容旧调用。

    返回：
        Git commit 哈希；后续可用它恢复该工作区的文件状态。
    """
    source = source_root.expanduser().resolve()
    workspace = workspace_root.expanduser().resolve()
    if not source.is_dir():
        raise ValueError(f"代码目录不存在：{source}")
    if workspace.exists():
        raise ValueError(f"任务工作区已经存在：{workspace}")
    if source.is_relative_to(workspace):
        raise ValueError("任务工作区不能包含原始代码目录")

    workspace.parent.mkdir(parents=True, exist_ok=True)
    repository = workspace.parent / f".{workspace.name}-repository.git"
    if revision is not None:
        if repository.exists():
            raise ValueError(f"任务 worktree 的私有仓库已经存在：{repository}")
        try:
            completed = run_process(
                ["git", "clone", "--bare", "--no-hardlinks", os.fspath(source), os.fspath(repository)],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=120,
            )
            if completed.returncode != 0:
                raise ValueError(f"无法创建任务私有 Git 仓库：{(completed.stderr or completed.stdout).strip()}")
            run_process(
                ["git", "-C", os.fspath(repository), "remote", "remove", "origin"],
                capture_output=True, check=True, timeout=30,
            )
            run_process(
                ["git", "-C", os.fspath(repository), "config", "core.autocrlf", "false"],
                capture_output=True, check=True, timeout=30,
            )
            checkout = run_process(
                ["git", "-C", os.fspath(repository), "worktree", "add", "--detach",
                 os.fspath(workspace), revision],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30,
            )
            if checkout.returncode != 0:
                raise ValueError(f"无法从固定 commit 创建任务 worktree：{(checkout.stderr or checkout.stdout).strip()}")
        except Exception:
            if workspace.exists():
                run_process(
                    ["git", "-C", os.fspath(repository), "worktree", "remove", "--force", os.fspath(workspace)],
                    capture_output=True, check=False, timeout=30,
                )
                if workspace.exists():
                    shutil.rmtree(workspace)
            if repository.exists():
                shutil.rmtree(repository)
            raise
    else:
        def ignore_copy_directory(directory: str, names: list[str]) -> set[str]:
            """跳过项目临时目录及当前目标路径，避免把工作区复制进自身。"""
            ignored_names = _task_copy_ignored(directory, names)
            # 不把指向原目录的链接带进副本，避免测试沿链接写回原文件。
            for name in set(names) - ignored_names:
                candidate = Path(directory) / name
                if candidate.is_symlink() or getattr(candidate.lstat(), "st_file_attributes", 0) & 0x400:
                    raise ValueError(f"代码目录含符号链接或目录联接，无法创建独立快照：{candidate}")
            current_directory = Path(directory).resolve()
            try:
                nested_workspace = workspace.relative_to(current_directory)
            except ValueError:
                return ignored_names
            if nested_workspace.parts:
                ignored_names.add(nested_workspace.parts[0])
            return ignored_names

        try:
            shutil.copytree(source, workspace, ignore=ignore_copy_directory, symlinks=True)
            if source_file is not None:
                original_file = source_file.expanduser().resolve()
                relative_file = original_file.relative_to(source)
                copied_file = workspace / relative_file
                if not copied_file.is_file():
                    raise ValueError(f"代码文件没有复制到任务工作区：{relative_file}")
            if pasted_code is not None:
                filename = Path(pasted_filename)
                if filename.name != pasted_filename or pasted_filename in (".", ".."):
                    raise ValueError("粘贴代码文件名必须是普通文件名")
                (workspace / filename).write_text(pasted_code, encoding="utf-8")
            run_process(
                ["git", "init", "--quiet", os.fspath(workspace)],
                capture_output=True, check=True, timeout=30,
            )
            # --force 将快照里原有的忽略文件也纳入基线，恢复时才能保留它们。
            # 关闭自动换行转换，确保 checkpoint 保存复制时的原始字节。
            run_process(
                ["git", "-C", os.fspath(workspace), "config", "core.autocrlf", "false"],
                capture_output=True, check=True, timeout=30,
            )
            run_process(
                ["git", "-C", os.fspath(workspace), "add", "--all", "--force"],
                capture_output=True, check=True, timeout=30,
            )
            run_process(
                [
                    "git", "-C", os.fspath(workspace), "-c", "user.name=Repair Agent",
                    "-c", "user.email=repair-agent@localhost", "commit", "--quiet",
                    "--allow-empty", "-m", "Create task checkpoint",
                ],
                capture_output=True, check=True, timeout=30,
            )
        except Exception:
            if workspace.exists():
                shutil.rmtree(workspace)
            raise

    try:
        completed = run_process(
            ["git", "-C", os.fspath(workspace), "rev-parse", "HEAD"],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=30,
        )
        # marker_path：只允许对带有任务标记的副本执行恢复，避免误用原仓库。
        checkpoint = completed.stdout.strip()
        marker_path = workspace.parent / f".{workspace.name}-repair-checkpoint.json"
        marker_path.write_text(
            json.dumps({"workspace": str(workspace), "checkpoint": checkpoint}, ensure_ascii=False),
            encoding="utf-8",
        )
        return checkpoint
    except Exception:
        if workspace.exists():
            if revision is not None and repository.exists():
                run_process(
                    ["git", "-C", os.fspath(repository), "worktree", "remove", "--force", os.fspath(workspace)],
                    capture_output=True, check=False, timeout=30,
                )
            if workspace.exists():
                shutil.rmtree(workspace)
        if revision is not None and repository.exists():
            shutil.rmtree(repository)
        raise


def _checkpoint_marker_path(workspace: Path) -> Path:
    marker = workspace.parent / f".{workspace.name}-repair-checkpoint.json"
    if marker.is_file():
        return marker
    git_path = workspace / ".git"
    if git_path.is_dir():
        return git_path / "repair-checkpoint.json"
    if git_path.is_file():
        text = git_path.read_text(encoding="utf-8", errors="replace").strip()
        if text.startswith("gitdir:"):
            raw_admin = Path(text.partition(":")[2].strip())
            admin = (raw_admin if raw_admin.is_absolute() else workspace / raw_admin).resolve()
            return admin / "repair-checkpoint.json"
    return marker


def restore_checkpoint_workspace(workspace_root: Path, checkpoint_revision: str) -> None:
    """丢弃任务副本中的修改和生成文件，恢复到固定的基线 commit。"""
    workspace = workspace_root.expanduser().resolve()
    if not workspace.is_dir() or not checkpoint_revision:
        raise RepairToolError("任务工作区或基线 checkpoint 不存在")
    try:
        marker = json.loads(_checkpoint_marker_path(workspace).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RepairToolError("恢复 checkpoint 仅允许用于程序创建的任务副本") from error
    if marker != {"workspace": str(workspace), "checkpoint": checkpoint_revision}:
        raise RepairToolError("任务工作区与 checkpoint 标记不一致，已拒绝恢复")
    reset = run_process(
        ["git", "-C", os.fspath(workspace), "reset", "--hard", checkpoint_revision],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    if reset.returncode != 0:
        raise RepairToolError(f"恢复 checkpoint 失败：{(reset.stderr or reset.stdout).strip()}")
    clean = run_process(
        ["git", "-C", os.fspath(workspace), "clean", "-fdx"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30,
    )
    if clean.returncode != 0:
        raise RepairToolError(f"清理 checkpoint 外的文件失败：{(clean.stderr or clean.stdout).strip()}")


def _remove_task_tree(root: Path) -> None:
    """删除已核验的任务目录；仅重试 Windows 只读文件的删除。"""
    root = root.resolve()

    def retry_readonly_file(function, path, exception_info):
        error = exception_info[1]
        target = Path(path)
        if (os.name != "nt" or not isinstance(error, PermissionError)
                or function not in (os.unlink, os.remove)
                or target.is_symlink() or not target.resolve().is_relative_to(root)):
            raise error
        metadata = target.lstat()
        if (not stat.S_ISREG(metadata.st_mode)
                or not metadata.st_file_attributes & stat.FILE_ATTRIBUTE_READONLY):
            raise error
        target.chmod(stat.S_IREAD | stat.S_IWRITE)
        function(path)

    shutil.rmtree(root, onerror=retry_readonly_file)


def remove_checkpoint_workspace(workspace_root: Path, checkpoint_revision: str) -> None:
    """Remove only a verified task worktree and its task-owned private Git repository."""
    workspace = workspace_root.expanduser().resolve()
    marker_path = _checkpoint_marker_path(workspace)
    try:
        marker = json.loads(marker_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise RepairToolError("删除任务工作区仅允许用于程序创建的副本") from error
    if marker != {"workspace": str(workspace), "checkpoint": checkpoint_revision}:
        raise RepairToolError("任务工作区与 checkpoint 标记不一致，已拒绝删除")
    git_path = workspace / ".git"
    if git_path.is_file():
        text = git_path.read_text(encoding="utf-8", errors="replace").strip()
        if not text.startswith("gitdir:"):
            raise RepairToolError("任务 worktree 的 Git 元数据无效")
        raw_admin = Path(text.partition(":")[2].strip())
        admin = (raw_admin if raw_admin.is_absolute() else workspace / raw_admin).resolve()
        common_file = admin / "commondir"
        if not admin.is_dir() or not common_file.is_file():
            raise RepairToolError("任务 worktree 缺少私有 Git 仓库")
        common = (admin / common_file.read_text(encoding="utf-8").strip()).resolve()
        expected_repository = workspace.parent / f".{workspace.name}-repository.git"
        if common != expected_repository.resolve():
            raise RepairToolError("任务 worktree 不属于任务私有 Git 仓库，已拒绝删除")
        removed = run_process(
            ["git", "-C", os.fspath(common), "worktree", "remove", "--force", os.fspath(workspace)],
            capture_output=True, text=True, encoding="utf-8", errors="replace", check=False, timeout=30,
        )
        if removed.returncode != 0:
            raise RepairToolError(f"移除任务 worktree 失败：{(removed.stderr or removed.stdout).strip()}")
        _remove_task_tree(common)
    else:
        _remove_task_tree(workspace)
    marker_path.unlink(missing_ok=True)


def _limited_text(value: str, limit: int) -> tuple[str, bool]:
    """把外部程序输出限制在指定字符数内，并返回是否发生截断。"""
    if limit <= 0:
        raise ValueError("输出长度限制必须是正整数")
    if len(value) <= limit:
        return value, False
    return value[:limit], True


def _workspace_path(workspace_root: Path, relative_path: str, *, must_exist: bool = True) -> Path:
    """解析工作区内的相对路径，拒绝绝对路径、目录穿越和工作区外路径。"""
    if not isinstance(relative_path, str) or not relative_path.strip():
        raise RepairToolError("路径必须是非空字符串")
    root = workspace_root.expanduser().resolve()
    candidate_text = relative_path.replace("\\", "/")
    pure_path = PurePosixPath(candidate_text)
    candidate_parts = pure_path.parts
    if pure_path == PurePosixPath("."):
        candidate_parts = ()
    if pure_path.is_absolute() or (candidate_parts and ":" in candidate_parts[0]) or ".." in candidate_parts:
        raise RepairToolError("工具路径必须是工作区内的相对路径")
    candidate = (root / Path(*candidate_parts)).resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        raise RepairToolError("工具路径不能超出工作区") from None
    if protected_file(root / Path(*candidate_parts), root):
        raise RepairToolError("敏感文件或受保护路径不可由模型访问", category="permission")
    if must_exist and not candidate.exists():
        raise RepairToolError(f"路径不存在：{relative_path}")
    return candidate


def _relative_path(workspace_root: Path, path: Path) -> str:
    """把绝对路径转换成统一的工作区相对 POSIX 路径。"""
    return path.resolve().relative_to(workspace_root.resolve()).as_posix()


def read_code(
    path: str,
    *,
    workspace_root: Path,
    max_bytes: int = 1_000_000,
    start_line: int | None = None,
    end_line: int | None = None,
) -> dict[str, object]:
    """读取工作区内的一个 UTF-8 文本文件。

    参数：
        path：相对于 workspace_root 的文件路径。
        workspace_root：工具允许访问的工作区根目录。
        max_bytes：整文件读取时最多读取的 UTF-8 字节数。
        start_line/end_line：同时提供时只返回指定的闭区间，最多 300 行。
    """
    if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
        raise ValueError("max_bytes 必须是正整数")
    if (start_line is None) != (end_line is None):
        raise ValueError("start_line 和 end_line 必须同时提供")
    if start_line is not None and (isinstance(start_line, bool) or isinstance(end_line, bool)
            or not isinstance(start_line, int) or not isinstance(end_line, int)
            or start_line < 1 or end_line < start_line or end_line - start_line >= 300):
        raise ValueError("行范围必须有效且不超过 300 行")
    file_path = _workspace_path(workspace_root, path)
    if not file_path.is_file():
        raise RepairToolError(f"只能读取文件：{path}")
    try:
        if file_path.stat().st_size > (max_bytes if start_line is None else 20_000_000):
            raise RepairToolError(f"文件超过读取大小限制：{path}")
        raw = file_path.read_bytes()
    except OSError as error:
        raise RepairToolError(f"读取文件失败：{path}（{error}）") from error
    if start_line is None and len(raw) > max_bytes:
        raise RepairToolError(f"文件超过读取大小限制：{path}")
    try:
        content = raw.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise RepairToolError(f"文件不是有效的 UTF-8 文本：{path}") from error
    lines = content.splitlines(keepends=True)
    selected_start = start_line or 1
    selected_end = end_line or max(1, len(lines))
    if start_line is not None:
        if start_line > len(lines):
            raise RepairToolError(f"起始行超出文件范围：{path}")
        content = "".join(lines[start_line - 1:min(end_line, len(lines))])
    if len(content.encode("utf-8")) > max_bytes:
        raise RepairToolError(f"读取内容超过字节限制：{path}")
    content = protect_input(content)
    from code_repair.source_context import source_digest
    return {
        "path": _relative_path(workspace_root, file_path),
        "content": content,
        "line_count": len(lines),
        "start_line": selected_start,
        "end_line": min(selected_end, len(lines)),
        "content_sha256": source_digest(content),
    }


# 文本搜索的执行边界：结果条数上限之外，再限制输出量、枚举文件数、单文件与
# 总扫描字节和耗时，避免高频词或超大仓库把内存和线程拖住。超限时返回截断原因，
# 由调用方决定是否继续缩小范围，而不是静默返回不完整结果。
_SEARCH_MAX_OUTPUT_BYTES = 2_000_000
_SEARCH_MAX_FILES = 5_000
_SEARCH_MAX_FILE_BYTES = 1_000_000
_SEARCH_MAX_SCAN_BYTES = 50_000_000
_SEARCH_MAX_SECONDS = 5.0


def _parse_rg_output(
    output: str, workspace_root: Path, max_results: int,
) -> tuple[list[dict[str, object]], bool, str | None]:
    """解析 rg 的无标题文本输出，返回匹配项、是否截断及原因。"""
    reason: str | None = None
    encoded = output.encode("utf-8", errors="replace")
    if len(encoded) > _SEARCH_MAX_OUTPUT_BYTES:
        output = encoded[:_SEARCH_MAX_OUTPUT_BYTES].decode("utf-8", errors="replace")
        reason = "output_limit"
    matches: list[dict[str, object]] = []
    for line in output.splitlines():
        parts = line.split(":", 3)
        if len(parts) != 4 or not parts[1].isdigit() or not parts[2].isdigit():
            continue
        try:
            path = _workspace_path(workspace_root, parts[0])
        except RepairToolError:
            continue
        matches.append({
            "path": _relative_path(workspace_root, path),
            "line": int(parts[1]),
            "column": int(parts[2]),
            "text": protect_input(parts[3]),
        })
        if len(matches) >= max_results:
            return matches, True, reason or "max_results"
    return matches, reason is not None, reason


def _fallback_search(
    query: str, search_path: Path, workspace_root: Path, max_results: int,
) -> tuple[list[dict[str, object]], bool, str | None]:
    """在系统没有 rg 时逐个读取 UTF-8 文件完成文本搜索，并限制扫描规模。"""
    if search_path.is_file():
        candidates = [search_path]
        over_files = False
    else:
        candidates = []
        over_files = False
        for path in search_path.rglob("*"):
            if not path.is_file() or ".git" in path.parts:
                continue
            if len(candidates) >= _SEARCH_MAX_FILES:
                over_files = True
                break
            candidates.append(path)
    matches: list[dict[str, object]] = []
    scanned = 0
    started = time.monotonic()
    reason: str | None = "file_limit" if over_files else None
    for file_path in candidates:
        if protected_file(file_path, workspace_root):
            continue
        if time.monotonic() - started > _SEARCH_MAX_SECONDS:
            reason = "time_limit"
            break
        if scanned >= _SEARCH_MAX_SCAN_BYTES:
            reason = "scan_limit"
            break
        try:
            with file_path.open("rb") as handle:
                raw = handle.read(_SEARCH_MAX_FILE_BYTES + 1)
        except OSError as error:
            error_info(error, operation="code.search.skip_file")
            continue
        if len(raw) > _SEARCH_MAX_FILE_BYTES:
            reason = reason or "file_limit"
            raw = raw[:_SEARCH_MAX_FILE_BYTES]
        scanned += len(raw)
        try:
            lines = raw.decode("utf-8-sig").splitlines()
        except UnicodeDecodeError as error:
            error_info(error, operation="code.search.skip_file")
            continue
        for line_number, line in enumerate(lines, start=1):
            column = line.find(query)
            if column < 0:
                continue
            matches.append({
                "path": _relative_path(workspace_root, file_path),
                "line": line_number,
                "column": column + 1,
                "text": protect_input(line),
            })
            if len(matches) >= max_results:
                return matches, True, reason or "max_results"
    return matches, reason is not None, reason


def search_code(
    query: str,
    *,
    workspace_root: Path,
    path: str = ".",
    max_results: int = 50,
) -> dict[str, object]:
    """在工作区中搜索文本，优先使用 rg，找不到 rg 时使用 Python 回退实现。"""
    if not isinstance(query, str) or not query.strip():
        raise ValueError("搜索内容不能为空")
    if not isinstance(max_results, int) or isinstance(max_results, bool) or max_results <= 0:
        raise ValueError("max_results 必须是正整数")
    search_path = _workspace_path(workspace_root, path)
    rg_path = shutil.which("rg")
    if rg_path is None:
        matches, truncated, reason = _fallback_search(query, search_path, workspace_root, max_results)
        return {"query": query, "matches": matches, "truncated": truncated,
                "truncation_reason": reason, "engine": "python"}

    search_argument = "." if search_path == workspace_root.resolve() else _relative_path(workspace_root, search_path)
    completed = run_process(
        [rg_path, "--fixed-strings", "--line-number", "--column", "--no-heading", "--color", "never",
         f"--max-count={max_results}", f"--max-filesize={_SEARCH_MAX_FILE_BYTES}",
         "--", query, search_argument],
        cwd=workspace_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=10,
    )
    if completed.returncode not in (0, 1):
        detail = completed.stderr.strip() or "rg 搜索失败"
        raise RepairToolError(detail)
    matches, truncated, reason = _parse_rg_output(completed.stdout, workspace_root, max_results)
    if not truncated and len(matches) == max_results:
        truncated, reason = True, reason or "max_results"
    return {"query": query, "matches": matches, "truncated": truncated,
            "truncation_reason": reason, "engine": "rg"}


def _validated_vector(values: Sequence[float], name: str) -> list[float]:
    """把嵌入结果转换成非空的有限浮点列表。"""
    if isinstance(values, (str, bytes)):
        raise KnowledgeBaseError(f"{name} 必须是数字序列")
    try:
        vector = [float(value) for value in values]
    except (TypeError, ValueError):
        raise KnowledgeBaseError(f"{name} 必须只包含数字") from None
    if not vector or any(not math.isfinite(value) for value in vector):
        raise KnowledgeBaseError(f"{name} 必须是非空有限数字序列")
    return vector


def _vector_literal(vector: Sequence[float]) -> str:
    """把数字列表编码成 pgvector 接受的文本格式。"""
    return "[" + ",".join(format(float(value), ".17g") for value in vector) + "]"


def _knowledge_database_dsn(env_path: Path | None = None) -> str | None:
    """从环境变量或项目 .env 读取知识库连接串，不输出连接信息。"""
    config_path = env_path if env_path is not None else (PROJECT_ROOT / ".env")
    settings = dotenv_values(config_path, encoding="utf-8-sig", interpolate=False)
    for name in ("KNOWLEDGE_DB_URL", "DATABASE_URL"):
        for value in (os.getenv(name), settings.get(name)):
            if value and value.strip():
                return value.strip()
    return None


@dataclass(frozen=True)
class PostgresKnowledgeBase:
    """使用 PostgreSQL pgvector 保存成功案例和标记为 rejected 的失败经验。"""

    dsn: str | None = None
    embedder: EmbeddingFunction = embed_text
    connection_factory: ConnectionFactory | None = None
    regression_path: Path | None = None

    @classmethod
    def from_environment(cls, env_path: Path | None = None) -> PostgresKnowledgeBase | None:
        """按项目配置创建知识库；没有连接串时返回 None，允许离线任务继续运行。"""
        dsn = _knowledge_database_dsn(env_path)
        return cls(dsn=dsn) if dsn is not None else None

    def _connect(self) -> Any:
        """打开数据库连接；默认从 KNOWLEDGE_DB_URL 或 DATABASE_URL 读取连接串。"""
        dsn = self.dsn or _knowledge_database_dsn()
        if not dsn:
            raise KnowledgeBaseError("请设置 KNOWLEDGE_DB_URL 或 DATABASE_URL")
        if self.connection_factory is not None:
            return self.connection_factory(dsn)
        try:
            import psycopg
        except ImportError as error:
            raise KnowledgeBaseError("使用 PostgreSQL 知识库需要安装 psycopg[binary]") from error
        return psycopg.connect(dsn)

    def ensure_schema(self) -> None:
        """创建 pgvector 扩展和修复案例表；重复执行不会破坏已有数据。"""
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute("CREATE EXTENSION IF NOT EXISTS vector")
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS repair_cases (
                        case_id TEXT PRIMARY KEY,
                        document JSONB NOT NULL,
                        embedding vector NOT NULL,
                        dimension INTEGER NOT NULL,
                        revision INTEGER NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS repair_reviews (
                        task_id TEXT PRIMARY KEY,
                        decision TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        document JSONB NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
                cursor.execute(
                    """
                    CREATE TABLE IF NOT EXISTS repair_failures (
                        case_id TEXT PRIMARY KEY,
                        document JSONB NOT NULL,
                        embedding vector NOT NULL,
                        dimension INTEGER NOT NULL,
                        revision INTEGER NOT NULL,
                        created_at TIMESTAMPTZ NOT NULL,
                        updated_at TIMESTAMPTZ NOT NULL
                    )
                    """
                )
            connection.commit()
        except Exception as error:
            connection.rollback()
            raise KnowledgeBaseError(f"初始化 PostgreSQL 知识库失败：{error}") from error
        finally:
            connection.close()

    def search(
        self,
        query: str,
        limit: int = 5,
        outcome: Literal["accepted", "rejected"] = "accepted",
        filters: Mapping[str, object] | None = None,
    ) -> list[dict[str, object]]:
        """按结果类型及 JSONB 元数据过滤，用 pgvector 余弦相似度检索案例。"""
        if not isinstance(query, str) or not query.strip():
            raise ValueError("知识库查询文本不能为空")
        if not isinstance(limit, int) or isinstance(limit, bool) or limit <= 0:
            raise ValueError("知识库查询数量必须是正整数")
        if outcome not in ("accepted", "rejected"):
            raise ValueError("outcome 必须是 accepted 或 rejected")
        normalized_filters = _normalize_retrieval_filters(filters)
        vector = _validated_vector(self.embedder(query), "查询向量")
        self.ensure_schema()
        connection = self._connect()
        literal = _vector_literal(vector)
        table = "repair_cases" if outcome == "accepted" else "repair_failures"
        where = ["dimension = %s"]
        parameters: list[object] = [literal, len(vector)]
        if "language" in normalized_filters:
            where.append("document->'retrieval_scope'->>'language' = %s")
            parameters.append(normalized_filters["language"])
        if "repository_id" in normalized_filters:
            where.append("document->'retrieval_scope'->>'repository_id' = %s")
            parameters.append(normalized_filters["repository_id"])
        if "file_paths" in normalized_filters:
            where.append("document->'retrieval_scope'->'file_paths' ?| %s::text[]")
            parameters.append(normalized_filters["file_paths"])
        if "dependency_versions" in normalized_filters:
            where.append("document->'retrieval_scope'->'dependency_versions' @> %s::jsonb")
            parameters.append(json.dumps(normalized_filters["dependency_versions"], ensure_ascii=False))
        parameters.append(limit)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    f"""
                    SELECT case_id, revision, document,
                           1 - (embedding <=> %s::vector) AS score, '{outcome}' AS outcome
                    FROM {table}
                    WHERE {' AND '.join(where)}
                    ORDER BY score DESC
                    LIMIT %s
                    """,
                    tuple(parameters),
                )
                rows = cursor.fetchall()
        except Exception as error:
            raise KnowledgeBaseError(f"检索 PostgreSQL 知识库失败：{error}") from error
        finally:
            connection.close()
        return [
            {
                "case_id": row[0],
                "revision": int(row[1]),
                "document": row[2] if isinstance(row[2], str) else json.dumps(row[2], ensure_ascii=False),
                "score": float(row[3]),
                "outcome": row[4],
            }
            for row in rows
        ]

    def save_case(self, state: RepairState) -> None:
        """保存已接受且独立验证通过的案例，并递增同一任务的版本号。"""
        document = build_case_document(state)
        search_text = _case_search_text(json.loads(document))
        vector = _validated_vector(self.embedder(search_text), "案例向量")
        self.ensure_schema()
        connection = self._connect()
        literal = _vector_literal(vector)
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO repair_cases
                        (case_id, document, embedding, dimension, revision, created_at, updated_at)
                    VALUES (%s, %s::jsonb, %s::vector, %s, 1, NOW(), NOW())
                    ON CONFLICT (case_id) DO UPDATE SET
                        document = EXCLUDED.document,
                        embedding = EXCLUDED.embedding,
                        dimension = EXCLUDED.dimension,
                        revision = repair_cases.revision + 1,
                        updated_at = NOW()
                    """,
                    (state["task_id"], document, literal, len(vector)),
                )
            connection.commit()
        except Exception as error:
            connection.rollback()
            raise KnowledgeBaseError(f"保存 PostgreSQL 修复案例失败：{error}") from error
        finally:
            connection.close()

    def record_rejection(self, state: RepairState) -> None:
        """记录拒绝理由，并把它保存为可检索的负向经验。"""
        if self.regression_path is not None:
            from code_repair.failure_regression import FailureRegressions
            FailureRegressions(self.regression_path).enqueue(state)
        document = build_rejection_document(state)
        reason = str(state["review_reason"]).strip()
        search_text = _case_search_text(json.loads(document))
        vector = _validated_vector(self.embedder(search_text), "失败经验向量")
        literal = _vector_literal(vector)
        self.ensure_schema()
        connection = self._connect()
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    INSERT INTO repair_reviews (task_id, decision, reason, document, created_at)
                    VALUES (%s, %s, %s, %s::jsonb, NOW())
                    ON CONFLICT (task_id) DO UPDATE SET
                        decision = EXCLUDED.decision,
                        reason = EXCLUDED.reason,
                        document = EXCLUDED.document,
                        created_at = NOW()
                    """,
                    (state["task_id"], "rejected", reason, document),
                )
                cursor.execute(
                    """
                    INSERT INTO repair_failures
                        (case_id, document, embedding, dimension, revision, created_at, updated_at)
                    VALUES (%s, %s::jsonb, %s::vector, %s, 1, NOW(), NOW())
                    ON CONFLICT (case_id) DO UPDATE SET
                        document = EXCLUDED.document,
                        embedding = EXCLUDED.embedding,
                        dimension = EXCLUDED.dimension,
                        revision = repair_failures.revision + 1,
                        updated_at = NOW()
                    """,
                    (state["task_id"], document, literal, len(vector)),
                )
            connection.commit()
        except Exception as error:
            connection.rollback()
            raise KnowledgeBaseError(f"保存 PostgreSQL 拒绝审核记录失败：{error}") from error
        finally:
            connection.close()


def retrieve_repair_experience(
    query: str,
    *,
    knowledge_base: Any,
    limit: int = 5,
    outcome: Literal["accepted", "rejected"] = "accepted",
    filters: Mapping[str, object] | None = None,
    selection=None,
) -> list[dict[str, object]]:
    """按结果类型和来源元数据单独查询，并整理模型需要的案例字段。"""
    if knowledge_base is None:
        raise RepairToolError("尚未配置修复经验知识库")
    from code_repair.case_projection import case_excerpt
    results = knowledge_base.search(query, limit=limit, outcome=outcome, filters=filters,
                                    **({"selection": selection} if selection is not None else {}))
    normalized: list[dict[str, object]] = []
    for result in results:
        if not isinstance(result, Mapping):
            continue
        item = dict(result)
        item["document"] = case_excerpt(item.get("document"))
        conditions = item["document"].get("applicable_conditions", [])
        item["applicable_conditions"] = conditions if isinstance(conditions, list) else []
        item["outcome"] = outcome
        if outcome == "accepted":
            item.update(decision="pending", matched_conditions=[], conflicts=[], unknowns=[])
        normalized.append(item)
    return normalized


def save_repair_experience(state: RepairState, *, knowledge_base: Any) -> None:
    """把已接受且验证通过的状态交给知识库写入工具。"""
    if knowledge_base is None:
        raise RepairToolError("尚未配置修复经验知识库")
    knowledge_base.save_case(state)


_DIFF_HEADER = re.compile(r"^(---|\+\+\+) ([^\t]+)(?:\t.*)?$")


def _diff_paths(patch_diff: str) -> set[str]:
    """提取 unified diff 中涉及的工作区相对路径。"""
    paths: set[str] = set()
    for line in patch_diff.splitlines():
        match = _DIFF_HEADER.match(line)
        if match is None:
            continue
        path = match.group(2)
        if path == "/dev/null":
            continue
        for prefix in ("a/", "b/"):
            if path.startswith(prefix):
                path = path[2:]
                break
        # _workspace_path() also rejects traversal and absolute paths.
        paths.add(path)
    if not paths:
        raise PatchFormatError("补丁中没有可识别的 unified diff 文件路径")
    return paths


def _check_patch_scope(
    patch_diff: str,
    workspace_root: Path,
    allowed_paths: Sequence[str],
    protected_test_targets: Sequence[str] = (),
    protected_test_files: Sequence[str] = (),
) -> set[str]:
    """确保补丁涉及的每个文件都在调用方明确允许的范围内。"""
    if not allowed_paths:
        raise RepairToolError("应用补丁前必须提供允许修改的路径范围")
    root = workspace_root.resolve()
    allowed = [_workspace_path(root, item, must_exist=False) for item in allowed_paths]
    protected_tests = []
    for test_target in protected_test_targets:
        file_part = test_target.split("::", 1)[0].strip()
        if PurePosixPath(file_part.replace("\\", "/")) == PurePosixPath("."):
            continue
        protected_tests.append(_workspace_path(root, file_part, must_exist=False))
    protected_tests.extend(
        _workspace_path(root, file_part, must_exist=False) for file_part in protected_test_files
    )
    touched = _diff_paths(patch_diff)
    for relative in touched:
        parts = PurePosixPath(relative.replace("\\", "/")).parts
        name = parts[-1].lower()
        if _is_protected_test_path(relative):
            raise RepairToolError("补丁不能修改测试文件、测试配置或 Git 元数据")
        target = _workspace_path(root, relative, must_exist=False)
        if any(target == protected or protected in target.parents for protected in protected_tests):
            raise RepairToolError("补丁不能修改任务配置的测试目标")
        if not any(target == permitted or permitted in target.parents for permitted in allowed):
            raise RepairToolError(f"补丁超出允许修改范围：{relative}")
    return touched


_TEST_CONFIG_NAMES = {
    "conftest.py", "pytest.ini", "pyproject.toml", "setup.cfg", "tox.ini",
    "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock",
    "jest.config.js", "jest.config.ts", "vitest.config.js", "vitest.config.ts",
    "go.mod", "go.sum", "cargo.toml", "cargo.lock", "composer.json", "composer.lock",
    "gemfile", "gemfile.lock", "pom.xml", "build.gradle", "build.gradle.kts",
    "gradle.properties", "directory.build.props",
}


def _is_protected_test_path(path: str | Path) -> bool:
    """Recognize common cross-language test names and runner configuration files."""

    normalized = PurePosixPath(str(path).replace("\\", "/"))
    parts = tuple(part.lower() for part in normalized.parts)
    name = parts[-1] if parts else ""
    stem = Path(name).stem.lower()
    return (
        any(part in {".git", "tests", "test", "__tests__", "spec"} for part in parts[:-1])
        or name in _TEST_CONFIG_NAMES
        or name.startswith(("test_", "test-"))
        or stem.endswith(("_test", "_tests", "_spec", "_specs", "test", "tests", "testcase"))
        or bool(re.search(r"\.(?:test|spec)\.[^.]+$", name))
    )


def _patch_input_bytes(patch_diff: str, root: Path) -> bytes:
    """用二进制输入传递补丁，并保留每个原文件的 LF 或 CRLF 换行。"""
    lines = []
    newline = "\n"
    for line in patch_diff.splitlines(keepends=True):
        content = line.rstrip("\r\n")
        header = _DIFF_HEADER.match(content)
        if header is not None and header.group(1) == "---":
            relative = header.group(2)
            if relative.startswith(("a/", "b/")):
                relative = relative[2:]
            newline = "\n"
            if relative != "/dev/null":
                source = _workspace_path(root, relative, must_exist=False)
                if source.is_file():
                    with source.open("rb") as stream:
                        first_line = stream.readline()
                    if first_line.endswith(b"\r\n"):
                        newline = "\r\n"
        lines.append(content + newline if line.endswith("\n") else content)
    return "".join(lines).encode("utf-8")


def apply_patch(
    patch_diff: str,
    *,
    workspace_root: Path,
    allowed_paths: Sequence[str],
    protected_test_targets: Sequence[str] = (),
    protected_test_files: Sequence[str] = (),
    baseline_manifest: Mapping[str, object] | None = None,
    max_output_chars: int = 20_000,
) -> dict[str, object]:
    """检查范围后用 git apply --check 和 git apply 应用 unified diff。"""
    if not isinstance(patch_diff, str) or not patch_diff.strip():
        raise ValueError("补丁内容不能为空")
    touched = _check_patch_scope(
        patch_diff, workspace_root, allowed_paths, protected_test_targets, protected_test_files,
    )
    root = workspace_root.resolve()
    if not (root / ".git").exists():
        raise RepairToolError("应用补丁需要工作区包含 .git")
    command = ["git", "apply", "--whitespace=error"]
    patch_bytes = _patch_input_bytes(patch_diff, root)
    parsed = run_process(["git", "apply", "--numstat", "-z", "-"], cwd=root, input=patch_bytes,
                         capture_output=True, check=False, timeout=10)
    if parsed.returncode:
        detail, truncated = _limited_text((parsed.stderr or parsed.stdout).decode("utf-8", errors="replace"), max_output_chars)
        raise _git_patch_error("补丁解析失败", detail, truncated=truncated, workspace_root=root)
    actual_paths = set()
    for record in parsed.stdout.decode("utf-8", errors="replace").split("\0"):
        if record:
            fields = record.split("\t", 2)
            if len(fields) != 3 or not fields[2]:
                raise RepairToolError("不支持重命名、复制或无法解析路径的补丁")
            actual_paths.add(fields[2])
    if actual_paths != touched:
        raise RepairToolError("Git 解析的补丁路径与声明不一致，拒绝应用")
    check = run_process(
        [*command, "--check", "-"], cwd=root, input=patch_bytes, capture_output=True, check=False, timeout=30,
    )
    if baseline_manifest is not None:
        _verify_patch_preimage(root, actual_paths, baseline_manifest)
    if check.returncode != 0:
        detail, truncated = _limited_text((check.stderr or check.stdout).decode("utf-8", errors="replace"), max_output_chars)
        raise _git_patch_error("补丁检查失败", detail, truncated=truncated, workspace_root=root)
    applied = run_process(
        [*command, "-"], cwd=root, input=patch_bytes, capture_output=True, check=False, timeout=30,
    )
    if applied.returncode != 0:
        detail, truncated = _limited_text((applied.stderr or applied.stdout).decode("utf-8", errors="replace"), max_output_chars)
        raise _git_patch_error("补丁应用失败", detail, truncated=truncated, workspace_root=root)
    output, truncated = _limited_text(applied.stdout.decode("utf-8", errors="replace"), max_output_chars)
    return {"paths": sorted(touched), "return_code": applied.returncode, "output": output, "truncated": truncated}


def _verify_patch_preimage(root: Path, paths: set[str], baseline_manifest: Mapping[str, object]):
    from code_repair.recovery_store import assert_plain_path

    changed = []
    for relative in sorted(paths):
        target = _workspace_path(root, relative, must_exist=False)
        assert_plain_path(root / relative)
        canonical = target.relative_to(root).as_posix()
        expected = baseline_manifest.get(canonical)
        try:
            mode = target.stat().st_mode
            if stat.S_ISREG(mode):
                with target.open("rb") as stream:
                    actual = {"hash": hashlib.file_digest(stream, "sha256").hexdigest(), "mode": mode & 0o777}
            else:
                actual = {"non_file": True}
        except FileNotFoundError:
            actual = None
        if actual != expected:
            changed.append(relative)
    if changed:
        fault = Fault("patch_preimage_changed", "候选补丁涉及的文件与冻结基线不一致，已阻止写入",
                      category="conflict", details={"paths": changed},
                      next_action="核对工作区文件变化，再根据当前源码创建修复任务")
        trace("patch.preimage", "failed", fault=fault, details={"paths": changed})
        raise fault
    trace("patch.preimage", "verified", details={"files": len(paths)})


def collect_test_files(
    *,
    workspace_root: Path,
    test_targets: Sequence[str],
    timeout_seconds: float = 300.0,
    execution_backend: str | None = None,
    task_id: str | None = None,
) -> tuple[str, ...]:
    """在基线 checkpoint 收集 pytest 用例，并返回包含测试的工作区相对路径。"""
    if not test_targets:
        raise RepairToolError("必须提供固定测试目标，才能保护验收测试")
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds 必须是正数")
    root = workspace_root.resolve()
    for target in test_targets:
        if not isinstance(target, str) or not target.strip():
            raise ValueError("测试目标必须是非空字符串")
        _workspace_path(root, target.split("::", 1)[0])
    backend = get_execution_backend(execution_backend)
    command = (
        ["python", "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider",
         "--rootdir=/workspace", "--collect-only", "-q", "--color=no", *test_targets]
        if backend == "docker" else
        [os.fspath(sys.executable), "-B", "-m", "pytest", "-p", "no:cacheprovider",
         "--collect-only", "-q", "--color=no", *test_targets]
    )
    test_env = os.environ.copy()
    for name in (
        "API_KEY", "CHAT_API_KEY", "EMBEDDING_API_KEY", "BASE_URL",
        "CHAT_BASE_URL", "EMBEDDING_BASE_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
    ):
        test_env.pop(name, None)
    max_output_bytes = 5_000_000
    with tempfile.TemporaryFile(mode="w+b") as stdout_stream, tempfile.TemporaryFile(mode="w+b") as stderr_stream:
        try:
            completed = run_execution(
                command, workspace=root, backend=backend, host_env=test_env,
                timeout=float(timeout_seconds), task_id=task_id,
                stdout=stdout_stream, stderr=stderr_stream,
            )
        except subprocess.TimeoutExpired as error:
            raise RepairToolError("基线测试收集超时，无法安全锁定验收测试") from error
        stdout_stream.seek(0)
        output_bytes = stdout_stream.read(max_output_bytes + 1)
    if len(output_bytes) > max_output_bytes:
        raise RepairToolError("基线测试收集输出过大，无法安全锁定验收测试")
    output = output_bytes.decode("utf-8", errors="replace")
    if completed.returncode != 0:
        raise RepairToolError(
            f"基线测试收集失败（退出码 {completed.returncode}），拒绝开放补丁和测试工具"
        )

    collected: set[str] = set()
    for line in output.splitlines():
        item = line.strip()
        path, separator, _ = item.partition("::")
        if not separator:
            # With two quiet flags pytest prints one count per file instead of node IDs.
            summary = re.fullmatch(r"(.+): [1-9][0-9]*", item)
            if summary is None:
                continue
            path = summary[1]
        candidate = Path(path.strip())
        try:
            if candidate.is_absolute():
                relative = candidate.resolve().relative_to(root).as_posix()
            else:
                relative = candidate.as_posix()
            resolved = _workspace_path(root, relative)
        except (OSError, ValueError, RepairToolError):
            raise RepairToolError("测试收集器返回了无法验证的测试路径，拒绝开放补丁和测试工具") from None
        if not resolved.is_file():
            raise RepairToolError("收集的测试文件不存在，拒绝开放补丁和测试工具")
        collected.add(resolved.relative_to(root).as_posix())
    if not collected:
        raise RepairToolError("没有返回可锁定的测试文件，拒绝开放补丁和测试工具")
    return tuple(sorted(collected))


def collect_configured_test_files(workspace_root: Path, test_targets: Sequence[str]) -> tuple[str, ...]:
    """为非 pytest 命令锁定显式测试文件，避免补丁通过改测试文件伪造成功。"""
    root = workspace_root.resolve()
    found: set[str] = set()
    # Runner and dependency manifests are rooted at the project, even when the
    # selected test target is a nested directory.
    for candidate in root.iterdir():
        if candidate.is_file() and _is_protected_test_path(candidate.name):
            found.add(candidate.relative_to(root).as_posix())
    for target in test_targets:
        file_part = str(target).split("::", 1)[0].strip()
        if not file_part or file_part == ".":
            candidates = root.rglob("*")
        else:
            path = _workspace_path(root, file_part, must_exist=False)
            candidates = path.rglob("*") if path.is_dir() else (path,)
        for candidate in candidates:
            if not candidate.is_file():
                continue
            relative = candidate.relative_to(root).as_posix()
            if _is_protected_test_path(relative):
                found.add(relative)
    if not found:
        raise RepairToolError("自定义测试命令没有可锁定的测试文件，请在 --test-target 中提供测试文件或目录")
    return tuple(sorted(found))


def attach_test_evidence(result, report_path, frozen_targets=()):
    """Attach execution evidence; incomplete evidence must not auto-release a candidate."""
    from code_repair.native_regression import junit_evidence
    evidence = junit_evidence(report_path, frozen_targets)
    result["test_evidence"] = evidence
    if not evidence["evidence_complete"]:
        result["raw_passed"] = result.get("passed")
        result["passed"] = False
        result["evidence_gap"] = evidence["gaps"]
    return result


def run_tests(
    *,
    workspace_root: Path,
    test_targets: Sequence[str],
    timeout_seconds: float = 300.0,
    max_output_chars: int = 30_000,
    junit_report: str | None = None,
    execution_backend: str | None = None,
    task_id: str | None = None,
    protected_test_files: Sequence[str] = (),
    test_command: Sequence[str] | str | None = None,
    language: str = "python",
    evidence_report: str | None = None,
) -> dict[str, object]:
    """在隔离工作区中运行固定测试命令；默认 Python 任务使用 pytest。"""
    from code_repair.language_support import normalize_language
    if normalize_language(language) != "python" and not test_command:
        raise ValueError("非 Python 或未确定语言的任务必须配置固定测试命令")
    if not test_targets:
        raise ValueError("必须提供至少一个测试目标")
    if not isinstance(timeout_seconds, (int, float)) or isinstance(timeout_seconds, bool) or timeout_seconds <= 0:
        raise ValueError("timeout_seconds 必须是正数")
    root = workspace_root.resolve()
    for target in test_targets:
        if not isinstance(target, str) or not target.strip():
            raise ValueError("测试目标必须是非空字符串")
        # 文件目标必须在工作区内；框架专用目标后缀保留给固定测试命令解析。
        file_part = target.split("::", 1)[0]
        _workspace_path(root, file_part)
    backend = get_execution_backend(execution_backend)
    if test_command:
        command = list(command_with_targets(test_command, test_targets))
        if backend == "docker" and command and command[0] == os.fspath(sys.executable):
            command[0] = "python"
    else:
        command = (["python", "-I", "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider",
                    "--rootdir=/workspace", *test_targets] if backend == "docker" else
                   [os.fspath(sys.executable), "-B", "-m", "pytest", *test_targets])
    if junit_report is not None:
        report = _workspace_path(root, junit_report, must_exist=False)
        report_target = f"/workspace/{report.relative_to(root).as_posix()}" if backend == "docker" else str(report)
        command.append(f"--junitxml={report_target}")
    evidence_path = (_workspace_path(root, evidence_report, must_exist=False)
                     if evidence_report is not None else None)
    test_env = os.environ.copy()
    for name in (
        "API_KEY", "CHAT_API_KEY", "EMBEDDING_API_KEY", "BASE_URL",
        "CHAT_BASE_URL", "EMBEDDING_BASE_URL", "OPENAI_API_KEY", "OPENAI_BASE_URL",
    ):
        test_env.pop(name, None)
    extra_mounts: list[BindMount] = []
    if backend == "docker":
        for test_file in protected_test_files:
            protected = _workspace_path(root, test_file)
            extra_mounts.append(BindMount(protected, f"/workspace/{protected.relative_to(root).as_posix()}", True))
    def read_output(stream) -> tuple[str, bool]:
        stream.seek(0)
        content = stream.read(max_output_chars + 1)
        text = content.decode("utf-8", errors="replace")
        return _limited_text(text, max_output_chars)

    with tempfile.TemporaryFile(mode="w+b") as stdout_stream, tempfile.TemporaryFile(mode="w+b") as stderr_stream:
        try:
            completed = run_execution(
                command, workspace=root, backend=backend, host_env=test_env,
                timeout=float(timeout_seconds), task_id=task_id,
                extra_mounts=tuple(extra_mounts),
                stdout=stdout_stream, stderr=stderr_stream,
            )
        except subprocess.TimeoutExpired as error:
            stdout, stdout_truncated = read_output(stdout_stream)
            stderr, stderr_truncated = read_output(stderr_stream)
            result = {
                "command": command,
                "return_code": None,
                "passed": False,
                "timed_out": True,
                "stdout": stdout,
                "stderr": stderr,
                "truncated": stdout_truncated or stderr_truncated,
                "error_info": error_info(error, operation="tests.run"),
            }
            if evidence_path is not None:
                attach_test_evidence(result, evidence_path, test_targets)
            return result
        stdout, stdout_truncated = read_output(stdout_stream)
        stderr, stderr_truncated = read_output(stderr_stream)
    result = {
        "command": command,
        "return_code": completed.returncode,
        "passed": completed.returncode == 0,
        "timed_out": False,
        "stdout": stdout,
        "stderr": stderr,
        "truncated": stdout_truncated or stderr_truncated,
    }
    if completed.returncode != 0:
        code, message = {1: ("tests_failed", "测试断言未通过"), 2: ("test_collection_failed", "测试收集失败或被中断"),
                         3: ("test_runner_failed", "测试运行器内部错误"), 4: ("test_configuration_invalid", "测试命令参数或配置错误"),
                         5: ("tests_not_collected", "没有收集到测试")}.get(completed.returncode, ("test_process_crashed", "测试进程异常退出"))
        result["error_info"] = error_info(Fault(code, message, category="business" if completed.returncode == 1 else "execution",
            next_action="查看测试日志并修复失败用例" if completed.returncode == 1 else "检查测试目标、依赖、配置和运行环境"),
            operation="tests.run", details={"return_code": completed.returncode})
    if evidence_path is not None:
        attach_test_evidence(result, evidence_path, test_targets)
    return result


TOOL_DESCRIPTIONS = {
    "search_memory": "按查询重排当前任务已冻结的用户、项目记忆和审核策略，仅作参考。",
    "read_code": "读取工作区内指定的 UTF-8 代码文件；需要原文时可提供 start_line/end_line 读取不超过 300 行。",
    "search_code": "在工作区中搜索文本并返回文件、行号、列号和匹配行。",
    "retrieve_repair_experience": "按 outcome 分开检索已验收案例或被拒绝的失败经验，并可按已读取文件路径缩小范围。",
}

TOOL_DEFINITIONS: tuple[dict[str, object], ...] = tuple(
    {
        "type": "function",
        "name": name,
        "description": TOOL_DESCRIPTIONS[name],
        "parameters": arguments_model.model_json_schema(),
    }
    for name, arguments_model in TOOL_ARGUMENTS.items()
)


@dataclass
class RepairToolbox:
    """绑定工作区和外部知识库的工具集合。"""

    workspace_root: Path
    knowledge_base: PostgresKnowledgeBase | Any | None = None
    retrieval_scope: Mapping[str, object] = field(default_factory=dict)
    allowed_paths: tuple[str, ...] = ()
    test_targets: tuple[str, ...] = ()
    test_command: tuple[str, ...] | None = None
    reproduce_command: tuple[str, ...] | None = None
    regression_command: tuple[str, ...] | None = None
    language: str = "python"
    test_timeout_seconds: float = 300.0
    checkpoint_revision: str | None = None
    source_root: Path | None = None
    validation_report_path: Path | None = None
    execution_backend: str = field(default_factory=get_execution_backend)
    task_id: str | None = None
    principal: str = "local-user"
    permitted_model_tools: tuple[str, ...] = (
        "read_code", "search_code", "retrieve_repair_experience", "search_memory",
    )
    mcp_client: MCPToolClient | None = field(default=None, repr=False)
    frozen_notes: tuple[dict, ...] = field(default=(), repr=False)
    protected_test_hashes: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _regression_case: dict[str, object] | None = field(default=None, init=False, repr=False)
    _last_validation: tuple[str, str, dict] | None = field(default=None, init=False, repr=False)
    _definitions: tuple[dict[str, object], ...] = field(default=TOOL_DEFINITIONS, init=False, repr=False)

    def __post_init__(self):
        from code_repair.language_support import normalize_language
        if not self.frozen_notes:
            self.permitted_model_tools = tuple(n for n in self.permitted_model_tools if n != "search_memory")
        language = normalize_language(self.language)
        if language not in {"auto", "text"}:
            self.retrieval_scope = {**self.retrieval_scope, "language": language}
        if self.mcp_client is None:
            from code_repair.operation_store import OperationStore
            workspace = self.workspace_root.resolve()
            root = workspace.parents[2] if len(workspace.parents) > 2 else workspace.parent
            self.mcp_client = MCPToolClient(operation_store=OperationStore(root / "operations.sqlite3"),
                                            task_id=self.task_id, principal=self.principal)

    def model_tool_definitions(self) -> list[dict[str, object]]:
        """返回本地工具和 MCP allowlist 中可交给模型的工具定义。"""
        local = [dict(definition) for definition in self._definitions
                 if definition["name"] in self.permitted_model_tools and definition["name"] in MODEL_TOOL_ALLOWLIST]
        assert self.mcp_client is not None
        definitions = local + self.mcp_client.start()
        contracts = []
        for definition in definitions:
            output_digest = self.mcp_client.output_schema_digest(definition["name"])
            contracts.append({**definition, "output_schema_sha256": output_digest} if output_digest else definition)
        from code_repair.runtime_config import active_manifest
        if active_manifest() is not None:
            from code_repair.execution_manifest import write_once
            from code_repair.resilience import digest
            contract = self.workspace_root.parent / "mcp-tools.snapshot.json"
            if contract.exists():
                try:
                    frozen = json.loads(contract.read_text(encoding="utf-8"))
                    expected = {item["name"]: item for item in frozen}
                    valid = isinstance(frozen, list) and len(expected) == len(frozen)
                except (OSError, ValueError, TypeError, KeyError):
                    valid, expected = False, {}
                live = {item["name"]: item for item in contracts}
                missing = expected.keys() - live.keys()
                added = live.keys() - expected.keys()
                if (not valid or len(live) != len(definitions)
                        or any(live[name] != expected[name] for name in live.keys() & expected.keys())
                        or not missing <= self.mcp_client.unavailable_read_tools
                        or any(name not in self.mcp_client.tool_names or self.mcp_client.is_external_write(name)
                               for name in added)):
                    self.close_mcp_client()
                    raise Fault("tool_schema_changed", "工具清单或 Schema 与已记录版本不同", category="validation",
                                next_action="检查 MCP 工具契约或使用当前环境重新创建任务")
                if added:
                    self.mcp_client.exclude_tools(added)
                wire = {item["name"]: item for item in definitions}
                definitions = [wire[name] for name in expected if name in live]
                contracts = [live[name] for name in expected if name in live]
                if missing or added:
                    trace("tools.contract", "degraded", decision="use_available_frozen_tools",
                          details={"unavailable": sorted(missing), "excluded_unfrozen": sorted(added)})
            else:
                write_once(contract, contracts)
            groups = {"read_only": [], "external_write": [], "fixed_node": sorted(FIXED_NODE_TOOLS)}
            names = {item["name"] for item in definitions}
            from code_repair.tool_policy import tool_group
            tool_groups = {name: [] for name in ("inspect", "edit", "execute", "external")}
            for name in sorted(names):
                groups[tool_access(name, names, self.mcp_client.is_external_write)].append(name)
            for name in sorted(names | FIXED_NODE_TOOLS):
                tool_groups[tool_group(name)].append(name)
            trace("tools.contract", "verified", result=contracts,
                  details={"sha256": digest(contracts), "artifact": contract.name, "access_groups": groups,
                           "tool_groups": tool_groups})
        return definitions

    def close_mcp_client(self) -> None:
        """释放本次补丁提议使用的 MCP 会话。"""
        if self.mcp_client:
            self.mcp_client.close()

    def reset_mcp_client(self) -> None:
        """Recreate the adapter after entering a task's frozen configuration scope."""
        self.close_mcp_client()
        self.mcp_client = None
        self.__post_init__()

    def validate_model_tool(self, name, arguments, *, normalize=False):
        """Validate role permissions and schemas before executing any call in a model batch."""
        from code_repair.multi_agent import tool_allowed
        from code_repair.tool_policy import build_context, decide

        context = build_context(tool=name, principal=self.principal, task_id=self.task_id,
                                task_path=str(self.workspace_root), risk="read_only")
        if name in FIXED_NODE_TOOLS:
            decide(context, role_allowed=False)
            return validate_tool_arguments(name, arguments)[1]
        if not tool_allowed(name):
            decide(context, role_allowed=False)
            return {"code": "agent_tool_forbidden", "category": "permission", "message": "当前代理角色无权调用该工具"}
        if name in MODEL_TOOL_ALLOWLIST:
            if name not in self.permitted_model_tools:
                decide(context, enabled=False)
                return {"code": "tool_not_allowed", "category": "permission", "message": "工具未获服务端授权"}
            normalized, error = validate_tool_arguments(name, arguments)
            if error:
                decide(context, schema_valid=False)
                return error
            if normalize:
                return normalized
            return None
        if not self.mcp_client:
            decide(context, enabled=False)
            return {"code": "tool_not_allowed", "category": "permission", "message": "MCP 客户端不可用"}
        error = self.mcp_client.validate_tool_arguments(name, arguments)
        if error:
            decide(self.mcp_client.policy_context(name, str(self.workspace_root)),
                   enabled=error["category"] != "permission", schema_valid=False)
        if normalize:
            return error or dict(arguments)
        return error

    def read_code(self, path: str, max_bytes: int = 1_000_000, *,
                  start_line: int | None = None, end_line: int | None = None) -> dict[str, object]:
        """调用工作区文件读取工具。"""
        return read_code(path, workspace_root=self.workspace_root, max_bytes=max_bytes,
                         start_line=start_line, end_line=end_line)

    def read_code_prefix(self, path: str, max_bytes: int, max_lines: int) -> dict[str, object]:
        if not isinstance(max_bytes, int) or isinstance(max_bytes, bool) or max_bytes <= 0:
            raise ValueError("max_bytes 必须是正整数")
        if not isinstance(max_lines, int) or isinstance(max_lines, bool) or not 1 <= max_lines <= 300:
            raise ValueError("max_lines 必须是 1–300 之间的正整数")
        file_path = _workspace_path(self.workspace_root, path)
        if not file_path.is_file():
            raise RepairToolError(f"只能读取文件：{path}")
        try:
            with file_path.open("rb") as stream:
                raw = stream.read(max_bytes + 1)
        except OSError as error:
            raise RepairToolError(f"读取文件失败：{path}（{error}）") from error
        if len(raw) > max_bytes:
            prefix = raw[:max_bytes]
            if prefix.endswith(b"\r") and raw.endswith(b"\n"):
                prefix = prefix[:-1]
            last_break = max(prefix.rfind(b"\n"), prefix.rfind(b"\r"))
            raw = prefix[:last_break + 1]
        try:
            lines = raw.decode("utf-8-sig").splitlines(keepends=True)[:max_lines]
        except UnicodeDecodeError as error:
            raise RepairToolError(f"文件不是有效的 UTF-8 文本：{path}") from error
        return {"path": _relative_path(self.workspace_root, file_path),
                "content": protect_input("".join(lines)), "end_line": len(lines)}

    def search_code(self, query: str, path: str = ".", max_results: int = 50) -> dict[str, object]:
        """调用工作区文本搜索工具。"""
        return search_code(query, workspace_root=self.workspace_root, path=path, max_results=max_results)

    def retrieve_repair_experience(
        self,
        query: str,
        limit: int = 5,
        outcome: Literal["accepted", "rejected"] = "accepted",
        file_paths: Sequence[str] = (),
        *,
        filters: Mapping[str, object] | None = None,
        selection=None,
    ) -> list[dict[str, object]]:
        """使用任务来源过滤条件检索指定类型的经验，可再按已读取文件收窄。"""
        effective_filters = dict(filters if filters is not None else self.retrieval_scope)
        if file_paths:
            requested = set()
            for path in file_paths:
                target = _workspace_path(self.workspace_root, path)
                if not target.is_file():
                    raise RepairToolError("检索过滤路径必须指向工作区内的现有文件")
                requested.add(_relative_path(self.workspace_root, target).casefold())
            current_paths = set(effective_filters.get("file_paths", []))
            effective_filters["file_paths"] = sorted(requested & current_paths) if current_paths else sorted(requested)
        return retrieve_repair_experience(
            query, knowledge_base=self.knowledge_base, limit=limit, outcome=outcome, filters=effective_filters,
            selection=selection,
        )

    def _ensure_test_protection(self, remaining_seconds: float | None = None) -> None:
        """在基线上收集 pytest 用例，并固定每个测试文件的内容哈希。"""
        if self.checkpoint_revision is None:
            return
        from code_repair.language_support import normalize_language
        if normalize_language(self.language) != "python" and not self.test_command:
            raise RepairToolError("非 Python 或未确定语言的任务必须配置固定测试命令")
        if self.protected_test_hashes:
            self._verify_test_protection()
            return
        timeout = self.test_timeout_seconds
        if remaining_seconds is not None:
            if remaining_seconds <= 0:
                raise RepairToolError("自动运行时间预算已耗尽，无法锁定验收测试")
            timeout = min(timeout, remaining_seconds)
        if self.test_command:
            files = collect_configured_test_files(self.workspace_root, self.test_targets)
        else:
            files = collect_test_files(
                workspace_root=self.workspace_root,
                test_targets=self.test_targets,
                timeout_seconds=timeout,
                execution_backend=self.execution_backend,
                task_id=self.task_id,
            )
        root = self.workspace_root.resolve()
        self.protected_test_hashes = {
            relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
            for relative in files
        }
        trace("tests.protection", "locked", details={"file_count": len(files)})

    def _verify_test_protection(self) -> None:
        """发现基线测试文件被执行代码修改时拒绝继续，并恢复任务副本。"""
        root = self.workspace_root.resolve()
        changed = []
        for relative, expected in self.protected_test_hashes.items():
            path = root / relative
            try:
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
            except OSError:
                actual = None
            if actual != expected:
                changed.append(relative)
        if changed:
            if self.checkpoint_revision is not None:
                with cleanup_scope():
                    restore_checkpoint_workspace(self.workspace_root, self.checkpoint_revision)
            raise RepairToolError("固定验收测试文件发生变化，任务副本已恢复到 checkpoint")

    def apply_patch(self, patch_diff: str, remaining_seconds: float | None = None, *,
                    baseline_manifest=None) -> dict[str, object]:
        """在任务工作区应用补丁，并检查调用方允许修改的路径。"""
        started = time.monotonic()
        self._ensure_test_protection(remaining_seconds)
        if remaining_seconds is not None and remaining_seconds - (time.monotonic() - started) <= 0:
            raise RepairToolError("自动运行时间预算已耗尽，不能应用补丁")
        return apply_patch(
            patch_diff,
            workspace_root=self.workspace_root,
            allowed_paths=self.allowed_paths,
            protected_test_targets=self.test_targets,
            protected_test_files=tuple(self.protected_test_hashes),
            baseline_manifest=baseline_manifest,
        )

    def run_tests(self, remaining_seconds: float | None = None) -> dict[str, object]:
        """运行固定测试目标，并把超时限制在当前预算内。"""
        started = time.monotonic()
        self._ensure_test_protection(remaining_seconds)
        timeout_seconds = self.test_timeout_seconds
        if remaining_seconds is not None:
            timeout_seconds = min(timeout_seconds, remaining_seconds - (time.monotonic() - started))
            if timeout_seconds <= 0:
                raise RepairToolError("自动运行时间预算已耗尽，无法运行测试")
        try:
            result = run_tests(
                workspace_root=self.workspace_root,
                test_targets=self.test_targets,
                timeout_seconds=timeout_seconds,
                execution_backend=self.execution_backend,
                task_id=self.task_id,
                protected_test_files=tuple(self.protected_test_hashes),
                test_command=self.test_command,
                language=self.language,
            )
        finally:
            self._verify_test_protection()
        return result

    def apply_model_patch(self, patch_diff: str, remaining_seconds: float | None = None) -> dict[str, object]:
        """内部调用从 checkpoint 应用完整补丁；不向模型工具分派入口开放。"""
        if self.checkpoint_revision is None:
            raise RepairToolError("模型应用补丁需要任务基线 checkpoint")
        started = time.monotonic()
        with cleanup_scope():
            restore_checkpoint_workspace(self.workspace_root, self.checkpoint_revision)
        remaining = None if remaining_seconds is None else remaining_seconds - (time.monotonic() - started)
        return self.apply_patch(patch_diff, remaining_seconds=remaining)

    def save_repair_experience(self, state: RepairState) -> None:
        """由固定工作流在人工接受后保存修复经验。"""
        save_repair_experience(state, knowledge_base=self.knowledge_base)

    def record_rejection(self, state: RepairState) -> None:
        """把拒绝理由和负向经验交给配置的知识库。"""
        if self.knowledge_base is None:
            raise RepairToolError("尚未配置修复经验知识库，无法记录拒绝理由")
        recorder = getattr(self.knowledge_base, "record_rejection", None)
        if not callable(recorder):
            raise RepairToolError("当前知识库不支持记录拒绝理由")
        recorder(state)
        from code_repair.failure_regression import FailureRegressions
        path = getattr(self.knowledge_base, "path", None) or getattr(self.knowledge_base, "regression_path", None)
        if path is not None:
            FailureRegressions(path).process(state, self)

    def restore_workspace(self, state: RepairState) -> None:
        """恢复本任务的隔离工作区，不触碰用户提供的原始目录。"""
        if self.checkpoint_revision is None:
            raise RepairToolError("当前任务没有基线 checkpoint")
        with traced_call("checkpoint.restore", parameters={"checkpoint": self.checkpoint_revision}):
            with cleanup_scope():
                restore_checkpoint_workspace(self.workspace_root, self.checkpoint_revision)

    def collect_context_for_state(self, state: RepairState, *, include_experience=True) -> dict[str, object]:
        """为工作流收集源码证据并检索原始报告相关的历史案例。"""
        evidence: list[dict[str, object]] = []
        source = state["source"]
        source_type = source.get("type")
        if state["code_text"] is not None:
            evidence.append({
                "path": "<pasted_code>",
                "start_line": 1,
                "end_line": max(1, len(state["code_text"].splitlines())),
                "quote": state["code_text"],
                "reason": "任务直接提供的源码",
            })
        elif source_type in ("python_file", "code_file") and isinstance(source.get("path"), str):
            source_path = Path(str(source["path"])).resolve()
            try:
                relative_root = (self.source_root or self.workspace_root).expanduser().resolve()
                relative = source_path.relative_to(relative_root).as_posix()
                file_data = self.read_code(relative)
                evidence.append({
                    "path": file_data["path"],
                    "start_line": 1,
                    "end_line": max(1, int(file_data["line_count"])),
                    "quote": file_data["content"],
                    "reason": "任务指定的代码源码",
                })
            except (ValueError, RepairToolError) as error:
                error_info(error, operation="context.read_code")
                # 外部路径不属于工具工作区时不读取，交给调用方明确配置工作区。
                pass
        graph = None
        if not evidence and source_type in ("git_repository", "directory"):
            from code_repair.source_retrieval import repository_context
            graph, evidence = repository_context(self, state)
        experience = self.retrieve_experience_for_state(state) if include_experience else {
            "case_matches": [], "failure_matches": []}
        return {"code_evidence": evidence, **({"repository_graph": graph} if graph else {}), **experience}

    def retrieve_experience_for_state(self, state: RepairState) -> dict[str, object]:
        from code_repair.llm_client import embedding_window
        with embedding_window():
            return self._retrieve_experience(state)

    def _retrieve_experience(self, state: RepairState) -> dict[str, object]:
        source = state["source"]
        matches: list[dict[str, object]] = []
        failures: list[dict[str, object]] = []
        if self.knowledge_base is not None:
            query = [state["original_report"]]
            reproduction = state.get("reproduction") or {}
            for key in ("revised_report", "steps"):
                if isinstance(reproduction.get(key), str):
                    query.append(reproduction[key][:2000])
            execution = reproduction.get("execution")
            if isinstance(execution, Mapping):
                query.extend(str(execution.get(key) or "")[:2000] for key in ("stdout", "stderr"))
            source_scope = source.get("retrieval_scope", {})
            filters = {**self.retrieval_scope, **(source_scope if isinstance(source_scope, Mapping) else {})}
            query_text = "\n".join(query)[:10_000]
            mode = getattr(self.knowledge_base, "mmr_mode", "baseline")
            if mode == "on_failure" and state.get("retrieval_failures"):
                mode = "feedback"
            if mode in ("standard", "adaptive", "feedback"):
                from code_repair.mmr import plan_for, feedback_query
                positive = plan_for(state, mode, "accepted")
                negative = plan_for(state, mode, "rejected")
                if mode == "feedback" and positive.failures:
                    query_text = feedback_query(query_text, state)
                matches = self.retrieve_repair_experience(
                    query_text, outcome="accepted", filters=filters, selection=positive)
                failures = self.retrieve_repair_experience(
                    query_text, outcome="rejected", filters=filters, selection=negative)
                return {"case_matches": matches, "failure_matches": failures,
                        "retrieval_profile": {"mode": mode, "accepted": positive.metrics,
                                              "rejected": negative.metrics}}
            matches = self.retrieve_repair_experience(query_text, outcome="accepted", filters=filters)
            failures = self.retrieve_repair_experience(query_text, outcome="rejected", filters=filters)
            if mode == "on_failure":
                return {"case_matches": matches, "failure_matches": failures,
                        "retrieval_profile": {"mode": mode, "accepted": len(matches), "rejected": len(failures)}}
        return {"case_matches": matches, "failure_matches": failures}

    def apply_patch_for_state(self, state: RepairState) -> None:
        """把状态中的候选补丁交给范围检查和 Git 应用工具。"""
        patch_diff = state["patch_diff"]
        if not isinstance(patch_diff, str):
            raise RepairToolError("状态中没有可应用的补丁")
        self.apply_patch(patch_diff, remaining_seconds=float(state["remaining_budget"]["seconds"]),
                         baseline_manifest=state.get("patch_baseline_manifest"))

    def build_replacement(self, edit: Mapping[str, str]) -> str:
        """Produce a candidate diff from an exact match in the task workspace."""
        from code_repair.patch_format import replacement_diff

        relative = edit["path"]
        try:
            path = _workspace_path(self.workspace_root, relative)
            canonical = _relative_path(self.workspace_root, path)
            if relative != canonical or not path.is_file() or _is_protected_test_path(relative):
                raise ValueError("精确替换必须指向允许修改的普通源码文件")
            with path.open("rb") as stream:
                raw = stream.read(1_000_001)
            if len(raw) > 1_000_000 or b"\0" in raw:
                raise ValueError("精确替换仅支持不超过 1 MB 的 UTF-8 文本文件")
            source = raw.decode("utf-8").replace("\r\n", "\n")
            patch = replacement_diff(relative, source, edit["old"], edit["new"])
            _check_patch_scope(patch, self.workspace_root, self.allowed_paths,
                               self.test_targets, tuple(self.protected_test_hashes))
            return patch
        except (OSError, RepairToolError) as error:
            raise ValueError(f"无法按基线生成精确替换：{error}") from None

    def _small_python_source_evidence(self) -> list[dict[str, object]]:
        if self.language != "python":
            return []
        paths = [path for path in self._source_paths() if not _is_protected_test_path(path)]
        if not 1 <= len(paths) <= 6:
            return []
        evidence, remaining = [], 8_000
        for path in paths:
            try:
                item = self.read_code(path, max_bytes=remaining)
            except RepairToolError:
                return []
            remaining -= max(1, len(item["content"].encode("utf-8")))
            if remaining <= 0:
                return []
            evidence.append({"path": item["path"], "start_line": 1, "end_line": item["end_line"],
                             "quote": item["content"], "reason": "小型仓库的基线源码"})
        return evidence

    def _source_paths(self) -> tuple[str, ...]:
        """给缺陷测试生成器提供有界的相对源码路径，避免模型猜测包结构。"""
        root = Path(self.workspace_root).resolve()
        paths = []
        for path in root.rglob("*.py"):
            relative = path.relative_to(root)
            if any(part in {"work", "__pycache__"} or part.startswith(".") for part in relative.parts):
                continue
            paths.append(relative.as_posix())
            if len(paths) >= 80:
                break
        return tuple(sorted(paths))

    def _validation_directory(self) -> Path:
        """把固定用例和运行日志保存在补丁工作区之外，重试恢复不会删除它们。"""
        if self.validation_report_path is not None:
            directory = self.validation_report_path.resolve().parent
            if directory.is_relative_to(self.workspace_root.resolve()):
                raise RepairToolError("验证报告和固定回归用例必须保存在补丁工作区之外")
            return directory
        root = self.workspace_root.resolve()
        return root.parent / f"{root.name}-validation"

    def _run_regression_test(self, code: str, timeout_seconds: float | None = None) -> dict[str, object]:
        """显式执行固定用例，并核对 JUnit 结果以排除跳过、收集错误及空运行。"""
        from code_repair.language_support import normalize_language
        if normalize_language(self.language) not in {"python", "auto"}:
            from code_repair.native_regression import run_native_regression
            return run_native_regression(self, code,
                self.test_timeout_seconds if timeout_seconds is None else timeout_seconds)
        root = self.workspace_root.resolve()
        with tempfile.TemporaryDirectory(prefix=".repair-regression-", dir=root) as directory:
            test_dir = Path(directory)
            test_file = test_dir / "test_reported_defect.py"
            test_file.write_text(code, encoding="utf-8")
            junit_file = test_dir / "result.xml"
            result = run_tests(
                workspace_root=root,
                test_targets=(test_file.relative_to(root).as_posix(),),
                timeout_seconds=self.test_timeout_seconds if timeout_seconds is None else timeout_seconds,
                junit_report=junit_file.relative_to(root).as_posix(),
                evidence_report=junit_file.relative_to(root).as_posix(),
                execution_backend=self.execution_backend,
                task_id=self.task_id,
            )
            try:
                cases = ET.parse(junit_file).getroot().findall(".//testcase")
                failures = [node for case in cases for node in case.findall("failure")]
                errors = sum(len(case.findall("error")) for case in cases)
                skipped = sum(len(case.findall("skipped")) for case in cases)
                dependency_error = any(
                    node.get("message", "").startswith(("ImportError:", "ModuleNotFoundError:", "SyntaxError:"))
                    for node in failures
                )
                valid = len(cases) == 1 and not errors and not skipped and not dependency_error
                valid = valid and (
                    (result["return_code"] == 0 and not failures)
                    or (result["return_code"] == 1 and len(failures) == 1)
                )
                result.update(collected=len(cases), failures=len(failures), errors=errors, skipped=skipped)
            except (OSError, ET.ParseError) as error:
                valid = False
                result["report_error"] = error_info(error, operation="tests.junit.read")
            if not (result.get("test_evidence") or {}).get("evidence_complete"):
                valid = False
            result["valid"] = valid
            result["passed"] = bool(valid and result["passed"])
            if not valid and not result.get("report_error"):
                result["report_error"] = error_info(Fault("regression_result_invalid", "缺陷用例运行结果不满足验收条件", category="validation"), operation="tests.junit.validate")
            return result

    def prepare_regression_for_state(
        self, state: RepairState, record: Mapping[str, object],
    ) -> dict[str, object]:
        """补丁生成前固定专用用例，只有它在原实现上真实失败才允许继续。"""
        self._regression_case = None
        started = time.monotonic()
        reproduction_code = record.get("reproduction_code")
        if (not isinstance(reproduction_code, str) or not reproduction_code.strip()) and not self.reproduce_command:
            raise RepairToolError("缺少已确认的原复现脚本，不能生成缺陷回归用例")
        from code_repair.language_support import normalize_language
        language = normalize_language(self.language)
        if language in {"python", "auto"}:
            generated = generate_regression_test(state["original_report"], record, state["code_text"],
                                                 source_paths=self._source_paths())
        else:
            from code_repair.native_regression import generate_native_regression
            generated = generate_native_regression(language, state["original_report"], record, state["code_text"])
        if generated.get("question"):
            return generated
        code = str(generated["test_code"])
        directory = self._validation_directory() / "regression"
        directory.mkdir(parents=True, exist_ok=True)
        from code_repair.language_support import default_code_filename
        test_path = directory / ("test_reported_defect.py" if language in {"python", "auto"} else
                                 "reported-defect.test.mjs" if language in {"javascript", "typescript"} else
                                 default_code_filename(language))
        test_path.write_text(code, encoding="utf-8")
        timeout = max(0.001, min(
            self.test_timeout_seconds,
            float(state["remaining_budget"]["seconds"]) - (time.monotonic() - started),
        ))
        baseline = self._observe_validation("regression.baseline", state,
            lambda: self._run_regression_test(code, timeout), expected_return_code=1)
        regression: dict[str, object] = {
            "test_code": code,
            "test_path": str(test_path),
            "test_hash": hashlib.sha256(code.encode("utf-8")).hexdigest(),
            "baseline": baseline,
            "language": language,
            "reproduce_command": list(self.reproduce_command or ()),
            "regression_command": list(self.regression_command or ()),
        }
        generated["regression"] = regression
        if not baseline["valid"] or baseline["return_code"] != 1:
            generated["question"] = "生成的缺陷回归用例未在基线上产生有效失败，请确认触发条件和预期行为。"
            generated["clarification_required"] = True
            generated["clarification_reasons"] = ["生成的专用回归用例未能在原实现上确认报告中的缺陷"]
        else:
            self._regression_case = {**regression, "reproduction_code": reproduction_code or ""}
        return generated

    def _reproduction_matches_regression(self, regression, execution):
        from code_repair.language_support import normalize_language
        if normalize_language(regression.get("language", self.language)) not in {"python", "auto"}:
            return execution.get("returncode") == 0 and not execution.get("timed_out")
        return reproduction_exit_matches_test(str(regression["test_code"]), execution)

    def _observe_validation(self, name, state, action, *, expected_return_code=0, matches=None):
        with traced_call("validation.check") as call:
            call["details"] = {"check": name, "patch_hash": state.get("patch_hash"),
                               "expected_return_code": expected_return_code}
            result = action()
            call["result"] = result
            code = result.get("return_code", result.get("returncode"))
            call["details"]["matched"] = (matches(result) if matches else
                code == expected_return_code and not result.get("timed_out") and result.get("valid", True))
            return result

    def validate_patch_for_state(self, state: RepairState) -> dict[str, object]:
        """Reuse complete verification only for the same inputs in this worker run."""
        from code_repair.recovery_store import file_manifest
        from code_repair.resilience import current
        from code_repair.runtime_config import active_manifest
        from code_repair.tool_policy import build_context, decide, raise_for

        policy = build_context(tool="run_tests", principal=self.principal, task_id=state["task_id"],
                               task_path=str(self.workspace_root), risk="sandbox_execution")
        raise_for(decide(policy))
        context, manifest = current(), active_manifest()
        if context is None or manifest is None or not state.get("patch_hash"):
            return self._validate_patch(state)
        context.check()
        workspace = digest(file_manifest(self.workspace_root, source=True))
        key = digest([state["task_id"], context.run_id, manifest, self.checkpoint_revision, state["patch_hash"],
                      workspace, self.test_targets, self.test_command, self.regression_command, self.reproduce_command,
                      self._regression_case, self.execution_backend, self.test_timeout_seconds, self.language,
                      state.get("verification"), state.get("known_cases"), state.get("confirmed_discount")])
        cached = self._last_validation
        if cached and cached[0] == key and not state.get("review_checkpoint"):
            report = Path(cached[2]["report_path"])
            if report.is_file() and hashlib.sha256(report.read_bytes()).hexdigest() == cached[1]:
                trace("validation.result", "reused", decision="identical_candidate_and_execution_inputs",
                      details={"patch_hash": state["patch_hash"], "validation_key": key})
                return deepcopy(cached[2])
        result = self._validate_patch(state)
        errors = result.get("failure_errors", [])
        definite = result["passed"] is True or (result["passed"] is False and errors and
                   all(error.get("code") == "tests_failed" for error in errors))
        if definite and not result["timed_out"] and workspace == digest(file_manifest(self.workspace_root, source=True)):
            report = Path(result["report_path"])
            self._last_validation = (key, hashlib.sha256(report.read_bytes()).hexdigest(), deepcopy(result))
        else:
            self._last_validation = None
        return result

    def _validate_patch(self, state: RepairState) -> dict[str, object]:
        """同时验证现有测试、基线失败的固定用例以及原复现脚本。"""
        deadline = time.monotonic() + float(state["remaining_budget"]["seconds"])

        def remaining_timeout() -> float:
            return max(0.001, min(self.test_timeout_seconds, deadline - time.monotonic()))

        def candidate_hashes():
            if not state.get("patch_diff"):
                return {}
            hashes = {}
            for path in _diff_paths(state["patch_diff"]):
                target = _workspace_path(self.workspace_root, path, must_exist=False)
                hashes[path] = hashlib.sha256(target.read_bytes()).hexdigest() if target.is_file() else None
            return hashes
        before_tests = candidate_hashes()
        result = self._observe_validation("existing_tests", state, lambda: self.run_tests(remaining_timeout()))
        checks = {"现有测试": result}
        from code_repair.failure_regression import FailureRegressions
        archive = (getattr(self.knowledge_base, "regression_read_path", None)
                   or getattr(self.knowledge_base, "path", None)
                   or getattr(self.knowledge_base, "regression_path", None))
        feedback_checks = []
        if archive is not None:
            for candidate in FailureRegressions(Path(archive).resolve(), readonly=True).published(state):
                code = candidate["test_code"]
                if hashlib.sha256(code.encode()).hexdigest() != candidate["test_hash"]:
                    raise RepairToolError("长期回归用例哈希不一致")
                check = self._observe_validation("feedback.regression", state,
                    lambda code=code: self._run_regression_test(code, remaining_timeout()))
                check["candidate_id"] = candidate["id"]
                feedback_checks.append(check)
                checks["历史拒绝回归：" + candidate["id"]] = check
        regression = self._regression_case
        patched = None
        reproduction = None
        if regression is None:
            passed = None
            summary = "缺少已在基线上失败的缺陷回归用例，无法确认原缺陷已修复"
            trace("validation.check", "skipped", details={"check": "regression.patched", "reason": "missing_baseline_regression"})
            trace("validation.check", "skipped", details={"check": "reproduction.patched", "reason": "missing_baseline_regression"})
        else:
            if hashlib.sha256(str(regression["test_code"]).encode("utf-8")).hexdigest() != regression["test_hash"]:
                raise RepairToolError("固定缺陷回归用例内容与基线哈希不一致")
            patched = self._observe_validation("regression.patched", state,
                lambda: self._run_regression_test(str(regression["test_code"]), remaining_timeout()))
            checks["缺陷回归用例：基线"] = regression["baseline"]
            checks["缺陷回归用例：补丁后"] = patched
            reproduction_dir = self._validation_directory() / "post-reproduction"
            reproduction_dir.mkdir(parents=True, exist_ok=True)
            reproduction = self._observe_validation("reproduction.patched", state, lambda: execute_reproduction(
                str(regression["reproduction_code"]), self.workspace_root.resolve(), reproduction_dir,
                remaining_timeout(), execution_backend=self.execution_backend, task_id=self.task_id,
                reproduction_command=tuple(regression.get("reproduce_command") or self.reproduce_command or ()) or None,
            ), matches=lambda execution: self._reproduction_matches_regression(regression, execution))
            reproduced_ok = self._reproduction_matches_regression(regression, reproduction)
            checks["原复现脚本：补丁后"] = {**reproduction, "passed": reproduced_ok}
            passed = bool(result["passed"] and patched["passed"] and reproduced_ok)
            failed_checks = [name for name, check in checks.items() if name != "缺陷回归用例：基线" and not check["passed"]]
            summary = "；".join(f"{name}未通过" for name in failed_checks) if failed_checks else "现有测试、缺陷回归用例及原复现脚本均通过"
        timed_out = any(check.get("timed_out") for check in checks.values())
        if timed_out:
            summary = "补丁验证超时"
        report_path = self.validation_report_path or self._validation_directory() / "validation.md"
        if any(not check["passed"] for check in feedback_checks):
            passed = False
            summary = "补丁未通过已审核的历史拒绝回归用例"
        if candidate_hashes() != before_tests:
            passed = False
            summary = "验证过程中候选源码发生变化，结果不能绑定原补丁"
        report_path.parent.mkdir(parents=True, exist_ok=True)
        report_path.write_text(
            "# 验证报告\n\n"
            f"- 补丁哈希：{state['patch_hash']}\n"
            f"- 是否通过：{passed}\n- 摘要：{summary}\n"
            + (f"- 缺陷回归用例：{regression['test_path']}\n"
               f"- 用例哈希：{regression['test_hash']}\n" if regression else "")
            + "\n".join(
                f"\n## {name}\n\n{fenced(json.dumps(check, ensure_ascii=False, indent=2), 'json')}\n"
                for name, check in checks.items()
            ),
            encoding="utf-8",
        )
        return {
            "patch_hash": state["patch_hash"] or "",
            "passed": passed,
            "summary": summary,
            "report_path": str(report_path),
            "return_code": result["return_code"],
            "stdout": result["stdout"],
            "stderr": result["stderr"],
            "timed_out": timed_out,
            "regression": {**regression, "patched": patched} if regression else None,
            "reproduction": reproduction,
            "feedback_regressions": feedback_checks,
            "failure_errors": [check["error_info"] for name, check in checks.items()
                               if name != "缺陷回归用例：基线" and check.get("error_info") and not check["passed"]],
        }

    def as_repair_services(
        self,
        reproduce: Callable[[RepairState], Mapping[str, object]],
        propose_patch: Callable[[RepairState], Mapping[str, object]] | None = None,
    ):
        """把工具箱适配为当前 LangGraph RepairServices 所需的固定节点回调。"""
        # 局部导入避免 repair_workflow 导入 llm_client 时形成模块循环依赖。
        from code_repair.repair_workflow import RepairServices, llm_propose_patch

        def reproduce_with_regression(state: RepairState) -> Mapping[str, object]:
            result = dict(reproduce(state))
            if result.get("matched") is True and not result.get("question"):
                record = dict(result["record"])
                generated = self.prepare_regression_for_state(state, record)
                if "regression" in generated:
                    record["regression"] = generated["regression"]
                result["record"] = record
                for key in ("question", "token_usage", "estimated_cost"):
                    if key in generated:
                        result[key] = generated[key]
            return result

        def propose_with_tools(state: RepairState) -> Mapping[str, object]:
            """模型只读本地证据并生成补丁；固定节点负责应用和验证。"""
            started = time.monotonic()
            used_mcp_tool = False

            def execute_tool(name: str, arguments: Mapping[str, object]) -> object:
                """执行只读本地工具或按独立策略获准的 MCP 工具。"""
                nonlocal used_mcp_tool
                if name.startswith("mcp__"):
                    used_mcp_tool = True
                remaining = float(state["remaining_budget"]["seconds"]) - (time.monotonic() - started)
                return self.call_model_tool(name, arguments, remaining_seconds=remaining)

            try:
                from code_repair.llm_client import DEFAULT_MAX_OUTPUT_TOKENS, structured_output_mode
                from code_repair.resilience import current, stage_scope
                from code_repair.runtime_config import load_settings
                from code_repair.stage_budget import STAGE_REVIEW

                definitions = self.model_tool_definitions()
                if self.mcp_client.operation_store and self.mcp_client.operation_store.outbox_for_task(self.mcp_client.task_id, self.mcp_client.principal):
                    used_mcp_tool = True
                receipts = self.mcp_client.dispatch_outbox(self.validate_model_tool)
                if receipts:
                    used_mcp_tool = True
                has_mcp_tools = bool(self.mcp_client.tool_names)
                supports_direct = not has_mcp_tools and structured_output_mode(load_settings()) == "final_only"
                small_sources = self._small_python_source_evidence() if supports_direct or not state["code_evidence"] else []
                direct = bool(supports_direct and small_sources)
                evidence = small_sources if direct else state["code_evidence"] or small_sources
                if direct:
                    trace("patch.proposal", "direct", decision="bounded_repository_evidence",
                          details={"source_files": len(small_sources)})
                    route_reason = "bounded_repository_evidence"
                elif has_mcp_tools:
                    route_reason = "discovered_mcp_tools"
                else:
                    route_reason = "model_assesses_evidence"
                trace("patch.route", "selected", decision="final_only" if direct else "allow_model_tool_selection",
                      details={"source": "rules", "reason": route_reason})
                from code_repair.repair_strategy import expand, compete
                evidence = expand(self, state, evidence)
                context = current()
                review = context.stage_policy.stage(STAGE_REVIEW) if context and context.stage_policy else None
                reserve = review.reserved_seconds if review else 0.0
                with stage_scope("patch_proposal", state["remaining_budget"]["seconds"],
                                 DEFAULT_MAX_OUTPUT_TOKENS, 10, reserved_seconds=reserve):
                    proposal = llm_propose_patch(
                        {**state, "external_tool_receipts": receipts, "code_evidence": evidence},
                        tool_definitions=definitions,
                        tool_executor=None if direct else execute_tool,
                        additional_tool_names=tuple(self.mcp_client.tool_names),
                        tool_validator=self.validate_model_tool,
                        conflict_group=self.mcp_client.conflict_group,
                        external_write=self.mcp_client.is_external_write,
                        build_replacement=self.build_replacement,
                    )
                return compete(self, state, dict(proposal),
                               state["remaining_budget"]["seconds"] - (time.monotonic()-started))
            finally:
                try:
                    if used_mcp_tool and self.checkpoint_revision is not None:
                        self.restore_workspace(state)
                finally:
                    self.close_mcp_client()

        from code_repair.joint_review import joint_review
        return RepairServices(
            reproduce=reproduce_with_regression,
            collect_context=lambda state: self.collect_context_for_state(state, include_experience=False),
            retrieve_experience=self.retrieve_experience_for_state,
            propose_patch=propose_patch or propose_with_tools,
            apply_patch=self.apply_patch_for_state,
            validate_patch=self.validate_patch_for_state,
            save_case=self.save_repair_experience,
            record_rejection=self.record_rejection,
            restore_checkpoint=self.restore_workspace,
            adversarial_review=lambda state: joint_review(state, self),
        )

    def call_model_tool(
        self,
        name: str,
        arguments: Mapping[str, object],
        *,
        remaining_seconds: float | None = None,
    ) -> object:
        """校验并执行模型工具，成对记录参数、观察结果或失败。"""
        trace_arguments = arguments
        with traced_call(name, parameters=trace_arguments, input_data=trace_arguments, tool_name=name) as call:
            result = self._call_model_tool(name, arguments, remaining_seconds=remaining_seconds)
            call["result"] = result
            return result

    def _call_model_tool(self, name, arguments, *, remaining_seconds=None):
        """先执行服务端权限校验，再校验参数并分派到固定工具实现。"""
        from code_repair.tool_policy import build_context, decide, from_fault, raise_for, record_decision

        issue = self.validate_model_tool(name, arguments)
        if issue:
            if issue["code"] == "tool_not_allowed":
                raise RepairToolError(f"模型不能直接调用工具：{name}")
            if issue["code"] == "tool_arguments_invalid" and name in MODEL_TOOL_ALLOWLIST:
                raise RepairToolError("工具参数无效（Schema 校验失败）：请修正字段名称、类型和取值范围")
            raise Fault(issue["code"], issue["message"], category=issue["category"], issues=issue.get("issues"))
        if remaining_seconds is not None and remaining_seconds <= 0:
            raise RepairToolError("自动运行时间预算已耗尽，无法执行模型请求的工具")
        if name not in MODEL_TOOL_ALLOWLIST:
            trace("mcp.tool", "authorized", decision="explicit_server_allowlist", details={"model_tool": name})
            return self.mcp_client.call_tool(name, arguments, timeout_seconds=remaining_seconds)
        arguments = TOOL_ARGUMENTS[name].model_validate(dict(arguments)).model_dump()
        context = build_context(tool=name, principal=self.principal, task_id=self.task_id,
                                task_path=str(self.workspace_root), risk="read_only")
        try:
            for path in ([arguments["path"]] if "path" in arguments else arguments.get("file_paths", [])):
                _workspace_path(self.workspace_root, path)
        except RepairToolError as error:
            record_decision(from_fault(error, context), next_action=error.next_action)
            raise
        raise_for(decide(context))
        trace(name, "authorized", parameters=arguments, decision="server_allowlist")
        if name == "search_memory":
            from code_repair.memory_search import search_memory
            return search_memory(self.frozen_notes, arguments["query"], backend="lexical", limit=3)[0]
        if name == "read_code":
            return self.read_code(arguments["path"], start_line=arguments.get("start_line"),
                                  end_line=arguments.get("end_line"))  # type: ignore[arg-type]
        if name == "search_code":
            return self.search_code(
                arguments["query"], arguments.get("path", "."), arguments.get("max_results", 50),  # type: ignore[arg-type]
            )
        if name == "retrieve_repair_experience":
            return self.retrieve_repair_experience(
                arguments["query"], arguments.get("limit", 5), arguments.get("outcome", "accepted"),
                arguments.get("file_paths", ()),  # type: ignore[arg-type]
            )
        raise RepairToolError(f"模型不能直接调用工具：{name}")
