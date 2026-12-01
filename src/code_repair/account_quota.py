"""账号级活跃任务与排队配额：入队前原子判断，占位数来自持久化任务。

占位不靠内存计数：直接统计该账号处于非终态的任务数，因此进程重启后仍可核对，
任务进入终态后自动释放。终态集合与 task_lifecycle 的 EDGES 空集合一致。
"""
from __future__ import annotations

import os
from dataclasses import dataclass

from code_repair.task_lifecycle import ACTIVE

# 终态：不再占用配额。reviewable 与 needs_input 仍占用（尚未终态）。
TERMINAL_STATUSES = frozenset({"succeeded", "cancelled", "failed", "budget_exceeded", "timed_out"})

QUOTA_OK = "quota_ok"
ACTIVE_QUOTA_EXCEEDED = "account_active_quota_exceeded"
QUEUED_QUOTA_EXCEEDED = "account_queued_quota_exceeded"

DEFAULT_ACTIVE_LIMIT = 3
DEFAULT_QUEUED_LIMIT = 8


@dataclass(frozen=True)
class AccountQuota:
    active_limit: int
    queued_limit: int

    def as_dict(self) -> dict[str, object]:
        return {"active_limit": self.active_limit, "queued_limit": self.queued_limit}


def configured_quota() -> AccountQuota:
    """读取运营可配置上限；默认只限制活跃与排队，不触碰总 Token/上传上限。"""
    def positive(name, default):
        try:
            value = int(os.environ.get(name, str(default)))
        except ValueError:
            return default
        return value if value > 0 else default

    return AccountQuota(
        active_limit=positive("REPAIR_ACCOUNT_ACTIVE_LIMIT", DEFAULT_ACTIVE_LIMIT),
        queued_limit=positive("REPAIR_ACCOUNT_QUEUED_LIMIT", DEFAULT_QUEUED_LIMIT),
    )


def is_queued(task: dict) -> bool:
    """真正未开始的排队任务：已领取（run_id 非空）但尚未执行的不算排队。

    否则空闲 worker 同时领取同一账号多个任务时，占位统计会把它们继续当作
    排队任务，从而绕过活跃上限。
    """
    progress = task.get("progress") or {}
    return (task.get("execution") == "queued"
            and task.get("state", {}).get("status") == "queued"
            and progress.get("run_id") is None)


def occupies(task: dict) -> bool:
    return task.get("state", {}).get("status") not in TERMINAL_STATUSES


def usage(tasks) -> dict[str, int]:
    active = sum(1 for task in tasks if occupies(task) and not is_queued(task))
    queued = sum(1 for task in tasks if occupies(task) and is_queued(task))
    return {"active": active, "queued": queued}


def decide(used: dict[str, int], quota: AccountQuota) -> dict:
    """按固定优先级裁决，返回稳定码与可读理由。"""
    used_active, used_queued = int(used.get("active", 0)), int(used.get("queued", 0))
    if used_active >= quota.active_limit:
        return {"allowed": False, "code": ACTIVE_QUOTA_EXCEEDED,
                "reason": f"该账号活跃任务已达上限 {quota.active_limit}，请等待现有任务完成后再提交。",
                "dimensions": {**used, **quota.as_dict()}}
    if used_queued >= quota.queued_limit:
        return {"allowed": False, "code": QUEUED_QUOTA_EXCEEDED,
                "reason": f"该账号排队任务已达上限 {quota.queued_limit}，请等待队列消化后再提交。",
                "dimensions": {**used, **quota.as_dict()}}
    return {"allowed": True, "code": QUOTA_OK,
            "reason": "账号配额充足，允许入队。", "dimensions": {**used, **quota.as_dict()}}
