"""Run from repo root with python tests/docker/shutdown.py IMAGE. No host data mounts."""

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

image = sys.argv[1]
probe = Path(__file__).resolve().parent


def docker(*args):
    return subprocess.check_output(
        ["docker", *args], text=True, stderr=subprocess.STDOUT, timeout=35
    ).strip()


def wait_for(condition):
    deadline = time.monotonic() + 25
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.2)


def sql(cid, query):
    return docker(
        "exec",
        cid,
        "python",
        "-I",
        "-c",
        f"import sqlite3;print(sqlite3.connect('/database/icloud_backup.db').execute({query!r}).fetchone()[0])",
    )


def ready(cid):
    wait_for(lambda: "Uvicorn running" in docker("logs", cid, "--since", "0"))


def test(case):
    cid = docker(
        "run",
        "-d",
        "-e",
        "ADAPTER=fake",
        "-e",
        "TAILSCALE_ENABLED=false",
        "-e",
        "PYTHONPATH=/probe:/app",
        "-e",
        f"STOP_CASE={case}",
        "-v",
        f"{probe}:/probe:ro",
        image,
    )
    try:
        if case == "idle":
            ready(cid)
        else:
            marker = "TEST " + ("download" if case == "crash" else case)
            wait_for(lambda: marker in docker("logs", cid))
        if case in ("crash", "download", "video", "network"):
            assert sql(cid, "select count(*) from local_file") == "1"
            path = "/photos/" + sql(cid, "select relative_path from local_file limit 1")
            digest = docker("exec", cid, "sha256sum", path)
            assert ".part-" in docker("exec", cid, "find", "/photos")
        if case == "retry":
            wait_for(
                lambda: int(sql(cid, "select count(*) from sync_task where state='RETRY_WAIT'")) > 0
            )
        begin = time.monotonic()
        if case == "crash":
            docker("kill", cid)
            assert docker("inspect", "-f", "{{.State.ExitCode}}", cid) == "137"
        elif case == "group":
            for _ in range(2):
                docker("kill", "-s", "TERM", cid)
            docker("wait", cid)
        elif case == "mfa":
            docker("kill", "-s", "INT", cid)
            docker("wait", cid)
        elif case == "idle":
            docker("restart", "-t", "10", cid)
            wait_for(lambda: docker("logs", cid).count("Uvicorn running") == 2)
            print("restart including readiness", round(time.monotonic() - begin, 3))
            begin = time.monotonic()
            docker("stop", "-t", "10", cid)
        else:
            docker("stop", "-t", "10", cid)
        elapsed = time.monotonic() - begin
        state = json.loads(docker("inspect", "-f", "{{json .State}}", cid))
        print(
            case,
            round(elapsed, 3),
            state["Status"],
            state["ExitCode"],
            state["OOMKilled"],
            state["Error"],
            flush=True,
        )
        assert state["Status"] == "exited" and not state["OOMKilled"] and not state["Error"]
        if case != "crash":
            assert state["ExitCode"] == 0 and elapsed < 8
            logs = docker("logs", cid)
            assert logs.count("state=STOPPED") == (2 if case == "idle" else 1)
            assert ("forced=True" in logs) == (case == "group")
        if case in ("crash", "download", "network", "video", "scan"):
            docker("start", cid)
            wait_for(lambda: docker("logs", cid).count("Uvicorn running") == 2)
            if case == "scan":
                wait_for(
                    lambda: sql(cid, "select count(*) from scan_run where state='COMPLETE'") == "1"
                )
            else:
                wait_for(
                    lambda: (
                        sql(cid, "select count(*) from sync_task where state='VERIFIED'") == "52"
                    )
                )
                assert sql(cid, "select max(attempt_count) from sync_task") == "1"
                assert docker("exec", cid, "sha256sum", path) == digest
                assert ".part-" not in docker("exec", cid, "find", "/photos")
                assert docker("logs", cid).count("worker executing task 1\n") == 1
            docker("stop", "-t", "10", cid)
            assert docker("inspect", "-f", "{{.State.ExitCode}}", cid) == "0"
            print(case, "recovery OK", flush=True)
    except Exception:
        print(docker("logs", "--tail", "35", cid))
        raise
    finally:
        docker("rm", "-f", cid)


for scenario in sys.argv[2:] or [
    "idle",
    "connecting",
    "mfa",
    "download",
    "video",
    "crash",
    "retry",
    "network",
    "group",
    "scan",
]:
    test(scenario)

with tempfile.TemporaryDirectory() as folder:
    file = Path(folder) / "compose.yaml"
    file.write_text(f"""services:
  app:
    image: {image}
    environment: {{ADAPTER: fake, TAILSCALE_ENABLED: 'false'}}
    stop_grace_period: 15s
""")
    compose = ("compose", "-f", str(file))
    try:
        docker(*compose, "up", "-d")
        ready(docker(*compose, "ps", "-q"))
    finally:
        start = time.monotonic()
        docker(*compose, "down")
        print("compose down", round(time.monotonic() - start, 3))
        assert time.monotonic() - start < 10

# A configured Telegram channel and a stalled tailscaled must not prevent HTTP startup.
cid = docker(
    "run", "-d", "--network", "none",
    "-e", "ADAPTER=fake", "-e", "TAILSCALE_ENABLED=true",
    "-e", "TELEGRAM_BOT_TOKEN=999999:FAKE",
    "-v", f"{probe}/slow-tailscaled.sh:/usr/sbin/tailscaled:ro", image,
)
try:
    ready(cid)
    logs = docker("logs", cid)
    assert "TEST tailscaled waiting" in logs and "telegram channel started" in logs
    assert "内置 daemon socket 等待结束" not in logs
    for path in ("/", "/health/ready"):
        assert docker(
            "exec", cid, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}",
            f"http://127.0.0.1:7788{path}",
        ) == "200"
finally:
    docker("stop", "-t", "12", cid)
    docker("rm", "-v", cid)
