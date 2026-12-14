"""Bounded source graph. Only relative paths and symbol names leave the index."""
from __future__ import annotations

from collections import defaultdict
from functools import lru_cache
from pathlib import PurePosixPath
import posixpath
import re

from tree_sitter import Language, Parser
import tree_sitter_python
import tree_sitter_javascript
import tree_sitter_typescript


@lru_cache(maxsize=3)
def language(suffix):
    return Language({".py": tree_sitter_python.language, ".ts": tree_sitter_typescript.language_typescript,
                     ".js": tree_sitter_javascript.language}[suffix]())


def symbols(path, text):
    raw = text.encode("utf-8")[:64000]
    lang = ".py" if path.endswith(".py") else ".ts" if path.endswith("ts") else ".js"
    stack = [Parser(language(lang)).parse(raw).root_node]
    names, calls, imports, clients, routes = set(), set(), set(), set(), set()
    for _ in range(12000):
        if not stack:
            break
        node = stack.pop()
        stack.extend(reversed(node.named_children))
        if node.type in ("class_definition", "class_declaration", "function_definition",
                         "function_declaration", "method_definition", "variable_declarator"):
            name = node.child_by_field_name("name")
            if name and name.type in ("identifier", "property_identifier"):
                names.add(name.text.decode(errors="ignore")[:96])
        elif node.type == "assignment":
            left = node.child_by_field_name("left")
            if left and left.type == "identifier" and left.text.isupper():
                names.add(left.text.decode(errors="ignore")[:96])
        elif node.type in ("import_statement", "import_from_statement"):
            source = node.text[:512].decode(errors="ignore")
            if lang == ".py":
                imports.update(re.findall(r"(?:from|^import)\s+([\w.]+)", source))
            else:
                imports.update(re.findall(r"""['"](\.[^'"]+)['"]""", source))
        elif node.type in ("call", "call_expression"):
            fn = node.child_by_field_name("function")
            if not fn:
                continue
            name = fn.text[:128].decode(errors="ignore").split(".")[-1]
            if name.isidentifier():
                calls.add(name)
            if name in ("get", "post", "put", "delete", "route", "fetch", "require"):
                literal = re.search(r"""[(]\s*['"\x60]([^'"\x60?#]+)""", node.text[:256].decode(errors="ignore"))
                if literal:
                    value = literal[1]
                    if name == "require":
                        imports.add(value)
                    elif re.fullmatch(r"/[\w/-]{1,120}", value):
                        (routes if lang == ".py" and name != "fetch" else clients).add(value)
    return names, calls, imports, clients, routes


def rank(files, query, targets=()):
    records, owners, endpoints, modules = {}, defaultdict(list), defaultdict(list), {}
    for path, text in files.items():
        if not path.endswith((".py", ".ts", ".js", ".mjs", ".mts", ".cts", ".cjs")):
            continue
        record = records[path] = symbols(path, text)
        for name in record[0]:
            owners[name].append(path)
        for url in record[4]:
            endpoints[url].append(path)
        modules[posixpath.splitext(path)[0]] = path
    edges = set()
    for path, (_, calls, imports, clients, _) in records.items():
        base = posixpath.dirname(path)
        test = bool(re.search(r"(^|/)test_|\.test\.|_test\.py", path))
        for imp in imports:
            if path.endswith(".py"):
                raw = imp.lstrip(".").replace(".", "/")
                key = posixpath.join(base, "../" * max(0,len(imp)-len(imp.lstrip("."))-1) + raw) if imp.startswith(".") else raw
            else:
                key = posixpath.join(base, posixpath.splitext(imp)[0])
            dest = modules.get(posixpath.normpath(key)) or modules.get(posixpath.join(base, key))
            if dest and path != dest:
                edges.add((path, dest, "test" if test else "import"))
        for name in calls:
            if len(owners[name]) == 1 and owners[name][0] != path:
                edges.add((path, owners[name][0], "test" if test else "call"))
        for client in clients:
            for dest in endpoints[client][:8]:
                if path != dest:
                    edges.add((path, dest, "http"))
    terms = set(re.findall(r"[\w]{2,}", query.lower())) - {"in", "is", "of", "an", "the", "and", "with", "to", "or"}
    terms = set(sorted(terms, key=lambda t: (-len(t), t))[:64])
    scores = {}
    for path, (names, *_) in records.items():
        tokens = {name.lower() for name in names} | {PurePosixPath(path).stem.lower()}
        code = files[path][:32000].lower()
        overlap = sum(1 for t in terms if len(t) >= 4 and t in code)
        specific = sum(1 for symbol in names if symbol.isupper() and symbol.lower() in terms)
        scores[path] = (8 * (path in targets) + 6 * (path in query) + 3 * len(tokens & terms)
                        + min(overlap, 8)*.3 + 2*specific)
    for _ in range(2):
        prev = scores.copy()
        for a, b, _kind in edges:
            scores[a] = max(scores[a], prev[b]*.55)
            scores[b] = max(scores[b], prev[a]*.55)
    order = sorted(records, key=lambda p: (-scores[p], p))
    links = sorted(edges, key=lambda e: (-(scores[e[0]]+scores[e[1]]), e))
    return {"paths": order[:32], "edges": [list(e) for e in links[:64]],
            "indexed": len(records), "edge_count": len(edges)}


def index_workspace(box, state, paths):
    from code_repair.repair_tools import RepairToolError
    plan = state.get("verification") or {}
    targets = [t["path"] for t in plan.get("targets", [])]
    if plan.get("service"):
        targets.append(plan["service"]["path"])
    files = {}
    remaining = 1_500_000
    for path in sorted(paths, key=lambda p: (p not in targets, p)):
        if len(files) >= 160 or remaining <= 0:
            break
        try:
            body = box.read_code_prefix(path, max_bytes=min(32000, remaining), max_lines=300)["content"]
        except (ValueError, OSError, RepairToolError):
            continue
        files[path] = body
        remaining -= len(body.encode())
    return rank(files, state["original_report"], targets)


RULE_HINTS = {
    "sort_ascending": r"升序|ascending|sorted\(",
    "unique_stable": r"保序去重|稳定去重|stable[_ ]unique|dict\.fromkeys",
    "json_roundtrip": r"json.{0,20}(?:往返|round.?trip)|loads\(.*dumps\(",
    "idempotent_int": r"幂等|idempotent",
    "monotone_int": r"单调不减|non.?decreasing|monotone",
    "reject_negative": r"负数.{0,12}(?:报错|拒绝|异常)|reject.negative",
    "less_equal": r"不超过|less.equal|at most",
    "integer_range": r"闭区间|inclusive range",
    "order_discount": r"整单.{0,8}(?:折扣|取整|优惠)",
    "item_discount": r"逐件.{0,8}(?:折扣|取整|优惠)",
}


def suggest(files):
    matches = defaultdict(list)
    for path, text in files.items():
        for rule, pattern in RULE_HINTS.items():
            match = re.search(pattern, text[:32000], re.I)
            if match:
                matches[rule].append({"path": path, "line": text[:match.start()].count("\n")+1})
    return {"confirmation_required": True, "multiple": len(matches)>1,
            "suggestions": [{"rule": k, "evidence": v[:5]} for k,v in sorted(matches.items())]}
