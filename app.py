#!/usr/bin/env python3
"""Nodaroo entrypoint (Startup PY_FILE=app.py).

Runs the canary as an always-on loop so the panel shows a long-lived process
instead of crash-looping. Interval defaults to 300s (5 min, same cadence as
the GitHub Actions watch workflow); override with a CANARY_INTERVAL env var
or a Startup variable in the panel.

Layout expected in /home/container (matches this folder 1:1):
  app.py                    <- this file
  scripts/canary.py         <- the actual checker (stdlib only, no pip installs)
  config/canary-targets.json
  .env                      <- alert channel secrets (optional but recommended)
  state/                    <- created automatically at first run
"""

import os
import runpy
import sys

BASE = os.path.dirname(os.path.abspath(__file__))


def main() -> int:
    interval = os.environ.get("CANARY_INTERVAL", "300")
    sys.argv = ["canary.py", "--loop", "--interval", interval]
    runpy.run_path(os.path.join(BASE, "scripts", "canary.py"), run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
