"""Canonicalize explicit unified-diff counts without inferring any source edits."""
from difflib import unified_diff
import re


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@([^\r\n]*)(\r?\n)?$")


def replacement_diff(path: str, source: str, old: str, new: str) -> str:
    """Compile one exact whole-line replacement against unmodified source."""
    if any(char in path for char in '\t\r\n\0"') or any(char in old + new for char in '\r\0'):
        raise ValueError("请提供普通仓库相对路径与 LF 分隔的完整代码行")
    before = source.split("\n")
    old_lines = old.split("\n")
    new_lines = new.split("\n")
    last_start = len(before) - len(old_lines) - int(source.endswith("\n"))
    matches = [i for i in range(last_start + 1) if before[i:i + len(old_lines)] == old_lines]
    if len(matches) != 1:
        raise ValueError(f"{path} 的原始代码须在基线恰好匹配一次，请核对缩进或加入相邻源码行")
    start = matches[0]
    updated = "\n".join([*before[:start], *new_lines, *before[start + len(old_lines):]])
    if updated == source:
        raise ValueError("替换没有改变源码")
    diff = unified_diff(source.splitlines(keepends=True), updated.splitlines(keepends=True),
                        fromfile=f"a/{path}", tofile=f"b/{path}", fromfiledate=" ", tofiledate=" ")
    return "".join(line if line.endswith("\n") else line + "\n\\ No newline at end of file\n" for line in diff)


def only_identical_hunks(patch: str) -> bool:
    """Recognize textual hunks whose removed and added lines are identical."""
    if re.search(r"(?m)^(?:old mode |new mode |rename |copy |new file mode |deleted file mode |GIT binary patch|\\ No newline)", patch):
        return False
    sections = re.split(r"(?m)^(?=diff --git |--- [^\n]*\n\+\+\+ )", patch)
    hunks = []
    for section in sections:
        for hunk in re.split(r"(?m)^@@ [^\n]*\n", section)[1:]:
            lines = hunk.splitlines()
            if any(not line.startswith((" ", "-", "+")) for line in lines):
                return False
            hunks.append(([line[1:] for line in lines if line.startswith((" ", "-"))],
                          [line[1:] for line in lines if line.startswith((" ", "+"))]))
    return bool(hunks) and all(removed == added for removed, added in hunks)


def terminate_diff(patch: str) -> str:
    """Terminate only a complete final unified hunk. Never infer a missing source line."""
    if not patch or patch.endswith(("\n", "\r")) or "\0" in patch:
        return patch
    lines = patch.split("\n")
    if not any(line.startswith("--- ") and lines[i + 1].startswith("+++ ")
               for i, line in enumerate(lines[:-1])):
        return patch
    for i in range(len(lines) - 1, -1, -1):
        header = _HUNK.fullmatch(lines[i])
        if header is None:
            continue
        body = lines[i + 1:]
        if not body or not all(s.startswith((" ", "+", "-")) or
                               s == "\\ No newline at end of file" for s in body):
            return patch
        counts = tuple(sum(s[0] in chars for s in body) for chars in (" -", " +"))
        if counts == (int(header[2] or 1), int(header[4] or 1)):
            return patch + "\n"
        break
    return patch


def recount_hunks(patch):
    """Return the original on ambiguous body syntax; Git still validates the candidate."""
    lines = patch.splitlines(keepends=True)
    result, changed, index = [], 0, 0
    while index < len(lines):
        header = _HUNK.fullmatch(lines[index])
        if not header:
            result.append(lines[index])
            index += 1
            continue
        end, old_count, new_count = index + 1, 0, 0
        while end < len(lines):
            line = lines[end]
            if (_HUNK.fullmatch(line) or line.startswith("diff --git ")
                    or (line.startswith("--- ") and end + 1 < len(lines) and lines[end + 1].startswith("+++ "))):
                break
            if line.rstrip("\r\n") == "\\ No newline at end of file":
                if end == index + 1:
                    return patch, 0
            elif line.startswith(" "):
                old_count += 1
                new_count += 1
            elif line.startswith("-"):
                old_count += 1
            elif line.startswith("+"):
                new_count += 1
            else:
                return patch, 0
            end += 1
        if old_count == new_count == 0:
            return patch, 0
        declared_old = int(header[2]) if header[2] is not None else 1
        declared_new = int(header[4]) if header[4] is not None else 1
        if (old_count, new_count) == (declared_old, declared_new):
            result.append(lines[index])
        else:
            result.append(f"@@ -{header[1]},{old_count} +{header[3]},{new_count} @@{header[5]}{header[6] or ''}")
            changed += 1
        result.extend(lines[index + 1:end])
        index = end
    return "".join(result), changed
