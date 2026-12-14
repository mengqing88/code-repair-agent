"""Shared bounded prompt representation for pricing and rendering retrieved cases."""
import json
from collections.abc import Mapping


def case_excerpt(document):
    """Use the same field limits for ranking and for the repair tool."""
    if isinstance(document, str):
        try:
            document = json.loads(document)
        except json.JSONDecodeError:
            return {}
    if not isinstance(document, Mapping):
        return {}
    result = {key: document.get(key) for key in (
        "original_report", "diagnosis", "patch_diff", "source", "applicable_conditions", "review_reason")}
    for key, maximum in (("original_report", 2000), ("diagnosis", 3000), ("patch_diff", 6000)):
        if isinstance(result[key], str):
            result[key] = result[key][:maximum]
    return result


def project_case_matches(matches):
    """Keep retrieval records intact in state while bounding historical prompt context."""
    if not matches:
        return [], {}
    limits = {"original_report": 300, "diagnosis": 500, "patch_diff": 700, "review_reason": 300}

    def bounded_excerpt(value, limit, *, patch=False):
        text = str(value)
        if len(text) <= limit:
            return text, False
        marker = ("\n...[历史补丁中段已省略；不是完整补丁]...\n" if patch
                  else "\n...[历史文本中段已省略]...\n")
        retained = max(0, limit - len(marker))
        prefix = (retained + 1) // 2
        suffix = retained - prefix
        tail = text[-suffix:] if suffix else ""
        return text[:prefix] + marker + tail, True

    projected = []
    original_bytes = len(json.dumps(matches, ensure_ascii=False, default=str).encode("utf-8"))
    truncated_fields = 0
    omitted_conditions = 0
    for match in matches:
        document = match.get("document") or {}
        excerpt = {}
        for key, limit in limits.items():
            value = str(document.get(key, ""))
            if key == "review_reason" and not document.get(key):
                continue
            value, truncated = bounded_excerpt(value, limit, patch=key == "patch_diff")
            if truncated:
                truncated_fields += 1
            excerpt[key] = value
        raw_conditions = document.get("applicable_conditions") or []
        if not isinstance(raw_conditions, list):
            raw_conditions = []
        if len(raw_conditions) <= 4:
            selected_conditions = raw_conditions
        else:
            selected_conditions = [*raw_conditions[:2], *raw_conditions[-2:]]
        omitted_conditions += len(raw_conditions) - len(selected_conditions)
        conditions = []
        for condition in selected_conditions:
            condition_text, truncated = bounded_excerpt(condition, 120)
            conditions.append(condition_text)
            truncated_fields += int(truncated)
        truncated_fields += len(raw_conditions) - len(selected_conditions)
        source = document.get("source") or {}
        projected.append({
            "case_id": match.get("case_id"),
            "revision": match.get("revision"),
            "score": match.get("score"),
            "retrieval_mode": match.get("retrieval_mode"),
            "outcome": match.get("outcome", "accepted"),
            "decision": match.get("decision"),
            "document": {**excerpt, "applicable_conditions": conditions,
                         "omitted_applicable_conditions": len(raw_conditions) - len(selected_conditions),
                         "source": {key: str(source.get(key))[:160] for key in ("project", "provenance", "review")
                                    if key in source}},
        })
    projected_bytes = len(json.dumps(projected, ensure_ascii=False, default=str).encode("utf-8"))
    return projected, {"case_count": len(projected), "original_bytes": original_bytes,
                       "projected_bytes": projected_bytes, "truncated_fields": truncated_fields,
                       "omitted_conditions": omitted_conditions}
