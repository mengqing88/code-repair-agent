# Isolated Python runner

Build the local image once from the project root:

```powershell
docker build -t code-repair-sandbox:py311 .\deploy\docker\runner
```

The API and repair CLI use this image by default for baseline reproduction and pytest. The runner uses Python 3.11 and pytest; add dependencies required by trusted projects to this Dockerfile and rebuild the image. The task container does not install packages or reach the network.

The container receives only the task workspace and explicit read-only reproduction/test mounts. It has no network, a read-only root filesystem, no Linux capabilities, resource limits, and no host model credentials. `.env` files and common cloud/SSH credential directories are masked. Git tasks use a task-owned bare repository and detached worktree; Git metadata is masked from model-generated code. Checkpoint and patch operations use the private repository on the host. Windows bind mounts currently run as container UID 0 with capabilities dropped; Linux uses the host UID/GID.

Set `REPAIR_DOCKER_IMAGE` to use a prebuilt compatible image. Set `REPAIR_EXECUTION_MODE=host` only for trusted local code when Docker is unavailable; host mode does not provide an OS sandbox.

Run actual Engine acceptance after building the image:

```powershell
.venv\Scripts\python.exe -m evaluation.docker_acceptance --output evaluation/docker-acceptance.json
```

This executes a synthetic defect with fixed model responses, while all source execution, pytest, mount probes and timeout cleanup use the real Engine. A `blocked` or `failed` report is not a pass. The report also records the resolved image identity and feedback regression evidence. On 2026-11-12, the Engine became available and the acceptance passed after fixing Windows read-only Git object cleanup. See [the saved acceptance report](../../../evaluation/docker-acceptance-20261112-verified.json); the earlier blocked and cleanup-failed reports are preserved. `container_cleanup`, `workspace_cleanup`, and `final_cleanup` are all true. This validates this synthetic scenario on the current Windows/Linux-container setup; live model quality, PostgreSQL, third-party MCP writes and production isolation require separate acceptance.

## Operator-managed execution profile (R06, 2026-11-29)

For a trusted project with external dependencies, an operator prepares the image in a controlled step and records a versioned profile outside the repository. The profile is a declaration only; `execution_profile.py` never installs packages, downloads anything or runs a model-suggested command. The task container stays offline through the existing `--network=none` runner setting. A profile contains:

```json
{
  "version": "execution-profile-1",
  "profile_id": "trusted-project-py311",
  "language": "python",
  "image_digest": "repo@sha256:<64 hex>",
  "lockfiles": {"requirements.lock": "<sha256 of the project lockfile>"},
  "test_command": ["python", "-m", "pytest", "-q"],
  "reproduce_command": [],
  "regression_command": [],
  "prepared_at": "2026-11-29T00:00:00Z"
}
```

The task must freeze `execution_profile_path`, `execution_profile_sha256` and the observed `execution_profile_lockfiles`. `execution_manifest.verify()` binds these to the frozen manifest: the image SHA-256 must match `program.container.digest`, every declared lockfile hash must match, and the frozen test command and language must match. Mismatches stop the task; a missing lockfile is classified as an `environment` error so it is not confused with a code fix. Credential-named fields and install/download commands are rejected by the loader. Tasks without a profile keep their original verification path.

**Not verified this round**: no prebuilt image was prepared, no real repository with external dependencies was installed from a clean container, and no container resource measurement was taken. The Docker Linux Engine was offline (`dockerDesktopLinuxEngine` pipe missing); starting Docker Desktop failed with `context deadline exceeded`, and the sandbox blocked `wsl.exe`, so the startup was not retried. Only the offline profile binding checks ran.
