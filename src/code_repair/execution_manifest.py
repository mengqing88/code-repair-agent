"""Immutable task configuration and separately indexed execution evidence."""
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timezone
import hashlib
from importlib.metadata import distributions
import json
import os
from pathlib import Path
import platform
import re
import shutil
import sqlite3
import subprocess

from code_repair.diagnostics import sensitive_name
from code_repair.input_protection import protect_input
from code_repair.resilience import Fault, digest
from code_repair.runtime_config import configuration_scope, load_settings
from code_repair.chat_completions import api_style, schema_mode


from code_repair.paths import PACKAGE_ROOT, PROJECT_ROOT
VERSION = 1
SETTING_NAMES = (
    "MODEL", "CHAT_BASE_URL", "EMBEDDING_BASE_URL", "BASE_URL", "EMBEDDING_MODEL",
    "CHAT_API_STYLE", "CHAT_COMPLETIONS_SCHEMA_MODE",
    "CHAT_REQUEST_TIMEOUT_SECONDS", "CHAT_LONG_REQUEST_TIMEOUT_SECONDS", "CHAT_REASONING_EFFORT",
    "CHAT_STRUCTURED_OUTPUT", "CHAT_INPUT_PRICE_PER_1K_TOKENS", "CHAT_OUTPUT_PRICE_PER_1K_TOKENS",
    "CHAT_CACHED_INPUT_PRICE_PER_1K_TOKENS",
    "CHAT_CONTEXT_WINDOW_TOKENS", "CHAT_CONTEXT_OUTPUT_RESERVE_TOKENS", "CHAT_CONTEXT_KEEP_TOOL_ROUNDS",
    "CHAT_CONTEXT_SUMMARY_TOKENS",
    "CHAT_PRICE_PER_1K_TOKENS", "EMBEDDING_PRICE_PER_1K_TOKENS", "CROSS_ENCODER_MODEL",
    "REPAIR_DOCKER_IMAGE", "REPAIR_DOCKER_IMAGES", "QDRANT_URL",
    "QDRANT_COLLECTION", "QDRANT_TIMEOUT_SECONDS", "CROSS_ENCODER_BACKEND",
    "CROSS_ENCODER_ONNX_PATH", "CROSS_ENCODER_PROVIDER", "CROSS_ENCODER_THREADS", "CROSS_ENCODER_CANDIDATES",
    "REPAIR_MMR_MODE", "REPAIR_CANDIDATES", "REPAIR_TEST_DESIGN", "REPAIR_FAST_MODEL",
    "REPAIR_SOURCE_EMBEDDINGS", "REPAIR_FAST_PRICE_PER_1K_TOKENS", "CHAT_PROMPT_CACHE_KEY_ENABLED",
)
CREDENTIAL_NAMES = ("CHAT_API_KEY", "EMBEDDING_API_KEY", "API_KEY", "QDRANT_API_KEY", "REPAIR_COORDINATION_DB_URL")


def sha256(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write_once(path, value):
    """Exclusive creation prevents silent replacement; DB and consumers verify the hash too."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, ensure_ascii=False, sort_keys=True, allow_nan=False)
        stream.flush()
        os.fsync(stream.fileno())


def runtime_identity():
    return {"python": platform.python_version(), "platform": platform.platform(),
            "packages": dict(sorted((d.metadata["Name"].lower(), d.version) for d in distributions()
                                     if d.metadata.get("Name"))),
            "code": {p.name: sha256(p) for p in sorted(PACKAGE_ROOT.glob("*.py"))
                     if not p.name.startswith("test_") and p.name != "conftest.py"}}


def _git_commit():
    try:
        result = subprocess.run(["git", "-C", str(PROJECT_ROOT), "rev-parse", "HEAD"],
                                capture_output=True, text=True, timeout=5, check=False)
        return result.stdout.strip() if result.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def _image(image, backend):
    record = {"reference": image, "digest": None, "image_id": None, "status": "not_applicable"}
    if backend != "docker":
        return record
    try:
        found = subprocess.run(["docker", "image", "inspect", image], capture_output=True,
                               text=True, timeout=5, check=False)
        item = json.loads(found.stdout)[0] if found.returncode == 0 else {}
        record.update(image_id=item.get("Id"), digest=next(iter(item.get("RepoDigests", [])), None))
        record["status"] = "resolved" if record["image_id"] else "unresolved"
    except (OSError, ValueError, IndexError, subprocess.TimeoutExpired):
        record["status"] = "unresolved"
    if record["status"] == "unresolved":
        record["reason"] = "本地 Docker Engine 未提供镜像身份；禁止以可变标签替代冻结身份"
    return record


def _settings_and_mcp():
    local = load_settings()
    effective = lambda name: (os.getenv(name) or local.get(name) or "").strip()
    values = {name: effective(name) for name in SETTING_NAMES}
    for key in ("REPAIR_SOURCE_EMBEDDINGS", "CHAT_PROMPT_CACHE_KEY_ENABLED"):
        values[key] = values[key].lower() or "false"
        if values[key] not in ("true", "false"):
            raise Fault("invalid_policy", f"{key} 仅支持 true 或 false", category="configuration")
    from code_repair.mmr import MODES
    values["REPAIR_CANDIDATES"] = values["REPAIR_CANDIDATES"] or "2"
    values["REPAIR_TEST_DESIGN"] = values["REPAIR_TEST_DESIGN"].lower() or "model"
    if (values["REPAIR_CANDIDATES"] not in {"1", "2", "3"}
            or values["REPAIR_TEST_DESIGN"] not in {"model", "local", "auto"}):
        raise Fault("invalid_policy", "候选数量或测试设计策略无效", category="configuration")
    values["REPAIR_MMR_MODE"] = values["REPAIR_MMR_MODE"].lower() or "on_failure"
    if values["REPAIR_MMR_MODE"] not in (*MODES, "on_failure"):
        raise Fault("invalid_mmr_mode", "REPAIR_MMR_MODE 无效", category="configuration")
    credentials = {name: {"ref": name, "present": bool(effective(name))} for name in CREDENTIAL_NAMES}
    path = Path(os.getenv("MCP_SERVERS_CONFIG") or PROJECT_ROOT / ".mcp.json").expanduser().resolve()
    payload = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {"servers": []}
    # Keep credential placeholders. Literal credentials have no safe reference and fail closed.
    unresolved = []
    def clean(item, trail=""):
        if isinstance(item, dict):
            result = {}
            for key, value in item.items():
                label = f"{trail}.{key}"
                if sensitive_name(key) and isinstance(value, str) and value:
                    match = re.fullmatch(
                        r"(?:(?:Sentry-Bearer|Bearer|Basic)\s+)?\$\{([A-Za-z_][A-Za-z0-9_]*)\}",
                        value, flags=re.IGNORECASE)
                    if match:
                        name = match.group(1)
                        credentials[name] = {"ref": name, "present": bool(effective(name))}
                        result[key] = value
                    else:
                        unresolved.append(label)
                        result[key] = "[credential reference required]"
                else:
                    result[key] = clean(value, label)
            return result
        if isinstance(item, list):
            return [clean(v, trail) for v in item]
        if isinstance(item, str):
            refs = re.findall(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}", item)
            for name in refs:
                if sensitive_name(name):
                    credentials[name] = {"ref": name, "present": bool(effective(name))}
                else:
                    values[name] = effective(name)
            if any(sensitive_name(name) for name in refs):
                safe_template = re.fullmatch(
                    r"(?:(?:Sentry-Bearer|Bearer|Basic)\s+)?\$\{[A-Za-z_][A-Za-z0-9_]*\}|"
                    r"[A-Za-z0-9_.-]*(?:token|secret|password|credential|api[_-]?key|authorization)"
                    r"\s*[:=]\s*(?:(?:Sentry-Bearer|Bearer|Basic)\s+)?\$\{[A-Za-z_][A-Za-z0-9_]*\}",
                    item, flags=re.IGNORECASE)
                if not safe_template:
                    unresolved.append(trail)
                    return "[credential reference required]"
                return item
            safe = protect_input(item, settings=local)
            if safe != item:
                unresolved.append(trail)
            return safe
        return item
    payload = clean(payload)
    for server in payload.get("servers", []):
        for name in server.get("required_env", []):
            credentials[name] = {"ref": name, "present": bool(effective(name))}
        # Relative cwd belongs to the original config, not the task directory.
        cwd = server.get("cwd")
        if cwd and "${" not in cwd and not Path(cwd).is_absolute():
            server["cwd"] = str(path.parent / cwd)
    # A reference used in a credential field remains a credential everywhere,
    # even when its variable name is opaque or also appears in ordinary fields.
    for name in credentials:
        values.pop(name, None)
    for name, value in values.items():
        if protect_input(value, settings=local) != value:
            raise Fault("configuration_reference_required", "非凭据配置中含敏感信息，请改用凭据引用",
                        category="validation")
    return {"values": values, "credentials": credentials}, {"configuration": payload,
        "sha256": digest(payload), "unresolved_credentials": unresolved,
        "schema_status": "recorded_and_pinned_at_first_discovery"}


def snapshot_knowledge(knowledge, destination):
    """Freeze SQLite directly; export PostgreSQL in one repeatable-read transaction."""
    from code_repair.knowledge_base import KnowledgeBase, _case_search_text
    incoming = knowledge._connect()
    if isinstance(incoming, sqlite3.Connection):
        outgoing = sqlite3.connect(destination)
        try:
            incoming.execute("BEGIN")
            # Establish one read snapshot for both files before exporting either outcome.
            failures = incoming.execute(f"SELECT * FROM {knowledge._failure_table}").fetchall()
            incoming.execute("SELECT COUNT(*) FROM repair_cases").fetchone()
            incoming.backup(outgoing)
            if knowledge.outcomes_separated and failures:
                columns = [row[1] for row in incoming.execute("PRAGMA main.table_info(repair_failures)")]
                outgoing.executemany(f"INSERT INTO repair_failures ({','.join(columns)}) "
                                     f"VALUES ({','.join('?' for _ in columns)})", [tuple(row) for row in failures])
                outgoing.commit()
        finally:
            outgoing.close()
            incoming.close()
        return
    # Initialize outside the read-only transaction, then export both outcome tables together.
    incoming.close()
    knowledge.ensure_schema()
    incoming = knowledge._connect()
    target = KnowledgeBase(destination, outcomes_separated=False)
    outgoing = target._connect()
    try:
        with incoming.cursor() as cursor:
            cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            for table in ("repair_cases", "repair_failures"):
                cursor.execute(f"SELECT case_id,document,embedding::text,dimension,revision,created_at,updated_at FROM {table}")
                for row in cursor.fetchall():
                    document = row[1] if isinstance(row[1], str) else json.dumps(row[1], ensure_ascii=False)
                    values = (row[0], document, str(row[2]), row[3], row[4], str(row[5]), str(row[6]),
                              _case_search_text(json.loads(document)), hashlib.sha256(document.encode()).hexdigest())
                    outgoing.execute(f"INSERT INTO {table} VALUES (?,?,?,?,?,?,?,?,?)", values)
        regression_path = getattr(knowledge, "regression_path", None)
        if regression_path is not None and Path(regression_path).is_file():
            from code_repair.failure_regression import FailureRegressions
            candidates = FailureRegressions(regression_path, readonly=True).list()
            outgoing.execute("CREATE TABLE IF NOT EXISTS failure_regressions "
                             "(id TEXT PRIMARY KEY, scope TEXT NOT NULL, payload TEXT NOT NULL)")
            outgoing.executemany("INSERT INTO failure_regressions VALUES (?,?,?)",
                [(item["id"], item["scope"], json.dumps(item, ensure_ascii=False)) for item in candidates])
        outgoing.commit()
    finally:
        outgoing.close()
        incoming.close()


def _stage_budget_snapshot(task):
    """冻结任务的阶段预算策略；总时间预算取自任务自身配置，不改动任何默认值。

    未显式配置阶段策略时按总时间推导默认比例，保证同一任务恢复执行时使用同一套
    阶段上限；策略只收紧单个阶段的占用与输出，不修改用户设定的总时间、Token 与修复次数。
    """
    from code_repair.stage_budget import build_policy
    config = task["config"]
    overrides = config.get("stage_budget")
    if overrides is not None and not isinstance(overrides, dict):
        raise Fault("stage_budget_invalid", "阶段预算覆盖必须是字典", category="configuration")
    # 总时间在冻结时写死：之后 remaining_budget.seconds 会随执行递减，
    # 若按当前剩余时间重建，任何一次校验都会与冻结快照不一致。
    total = float(config.get("runtime_seconds") or task["state"]["remaining_budget"]["seconds"])
    config["runtime_seconds"] = total
    try:
        policy = build_policy(total, overrides)
    except ValueError as error:
        raise Fault("stage_budget_invalid", f"阶段预算配置无效：{error}", category="configuration") from None
    snapshot = json.loads(json.dumps(policy.to_dict(), ensure_ascii=False))
    config["stage_budget_snapshot"] = snapshot
    return snapshot


def verify_stage_budget(task, manifest):
    """清单里的阶段策略必须与任务可用配置一致，否则拒绝继续执行。"""
    frozen = manifest.get("stage_budget")
    if frozen is None:
        return None
    from code_repair.stage_budget import build_policy, policy_from_dict
    try:
        policy = policy_from_dict(frozen)
    except (KeyError, TypeError, ValueError):
        raise Fault("configuration_changed", "冻结的阶段预算策略已损坏", category="validation") from None
    if (task["config"].get("stage_budget_snapshot") is not None
            and task["config"]["stage_budget_snapshot"] != frozen):
        raise Fault("configuration_changed", "阶段预算策略与冻结清单不一致", category="validation")
    configured = task["config"].get("stage_budget")
    # 用清单冻结的总时间重建，而不是当前剩余时间；剩余时间会随执行递减。
    total = float(task["config"].get("runtime_seconds") or policy.total_seconds)
    try:
        rebuilt = build_policy(total, configured)
    except ValueError:
        raise Fault("configuration_changed", "任务阶段预算配置已失效", category="validation") from None
    if rebuilt.to_dict() != policy.to_dict():
        raise Fault("configuration_changed", "阶段预算策略与当前配置不一致", category="validation")
    return policy


def freeze(task, directory, request, knowledge):
    from code_repair.repair_tools import TOOL_DEFINITIONS
    from code_repair.recovery_store import WORKFLOW_VERSION
    from code_repair.docker_executor import DEFAULT_IMAGE, configured_image_for_language
    directory = Path(directory)
    settings, mcp = _settings_and_mcp()
    if task["config"].get("deployment_mode") == "untrusted":
        mcp = {"configuration": {"servers": []}, "sha256": digest({"servers": []}),
               "unresolved_credentials": [], "schema_status": "disabled_for_untrusted_users"}
    mcp_path = directory / "mcp-config.snapshot.json"
    write_once(mcp_path, mcp["configuration"])
    snapshot = directory / "knowledge.snapshot.sqlite3"
    snapshot_knowledge(knowledge, snapshot)
    # 冻结内容和用户身份共同决定远端索引，不能复用持续更新的 live namespace。
    from code_repair.qdrant_store import QdrantVectorIndex
    from code_repair.retrieval_reranker import configured_reranker
    with configuration_scope({"settings": settings}):
        reranker = configured_reranker()
    snapshot_hash = sha256(snapshot)
    live_path = getattr(knowledge, "path", None) or getattr(knowledge, "regression_path", None) or directory
    snapshot_namespace = digest([QdrantVectorIndex.namespace_for_path(Path(live_path)), snapshot_hash])
    remote_enabled = settings["values"]["QDRANT_URL"].lower() not in {"", "off", "disabled"}
    templates = {}
    for name in ("repair_workflow.py", "reproduction.py", "defect_regression.py",
                 "model_contracts.py", "input_protection.py", "personal_memory.py", "multi_agent.py",
                 "adversarial_review.py", "failure_regression.py", "native_regression.py"):
        body = protect_input((PACKAGE_ROOT / name).read_text(encoding="utf-8"))
        templates[name] = {"body": body, "sha256": digest(body), "version": sha256(PACKAGE_ROOT / name)}
    runtime = runtime_identity()
    has_lock = any((PROJECT_ROOT / name).is_file() for name in ("uv.lock", "poetry.lock", "Pipfile.lock"))
    language = str(task["config"].get("language", "auto"))
    image = (configured_image_for_language(language, settings["values"])
             if task["config"]["execution_backend"] == "docker"
             else settings["values"]["REPAIR_DOCKER_IMAGE"] or DEFAULT_IMAGE)
    manifest = {"version": VERSION, "created_at": datetime.now(timezone.utc).isoformat(),
        "program": {"commit": _git_commit(), "runtime": runtime, "workflow_version": WORKFLOW_VERSION,
                    "dependency_files": {p.name: sha256(p) for pattern in
                        ("pyproject.toml", "requirements*.txt", "uv.lock", "poetry.lock", "Pipfile.lock")
                        for p in PROJECT_ROOT.glob(pattern)},
                    "dependency_lock_status": "locked" if has_lock else "unresolved",
                    "dependency_status_reason": None if has_lock else "未发现完整依赖锁文件；仅记录当前已安装版本",
                     "container": _image(image, task["config"]["execution_backend"])},
        "settings": settings,
        "models": {"protocol": "openai-compatible-" + api_style(settings["values"]).replace("_", "-"),
                   "schema_mode": schema_mode(settings["values"]) if api_style(settings["values"]) == "chat_completions" else "json_schema",
                   "model": settings["values"]["MODEL"],
                   "version_status": "provider_model_id_only", "max_output_tokens": 40960,
                   "store": False, "generation_parameters": {"temperature": "provider_default", "seed": "provider_default"}},
        "prompts": {"format": "python_template_sources", "templates": templates},
        "tools": {"local": TOOL_DEFINITIONS, "mcp": {**mcp, "snapshot": mcp_path.name},
                  "adapter_version": runtime["code"]["mcp_tool_client.py"],
                  "permissions": {"allowed_paths": task["config"]["allowed_paths"],
                                  "external_write": "per_action_human_authorization"}},
        "retrieval": {"engine": "sqlite_frozen_snapshot", "snapshot": snapshot.name,
                      "mmr_mode": settings["values"]["REPAIR_MMR_MODE"],
                      "sha256": snapshot_hash, "embedding_model": settings["values"]["EMBEDDING_MODEL"],
                      "reranker": settings["values"]["CROSS_ENCODER_MODEL"],
                      "reranker_artifacts": reranker.artifact_identity() if reranker else {},
                      "remote_index": "qdrant_frozen_namespace" if remote_enabled else "not_used_for_snapshot_consistency",
                      "index_namespace": snapshot_namespace if remote_enabled else None,
                      "filters": task["state"]["source"].get("retrieval_scope", {}),
                      "limit": 5, "min_similarity": 0.35},
        "task": {"input": protect_input(request), "input_sha256": digest(request),
                 "input_was_redacted": protect_input(request) != request,
                 "task_id": task["state"]["task_id"],
                 "initial_state": protect_input(deepcopy(task["state"])),
                 "memory": protect_input(task["config"].get("user_memory_snapshot", [])),
                 "budget": deepcopy(task["state"]["remaining_budget"]),
                 "test_targets": task["config"]["test_targets"],
                 "allowed_paths": task["config"]["allowed_paths"],
                 "source_fingerprint": task["config"]["source_fingerprint"],
                 "execution_backend": task["config"]["execution_backend"],
                 "execution_commands": {key: task["config"].get(key, "auto" if key == "language" else [])
                     for key in ("language", "test_command", "reproduce_command", "regression_command")},
                 "deployment_mode": task["config"].get("deployment_mode", "local")},
        "stage_budget": _stage_budget_snapshot(task),
        # 操作者选择的项目约定；仓库正文与日志里的同类文字不会进入这里。
        "conventions": task["config"].get("project_conventions"),
        "evidence": {"trace": "trace.jsonl", "index": "computed_from_trace_and_artifacts",
                     "tool_contract": "mcp-tools.snapshot.json"}}
    manifest["task"]["persistence"] = {key: task["config"].get(key) for key in
        ("principal", "cli_task", "cli_knowledge_backend", "cli_knowledge_identity", "knowledge_path")}
    # Canonical JSON shape is shared by the file and DB (tuples become lists).
    manifest = json.loads(json.dumps(manifest, ensure_ascii=False))
    manifest_path = directory / "execution-manifest.json"
    write_once(manifest_path, manifest)
    task["config"]["execution_manifest_path"] = manifest_path.name
    task["config"]["execution_manifest_hash"] = digest(manifest)
    task["config"]["mcp_config_path"] = str(mcp_path)
    return manifest, digest(manifest)


def verify(task, directory, *, runtime=False):
    name = task["config"].get("execution_manifest_path")
    if name != "execution-manifest.json":
        raise Fault("manifest_missing", "旧任务没有冻结执行清单，不能宣称可复现", category="validation")
    expected = task["config"].get("execution_manifest_hash")
    path = Path(directory) / "execution-manifest.json"
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        manifest = None
    if not isinstance(manifest, dict) or digest(manifest) != expected:
        raise Fault("manifest_changed", "执行清单与冻结哈希不一致，已拒绝执行", category="validation")
    try:
        mcp_snapshot = Path(directory) / manifest["tools"]["mcp"]["snapshot"]
        mcp_configuration = json.loads(mcp_snapshot.read_text(encoding="utf-8"))
    except (KeyError, OSError, ValueError, TypeError):
        raise Fault("mcp_configuration_changed", "冻结 MCP 配置快照缺失或损坏", category="validation") from None
    if digest(mcp_configuration) != manifest["tools"]["mcp"]["sha256"]:
        raise Fault("mcp_configuration_changed", "冻结 MCP 配置发生变化", category="validation")
    try:
        snapshot_path = Path(directory) / manifest["retrieval"]["snapshot"]
        snapshot_hash = sha256(snapshot_path)
    except (KeyError, OSError, TypeError):
        raise Fault("knowledge_snapshot_changed", "冻结知识库快照缺失或不可读", category="validation") from None
    if snapshot_hash != manifest["retrieval"]["sha256"]:
        raise Fault("knowledge_snapshot_changed", "冻结知识库快照已变化", category="validation")
    if runtime and runtime_identity() != manifest["program"]["runtime"]:
        raise Fault("runtime_changed", "程序或依赖已变化，请先恢复清单记录的运行环境", category="validation")
    if runtime:
        dependency_files = manifest["program"].get("dependency_files", {})
        current_files = {p.name: sha256(p) for pattern in
                         ("pyproject.toml", "requirements*.txt", "uv.lock", "poetry.lock", "Pipfile.lock")
                         for p in PROJECT_ROOT.glob(pattern)}
        if current_files != dependency_files:
            raise Fault("dependencies_changed", "依赖声明或锁文件已变化", category="validation")
    bindings = {"test_targets": task["config"]["test_targets"],
                "execution_backend": task["config"]["execution_backend"],
                "allowed_paths": task["config"]["allowed_paths"],
                "source_fingerprint": task["config"]["source_fingerprint"]}
    persistence = manifest["task"].get("persistence")
    if persistence is not None and persistence != {key: task["config"].get(key) for key in persistence}:
        raise Fault("configuration_changed", "任务持久化后端或账号绑定与冻结清单不一致", category="validation")
    if task["config"].get("deployment_mode", "local") != manifest["task"].get("deployment_mode", "local"):
        raise Fault("configuration_changed", "任务部署边界发生变化", category="validation")
    if (task["config"].get("memory_project", "") != manifest["task"]["input"].get("memory_project", "")
            or protect_input(task["config"].get("user_memory_snapshot", [])) != manifest["task"].get("memory", [])):
        raise Fault("configuration_changed", "任务个人记忆快照与冻结清单不一致", category="validation")
    if any(manifest["task"][key] != value for key, value in bindings.items()):
        raise Fault("configuration_changed", "任务执行参数与冻结清单不一致", category="validation")
    commands = manifest["task"].get("execution_commands")
    if commands is not None and commands != {key: task["config"].get(key, "auto" if key == "language" else [])
        for key in ("language", "test_command", "reproduce_command", "regression_command")}:
        raise Fault("configuration_changed", "任务语言或固定执行命令与冻结清单不一致", category="validation")
    source_task_id = manifest["task"].get("task_id")
    if task["state"].get("task_id") != source_task_id and task["config"].get("rerun_of") != source_task_id:
        raise Fault("configuration_changed", "任务身份与冻结清单不一致", category="validation")
    if protect_input(task["state"].get("original_report")) != manifest["task"].get("initial_state", {}).get("original_report"):
        raise Fault("configuration_changed", "任务原始缺陷描述与冻结清单不一致", category="validation")
    verify_stage_budget(task, manifest)
    if protect_input(task["state"].get("verification")) != manifest["task"].get("initial_state", {}).get("verification"):
        raise Fault("configuration_changed", "联合验证规则与清单不一致", category="validation")
    from code_repair.project_conventions import verify_snapshot
    verify_snapshot(manifest.get("conventions"), task["config"].get("project_conventions"))
    # Optional operator-managed execution profile. Legacy tasks without one keep
    # their original verification path; no dependency is installed here.
    profile_path = task["config"].get("execution_profile_path")
    if profile_path:
        from code_repair.execution_profile import bind_profile, load_profile
        profile, profile_sha = load_profile(Path(profile_path))
        bind_profile(profile, task["config"], manifest, profile_sha)
    return manifest


@contextmanager
def task_configuration(task, directory):
    # Legacy tasks retain their old behavior; no retrospective configuration is invented.
    manifest = verify(task, directory, runtime=True) if task["config"].get("execution_manifest_path") else None
    with configuration_scope(manifest):
        yield


class SnapshotKnowledge:
    """Read from a frozen corpus; reviewed writes still go to the user's live corpus."""
    def __init__(self, live, directory, manifest):
        from code_repair.knowledge_base import KnowledgeBase
        from code_repair.retrieval_reranker import CrossEncoderReranker, configured_reranker
        from code_repair.qdrant_store import configured_qdrant_index
        name = manifest["retrieval"]["reranker"]
        self.live = live
        self.mmr_mode = manifest["retrieval"].get("mmr_mode", "baseline")
        self.path = (getattr(live, "path", None) or getattr(live, "regression_path", None)
                     or Path(directory) / "failure-regressions.sqlite3")
        with configuration_scope(manifest):
            # 旧清单保持原来的本地快照和 torch 行为，不追溯切换执行路径。
            reranker = (configured_reranker() if "CROSS_ENCODER_BACKEND" in manifest["settings"]["values"]
                        else CrossEncoderReranker(name) if name else None)
            index = (configured_qdrant_index()
                     if manifest["retrieval"].get("remote_index") == "qdrant_frozen_namespace" else None)
        expected_artifacts = manifest["retrieval"].get("reranker_artifacts")
        if expected_artifacts:
            try:
                valid = reranker is not None and reranker.artifact_identity() == expected_artifacts
            except OSError:
                valid = False
            if not valid:
                raise Fault("reranker_artifact_changed", "本地重排模型与冻结身份不一致", category="validation")
        namespace = manifest["retrieval"].get("index_namespace")
        if index is not None and not namespace:
            raise Fault("knowledge_namespace_missing", "冻结向量索引缺少隔离身份", category="validation")
        self.snapshot = KnowledgeBase(Path(directory) / manifest["retrieval"]["snapshot"],
            embedder=live.embedder, qdrant_index=index, reranker=reranker, index_namespace=namespace,
            outcomes_separated=False, mmr_mode=self.mmr_mode)
        self.regression_read_path = self.snapshot.path

    def search(self, *args, **kwargs):
        # Schema initialization may write SQLite metadata; query a disposable copy, never the snapshot.
        import tempfile
        from dataclasses import replace
        with tempfile.TemporaryDirectory(prefix="repair-knowledge-") as temp:
            copy = Path(temp) / "knowledge.sqlite3"
            shutil.copyfile(self.snapshot.path, copy)
            return replace(self.snapshot, path=copy).search(*args, **kwargs)

    def save_case(self, state):
        return self.live.save_case(state)

    def record_rejection(self, state):
        return self.live.record_rejection(state)
