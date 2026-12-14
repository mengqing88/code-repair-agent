"""把审查反例转成可执行证据：区分已运行证实、静态发现、模型推断与无法判断。

探针只通过既有隔离执行器（宿主子进程或 Docker）在基线与候选副本上各跑一次；
模型声称的结论不会被当成证据，只有真实退出状态和输出才参与分类。
"""
from __future__ import annotations

from dataclasses import dataclass
import io
import json
from pathlib import Path
import shutil
import tarfile

from code_repair.resilience import Fault, run_process

# 证据等级；refuted 表示探针没能复现模型声称的反例。
EVIDENCE_EXECUTED = "executed"
EVIDENCE_STATIC = "static"
EVIDENCE_INFERRED = "inferred"
EVIDENCE_UNKNOWN = "unknown"
EVIDENCE_REFUTED = "refuted"
EVIDENCE_PASS = "pass"

EVIDENCE_LABELS = {
    EVIDENCE_EXECUTED: "已运行证实",
    EVIDENCE_STATIC: "静态发现",
    EVIDENCE_INFERRED: "模型推断",
    EVIDENCE_UNKNOWN: "无法判断",
    EVIDENCE_REFUTED: "探针已排除",
    EVIDENCE_PASS: "未发现问题",
}
# 只有这些等级会阻止自动放行；refuted 是探针明确排除了该反例。
BLOCKING_KINDS = (EVIDENCE_EXECUTED, EVIDENCE_STATIC, EVIDENCE_INFERRED, EVIDENCE_UNKNOWN)

# 探针在观察到反例时必须打印这一行；只用退出码无法区分"反例成立"和环境故障。
COUNTEREXAMPLE_MARKER = "COUNTEREXAMPLE"
PROBE_TIMEOUT_SECONDS = 10
PROBE_LOG_LIMIT = 2000


@dataclass(frozen=True)
class ProbeRun:
    """一次探针的真实执行结果，字段全部来自执行器而不是模型。"""

    status: str            # passed / counterexample / error / timeout
    returncode: int | None
    timed_out: bool
    observed: bool
    stdout_tail: str
    stderr_tail: str

    def to_dict(self) -> dict[str, object]:
        return {"status": self.status, "returncode": self.returncode, "timed_out": self.timed_out,
                "observed": self.observed, "stdout_tail": self.stdout_tail,
                "stderr_tail": self.stderr_tail}


def _run_once(code, source_dir, work_dir, backend, timeout):
    from code_repair.reproduction import execute_reproduction

    work_dir.mkdir(parents=True, exist_ok=True)
    try:
        execution = execute_reproduction(code, Path(source_dir), work_dir, timeout,
                                         execution_backend=backend)
    except Exception as error:  # 编译失败、执行器不可用等都不能当成反例成立。
        return ProbeRun(status="error", returncode=None, timed_out=False, observed=False,
                        stdout_tail="", stderr_tail=f"{type(error).__name__}: {error}"[:PROBE_LOG_LIMIT])
    stdout = str(execution.get("stdout") or "")
    stderr = str(execution.get("stderr") or "")
    observed = any(line.strip() == COUNTEREXAMPLE_MARKER for line in stdout.splitlines())
    timed_out = bool(execution.get("timed_out"))
    returncode = execution.get("returncode")
    if timed_out:
        status = "timeout"
    elif observed and returncode == 0:
        status = "counterexample"
    elif returncode == 0 and COUNTEREXAMPLE_MARKER not in stdout:
        status = "passed"
    else:
        # 非零退出但没有标记：更像环境或导入失败，不能据此认定反例成立。
        status = "error"
    return ProbeRun(status=status, returncode=returncode, timed_out=timed_out, observed=observed,
                    stdout_tail=stdout[-PROBE_LOG_LIMIT:], stderr_tail=stderr[-PROBE_LOG_LIMIT:])


def prepare_probe_sources(workspace_root, revision, directory):
    """导出固定基线与当前候选两份只读副本；探针不会在工作区里运行。"""
    directory = Path(directory)
    baseline = directory / "baseline"
    candidate = directory / "candidate"
    if baseline.exists():
        shutil.rmtree(baseline, ignore_errors=True)
    if candidate.exists():
        shutil.rmtree(candidate, ignore_errors=True)
    baseline.mkdir(parents=True)
    archived = run_process(["git", "-C", str(workspace_root), "archive", "--format=tar", str(revision)],
                           capture_output=True, timeout=120)
    if getattr(archived, "returncode", 1) != 0:
        raise Fault("review_probe_unavailable", "无法导出固定基线用于探针，已停止审查", category="execution")
    with tarfile.open(fileobj=io.BytesIO(archived.stdout or b""), mode="r:") as archive:
        archive.extractall(baseline)
    shutil.copytree(Path(workspace_root), candidate,
                    ignore=shutil.ignore_patterns(".git", "__pycache__", ".venv", "venv",
                                                  "node_modules", ".pytest_cache", ".mypy_cache"))
    return baseline, candidate


def _classify(mode, baseline, candidate):
    """按模式比较两次真实运行；任何一侧执行失败都只能是"无法判断"。"""
    if baseline.status in {"error", "timeout"} or candidate.status in {"error", "timeout"}:
        return EVIDENCE_UNKNOWN, "探针在基线与候选上未能完整执行"
    if mode == "regression":
        if not baseline.observed and candidate.observed:
            return EVIDENCE_EXECUTED, "基线未出现该反例，候选出现，行为回退已运行证实"
        if not baseline.observed and not candidate.observed:
            return EVIDENCE_REFUTED, "探针在基线与候选上都未观察到反例"
    else:
        if candidate.observed:
            return EVIDENCE_EXECUTED, "不变量在候选上仍未满足，反例已运行证实"
        if not candidate.observed:
            return EVIDENCE_REFUTED, "探针在候选上未观察到反例"
    return EVIDENCE_UNKNOWN, "探针结果不足以判定该反例"


def run_probe(probe, *, baseline_dir, candidate_dir, task_dir, execution_backend, timeout=PROBE_TIMEOUT_SECONDS):
    """在基线与候选副本上各运行一次同一探针，返回两侧真实结果与分类。"""
    task_dir = Path(task_dir)
    baseline = _run_once(probe["code"], baseline_dir, task_dir / "baseline", execution_backend, timeout)
    candidate = _run_once(probe["code"], candidate_dir, task_dir / "candidate", execution_backend, timeout)
    kind, reason = _classify(probe["mode"], baseline, candidate)
    return {"mode": probe["mode"], "kind": kind, "reason": reason,
            "baseline": baseline.to_dict(), "candidate": candidate.to_dict()}


def classify_checks(checks, *, runner):
    """为每条审查结论标注证据等级；探针缺失时最多只是模型推断。"""
    enriched, probes = [], []
    for check in checks:
        item = dict(check)
        if check.get("verdict") == "pass":
            item["evidence"] = {"kind": EVIDENCE_PASS, "reason": "该结论没有反例"}
            enriched.append(item)
            continue
        probe = check.get("probe") or None
        if not probe:
            item["evidence"] = {"kind": EVIDENCE_INFERRED, "reason": "模型给出的反例没有附带探针，未运行证实"}
            enriched.append(item)
            continue
        try:
            result = runner(probe)
        except Exception as error:  # 探针准备或执行失败只能降级为无法判断。
            result = {"mode": probe.get("mode"), "kind": EVIDENCE_UNKNOWN,
                      "reason": f"探针未能执行：{type(error).__name__}", "baseline": None, "candidate": None}
        item["evidence"] = {"kind": result["kind"], "reason": result["reason"]}
        probes.append({"aspect": check.get("aspect"), "path": check.get("path"), **result})
        enriched.append(item)
    return enriched, probes


def evidence_report(checks, probes, *, patch_hash, validation, execution_backend):
    """汇总证据等级与真实退出状态，绑定补丁、验证结果和执行后端。"""
    kinds = {name: 0 for name in (EVIDENCE_EXECUTED, EVIDENCE_STATIC, EVIDENCE_INFERRED,
                                  EVIDENCE_UNKNOWN, EVIDENCE_REFUTED, EVIDENCE_PASS)}
    for check in checks:
        kind = (check.get("evidence") or {}).get("kind") or EVIDENCE_INFERRED
        kinds[kind] = kinds.get(kind, 0) + 1
    validation = validation if isinstance(validation, dict) else {}
    return {"kinds": kinds, "probes": probes, "patch_hash": patch_hash,
            "execution_backend": execution_backend,
            "validation": {"passed": validation.get("passed"),
                           "patch_hash": validation.get("patch_hash"),
                           "summary": str(validation.get("summary") or "")[:500]},
            "probe_digest": _digest(probes)}


def _digest(value):
    import hashlib
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
                          .encode("utf-8")).hexdigest()


def blocking_findings(checks):
    """只返回会阻止自动放行的结论；被探针排除的误报不计入。"""
    return [check for check in checks
            if (check.get("evidence") or {}).get("kind") in BLOCKING_KINDS]
