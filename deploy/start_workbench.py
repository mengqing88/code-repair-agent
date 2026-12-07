"""Open the locally installed workbench, starting its API if needed."""

import http.client
import json
import socket
import threading
import time
import webbrowser
from contextlib import closing
from pathlib import Path


HOST = "127.0.0.1"
PORT = 8000
URL = f"http://{HOST}:{PORT}/"
WORKBENCH_TITLE = "<title>代码修复工作台</title>".encode("utf-8")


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


def main() -> int:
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
