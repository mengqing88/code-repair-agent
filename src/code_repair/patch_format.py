"""Canonicalize explicit unified-diff counts without inferring any source edits."""
import re


_HUNK = re.compile(r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@([^\r\n]*)(\r?\n)?$")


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
