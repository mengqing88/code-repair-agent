"""Task-local patch history. Only observed failures can exclude a candidate."""

from __future__ import annotations

from hashlib import sha256
import re


def fingerprint(patch):
    # Ignore Git index lines, timestamps and hunk captions. Keep paths, offsets,
    # indentation, context and no-newline markers, including significant whitespace.
    lines = []
    in_hunk = False
    for line in patch.replace("\r\n", "\n").split("\n"):
        if line.startswith("diff --git "):
            in_hunk = False
        if line.startswith(("index ", "diff --git ")):
            continue
        if not in_hunk and line.startswith(("--- ", "+++ ")):
            line = line.split("\t", 1)[0]
        if line.startswith("@@ "):
            in_hunk = True
            line = re.sub(r"^(@@ .*? @@).*", r"\1", line)
        lines.append(line)
    return sha256("\n".join(lines).rstrip("\n").encode()).hexdigest()


def blocked(state, patch, key):
    if any(
        r.get("status") == "failed" and r.get("patch_hash") == key
        for r in state.get("verification_history", [])
    ):
        return True
    signature = fingerprint(patch)
    return any(
        r["patch_hash"] == key or r["fingerprint"] == signature
        for r in state.get("failed_candidates", [])
    )


def remember_failure(state, reason):
    row = {
        "patch_hash": state["patch_hash"],
        "fingerprint": fingerprint(state["patch_diff"]),
        "reason": reason,
        "round": state["attempt_count"] + 1,
    }
    previous = [
        r
        for r in state.get("failed_candidates", [])
        if r["patch_hash"] != row["patch_hash"]
    ]
    return [*previous, row]


def retain(state, update):
    """Record the strongest non-refuted version. A snapshot is never approval."""
    patch, key = state.get("patch_diff"), state.get("patch_hash")
    if not patch or not key or sha256(patch.encode()).hexdigest() != key:
        return
    previous = state.get("best_candidate")
    validation = update.get("validation") or {}
    review = update.get("adversarial_review") or {}
    joint = review.get("joint") or {}
    evidence = {(c.get("evidence") or {}).get("kind") for c in review.get("checks", [])}
    reason = None
    if validation.get("patch_hash") != key:
        return
    if (
        validation.get("passed") is False
        and not validation.get("error_info")
        and not validation.get("timed_out")
    ):
        failures = validation.get("failure_errors") or []
        if all(e.get("code") == "tests_failed" for e in failures):
            reason = "fixed_tests"
    elif joint.get("status") == "failed" and joint.get("patch_hash") == key:
        reason = "joint"
    elif not review.get("approved") and evidence & {"executed", "static"}:
        reason = "executed" if "executed" in evidence else "static"
    if reason:
        update["failed_candidates"] = remember_failure(state, reason)
        if previous and previous["patch_hash"] == key:
            update["best_candidate"] = None
        return
    if validation.get("passed") is not True or update.get("status") == "failed":
        return
    qualified = update.get("status") == "reviewable" or (
        review.get("approved") is True
        and joint.get("status") == "passed"
        and joint.get("patch_hash") == key
        and update.get("original_candidate") is not None
    )
    rank = (
        3
        if qualified
        else 2
        if joint.get("modules")
        and all(m.get("status") == "passed" for m in joint["modules"])
        else 1
    )
    if (
        previous
        and previous["patch_hash"] != key
        and (previous["rank"] > rank or (previous["rank"] == rank and not qualified))
    ):
        return
    update["best_candidate"] = {
        "patch_hash": key,
        "patch_diff": patch,
        "rank": rank,
        "round": state["attempt_count"] + 1,
        "level": {1: "fixed", 2: "modules", 3: "verified"}[rank],
    }
