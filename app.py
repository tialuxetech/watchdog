#!/usr/bin/env python3
"""Nodaroo entrypoint (Startup PY_FILE=app.py) - supervisor for two jobs:

1. the canary loop (scripts/canary.py --loop --interval 60), restarted
   automatically if it ever dies (10 s backoff), and
2. the status page (scripts/status_server.py) on the server's public port,
   so http://se5.nodaroo.fun:26464/ shows the live dashboard.

Both are stdlib only. On start, one test alert is sent through every
configured channel (see .env), so every restart proves alerting works.

The panel has no variable for the interval, so change it here, push, and
Restart the server (AUTO_UPDATE pulls on every start). CANARY_INTERVAL in the
environment still wins where one can be set.
"""

import os
import subprocess
import sys
import threading
import time
from pathlib import Path

BASE = os.path.dirname(os.path.abspath(__file__))
CANARY = os.path.join(BASE, "scripts", "canary.py")
SERVER = os.path.join(BASE, "scripts", "status_server.py")
DEFAULT_INTERVAL = 60
RESPAWN_DELAY = 10


def test_alerts():
    """Prove the alert channels work. Failing here must not stop the checks."""
    result = subprocess.run([sys.executable, CANARY, "--test-alert"])
    if result.returncode:
        print(f"warning: test alert did not fully succeed (exit {result.returncode})",
              file=sys.stderr)


def canary_watchdog(interval, stop_event):
    """Keep a canary-loop process alive forever."""

    def spawn():
        env = dict(os.environ)
        env["CANARY_INTERVAL"] = interval
        return subprocess.Popen([sys.executable, CANARY, "--loop", "--interval", interval],
                                env=env)

    child = spawn()
    while not stop_event.is_set():
        if child.poll() is None:
            time.sleep(2)
            continue
        code = child.returncode
        print(f"canary exited with {code}; respawning in {RESPAWN_DELAY}s", flush=True)
        stop_event.wait(RESPAWN_DELAY)
        if not stop_event.is_set():
            child = spawn()


def main() -> int:
    test_alerts()

    interval = os.environ.get("CANARY_INTERVAL", str(DEFAULT_INTERVAL))
    stop_event = threading.Event()
    threading.Thread(target=canary_watchdog, args=(interval, stop_event),
                     daemon=True).start()

    # The web server runs in the main thread: a crash in the status page must
    # not take the canary with it, and the container stays alive as long as
    # this thread serves.
    import runpy
    # The panel exports SERVER_PORT (the allocation). PORT is for local runs.
    os.environ.setdefault("PORT", os.environ.get("SERVER_PORT", "26464"))
    runpy.run_path(SERVER, run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
