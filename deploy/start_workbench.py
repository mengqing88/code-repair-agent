"""Open the locally installed workbench, starting its API if needed."""

import http.client
import json
import os
import shutil
import socket
import subprocess
import threading
import time
import webbrowser
from contextlib import closing
from pathlib import Path


HOST = "127.0.0.1"
PORT = 8000
URL = f"http://{HOST}:{PORT}/"
WORKBENCH_TITLE = "<title>代码修复工作台</title>".encode("utf-8")
DOCKER_START_TIMEOUT_SECONDS = 120
DOCKER_POLL_INTERVAL_SECONDS = 3


def workbench_is_serving() -> bool:
    try:
        with closing(http.client.HTTPConnection(HOST, PORT, timeout=0.5)) as connection:
            connection.request("GET", "/api/health")
            health = connection.getresponse()
            if health.status != 200 or json.loads(health.read(1024)) != {"status": "ok"}:
                return False
            connection.request("GET", "/")
            page = connection.getresponse()
            return page.status == 200 and WORKBENCH_TITLE in page.read(4096)
    except (OSError, http.client.HTTPException, ValueError):
        return False


def wait_for_workbench(seconds: float) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if workbench_is_serving():
            return True
        time.sleep(0.25)
    return False


def open_workbench() -> None:
    print(f"Workbench: {URL}", flush=True)
    try:
        if webbrowser.open(URL):
            return
    except (OSError, webbrowser.Error):
        pass
    print("Could not open the default browser. Open the address above manually.", flush=True)


def open_after_startup() -> None:
    if wait_for_workbench(30):
        open_workbench()
    else:
        print(f"Workbench did not respond within 30 seconds. See the logs and try {URL}", flush=True)


def _docker_engine_info(timeout: float = 5) -> tuple[str, str] | None:
    docker = shutil.which("docker")
    if not docker:
        return None
    try:
        result = subprocess.run(
            [docker, "info", "--format", "{{.OSType}}|{{.ServerVersion}}"],
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    engine_type, separator, version = result.stdout.strip().partition("|")
    if result.returncode != 0 or not separator or not engine_type or not version:
        return None
    return engine_type.lower(), version


def _docker_desktop_path() -> Path | None:
    candidates = (
        Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        / "Docker"
        / "Docker"
        / "Docker Desktop.exe",
        Path(os.environ.get("LOCALAPPDATA", ""))
        / "Programs"
        / "Docker"
        / "Docker"
        / "Docker Desktop.exe",
    )
    return next((path for path in candidates if path.is_file()), None)


def _start_docker_desktop() -> bool:
    docker = shutil.which("docker")
    if docker:
        try:
            result = subprocess.run(
                [docker, "desktop", "start", "--detach", "--timeout", "30"],
                capture_output=True,
                text=True,
                timeout=35,
                check=False,
            )
            if result.returncode == 0:
                print("Starting Docker Desktop…", flush=True)
                return True
        except (OSError, subprocess.TimeoutExpired):
            pass

    desktop = _docker_desktop_path()
    if desktop is None:
        print("Docker Desktop was not found. Install or start Docker Desktop, then try again.", flush=True)
        return False
    try:
        subprocess.Popen([str(desktop)], close_fds=True)
        print("Starting Docker Desktop…", flush=True)
        return True
    except OSError as exc:
        print(f"Could not start Docker Desktop: {exc}", flush=True)
        return False


def _use_linux_engine() -> bool:
    docker = shutil.which("docker")
    if not docker:
        print("Docker CLI was not found. Install Docker Desktop, then try again.", flush=True)
        return False
    try:
        result = subprocess.run(
            [docker, "desktop", "engine", "use", "linux"],
            capture_output=True,
            text=True,
            timeout=35,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        print("Could not switch Docker Desktop to Linux containers.", flush=True)
        return False
    if result.returncode != 0:
        print("Could not switch Docker Desktop to Linux containers.", flush=True)
        if result.stderr.strip():
            print(result.stderr.strip(), flush=True)
        return False
    print("Switching Docker Desktop to Linux containers…", flush=True)
    return True


def _wait_for_linux_engine() -> bool:
    deadline = time.monotonic() + DOCKER_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        remaining = deadline - time.monotonic()
        engine = _docker_engine_info(timeout=min(5, remaining))
        if engine and engine[0] == "linux":
            print(f"Docker Engine {engine[1]} is ready.", flush=True)
            return True
        time.sleep(min(DOCKER_POLL_INTERVAL_SECONDS, max(0, remaining)))

    print(
        f"Linux Docker Engine did not become ready within {DOCKER_START_TIMEOUT_SECONDS} seconds. "
        "The workbench was not started.",
        flush=True,
    )
    return False


def ensure_docker_engine() -> bool:
    engine = _docker_engine_info()
    if engine and engine[0] == "linux":
        version = engine[1]
        print(f"Docker Engine {version} is ready.", flush=True)
        return True
    if engine:
        if not _use_linux_engine():
            return False
        return _wait_for_linux_engine()
    if not _start_docker_desktop():
        return False
    return _wait_for_linux_engine()


def main() -> int:
    if not ensure_docker_engine():
        return 1

    try:
        listener = socket.create_server((HOST, PORT))
    except OSError as exc:
        if wait_for_workbench(10):
            open_workbench()
            return 0
        print(f"Cannot listen on {HOST}:{PORT}. No workbench responded there.\n{exc}")
        return 1

    with listener:
        if not Path("frontend/dist/index.html").is_file():
            print("Frontend build not found. Run npm.cmd --prefix frontend ci,")
            print("then npm.cmd --prefix frontend run build.")
            return 1
        try:
            import uvicorn
        except ModuleNotFoundError:
            print("Python dependencies not found. Run uv sync --frozen in the project folder.")
            return 1

        print("Starting the workbench. Press Ctrl+C in this window to stop it.", flush=True)
        config = uvicorn.Config("code_repair.repair_api:app", host=HOST, port=PORT, workers=1)
        server = uvicorn.Server(config)
        threading.Thread(target=open_after_startup, daemon=True).start()
        try:
            server.run(sockets=[listener])
        except KeyboardInterrupt:
            pass
        return 0 if server.started else 1


if __name__ == "__main__":
    raise SystemExit(main())
