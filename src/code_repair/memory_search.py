"""Rank a bounded, already authorized SQLite snapshot, with no remote model calls."""
from __future__ import annotations

from functools import lru_cache
from hashlib import blake2b
import logging
import math
import os
import re
import unicodedata

from code_repair.diagnostics import redact


def canonical(text):
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


def terms(text):
    text = canonical(text)
    tokens = set(re.findall(r"[a-z0-9_]+", text))
    for group in re.findall(r"[\u3400-\u9fff]+", text):
        tokens.update(group[i:i+2] for i in range(max(1, len(group)-1)))
    for key, aliases in {
        "rounding": ("取整", "舍入", "rounding", "round("),
        "money": ("金额", "折扣", "优惠", "discount", "price"),
        "boundary": ("边界", "端点", "boundary", "上限"),
        "typing": ("类型注解", "类型提示", "type hint", "annotation"),
        "http": ("接口", "http", "联调"),
    }.items():
        if any(name in text for name in aliases):
            tokens.add(key)
    return tokens


def local_vector(text):
    values = [0.0] * 512
    for token in terms(text):
        value = int.from_bytes(blake2b(token.encode(), digest_size=4).digest(), "big")
        values[value % len(values)] += 1 if value & 512 else -1
    return values


@lru_cache(maxsize=1)
def encoder(path):
    from sentence_transformers import SentenceTransformer
    return SentenceTransformer(path, device="cpu", local_files_only=True, trust_remote_code=False)


def mem0_scores(query, rows):
    """Only infer=False. Ephemeral index prevents stale hits after edits, expiry or deletion."""
    os.environ["MEM0_TELEMETRY"] = "false"
    from mem0 import Memory
    from mem0.configs.base import MemoryConfig
    from mem0.memory.storage import SQLiteManager
    from mem0.memory.telemetry import MEM0_TELEMETRY
    from mem0.vector_stores.qdrant import Qdrant
    from qdrant_client import QdrantClient

    if MEM0_TELEMETRY:
        raise RuntimeError("Mem0 telemetry was already enabled before initialization")
    texts = list(dict.fromkeys([query, *(row["content"] for row in rows)]))
    path = os.environ.get("REPAIR_MEMORY_ENCODER")
    vectors = (encoder(path).encode(texts, normalize_embeddings=True).tolist()
               if path else [local_vector(t) for t in texts])
    lookup = dict(zip(texts, vectors))

    class LocalEmbedder:
        def embed(self, text, *args, **kwargs):
            return lookup[text]

    class SnapshotIndex(Memory):
        # Pinned to mem0ai 1.0.10. Its default constructor builds network clients
        # even with infer=False. Inject only the components used by add/search.
        def __init__(self, client):
            self.config = MemoryConfig(history_db_path=":memory:")
            self.api_version = self.config.version
            self.enable_graph = False
            self.llm = self.graph = self.reranker = None
            self.embedding_model = LocalEmbedder()
            self.collection_name = "approved"
            self.vector_store = Qdrant(self.collection_name, len(vectors[0]), client=client)
            self.db = SQLiteManager(":memory:")

    client = QdrantClient(":memory:")
    index = None
    try:
        index = SnapshotIndex(client)
        for row in rows:
            index.add([{"role": "user", "content": row["content"]}], user_id="snapshot",
                      metadata={"source_id": row["id"]}, infer=False)
        hits = index.search(query, user_id="snapshot", limit=len(rows), rerank=False)["results"]
        return {h["metadata"]["source_id"]: max(0, float(h["score"])) for h in hits}
    finally:
        if index is not None:
            index.db.close()
        client.close()


def search_memory(rows, query, *, backend=None, limit=6):
    query = redact(query[:2000], limit=2000)
    rows = [dict(r, content=redact(r["content"], limit=2000)) for r in rows]
    if not rows:
        return [], "empty"
    backend = backend or os.environ.get("REPAIR_MEMORY_BACKEND", "auto")
    semantic = {}
    engine = "lexical"
    if backend in ("auto", "mem0"):
        try:
            semantic = mem0_scores(query, rows)
            engine = "mem0-local" if os.environ.get("REPAIR_MEMORY_ENCODER") else "mem0-hash"
        except Exception as exc:
            if backend == "mem0":
                raise
            if not isinstance(exc, ModuleNotFoundError) or exc.name != "mem0":
                logging.getLogger(__name__).warning("Mem0 fallback (%s)", type(exc).__name__)

    keys = terms(query)
    def rank(row):
        words = terms(row["content"])
        match = len(keys & words) / math.sqrt(max(1, len(keys) * len(words)))
        score = (0.4 * match + 0.6 * semantic.get(row["id"], 0)) if semantic else match
        score += 0.06 * row.get("importance", 3) + 0.05 * bool(row.get("project"))
        return (-score, -row.get("updated_at", 0), row["id"])

    result, remaining, seen = [], 6000, set()
    for row in sorted(rows, key=rank):
        text = canonical(row["content"])
        if text in seen or len(row["content"]) > remaining:
            continue
        result.append(row)
        remaining -= len(row["content"])
        seen.add(text)
        if len(result) == limit:
            break
    return result, engine
