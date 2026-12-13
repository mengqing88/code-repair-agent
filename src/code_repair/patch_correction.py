"""把补丁拆成文件与 hunk 级别，支持只更正 Git 指出的失败片段。

模型只返回失败文件的那几段，程序在固定基线上重建完整候选并重新计算哈希。
范围外路径、含糊失败定位、旧基线和无法覆盖全部失败文件的情况一律拒绝。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import re
from typing import Sequence

from code_repair.patch_format import recount_hunks
from code_repair.resilience import Fault

_DIFF_START = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
_HUNK = re.compile(r"^@@ -\d+(?:,\d+)? \+\d+(?:,\d+)? @@")
# 与 repair_tools 使用同一组诊断；这里只负责把失败定位到文件，不改判定口径。
_FAILED_LINE = re.compile(r"^error: patch failed: (.+):(\d+)$")
_NOT_APPLY = re.compile(r"^error: (.+): patch does not apply$")
_UNLOCALIZED = (
    re.compile(r"^error: corrupt patch at (?:line |<stdin>:)?\d+"),
    re.compile(r"^error: patch fragment without header at (?:line \d+|<stdin>:\d+):.*"),
    re.compile(r"^error: no valid patches in input.*"),
)


class CorrectionRejected(Fault):
    """受限更正不可用；调用方必须回到完整补丁重试或停止。"""

    def __init__(self, reason: str, message: str, *, details=None):
        super().__init__("patch_correction_rejected", message, category="validation",
                         next_action="返回相对原始基线的完整 unified diff",
                         details={"reason": reason, **(details or {})})


@dataclass(frozen=True)
class Hunk:
    header: str
    lines: tuple[str, ...]

    def text(self) -> str:
        return "".join([self.header, *self.lines])


@dataclass(frozen=True)
class FileSection:
    path: str
    header: tuple[str, ...]
    hunks: tuple[Hunk, ...]

    def text(self) -> str:
        return "".join([*self.header, *(hunk.text() for hunk in self.hunks)])


@dataclass(frozen=True)
class PatchDocument:
    files: tuple[FileSection, ...]
    trailing: str = ""

    def text(self) -> str:
        return "".join(section.text() for section in self.files) + self.trailing

    def paths(self) -> tuple[str, ...]:
        return tuple(section.path for section in self.files)

    def section(self, path: str) -> FileSection | None:
        return next((section for section in self.files if section.path == path), None)


@dataclass(frozen=True)
class CorrectionScope:
    """Git 明确指出的失败文件集合；ambiguous 表示无法安全归到具体文件。"""

    failed_paths: tuple[str, ...]
    ambiguous: bool
    reason: str

    def to_dict(self) -> dict[str, object]:
        return {"failed_paths": list(self.failed_paths), "ambiguous": self.ambiguous, "reason": self.reason}

    @classmethod
    def from_dict(cls, value: dict | None) -> "CorrectionScope | None":
        if not isinstance(value, dict):
            return None
        paths = value.get("failed_paths")
        if not isinstance(paths, list) or any(not isinstance(item, str) for item in paths):
            return None
        return cls(failed_paths=tuple(paths), ambiguous=bool(value.get("ambiguous")),
                   reason=str(value.get("reason") or ""))


def _normalize_path(value: str) -> str:
    path = value.strip().strip('"')
    for prefix in ("a/", "b/"):
        if path.startswith(prefix):
            return path[len(prefix):]
    return path


def split_patch(patch: str) -> PatchDocument:
    """按文件与 hunk 切分补丁；声明不一致的行保留原样，由 Git 继续校验。"""
    if not isinstance(patch, str) or not patch.strip():
        raise CorrectionRejected("empty_patch", "补丁内容为空，无法拆分文件片段")
    lines = patch.splitlines(keepends=True)
    starts: list[int] = []
    for index, line in enumerate(lines):
        if _DIFF_START.match(line):
            starts.append(index)
        elif (line.startswith("--- ") and index + 1 < len(lines) and lines[index + 1].startswith("+++ ")
              and not _inside_hunk(lines, index)):
            # 兼容没有 diff --git 头的单文件补丁；hunk 内部的行不算文件头。
            starts.append(index)
    if not starts:
        raise CorrectionRejected("no_file_sections", "补丁没有可识别的文件段落")
    starts = sorted(set(starts))
    files = [
        _parse_section(lines[start:starts[position + 1] if position + 1 < len(starts) else len(lines)])
        for position, start in enumerate(starts)
    ]
    return PatchDocument(files=tuple(files))


def _inside_hunk(lines: Sequence[str], index: int) -> bool:
    """判断该行是否位于某个已开始的 hunk 正文里。"""
    for position in range(index - 1, -1, -1):
        line = lines[position]
        match = re.match(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@", line)
        if match:
            body = lines[position+1:index]
            return (sum(row.startswith((" ", "-")) for row in body) != int(match[1] or 1)
                    or sum(row.startswith((" ", "+")) for row in body) != int(match[2] or 1))
        if _DIFF_START.match(line):
            # This header belongs to the existing Git file section.
            return True
        if line.startswith("@@"):
            return True
    return False


def _parse_section(lines: list[str]) -> FileSection:
    header: list[str] = []
    hunks: list[Hunk] = []
    index = 0
    while index < len(lines):
        line = lines[index]
        if _HUNK.match(line):
            body: list[str] = []
            index += 1
            while index < len(lines) and not _HUNK.match(lines[index]):
                body.append(lines[index])
                index += 1
            hunks.append(Hunk(header=line, lines=tuple(body)))
            continue
        header.append(line)
        index += 1
    path = _section_path(header)
    if not path:
        raise CorrectionRejected("unknown_file_path", "补丁段落缺少可识别的文件路径")
    return FileSection(path=path, header=tuple(header), hunks=tuple(hunks))


def _section_path(header: Sequence[str]) -> str:
    for line in header:
        match = _DIFF_START.match(line)
        if match:
            return _normalize_path(match.group(2))
    for line in header:
        if line.startswith("+++ "):
            value = line[4:].strip()
            if value and value != "/dev/null":
                return _normalize_path(value)
    for line in header:
        if line.startswith("--- "):
            value = line[4:].strip()
            if value and value != "/dev/null":
                return _normalize_path(value)
    return ""


def identify_failures(detail: str, patch: str | PatchDocument) -> CorrectionScope:
    """从 Git 诊断中定位失败文件；无法唯一归因时明确返回 ambiguous。"""
    document = patch if isinstance(patch, PatchDocument) else split_patch(patch)
    known = {section.path for section in document.files}
    failed: list[str] = []
    ambiguous_reason = ""
    for raw in str(detail or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        match = _FAILED_LINE.match(line) or _NOT_APPLY.match(line)
        if match:
            path = _normalize_path(match.group(1))
            if path not in known:
                ambiguous_reason = ambiguous_reason or "stale_baseline"
                continue
            if path not in failed:
                failed.append(path)
            continue
        if any(pattern.match(line) for pattern in _UNLOCALIZED):
            ambiguous_reason = ambiguous_reason or "unlocalized_diagnostic"
    if ambiguous_reason:
        return CorrectionScope(failed_paths=tuple(failed), ambiguous=True, reason=ambiguous_reason)
    if not failed:
        return CorrectionScope(failed_paths=(), ambiguous=True, reason="no_failed_path")
    # 按候选里的文件顺序返回，保证重建结果稳定。
    order = [section.path for section in document.files if section.path in set(failed)]
    return CorrectionScope(failed_paths=tuple(order), ambiguous=False, reason="localized")


def rebuild_candidate(
    original: str,
    fragment: str,
    scope: CorrectionScope,
    *,
    allowed_paths: Sequence[str] | None = None,
) -> tuple[str, dict[str, object]]:
    """用失败片段的更正重建完整候选；未失败的文件逐字保留原样。"""
    if scope.ambiguous or not scope.failed_paths:
        raise CorrectionRejected("scope_ambiguous",
                                 "没有可唯一定位的失败文件，不能接受片段更正", details=scope.to_dict())
    original_document = split_patch(original)
    fragment_document = split_patch(fragment)
    fragment_paths = fragment_document.paths()
    if len(set(fragment_paths)) != len(fragment_paths):
        raise CorrectionRejected("fragment_duplicate_path", "片段更正重复包含同一文件", details={
            "fragment_paths": list(fragment_paths)})
    failed = set(scope.failed_paths)
    outside = [path for path in fragment_paths if path not in failed]
    if outside:
        raise CorrectionRejected("fragment_outside_scope", "片段更正包含未失败的文件，已拒绝",
                                 details={"outside": outside, "failed_paths": list(scope.failed_paths)})
    missing = [path for path in scope.failed_paths if path not in set(fragment_paths)]
    if missing:
        raise CorrectionRejected("fragment_incomplete", "片段更正没有覆盖全部失败文件，已拒绝",
                                 details={"missing": missing})
    if allowed_paths is not None:
        allowed = {_normalize_path(path) for path in allowed_paths}
        disallowed = [path for path in fragment_paths if path not in allowed]
        if disallowed:
            raise CorrectionRejected("fragment_outside_allowed_paths", "片段更正超出允许修改范围，已拒绝",
                                     details={"paths": disallowed})

    retained, replaced = [], {}
    for section in original_document.files:
        if section.path in failed:
            if section.path in replaced:
                continue
            replacement = fragment_document.section(section.path)
            if replacement is None:
                raise CorrectionRejected("fragment_incomplete", "片段更正缺少失败文件段落", details={
                    "path": section.path})
            replaced[section.path] = replacement.text()
            retained.append(replacement.text())
        else:
            retained.append(section.text())
    merged = "".join(retained) + original_document.trailing
    missing_newline = bool(merged) and not merged.endswith("\n")
    if missing_newline:
        # 补丁缺少末行换行时 Git 会判为 corrupt patch；这是格式归一，不改任何增删行。
        merged += "\n"
    merged, recounted = recount_hunks(merged)
    record = {
        "replaced_paths": list(scope.failed_paths),
        "retained_paths": [section.path for section in original_document.files if section.path not in failed],
        "scope_reason": scope.reason,
        "recounted_hunks": recounted,
        "trailing_newline_added": missing_newline,
        "original_sha256": hashlib.sha256(original.encode("utf-8")).hexdigest(),
        "fragment_sha256": hashlib.sha256(fragment.encode("utf-8")).hexdigest(),
        "candidate_sha256": hashlib.sha256(merged.encode("utf-8")).hexdigest(),
    }
    return merged, record
