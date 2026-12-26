"""One service per database. Tini reaps orphans, the supervisor owns the service group."""

from __future__ import annotations

import logging
import os
import signal
import subprocess
import threading
import time

logger = logging.getLogger("lifecycle")
stopping = threading.Event()
started = None
active = 0
state = "STARTING"


def budget():
    try:
        seconds = float(os.getenv("SHUTDOWN_TIMEOUT_SECONDS", "8"))
        if 1 <= seconds <= 3600:
            return seconds
    except ValueError:
        pass
    return 8.0


def supervise():
    # Separate session includes the shell, migrations, builtin tailscaled, gosu and CLI
    # descendants. External tailscaled is never in this group.
    received = []

    def request(sig, frame):
        if not received:
            received.append((sig, time.monotonic()))

    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, request)
    child = subprocess.Popen(["/entrypoint.sh"], start_new_session=True)

    def send(sig):
        try:
            os.killpg(child.pid, sig)
            return True
        except ProcessLookupError:
            return False

    # Block only in the parent after spawn. Children must inherit unblocked signals.
    watched = {signal.SIGINT, signal.SIGTERM, signal.SIGCHLD}
    signal.pthread_sigmask(signal.SIG_BLOCK, watched)
    while not received and child.poll() is None:
        sig = signal.sigwait(watched)
        if sig != signal.SIGCHLD:
            request(sig, None)
    normal = bool(received)
    sig, begin = received[0] if normal else (signal.SIGTERM, time.monotonic())
    seconds = budget()
    deadline = begin + seconds
    grace = min(begin + 5, deadline - min(1, seconds / 4))
    print(
        f"[Lifecycle] state=STOPPING signal={signal.Signals(sig).name if normal else 'child_exit'} "
        f"start={time.time():.3f} pgid={child.pid} budget={seconds}s",
        flush=True,
    )
    send(sig)
    forced = False
    while True:
        child.poll()
        if not send(0):
            break
        now = time.monotonic()
        if not forced and now >= grace:
            print(
                f"[Process] timeout after {now - begin:.3f}s, SIGKILL managed group; "
                "unfinished work will recover at startup",
                flush=True,
            )
            forced = True
            send(signal.SIGKILL)
            deadline = min(deadline, now + 1)
        if now >= deadline:
            print("[Process] incomplete reap; check host D-state and filesystem I/O", flush=True)
            break
        time.sleep(0.025)
    code = child.poll()
    print(
        f"[Lifecycle] state={'STOPPED' if normal else 'FAILED'} child={code} "
        f"forced={forced} elapsed_ms={(time.monotonic() - begin) * 1000:.0f}",
        flush=True,
    )
    if normal and (code in (0, -sig) or (forced and code == -signal.SIGKILL)):
        return 0
    return code if code and code > 0 else 1


def request_stop(sig, container):
    global started, state, active
    if started is None:
        started = time.monotonic()
        # Signal handlers must not acquire locks possibly held by the interrupted thread.
        if container is not None:
            active = len(container.downloader._active_downloads) + int(container.scan_in_progress())
        state = "STOPPING"
        stopping.set()


def cleanup(container, scheduler, telegram):
    global state
    begin = started or time.monotonic()
    deadline = begin + min(4.2, budget() * 0.6)
    stopping.set()
    container.stop_workers()
    logger.info("[Lifecycle] state=%s web_ms=%.0f", state, (time.monotonic() - begin) * 1000)
    logger.info("[Sync] active=%d cancellation_requests=%d", active, active)

    def run(name, action):
        t = time.monotonic()
        try:
            action()
            logger.info("[Lifecycle] phase=%s ms=%.0f", name, (time.monotonic() - t) * 1000)
        except Exception as exc:
            logger.warning("[Lifecycle] incomplete=%s error=%s", name, type(exc).__name__)

    threads = list(container._workers)
    for name, action in [
        ("scheduler", scheduler.shutdown),
        ("watcher", container.sync_watcher.stop),
        ("channels", telegram.stop),  # shared manager stops both Telegram and webhook
    ]:
        thread = threading.Thread(target=run, args=(name, action), name=name, daemon=True)
        threads.append(thread)
        thread.start()
    for thread in threads:
        thread.join(max(0, deadline - time.monotonic()))
    pending = [t.name for t in threads if t.is_alive()]
    while container.scan_in_progress() and time.monotonic() < deadline:
        time.sleep(0.025)
    if container.scan_in_progress():
        pending.append("scan")
    if pending:
        logger.warning("[Lifecycle] incomplete=%s; pending leases recover on restart", pending)
    logger.info("[Lifecycle] phase=drain elapsed_ms=%.0f", (time.monotonic() - begin) * 1000)
    run("database", container.session_factory.kw["bind"].dispose)
    state = "STOPPED"


if __name__ == "__main__":
    raise SystemExit(supervise())
