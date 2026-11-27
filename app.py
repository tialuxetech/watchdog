#!/usr/bin/env python3
"""Nodaroo entrypoint (Startup PY_FILE=app.py).

Sends one test alert first, so the alert channels are proven on every start,
then runs the canary as an always-on loop: every 60 seconds the fast-lane
pages, plus a few of the slower targets each tick (see config/canary-targets.json).

The Nodaroo panel has no variable for the interval, so change it here, push,
and Restart the server (AUTO_UPDATE pulls on every start). CANARY_INTERVAL in
the environment still wins where one can be set.

Layout in /home/container (this repo, cloned by the panel):
  app.py, scripts/canary.py, config/canary-targets.json
  .env      alert channel secrets - created on the server only, never committed
  state/    log and run state - created automatically
"""

import os
import runpy
import subprocess
import sys

BASE = os.path.dirname(os.path.abspath(__file__))
CANARY = os.path.join(BASE, "scripts", "canary.py")
DEFAULT_INTERVAL = 60


def test_alerts():
    """Prove the alert channels work. Failing here must not stop the checks."""
    result = subprocess.run([sys.executable, CANARY, "--test-alert"])
    if result.returncode:
        print(f"warning: test alert did not fully succeed (exit {result.returncode})",
              file=sys.stderr)


def main() -> int:
    test_alerts()
    interval = os.environ.get("CANARY_INTERVAL", str(DEFAULT_INTERVAL))
    sys.argv = ["canary.py", "--loop", "--interval", interval]
    runpy.run_path(CANARY, run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
