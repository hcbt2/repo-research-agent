import os
from pathlib import Path
import socket
import subprocess
import sys
from time import monotonic, sleep

import httpx
import pytest
from fastapi.testclient import TestClient

from repo_research.app import create_app


def test_workbench_launch_serves_static_files_and_releases_storage_on_interrupt(data_dir):
    web = data_dir / "web"
    (web / "dist").mkdir(parents=True)
    (web / "dist" / "index.html").write_text("<main>Workbench smoke</main>", encoding="utf-8")
    storage = data_dir / "store"
    with socket.socket() as port_reservation:
        port_reservation.bind(("127.0.0.1", 0))
        port = port_reservation.getsockname()[1]

    # This drives the CLI's real SIGINT handler on Windows even when pytest has no console.
    launch = """
import _thread
import runpy
import sys
from threading import Thread

def interrupt():
    if sys.stdin.readline():
        _thread.interrupt_main()

Thread(target=interrupt, daemon=True).start()
runpy.run_module("repo_research", run_name="__main__", alter_sys=True)
"""
    root = Path(__file__).resolve().parents[1]
    command = [sys.executable, "-c", launch, "workbench", "--port", str(port),
               "--web-dir", str(web), "--data-dir", str(storage)]
    env = os.environ | {"PYTHONPATH": str(root / "src")}
    with subprocess.Popen(command, cwd=root, env=env, stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as process:
        try:
            with httpx.Client(base_url=f"http://127.0.0.1:{port}", timeout=1, trust_env=False) as client:
                deadline = monotonic() + 10
                while process.poll() is None and monotonic() < deadline:
                    try:
                        response = client.get("/")
                        break
                    except httpx.TransportError:
                        sleep(0.05)
                else:
                    pytest.fail("locally launched workbench did not start")
                assert response.text == "<main>Workbench smoke</main>"
                session = client.post("/sessions").json()
                run = client.post(f"/sessions/{session['session_id']}/runs", json={
                    "budget_micro": 100, "token_limit": 10_000, "rubric": ["architecture"],
                    "repositories": [{"repo_identity": "example/project", "ref": "main"}],
                })
                assert run.status_code == 201 and run.json()["state"] == "WAIT_SPEC"
                run_id = run.json()["run_id"]

                output, _ = process.communicate(input=b"\n", timeout=10)
                assert process.returncode == 0, output.decode(errors="replace")
                assert f"http://127.0.0.1:{port}".encode() in output
                assert b"Application shutdown complete" in output
                with pytest.raises(OSError):
                    with socket.create_connection(("127.0.0.1", port), timeout=1):
                        pass
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
    with TestClient(create_app(storage)) as client:
        assert client.get(f"/runs/{run_id}").json()["state"] == "WAIT_SPEC"
