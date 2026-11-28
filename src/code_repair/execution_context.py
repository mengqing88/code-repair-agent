"""Bound model-facing log views while preserving complete execution evidence."""
import hashlib


def model_execution_view(execution, max_chars=2000):
    result = dict(execution or {})
    metadata = {}
    marker = "\n[日志中段已省略；完整日志保存在原执行记录]\n"
    for stream in ("stdout", "stderr"):
        text = result.get(stream)
        if not isinstance(text, str) or len(text) <= max_chars:
            continue
        available = max(0, max_chars - len(marker))
        head = (available + 1) // 2
        tail = available - head
        result[stream] = text[:head] + marker + (text[-tail:] if tail else "")
        metadata[stream] = {"truncated": True, "original_chars": len(text),
                            "sha256": hashlib.sha256(text.encode("utf-8")).hexdigest()}
    if metadata:
        result["log_view"] = metadata
    return result
