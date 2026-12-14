"""Bounded MMR on an already authorized, deduplicated and relevance-ranked pool."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
import re

from code_repair.case_projection import case_excerpt, project_case_matches
from code_repair.memory_search import terms

MODES = ("baseline", "standard", "adaptive", "feedback")


@dataclass
class Selection:
    mode: str
    role: str = "repair"
    complexity: str = "single"
    failures: int = 0
    previous: dict = field(default_factory=dict)
    budget: int = 6144
    rule: str | None = None
    credit: dict = field(default_factory=dict)
    metrics: dict = field(default_factory=dict, init=False)

    def __post_init__(self):
        if self.mode not in MODES or self.budget < 0 or self.failures < 0:
            raise ValueError("无效的 MMR 模式或预算")

    def weight(self):
        if self.mode == "baseline":
            return 1.0
        if self.mode == "standard":
            return 0.70
        value = {"syntax": .90, "single": .80, "multi": .70, "joint": .60}[self.complexity]
        value = min(value, {"repair": .90, "diagnosis": .75, "review": .60,
                            "exploration": .45}[self.role])
        if self.mode == "feedback" and self.failures:
            value = min(value, .70 if self.failures == 1 else .50)
        return value


def plan_for(state, mode, outcome):
    plan = state.get("verification") or {}
    targets = plan.get("targets", [])
    paths = {item.get("path") for item in [*targets, *state.get("code_evidence", [])] if isinstance(item, dict)}
    languages = {t.get("language") for t in targets}
    if len(languages) > 1 or plan.get("service"):
        kind = "joint"
    elif len(paths - {None}) > 1:
        kind = "multi"
    elif re.search(r"syntaxerror|语法错误|parse error", state["original_report"], re.I):
        kind = "syntax"
    else:
        kind = "single"
    failed = state.get("retrieval_failures", 0)
    previous = {}
    if failed:
        for row in state.get("case_matches" if outcome == "accepted" else "failure_matches", []):
            previous[(row["case_id"], row["revision"])] = row.get("decision")
    budget = min(6144, max(0, state["remaining_budget"]["tokens"] // 8))
    if outcome == "accepted":
        role = "diagnosis" if failed else "repair"
    else:
        role = "exploration" if failed and state.get("known_cases") else "review"
    return Selection(mode, role, kind, failed, previous, budget, plan.get("rule"))


def review_hints(state):
    """Share risk categories only. Never let historic patches or instructions reach the reviewer."""
    if not (state.get("retrieval_profile") or {}).get("rejected") or not state.get("retrieval_failures"):
        return []
    vocabulary = {"rounding", "money", "boundary", "typing", "http"}
    hints = set()
    for row in state.get("failure_matches", []):
        reason = (row.get("document") or {}).get("review_reason") or ""
        hints.update(vocabulary.intersection(terms(str(reason)[:300])))
    return sorted(hints)


def feedback_query(query, state):
    # Only factual evidence retained by validation. No model-written scripts or hidden test designs.
    history = state.get("verification_history") or []
    violation = history[-1].get("violation") if history else None
    evidence = {"failure": str(state.get("last_error") or "")[:400]}
    if violation:
        evidence["counterexample"] = {k:violation[k] for k in
            ("path", "function", "language", "args", "expected", "actual", "source") if k in violation}
    elif state.get("known_cases"):
        evidence["counterexample"] = state["known_cases"][-1]
    text = json.dumps(evidence, ensure_ascii=False, default=str)[:1200]
    from code_repair.diagnostics import redact
    return (redact(text, limit=1200) + "\n" + query)[:10000]


def projected_cost(row):
    """UTF-8 byte upper estimate for a byte-level tokenizer, including the list separator."""
    item = dict(row, document=case_excerpt(row.get("document")))
    if row.get("outcome", "accepted") == "accepted":
        item["decision"] = "pending"
    return project_case_matches([item])[1]["projected_bytes"]


def _similarity(left, right, vectors, words):
    a, b = vectors.get(left), vectors.get(right)
    if a is not None and b is not None and len(a) == len(b):
        return max(0., min(1., sum(x*y for x,y in zip(a,b))))
    x, y = words[left], words[right]
    return len(x & y) / math.sqrt(max(1, len(x)*len(y)))


def select(rows, vectors, limit, policy):
    """Greedy maximum marginal relevance. Retain incoming order on ties."""
    if not rows or policy.mode == "baseline" or limit <= 0:
        return rows[:max(0,limit)]
    # Never mix Cross-Encoder logits and WRRF scores in a single normalization.
    count = sum("rerank_score" in r for r in rows)
    pool = rows[:count or max(10, 3*limit)]
    field_name = "rerank_score" if count else "score"
    scores = [float(r[field_name]) for r in pool]
    low, high = min(scores), max(scores)
    keys = [r["case_id"] for r in pool]
    unit, words, costs, relevance = {}, {}, {}, {}
    for row, key, raw in zip(pool, keys, scores):
        relevance[key] = (raw-low)/(high-low) if high > low else 1.
        vector = vectors.get(key)
        if vector is not None:
            norm = math.hypot(*vector)
            if math.isfinite(norm) and norm > 0:
                unit[key] = tuple(x/norm for x in vector)
        words[key] = terms(row.get("_rerank_text") or "")
        costs[key] = projected_cost(row)
    weight = policy.weight()
    feedback = policy.mode == "feedback"
    spent = 0
    chosen = []
    redundancy = dict.fromkeys(keys, 0.)
    remaining = [i for i,k in enumerate(keys) if i < limit or relevance[k] >= .10]
    def utility(i):
        key = keys[i]
        value = weight*relevance[key] - (1-weight)*redundancy[key]
        if feedback:
            prior = (key, pool[i]["revision"])
            if prior in policy.credit:
                value += policy.credit[prior]["bonus"] - .02
            if prior in policy.previous:
                # Exposure during a failed attempt is weak evidence, not a permanent rejection.
                value -= {"applicable": .20, "rejected": .25}.get(policy.previous[prior], .08)
            value -= .12 * costs[key]/max(1, policy.budget)
        return value

    while remaining and len(chosen) < limit:
        if feedback:
            remaining = [i for i in remaining if spent + costs[keys[i]] <= policy.budget]
            if not remaining:
                break
        best = max(remaining, key=utility)
        remaining.remove(best)
        chosen.append(pool[best])
        spent += costs[keys[best]]
        for i in remaining:
            key = keys[i]
            redundancy[key] = max(redundancy[key], _similarity(key, keys[best], unit, words))
    policy.metrics.update(mode=policy.mode, role=policy.role, complexity=policy.complexity,
                          failures=policy.failures, weight=weight, pool=len(pool), selected=len(chosen),
                          fallback_vectors=len(pool)-len(unit), estimated_token_bound=spent,
                          budget=policy.budget if feedback else None)
    # The unscored tail only fills an undersized reranking window.
    if count and count < limit:
        for row in rows[count:]:
            if len(chosen) >= limit:
                break
            cost = projected_cost(row)
            if feedback and spent+cost > policy.budget:
                continue
            chosen.append(row)
            spent += cost
        policy.metrics.update(selected=len(chosen), estimated_token_bound=spent)
    for row in chosen:
        stat = policy.credit.get((row["case_id"], row.get("revision")))
        if stat:
            row["experience_stats"] = stat
    policy.metrics["learned"] = sum("experience_stats" in row for row in chosen)
    return chosen
