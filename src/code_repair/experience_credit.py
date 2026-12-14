"""Revision-specific association, never an assertion that an example caused a fix."""
from __future__ import annotations

import json
import math
from collections import defaultdict


def observe(state, verified):
    return {"patch": state.get("patch_hash"), "passed": bool(verified),
            "items": [{"key": r["case_id"], "revision": r["revision"], "decision": r.get("decision")}
                      for r in state.get("case_matches", [])[:5] if "case_id" in r and "revision" in r]}


def credit_document(state):
    rounds = state.get("feedback_history") or []
    if not rounds:
        return {}
    return {"experience_feedback": {"rule": (state.get("verification") or {}).get("rule"),
                                    "rounds": rounds[-8:]}}


def aggregate(documents, rule):
    stats = defaultdict(lambda: dict(seen=0, used=0, wins=0, conflicts=0, positive=0., negative=0.))
    for age, doc in enumerate(documents):
        record = doc.get("experience_feedback")
        if not isinstance(record, dict) or record.get("rule") != rule:
            continue
        weight = .5 ** (age/64)
        for rnd in record["rounds"]:
            for item in rnd["items"]:
                stat = stats[(item["key"], item["revision"])]
                stat["seen"] += 1
                stat["conflicts"] += item["decision"] == "rejected"
                if item["decision"] != "applicable":
                    continue
                stat["used"] += 1
                won = bool(rnd["passed"] and doc.get("review_decision") == "accepted")
                stat["wins"] += won
                stat["positive" if won else "negative"] += weight
    for row in stats.values():
        good, bad = row.pop("positive"), row.pop("negative")
        row["posterior"] = round((1+good)/(2+good+bad), 5)
        row["bonus"] = round(.20*(row["posterior"]-.5) + .02/math.sqrt(1+row["used"])
                             - .05*row["conflicts"]/(2+row["seen"]), 5)
    return dict(stats)


def load_feedback(db, failure_table, matches, rule):
    docs = []
    # Only authorized rows enter the posterior. Recency is measured in frozen task order.
    query = ("SELECT document,updated_at FROM repair_cases UNION ALL "
             f"SELECT document,updated_at FROM {failure_table} ORDER BY updated_at DESC, document LIMIT 256")
    for row in db.execute(query):
        try:
            document = json.loads(row[0])
            if isinstance(document, dict) and document.get("experience_feedback") and matches(document):
                docs.append(document)
        except (TypeError, ValueError):
            continue
    return aggregate(docs, rule)
