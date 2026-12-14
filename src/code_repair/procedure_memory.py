"""Induce non-executable checklists from reviewed tasks. Never execute archived code."""
import hashlib
import json
import re
import time

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field
from typing import Annotated, Literal

from code_repair.execution_replay import replay
from code_repair.resilience import digest


class LearnInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tasks: list[Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]] = Field(min_length=3, max_length=8)


class Decision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    action: Literal["approve", "reject", "retire"]
    evidence: str = Field(pattern=r"^[a-f0-9]{64}$")


CHECKS = {
    "operator": "定位同一表达式中变动的算术运算符，使用不相等且非零的操作数构造回归用例。",
    "inclusive": "遇到比较符变更，优先核对相等时的结果，再对照两侧输入。",
    "http": "模块验证通过后，单独比对 HTTP 入参、序列化与返回值。",
    "multi": "对各语言入口使用相同边界输入，逐项比较结果。",
    "typed": "将 TypeScript 编译和运行结果分开检查。",
    "retry": "再次改动前先建立最小复现，复核上一轮失败条件。",
    "counterexample": "保留已发现的反例，先复测再扩展到相邻输入。",
    "integer_range": "用上下界及其两侧的整数检查区间。",
    "less_equal": "检查等值、差一以及量纲转换是否丢失精度。",
    "order_discount": "检查整单汇总后取整，覆盖跨批次与临界值。",
    "item_discount": "检查逐项取整后求和，覆盖重复项、零值与空输入。",
}


def signals(state):
    plan = state.get("verification") or {}
    keys = {plan.get("rule")}
    lines = state.get("patch_diff", "").splitlines()
    for index, line in enumerate(lines[:-1]):
        if not line.startswith("-") or not lines[index+1].startswith("+") or line.startswith("---"):
            continue
        old, new = line[1:].strip(), lines[index+1][1:].strip()
        for pattern, feature in ((r"\s[+*/%-]\s", "operator"), (r"[<>]=?", "inclusive")):
            if old != new and re.search(pattern, old) and re.sub(pattern, "#", old) == re.sub(pattern, "#", new):
                keys.add(feature)
    if plan.get("service"):
        keys.add("http")
    if len({t["language"] for t in plan.get("targets", [])}) > 1:
        keys.add("multi")
    if plan.get("compile_typescript"):
        keys.add("typed")
    if state.get("known_cases"):
        keys.add("counterexample")
    if state.get("attempt_count", 0) > 1:
        keys.add("retry")
    return keys.intersection(CHECKS)


def contract_scope(plan):
    if not plan:
        return ""
    return digest(dict(rule=plan["rule"],
                       bounds=[plan.get("lower"), plan.get("upper")] if plan["rule"]=="integer_range" else [],
                       languages=sorted({t["language"] for t in plan.get("targets", [])}),
                       compile=bool(plan.get("compile_typescript")), http=bool(plan.get("service"))))


def verified_example(task, directory):
    s = task["state"]
    review = task.get("review") or {}
    validation = s.get("validation") or {}
    patch = hashlib.sha256((s.get("patch_diff") or "").encode()).hexdigest()
    if not (task["execution"] == "idle" and s["status"] == "succeeded" and s.get("patch_diff")
            and review.get("decision") == "accepted" and s.get("review_decision") == "accepted"
            and validation.get("passed") is True
            and s.get("patch_hash") == validation.get("patch_hash") == review.get("patch_hash") == patch):
        raise HTTPException(409, "只能归纳已通过验证并经本人接受的补丁")
    record = replay(task, directory, persist=False)
    if not (record["status"] == "replayed" and record["deterministic_node_replay"]
            and record["recording_coverage_complete"]):
        raise HTTPException(409, "原任务节点回放证据不足或产生差异")
    if (s.get("verification") or {}).get("rule") == "ask_discount":
        raise HTTPException(409, "需要固定的取整契约才能归纳策略")
    return dict(id=s["task_id"], patch=patch, manifest=record["manifest_hash"],
                scope=contract_scope(s.get("verification")),
                trace=record["evidence"]["trace_sha256"], project=task["config"].get("memory_project", ""),
                language=task["config"]["language"], rule=(s.get("verification") or {}).get("rule", ""),
                features=sorted(signals(s)), created=task["created_at"])


def induce(examples):
    ordered = sorted(examples, key=lambda e: (e["created"], e["id"]))
    if (len(ordered) < 3 or len({e["patch"] for e in ordered}) != len(ordered)
            or len({(e["project"], e["language"], e["rule"], e.get("scope", "")) for e in ordered}) != 1):
        raise HTTPException(409, "需要至少三个同项目、同语言和同契约的不同补丁")
    train, holdout = ordered[:-1], ordered[-1]
    common = set.intersection(*(set(e["features"]) for e in train))
    if not common:
        raise HTTPException(409, "历史中没有共同的可归纳检查项")
    matched = common.intersection(holdout["features"])
    return dict(project=holdout["project"], language=holdout["language"], rule=holdout["rule"],
                content=" ".join(CHECKS[key] for key in sorted(common)),
                tasks=[e["id"] for e in ordered], evidence=digest(ordered), scope=holdout.get("scope", ""),
                holdout=holdout["id"], matched=len(matched), checks=len(common),
                replay_passed=matched == common)


class Strategies:
    def __init__(self, memory, store, user):
        self.memory, self.store, self.user = memory, store, user

    @staticmethod
    def init(db):
        db.execute("""CREATE TABLE IF NOT EXISTS strategies (
            version INTEGER PRIMARY KEY AUTOINCREMENT, evidence TEXT UNIQUE,
            body TEXT NOT NULL, status TEXT NOT NULL, created REAL NOT NULL)""")

    def outcomes(self):
        with self.store.connect() as db:
            rows = db.execute("""SELECT json_extract(n.value,'$.id'),
                sum(json_extract(t.payload,'$.state.status')='succeeded'
                    AND json_extract(t.payload,'$.review.decision')='accepted'), count(*)
                FROM tasks t JOIN task_owners o ON o.task_id=t.id
                JOIN json_each(t.payload,'$.config.user_memory_snapshot') n
                WHERE o.user_id=? AND json_extract(n.value,'$.kind')='strategy'
                AND json_extract(t.payload,'$.review.decision') IN ('accepted','rejected')
                AND json_extract(t.payload,'$.execution')='idle'
                GROUP BY 1""", (self.user,)).fetchall()
        return {key: (wins or 0, count) for key, wins, count in rows}

    def list(self, active=False):
        with self.memory.connect() as db:
            self.init(db)
            rows = db.execute("SELECT * FROM strategies " + ("WHERE status='approved' " if active else "")
                              + "ORDER BY version DESC").fetchall()
        stats = self.outcomes() if rows else {}
        results = []
        for row in rows:
            key = f"strategy-{row['version']}"
            wins, count = stats.get(key, (0, 0))
            results.append(dict(json.loads(row["body"]), id=key, version=row["version"],
                                status=row["status"], wins=wins, uses=count,
                                score=(wins + 1) / (count + 2)))
        return results

    def derive(self, ids):
        if len(set(ids)) != len(ids):
            raise HTTPException(422, "请提供不同任务")
        examples = []
        for key in ids:
            task = self.store.get_owned(key, self.user)
            examples.append(verified_example(task, self.store.root / "tasks" / key))
        return induce(examples)

    def learn(self, ids):
        data = self.derive(ids)
        with self.memory.connect() as db:
            self.init(db)
            db.execute("INSERT OR IGNORE INTO strategies(evidence,body,status,created) VALUES(?,?,?,?)",
                       (data["evidence"], json.dumps(data), "pending" if data["replay_passed"] else "failed", time.time()))

    def decide(self, version, decision):
        current = next((s for s in self.list() if s["version"] == version), None)
        if not current:
            raise HTTPException(404, "策略不存在")
        if current["evidence"] != decision.evidence:
            raise HTTPException(409, "证据版本不一致")
        if decision.action == "approve":
            if not current["replay_passed"] or self.derive(current["tasks"])["evidence"] != decision.evidence:
                raise HTTPException(409, "证据已变动或留出检查未通过")
        old = "approved" if decision.action == "retire" else "pending"
        new = {"approve": "approved", "reject": "rejected", "retire": "retired"}[decision.action]
        with self.memory.connect() as db:
            if not db.execute("UPDATE strategies SET status=? WHERE version=? AND status=? AND evidence=?",
                              (new, version, old, decision.evidence)).rowcount:
                raise HTTPException(409, "策略状态已变化")

    def snapshot(self, project, query, language, plan):
        notes, engine = self.memory.search_memory(query, project)
        for note in notes:
            note["retrieval"] = engine
        scope = contract_scope(plan)
        matching = [s for s in self.list(active=True) if s["project"] == project and s["scope"] == scope
                    and s["language"] == language and s["rule"] == (plan or {}).get("rule", "")]
        included = set()
        for s in sorted(matching, key=lambda x: (-x["score"], -x["version"])):
            if s["content"] in included:
                continue
            included.add(s["content"])
            notes.append(dict(kind="strategy", id=s["id"], content=s["content"], evidence=s["evidence"],
                              score=s["score"], version=s["version"]))
            if len(included) == 2:
                break
        return notes
