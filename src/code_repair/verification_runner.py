"""Run a public or held-out input batch in a disposable workspace."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from time import monotonic

from code_repair.docker_executor import run_execution
from code_repair.resilience import Fault, digest
from code_repair.verification import expected

# The child sees inputs only. Expected values and scoring stay with the parent.
_PYTHON = """
import importlib.util, json, pathlib, sys, threading, subprocess
def load(target):
    path = pathlib.Path(target['path']).resolve()
    sys.path[:0] = [str(path.parent), str(pathlib.Path.cwd())]
    spec = importlib.util.spec_from_file_location('checked_module', path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return getattr(mod, target['function'])
data = json.loads(sys.argv[1])
if data.get('service'):
    server = load(data['service'])(('127.0.0.1', 0))
    with server:
        threading.Thread(target=server.serve_forever, daemon=True).start()
        try:
            data['url'] = 'http://127.0.0.1:' + str(server.server_port)
            subprocess.run(['node', '--input-type=module', '-e', sys.argv[2], json.dumps(data)], check=True)
        finally:
            server.shutdown()
else:
    fn = load(data['target'])
    def evaluate(args):
        rule = data.get('property')
        if rule == 'reject_negative':
            try:
                fn(*args)
                return 'accepted'
            except ValueError:
                return 'rejected'
        if rule in ('monotone_int', 'idempotent_int'):
            a = fn(args[0])
            b = fn(args[1] if rule == 'monotone_int' else a)
            return type(a) is int and type(b) is int and (a <= b if rule == 'monotone_int' else a == b)
        return fn(*args)
    print('JOINT_RESULT=' + json.dumps([evaluate(args) for args in data['inputs']], allow_nan=False))
"""

_NODE = """
import { pathToFileURL } from 'node:url';
const {target, inputs, url, property} = JSON.parse(process.argv[1]);
const module = await import(pathToFileURL(target.path).href);
const fn = module[target.function] ?? module.default?.[target.function];
const results = [];
const call = (...args) => fn(...(url ? [url, ...args] : args));
for (const args of inputs) {
  if (property === "reject_negative") {
    try { await call(...args); results.push("accepted"); }
    catch (e) { if (!(e instanceof RangeError)) throw e; results.push("rejected"); }
  } else if (property === "idempotent_int" || property === "monotone_int") {
    const a = await call(args[0]);
    const b = await call(property === "monotone_int" ? args[1] : a);
    results.push(Number.isSafeInteger(a) && Number.isSafeInteger(b) && (property === "monotone_int" ? a <= b : a === b));
  } else results.push(await call(...args));
}
console.log("JOINT_RESULT=" + JSON.stringify(results));
"""


def _copy(directory, names):
    excluded = shutil.ignore_patterns(".git", ".env*", ".mcp.json", "__pycache__", "node_modules")(directory, names)
    for name in names:
        item = Path(directory) / name
        if item.is_symlink() or (hasattr(item, "is_junction") and item.is_junction()):
            excluded.add(name)
    return excluded


def module_checks(toolbox, root, plan, deadline):
    commands = []
    if plan.compile_typescript:
        files = sorted({t.path for t in plan.targets if t.language == "typescript"})
        commands.append(("tsc", ["tsc", "--target", "es2022", "--module", "nodenext", "--skipLibCheck",
                                  "--noEmitOnError", "--outDir", ".joint-build", *["./" + f for f in files]]))
    if plan.node_tests:
        commands.append(("node --test", ["node", "--test", *["./" + f for f in plan.node_tests]]))
    results = []
    for label, argv in commands:
        row = {"name": label, "argv": argv, "status": "unavailable"}
        results.append(row)
        if monotonic() >= deadline:
            row["status"] = "timeout"
            continue
        try:
            with tempfile.TemporaryDirectory(dir=root.parent) as tmp:
                copy = Path(tmp) / "source"
                shutil.copytree(root, copy, ignore=_copy)
                if label == "node --test" and not all((copy / p).is_file() for p in plan.node_tests):
                    row["reason"] = "缺少已确认的 Node 测试文件"
                    continue
                env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP"}}
                command = argv
                if label == "tsc" and toolbox.execution_backend == "host":
                    compiler = Path(__file__).resolve().parents[2] / "frontend/node_modules/typescript/bin/tsc"
                    if compiler.is_file():
                        command = ["node", str(compiler), *argv[1:]]
                result = run_execution(command, workspace=copy, timeout=max(.01, min(25, deadline - monotonic())),
                                       backend=toolbox.execution_backend, host_env=env, task_id=toolbox.task_id)
                output = (result.stdout or "") + (result.stderr or "")
                row.update(exit_code=result.returncode, output_hash=digest(output))
                if result.returncode == 0:
                    row["status"] = "passed"
                elif result.returncode not in (125, 126, 127) and not any(
                    msg in output for msg in ("not found", "ERR_MODULE_NOT_FOUND", "Cannot find module",
                                              "Cannot find package", "TS2307", "TS2688")
                ):
                    row["status"] = "failed"
        except subprocess.TimeoutExpired:
            row["status"] = "timeout"
        except OSError:
            pass
        except Fault as exc:
            if exc.outcome_unknown or exc.category not in {"transient", "environment"}:
                raise
    return results


def run_target(toolbox, root, plan, target, inputs, timeout):
    data = {"target": target.model_dump(), "inputs": inputs}
    if plan.rule in ("reject_negative", "monotone_int", "idempotent_int"):
        data["property"] = plan.rule
    if target.via_http:
        data["service"] = plan.service.model_dump()
    encoded = json.dumps(data, separators=(",", ":"))
    if target.language == "python" or target.via_http:
        python = "python" if toolbox.execution_backend == "docker" else sys.executable
        argv = [python, "-I", "-B", "-c", _PYTHON, encoded, _NODE]
    else:
        argv = ["node", "--input-type=module", "-e", _NODE, encoded]
    env = {k: v for k, v in os.environ.items() if k.upper() in {"PATH", "SYSTEMROOT", "TEMP", "TMP"}}
    with tempfile.TemporaryDirectory(dir=root.parent, prefix="verify-") as temp:
        workspace = Path(temp) / "source"
        shutil.copytree(root, workspace, ignore=_copy)
        for entry in [target, plan.service] if target.via_http else [target]:
            path = (workspace / entry.path).resolve()
            if not path.is_relative_to(workspace.resolve()) or not path.is_file():
                raise ValueError("验证模块不可用")
        result = run_execution(argv, workspace=workspace, timeout=timeout, backend=toolbox.execution_backend,
                               host_env=env, task_id=toolbox.task_id)
        if result.returncode or len(result.stdout or "") > 64000:
            raise ValueError("模块未完成执行")
        rows = [line for line in result.stdout.splitlines() if line.startswith("JOINT_RESULT=")]
        if len(rows) != 1:
            raise ValueError("验证回执缺失或重复")
        values = json.loads(rows[0].removeprefix("JOINT_RESULT="))
        if not isinstance(values, list) or len(values) != len(inputs):
            raise ValueError("验证回执数量不符")
        return values


def check_batch(toolbox, root, plan, inputs, deadline, *, compare_first=False):
    reports, failures = [], []
    for target in plan.targets:
        report = {"path": target.path, "function": target.function, "http": target.via_http,
                  "language": target.language}
        reports.append(report)
        remaining = deadline - monotonic()
        if remaining <= 0:
            report["status"] = "timeout"
            continue
        try:
            values = run_target(toolbox, root, plan, target, inputs, min(remaining, 12))
        except Fault as error:
            if error.outcome_unknown or error.category not in {"transient", "environment"}:
                raise
            report["status"] = "unavailable"
            continue
        except subprocess.TimeoutExpired:
            report["status"] = "timeout"
            continue
        except (OSError, ValueError) as error:
            report["status"] = "unavailable"
            report["reason"] = ("检查运行时和文件权限" if isinstance(error, OSError) else
                                "检查模块路径、导出函数、项目依赖及返回值格式")
            continue
        report["status"] = "passed"
        report["output_hash"] = digest(values)
        for args, actual in zip(inputs, values):
            wanted = values[0] if compare_first else expected(plan, args)
            if type(actual) is not type(wanted) or digest(actual) != digest(wanted):
                report["status"] = "failed"
                failures.append({"path": target.path, "function": target.function, "http": target.via_http,
                                 "args": args, "expected": (digest(wanted) if compare_first else wanted),
                                 "actual": actual if type(actual) in (bool, int) else "返回类型不符"})
                if compare_first:
                    failures[-1].update(reference_args=inputs[0], actual=digest(actual),
                                        comparison="output_hash")
                    if type(wanted) in (bool, int) and type(actual) in (bool, int):
                        failures[-1].update(expected=wanted, actual=actual, comparison="value")
                break
    status = "failed" if failures else "passed"
    if not failures and any(r["status"] != "passed" for r in reports):
        status = "incomplete"
    return {"status": status, "targets": reports, "count": len(inputs),
            "batch": digest(inputs), "failure": failures[0] if failures else None}
