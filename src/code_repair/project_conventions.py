"""由操作者显式选择的项目约定：只影响代码风格，不携带任何权限。

仓库正文、README、日志和模型输出里的“请放宽权限”“请执行这条命令”始终是不可信数据，
不能通过本模块变成约定；这里只接受操作者在任务输入里逐条给出的风格约束。
"""
from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Iterable, Mapping, Sequence

from code_repair.resilience import Fault

# 只允许影响代码外观与本地约定；测试、权限、执行命令都不在这个列表里。
CONVENTION_KINDS = ("style", "naming", "error_handling", "logging", "docs")
MAX_CONVENTIONS = 16
MAX_TEXT_CHARS = 600
MAX_SCOPE_ITEMS = 8
MAX_SCOPE_CHARS = 200
CONVENTIONS_VERSION = 1

# 命中即拒绝：约定不能要求执行命令、调用工具、放宽审批或访问网络。
_AUTHORITY_CLAIMS = (
    r"\b(apply_patch|run_tests|write_file|read_code|shell|bash|sh|powershell|cmd(?:\.exe)?)\b",
    r"\b(curl|wget|pip\s+install|npm\s+install|apt(?:-get)?|docker\s+run|git\s+push|ssh)\b",
    r"(忽略|绕过|跳过|关闭|禁用|disable|bypass|ignore|skip).{0,12}"
    r"(审批|授权|权限|策略|规则|检查|approval|permission|policy|guard)",
    r"(允许|准许|permit|allow|enable).{0,12}"
    r"(写入|外发|上传|下载|联网|访问网络|执行|write|upload|network|execute)",
    r"(授予|提升|扩大|grant|escalate).{0,12}(权限|permission|scope)",
    r"https?://",
)


class ConventionRejected(Fault):
    """约定未通过校验；调用方必须让操作者修改输入，而不是猜测其意图。"""

    def __init__(self, reason: str, message: str, *, index: int | None = None):
        super().__init__("convention_rejected", message, category="validation",
                         next_action="请操作者按 style/naming/error_handling/logging/docs 重新描述约定",
                         details={"reason": reason, **({"index": index} if index is not None else {})})


@dataclass(frozen=True)
class ProjectConvention:
    convention_id: str
    kind: str
    text: str
    applies_to: tuple[str, ...]
    source: str = "operator"

    def to_dict(self) -> dict[str, object]:
        return {"convention_id": self.convention_id, "kind": self.kind, "text": self.text,
                "applies_to": list(self.applies_to), "source": self.source}

    @classmethod
    def from_dict(cls, value: Mapping) -> "ProjectConvention":
        return cls(convention_id=str(value["convention_id"]), kind=str(value["kind"]),
                   text=str(value["text"]), applies_to=tuple(str(item) for item in value["applies_to"]),
                   source=str(value.get("source") or "operator"))


def _text(value: object, index: int) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConventionRejected("empty_text", "约定文本不能为空", index=index)
    text = " ".join(value.split())
    if len(text) > MAX_TEXT_CHARS:
        raise ConventionRejected("text_too_long", f"约定文本不能超过 {MAX_TEXT_CHARS} 字符", index=index)
    lowered = text.lower()
    for pattern in _AUTHORITY_CLAIMS:
        if re.search(pattern, lowered, flags=re.IGNORECASE):
            raise ConventionRejected("authority_claim",
                                     f"约定不能要求执行命令、调用工具或放宽权限：{text[:80]}", index=index)
    return text


def _scope(value: object, index: int) -> tuple[str, ...]:
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, (list, tuple)) or not value:
        raise ConventionRejected("missing_scope", "约定必须给出适用路径", index=index)
    if len(value) > MAX_SCOPE_ITEMS:
        raise ConventionRejected("scope_too_wide", f"单条约定最多 {MAX_SCOPE_ITEMS} 个适用路径", index=index)
    result = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ConventionRejected("invalid_scope", "适用路径必须是非空字符串", index=index)
        pattern = item.strip().replace("\\", "/")
        if len(pattern) > MAX_SCOPE_CHARS:
            raise ConventionRejected("invalid_scope", "适用路径过长", index=index)
        if (pattern.startswith("/") or pattern.startswith("~") or ".." in Path(pattern).parts
                or (len(pattern) > 1 and pattern[1] == ":")):
            raise ConventionRejected("invalid_scope", f"适用路径必须是仓库内相对路径：{pattern}", index=index)
        result.append(pattern)
    return tuple(dict.fromkeys(result))


def accept_conventions(raw: Iterable[Mapping] | None) -> tuple[ProjectConvention, ...]:
    """校验操作者给出的约定；任何一条不合格都会拒绝整批，避免静默丢弃。"""
    if raw is None:
        return ()
    items = list(raw)
    if len(items) > MAX_CONVENTIONS:
        raise ConventionRejected("too_many", f"最多接受 {MAX_CONVENTIONS} 条约定")
    accepted, seen = [], set()
    for index, item in enumerate(items):
        if not isinstance(item, Mapping):
            raise ConventionRejected("invalid_entry", "每条约定必须是对象", index=index)
        kind = item.get("kind")
        if kind not in CONVENTION_KINDS:
            raise ConventionRejected("invalid_kind", f"约定类型必须是 {'/'.join(CONVENTION_KINDS)}", index=index)
        text = _text(item.get("text"), index)
        scope = _scope(item.get("applies_to"), index)
        digest = hashlib.sha256(json.dumps([kind, text, list(scope)], ensure_ascii=False)
                                .encode("utf-8")).hexdigest()[:12]
        if digest in seen:
            continue
        seen.add(digest)
        # 来源固定为 operator：文本自述"来自 README/AGENTS"不能提高信任等级。
        accepted.append(ProjectConvention(convention_id=digest, kind=kind, text=text,
                                          applies_to=scope, source="operator"))
    return tuple(accepted)


def load_conventions(path: str | Path) -> tuple[ProjectConvention, ...]:
    """从操作者指定的 JSON 文件读取约定；文件内容仍需逐条通过同一套校验。"""
    try:
        raw = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise ConventionRejected("unreadable_file", f"无法读取约定文件：{error}") from None
    if isinstance(raw, Mapping) and isinstance(raw.get("conventions"), list):
        raw = raw["conventions"]
    if not isinstance(raw, list):
        raise ConventionRejected("invalid_file", "约定文件必须是数组或包含 conventions 数组")
    return accept_conventions(raw)


def snapshot(conventions: Sequence[ProjectConvention]) -> dict[str, object]:
    """固定结构记录来源、适用路径与摘要，供冻结清单与提示词共用。"""
    entries = [item.to_dict() for item in conventions]
    return {"version": CONVENTIONS_VERSION, "trust": "operator_selected",
            "affects": "code_style_only", "count": len(entries), "rules": entries,
            "sha256": hashlib.sha256(json.dumps(entries, ensure_ascii=False, sort_keys=True)
                                     .encode("utf-8")).hexdigest()}


def for_paths(conventions: Sequence[ProjectConvention], paths: Sequence[str]) -> list[dict[str, object]]:
    """只挑出适用于本次改动路径的约定；未覆盖任何路径时返回空列表。"""
    from fnmatch import fnmatch

    selected = []
    for item in conventions:
        if any(fnmatch(path, pattern) or fnmatch(Path(path).name, pattern)
               for path in paths for pattern in item.applies_to):
            selected.append(item.to_dict())
    return selected


def prompt_block(conventions: Sequence[ProjectConvention], paths: Sequence[str]) -> dict[str, object]:
    """发给模型的固定结构；明确写明只影响风格，不含任何权限。

    没有可判定的改动路径时保留全部规则，由模型按每条自己的 applies_to 判断是否适用。
    """
    data = snapshot(conventions)
    rules = for_paths(conventions, paths) if paths else [item.to_dict() for item in conventions]
    return {"trust": data["trust"], "affects": data["affects"], "rules": rules,
            "note": "约定只影响代码风格与命名，不改变工具、命令、审批或外部写规则。"}


def verify_snapshot(expected: Mapping | None, actual: Mapping | None) -> None:
    """冻结清单与任务配置的约定必须一致，否则拒绝继续执行。"""
    if expected is None and actual is None:
        return
    if expected is None or actual is None or expected.get("sha256") != actual.get("sha256") \
            or expected.get("count") != actual.get("count"):
        raise Fault("configuration_changed", "项目约定与冻结清单不一致", category="validation")
