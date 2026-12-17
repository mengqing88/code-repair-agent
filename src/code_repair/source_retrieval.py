"""Bounded, request-local source index. No workspace content in global caches."""
from collections import Counter
import math
import os
import re

from code_repair.resilience import Fault, current, trace
from code_repair.runtime_config import setting, load_settings


def _terms(text):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text).lower()
    for part in re.findall(r"[a-z][a-z0-9]+|[\u4e00-\u9fff]+", text):
        if part.isascii():
            if part not in {"return", "def", "const", "function", "import", "the", "and", "from"}:
                yield part
        else:
            yield from (part[i:i+2] for i in range(len(part)-1))


def _unit(seq):
    norm = math.hypot(*seq)
    if not norm or not math.isfinite(norm):
        raise ValueError("invalid source vector")
    return [v / norm for v in seq]


def _dense(query, rows):
    # Sending source to a separate embedding service requires explicit configuration.
    ctx = current()
    if not ctx or ctx.remaining() < 30 or not query.strip():
        return None
    if (setting("REPAIR_SOURCE_EMBEDDINGS", load_settings()) or "").lower() != "true":
        return None
    if ctx.max_tokens is not None and ctx.max_tokens - ctx.tokens - ctx.held("held_tokens") < 32768:
        return None
    from code_repair.llm_client import embed_texts
    texts = [query[:600], *[r["path"][:160] + "\n" + r["text"][:600] for r in rows]]
    # Leave room for the patch and verification even with the UTF-8 estimator.
    if ctx.max_tokens is not None:
        available = ctx.max_tokens - ctx.tokens - ctx.held("held_tokens") - 16384
        if sum(len(t.encode()) for t in texts) * 1.2 + 1024 > available:
            return None
    try:
        vectors = embed_texts(texts, batch_size=32)
        if len(vectors) != len(rows)+1 or len({len(v) for v in vectors}) != 1:
            raise ValueError("source vector shape")
        return [_unit(v) for v in vectors]
    except Fault as exc:
        if exc.category != "protocol" or exc.outcome_unknown:
            raise
    except ValueError:
        pass
    trace("source.retrieval", "fallback", decision="invalid_embedding")
    return None


def select_chunks(chunks, query, *, limit=6, priorities=(), mandatory=(), semantic=False):
    """Sparse TF-IDF, optional dense reranking and greedy MMR over the shortlist."""
    if not chunks:
        return []
    # Identical code in different mandatory modules may still require separate edits.
    unique = {}
    docs, df, rows = [], Counter(), []
    for row in chunks:
        key = (row["path"] if row["path"] in mandatory else "", row["source_sha256"])
        if not row["text"].strip():
            continue
        if key not in unique or row["score"] > unique[key]["score"]:
            unique[key] = row
    for row in unique.values():
        rows.append(row)
        counts = Counter(_terms(row["path"] + "\n" + row["text"]))
        docs.append(counts)
        df.update(counts.keys())
    if not rows:
        return []
    def vector(counts):
        weights = {w: (1 + math.log(n)) * (1 + math.log((len(rows)+1)/(1+df[w])))
                   for w,n in counts.items() if w in df}
        norm = math.sqrt(sum(x*x for x in weights.values())) or 1
        return {k: v/norm for k,v in weights.items()}

    def cosine(a, b):
        if len(a) > len(b):
            a,b = b,a
        return sum(v*b.get(k, 0) for k,v in a.items())

    q = vector(Counter(_terms(query[:6000])))
    vectors = [vector(counts) for counts in docs]
    prior = {p: 0.08/(i+1) for i,p in enumerate(priorities)}
    relevance = [cosine(q, v) + prior.get(r["path"], 0) + 0.05 * min(3, r["score"])
                 for v,r in zip(vectors,rows)]
    order = sorted(range(len(rows)), key=lambda i: -relevance[i])
    leads = {}
    for i in order:
        if rows[i]["path"] in mandatory:
            leads.setdefault(rows[i]["path"], i)
    pool = list(dict.fromkeys([*leads.values(), *order]))[:24]
    dense = _dense(query, [rows[i] for i in pool]) if semantic else None
    if dense:
        def dot(a, b):
            return sum(x*y for x,y in zip(a,b))
        embedded = dict(zip(pool, dense[1:]))
        for i in pool:
            relevance[i] = 0.55*relevance[i] + 0.45*dot(dense[0], embedded[i])

    def similarity(i,j):
        sparse = cosine(vectors[i], vectors[j])
        return max(sparse, dot(embedded[i],embedded[j])) if dense else sparse

    chosen = []
    redundancy = dict.fromkeys(pool, 0.0)
    while pool and len(chosen) < limit:
        index = max(pool, key=lambda i: (i in leads.values(), 0.75*relevance[i] - 0.25*redundancy[i]))
        if (semantic and chosen and index not in leads.values()
                and 0.75*relevance[index] <= 0.25*redundancy[index]):
            break
        chosen.append(index)
        pool.remove(index)
        for i in pool:
            redundancy[i] = max(redundancy[i], similarity(i,index))
    trace("source.retrieval", "selected", details={"chunks":len(chunks), "unique":len(rows),
          "selected":len(chosen), "dense":bool(dense), "lambda":0.75})
    return [rows[i] for i in chosen]


def repository_context(box, state):
    from code_repair.language_support import is_code_path
    from code_repair.repository_graph import index_workspace
    from code_repair.source_context import SOURCE_SUMMARY_THRESHOLD_CHARS
    paths = []
    size = 0
    root = box.workspace_root
    from pathlib import Path
    from code_repair.input_protection import protected_file
    for base, dirs, names in os.walk(root):
        parent = Path(base)
        dirs[:] = sorted(d for d in dirs if not d.startswith(".")
                         and d not in {"work", "node_modules", "__pycache__", "venv"}
                         and not (parent / d).is_symlink() and not protected_file(parent / d, root))
        for name in sorted(names):
            path = parent / name
            if (name.startswith(".") or not is_code_path(path) or path.is_symlink()
                    or not path.is_file() or protected_file(path, root)):
                continue
            paths.append(path.relative_to(root).as_posix())
            size += path.stat().st_size
    if size <= SOURCE_SUMMARY_THRESHOLD_CHARS:
        return None, []
    graph = index_workspace(box, state, paths)
    return graph, workspace_evidence(box, paths, graph, state)


def workspace_evidence(box, paths, graph, state):
    """Read via the same protected workspace tools used by the repair agent."""
    from code_repair.repair_tools import RepairToolError
    from code_repair.source_context import _source_chunks, should_compress_source
    query = state["original_report"][:4000]
    reproduction = state.get("reproduction") or {}
    query += "\n" + str(reproduction.get("revised_report") or "")[:1000]
    plan = state.get("verification") or {}
    targets = [row["path"] for row in plan.get("targets", [])]
    if plan.get("service"):
        targets.append(plan["service"]["path"])
    ordered = list(dict.fromkeys([*targets, *graph["paths"], *paths]))
    sources = []
    remaining = 1_500_000
    terms = set(_terms(query))
    dense_enabled = (setting("REPAIR_SOURCE_EMBEDDINGS", load_settings()) or "").lower() == "true"
    allowed = set(paths)
    for path in ordered[:160]:
        if path not in allowed:
            continue
        if remaining < 1024:
            break
        try:
            try:
                data = box.read_code(path, max_bytes=min(256000, remaining))
            except RepairToolError:
                data = box.read_code_prefix(path, max_bytes=min(4000, remaining), max_lines=60)
            size = len(data["content"].encode())
            if (not dense_enabled and path not in targets and size > 100000
                    and not terms.intersection(_terms(data["content"]))):
                data = box.read_code_prefix(path, max_bytes=4000, max_lines=60)
        except (RepairToolError, ValueError, OSError):
            continue
        remaining -= size
        sources.append(data)
    if not should_compress_source(sources):
        return []
    chunks = [c for c in _source_chunks(sources, query) if not c["excerpt_truncated"]]
    selected = select_chunks(chunks, query, priorities=graph["paths"], mandatory=targets, semantic=True)
    # Never substitute a cut line for an exact editable source range.
    evidence = []
    remaining_chars = 16000
    for row in selected:
        if len(row["text"]) > remaining_chars:
            continue
        evidence.append(dict(path=row["path"], start_line=row["start_line"], end_line=row["end_line"],
                             quote=row["text"], reason="按报告和依赖图检索，修改前核对完整函数及调用方"))
        remaining_chars -= len(row["text"])
    return evidence
