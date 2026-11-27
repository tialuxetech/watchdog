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
    # TEMPORARY DIAGNOSTIC: why can't the container see /home/container/.env?
    import traceback
    from pathlib import Path as _P
    lines = [f"diag at {__import__('datetime').datetime.utcnow().isoformat()}Z",
             f"BASE={BASE}", f"uid={os.geteuid()} cwd={os.getcwd()}"]
    env_path = _P(BASE) / ".env"
    lines.append(f"env_path={env_path} exists={env_path.exists()} size={env_path.stat().st_size if env_path.exists() else '-'}")
    if env_path.exists():
        raw = env_path.read_bytes()
        lines.append(f"first bytes={raw[:40]!r}")
        sys.path.insert(0, os.path.join(BASE, "scripts"))
        import canary as _c
        parsed = _c.load_env_file(env_path)
        lines.append("parsed keys: " + ", ".join(f"{k}={v[:8]}..." for k, v in parsed.items()))
        lines.append(f"os.environ has TEL? {any(k.startswith('TELEGRAM') for k in os.environ)}")
    try:
        result = subprocess.run([sys.executable, CANARY, "--test-alert"],
                                capture_output=True, text=True, timeout=60)
        lines.append(f"test-alert exit={result.returncode}")
        lines.append("stdout: " + result.stdout.strip().replace("\n", " | ")[:300])
        lines.append("stderr: " + result.stderr.strip().replace("\n", " | ")[:300])
    except Exception:
        lines.append("test-alert crashed: " + traceback.format_exc()[-300:])
    try:
        diag_dir = _P(BASE) / "state"
        diag_dir.mkdir(parents=True, exist_ok=True)
        (diag_dir / "test-alert-debug.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass
    for line in lines:
        print(line, flush=True)


def main() -> int:
    test_alerts()
    interval = os.environ.get("CANARY_INTERVAL", str(DEFAULT_INTERVAL))
    sys.argv = ["canary.py", "--loop", "--interval", interval]
    runpy.run_path(CANARY, run_name="__main__")
    return 0


if __name__ == "__main__":
    sys.exit(main())
