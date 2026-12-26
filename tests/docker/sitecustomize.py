import os

if os.getenv("STOP_CASE") == "connecting":
    from backend.app.service import ServiceContainer

    def waiting(self):
        print("TEST connecting", flush=True)
        return False

    ServiceContainer.adapter_ready = waiting

case = os.getenv("STOP_CASE")
if case in {"download", "crash", "video", "network", "retry", "scan", "group", "mfa"}:
    import subprocess
    import sys
    import threading
    import time
    from pathlib import Path

    from backend.app.lifecycle import stopping
    from backend.app.service import ServiceContainer

    original = ServiceContainer.start_workers

    def start(self, worker_count=1):
        adapter = self.adapter
        adapter.begin_login("test@example.invalid")
        if case == "mfa":
            assert adapter.auth_state() == "PENDING_MFA"
        else:
            adapter.submit_mfa("123456")
        first = not Path("/database/test-started").exists()
        Path("/database/test-started").touch()
        if case == "group":
            subprocess.Popen(
                [
                    sys.executable,
                    "-c",
                    "import subprocess,signal,time; signal.signal(signal.SIGTERM,signal.SIG_IGN); "
                    "subprocess.Popen(['sleep','120']); print('TEST group',flush=True); time.sleep(120)",
                ]
            )
        elif case == "mfa":
            print("TEST mfa")
        elif case == "scan" and first:

            def fetch(*args, **kwargs):
                print("TEST scan")
                stopping.wait(120)
                return real_fetch(*args, **kwargs)

            real_fetch = adapter.fetch_page
            adapter.fetch_page = fetch
            threading.Thread(target=self.start_scan, daemon=True).start()
        elif case != "scan" and first:
            self.start_scan()
            self.start_sync()
            stream = adapter.stream_download
            calls = 0

            def slow(instruction, write):
                nonlocal calls
                calls += 1
                if calls == 1:
                    return stream(instruction, write)
                if case == "retry":
                    from backend.app.adapters.base import RateLimitedError

                    print("TEST retry")
                    raise RateLimitedError(300)
                write(b"partial")
                if case == "network":
                    import socket

                    a, b = socket.socketpair()
                    print("TEST network")
                    a.recv(1)
                print("TEST " + ("download" if case == "crash" else case))
                while True:
                    time.sleep(0.05)
                    write(b"x" * (1048576 if case == "video" else 10))

            adapter.stream_download = slow
        original(self, worker_count=1)

    ServiceContainer.start_workers = start
