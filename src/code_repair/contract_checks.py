"""Trusted contract oracles and bounded mutation analysis. No generated script is evaluated."""
from __future__ import annotations

import random

from code_repair.resilience import digest

PROPERTIES = ("sort_ascending", "unique_stable", "json_roundtrip", "idempotent_int",
              "monotone_int", "reject_negative")


def property_cases(rule, n):
    if rule in ("sort_ascending", "unique_stable"):
        return [[[n, -n, n, 0]], [[0, n, -n]], [[n, n]], [[-n, n]], [[n]]]
    if rule == "json_roundtrip":
        return [[{"items": [n, False, None, "测试"], "count": 0}], [[n, "01", True]], [str(n)], [n]]
    if rule == "monotone_int":
        return [[-n, n], [n, n+1], [-n-1, -n]]
    return [[n], [-n]]


def oracle(rule, args):
    if rule == "sort_ascending":
        return sorted(args[0])
    if rule == "unique_stable":
        return list(dict.fromkeys(args[0]))
    if rule == "json_roundtrip":
        return args[0]
    if rule in ("idempotent_int", "monotone_int"):
        return True
    if rule == "reject_negative":
        return "rejected" if args[0] < 0 else "accepted"
    raise ValueError("未确认的规则")


def sample(plan, rng, index, focus):
    n = rng.randrange(2, 101) if focus == "near" and index < 6 else rng.randrange(10, 1000000)
    if plan.rule in PROPERTIES:
        rows = property_cases(plan.rule, n)
        return rows[index % len(rows)]
    if plan.rule == "less_equal":
        distance = rng.randint(2, n)
        delta = (-distance, 0, distance, -1, 1, -n, -n-1, 2*n, -2*n)[index % 9]
        return [n+delta, n]
    if plan.rule == "integer_range":
        a, b = plan.lower, plan.upper
        return [(a-n, rng.randint(a,b), b+n, a+1, b-1, (a+b)//2)[index % 6]]
    if index == 0 and focus == "near":
        return [[15, 15]]
    price = n*10
    return [([price+5, price+5, 0], [price+4, 4], [price+6], [0, price+9],
               [price+5], [price, 0], [1, 3, price+1], [price+7, 7], [price+8, 2, 1, 5])[index % 9]]


def faults(plan, args):
    """Executed mutants of the reference semantics, not edits to the repository."""
    x = args[0]
    if plan.rule == "less_equal":
        t = args[1]
        return {"strict": x < t, "equal_only": x == t, "near_only": t-1 <= x <= t,
                "reverse": x >= t, "constant": True, "ignore_negative": 0 <= x <= t}
    if plan.rule == "integer_range":
        a, b = plan.lower, plan.upper
        return {"lower_open": a < x <= b, "upper_open": a <= x < b, "omit_lower": x <= b,
                "omit_upper": x >= a, "constant": False}
    if plan.rule in ("order_discount", "item_discount"):
        order = (sum(x)+5)//10
        items = sum((v+5)//10 for v in x)
        return {"wrong_scope": items if plan.rule == "order_discount" else order,
                "truncate": sum(x)//10, "always_up": (sum(x)+9)//10, "constant": 0}
    if plan.rule in ("sort_ascending", "unique_stable"):
        return {"unchanged": x, "sort_set": sorted(set(x)), "reverse": list(reversed(x))}
    if plan.rule == "json_roundtrip":
        return {"stringify": str(x), "drop": None, "cast_bool": bool(x)}
    if plan.rule == "reject_negative":
        return {"never_raise": "accepted", "reject_zero": "rejected" if x <= 0 else "accepted"}
    if plan.rule == "monotone_int":
        a, b = args
        return {"negate": -a <= -b, "absolute": abs(a) <= abs(b)}
    return {"increment": x+2 == x+1, "negate": x == -x}


def mutation_suite(plan, public, batch, seed, excluded):
    """Challenge a suite with independent faulty oracles and add only useful witnesses."""
    from code_repair.verification import expected

    def killed(args):
        wanted = digest(expected(plan, args))
        return {name for name, answer in faults(plan, args).items() if digest(answer) != wanted}

    names = set(faults(plan, public[0]))
    initial = set().union(*(killed(args) for args in public))
    detected = initial.union(*(killed(args) for args in batch))
    rng = random.Random(str(seed) + "/mutations")
    expanded = list(batch)
    seen = set(excluded) | {digest(x) for x in public + batch}
    for i in range(36):
        if detected == names or len(expanded) >= len(batch)+4:
            break
        args = sample(plan, rng, i, "wide")
        if digest(args) in seen:
            continue
        useful = killed(args) - detected
        if useful:
            seen.add(digest(args))
            expanded.append(args)
            detected.update(useful)
    return expanded, {"total": len(names), "killed": len(detected), "before": len(initial),
                      "survivors": sorted(names-detected), "added": len(expanded)-len(batch),
                      "score": len(detected)/len(names)}
