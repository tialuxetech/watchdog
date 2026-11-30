#!/usr/bin/env python3
"""ur_watch.py - watch the primary watcher.

The canary and pagediff watch the SITE; Healthchecks.io watches the canary.
But UptimeRobot is layer 1, the primary 5-minute monitor - and if UR itself
ever stops (account issue, plan change, UR outage), its monitors keep their
last status forever and nobody would notice. This script reads UR's read-only
API on the same 30-minute cadence as watch.yml and:

  1. forwards confirmed DOWN events (status 9) and their recoveries to the
     normal alert channels (Telegram), so UR events reach the same place the
     canary alerts do. Status 8 ("seems down") is UR's own retry window and is
     ignored, exactly as UR's own alerting ignores it.
  2. detects STALENESS: the v2 API exposes no "last checked" field, so the
     freshness signal is the newest response-time datapoint across the active
     monitors. Measured on the free plan (2026-11-30): datapoints are NOT
     recorded per check - the freshest seen was ~19-24 h old - so the default
     threshold is 36 h: quiet enough to never false-alarm on the coarse
     signal, still tight enough that a UR that truly stops (no datapoints at
     all) alerts within a day or two. Set UR_STALE_MINUTES to tune. If a
     monitor returns no datapoints it contributes nothing (a missing signal
     never causes a false alarm); if NO active monitor has datapoints, the
     staleness check is marked unknown and skipped for that run.
  3. pings a Healthchecks.io dead-man's switch (HEALTHCHECK_UR_URL) so the
     Actions schedule that runs this script is itself watched; /fail on API
     trouble or staleness.

State changes only on transitions (first sight baselines silently), so Actions
commits nothing on quiet runs. Standard library only; alerting and logging are
borrowed from canary.py.

Env (process environment wins over the repo .env):
  UR_API_KEY              required to do anything; the READ-ONLY key from
                          UptimeRobot -> My Settings -> API. Without it:
                          exit 0 with a note, so the job stays green until
                          the hand-off pastes the secret.
  UR_STATE_FILE           state path (default <repo>/actions-state/ur/state.json)
  UR_STALE_MINUTES        staleness threshold in minutes (default 2160 = 36 h;
                          the free-plan datapoint signal is coarse, see above)
  UR_API_URL              endpoint override (default v2 getMonitors)
  UR_TIMEOUT_SECONDS      per-request limit (default 30)
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID, SMTP_*   via canary.deliver_alerts
  HEALTHCHECK_UR_URL      dead-man's switch for this watcher (optional)

Exit codes: 0 ok (also when UR reports problems - alerting is our job, the
            job's colour only reflects the WATCHER's health),
            1 the UR API could not be reached or answered nonsense.
"""

import argparse
import json
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import canary  # noqa: E402

DEFAULT_API_URL = "https://api.uptimerobot.com/v2/getMonitors"
DEFAULT_STATE_FILE = canary.REPO_DIR / "actions-state" / "ur" / "state.json"
USER_AGENT = "MallardWatchdog-URWatch/1.0"

# v2 API monitor status values (legacy docs).
STATUS_PAUSED, STATUS_NOT_STARTED, STATUS_UP, STATUS_SEEMS_DOWN, STATUS_DOWN = 0, 1, 2, 8, 9


def fetch_monitors(api_key, api_url, timeout):
    """One POST to getMonitors. Raises on network trouble; returns parsed JSON."""
    data = urllib.parse.urlencode({
        "api_key": api_key,
        "format": "json",
        # the freshness signal: response-time datapoints per monitor. Ask for
        # several - the API returns them OLDEST-FIRST, so limit=1 (used
        # 2026-11-30) yields the oldest datapoint of the retention window
        # (~24 h old on the free plan) and looks like UR stopped checking.
        # classify() takes the freshest of whatever comes back.
        "response_times": "1",
        "response_times_limit": "50",
    }).encode("utf-8")
    request = urllib.request.Request(
        api_url, data=data, method="POST",
        headers={"User-Agent": USER_AGENT,
                 "Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", errors="replace"))


def payload_problem(payload):
    """A human-readable reason the payload is unusable, or '' if it is fine."""
    if not isinstance(payload, dict):
        return "reply is not a JSON object"
    if payload.get("stat") != "ok":
        return f"API said stat={payload.get('stat')!r} error={payload.get('error')!r}"
    if not isinstance(payload.get("monitors"), list):
        return "reply has no monitors list"
    return ""


def classify(monitors, now):
    """Split one getMonitors reply into what this watcher cares about.

    Returns (down, active, stale_age_min, staleness_known):
      down            {id: friendly_name} currently confirmed DOWN (status 9),
                      any monitor type; paused monitors are never included
      active          monitors that UR claims to be running (status 2/8/9);
                      staleness is judged on their response datapoints
      stale_age_min   age in minutes of the FRESHEST datapoint across active
                      monitors, or None when no active monitor returned one
      staleness_known False when no datapoints came back at all (then the
                      staleness watch is skipped for this run)
    """
    down = {str(m.get("id")): str(m.get("friendly_name") or m.get("id"))
            for m in monitors if m.get("status") == STATUS_DOWN}
    active = [m for m in monitors if m.get("status") in
              (STATUS_UP, STATUS_SEEMS_DOWN, STATUS_DOWN)]
    freshest = None
    for monitor in active:
        points = monitor.get("response_times") or []
        for point in points:
            when = point.get("datetime")
            if isinstance(when, (int, float)) and when > 0:
                freshest = when if freshest is None else max(freshest, when)
    if freshest is None:
        return down, active, None, False
    return down, active, max(0.0, (now - freshest) / 60.0), True


class UrState:
    """Tiny transitions-only store: {down: {id: name}, stale: bool, initialized: bool}.

    save() only writes when mark() was called, so quiet runs change nothing on
    disk (and the Actions commit step finds no diff).
    """

    def __init__(self, path):
        self.path = Path(path)
        self.data = {"version": 1, "down": {}, "stale": None, "initialized": False}
        self.changed = False
        try:
            with open(self.path, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if isinstance(loaded, dict) and isinstance(loaded.get("down"), dict):
                self.data = loaded
                self.data.setdefault("down", {})
        except (OSError, ValueError):
            pass  # missing or corrupt state = start fresh

    def save(self):
        if not self.changed:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=1, sort_keys=True)
            tmp.replace(self.path)
        except OSError as err:
            print(f"warning: cannot write state file {self.path}: {err}", file=sys.stderr)


def run_watch(env, log, state, *, fetch, deliver, ping, now, stale_minutes,
              stale_enabled=True):
    """One pass. fetch(api_key) -> payload | raises; deliver(subject, body);
    ping(url, failed); now() -> unix time. Returns the exit code."""
    api_key = canary.setting(env, "UR_API_KEY")
    if not api_key:
        log.write(f"{canary.now_utc()}  UR-WATCH no UR_API_KEY set - UptimeRobot "
                  "forwarding disabled (paste the read-only key as the UR_API_KEY "
                  "secret to enable)")
        return 0

    try:
        payload = fetch(api_key)
    except Exception as err:  # noqa: BLE001 - any network trouble means "check failed"
        log.write(f"{canary.now_utc()}  UR-WATCH FAILED to read the UptimeRobot API: "
                  f"{type(err).__name__}: {err}")
        url = canary.setting(env, "HEALTHCHECK_UR_URL")
        if url:
            ping(url, failed=True)
        return 1

    problem = payload_problem(payload)
    if problem:
        log.write(f"{canary.now_utc()}  UR-WATCH FAILED unexpected API reply: {problem}")
        url = canary.setting(env, "HEALTHCHECK_UR_URL")
        if url:
            ping(url, failed=True)
        return 1

    monitors = payload["monitors"]
    down, active, stale_age, staleness_known = classify(monitors, now())
    log.write(f"{canary.now_utc()}  UR-WATCH {len(monitors)} monitors: "
              f"{len(active)} active, {len(down)} down"
              + (f", freshest datapoint {stale_age:.0f} min old"
                 if staleness_known else ", no freshness data"))

    # 1. forward down / recovery transitions (first run baselines silently)
    if not state.data.get("initialized"):
        state.data["initialized"] = True
        state.data["down"] = dict(down)
        state.changed = True
        if down:
            log.write(f"{canary.now_utc()}  UR-WATCH baseline: already down at first "
                      f"sight ({', '.join(down.values())}) - no alert, UR's own "
                      "notification covers it")
    else:
        known = state.data["down"]
        new_downs = [name for mid, name in down.items() if mid not in known]
        recovered = [known[mid] for mid in list(known) if mid not in down]
        for name in new_downs:
            log.write(f"{canary.now_utc()}  UR-WATCH STATE {name}: down (per "
                      "UptimeRobot)")
            deliver(f"🔴 [watchdog] DOWN (UptimeRobot): {name}",
                    f"🔴 [watchdog] UptimeRobot reports {name} DOWN. UR is the "
                    "primary layer - its own alert email accompanies this one.")
            state.changed = True
        for name in recovered:
            log.write(f"{canary.now_utc()}  UR-WATCH STATE {name}: recovered (per "
                      "UptimeRobot)")
            deliver(f"🟢 [watchdog] RECOVERED (UptimeRobot): {name}",
                    f"🟢 [watchdog] UptimeRobot reports {name} is passing again.")
            state.changed = True
        if new_downs or recovered:
            state.data["down"] = dict(down)  # sync: also tracks renames of live ids

    # 2. staleness of the primary layer itself
    stale_now = None
    if active and stale_enabled:
        if staleness_known:
            stale_now = stale_age > stale_minutes
        else:
            log.write(f"{canary.now_utc()}  UR-WATCH staleness unknown: no active "
                      "monitor returned response datapoints")
    if state.data.get("stale") is True and stale_now is False:
        deliver(f"🟢 [watchdog] UptimeRobot is checking again",
                f"🟢 [watchdog] UptimeRobot's check data is fresh again - the "
                "primary layer is back.")
        state.changed = True
    if stale_now is True and state.data.get("stale") is not True:
        age = f"{stale_age:.0f} min"
        deliver(f"🟠 [watchdog] UptimeRobot looks STALE",
                f"🟠 [watchdog] UptimeRobot's newest check data is {age} old "
                f"(threshold {stale_minutes} min). The primary monitoring layer "
                "may have stopped checking - the site itself is still covered by "
                "the canary and pagediff.")
        state.changed = True
    if stale_now is not None and stale_now != state.data.get("stale"):
        state.data["stale"] = stale_now
        state.changed = True

    # 3. dead-man's switch for this watcher: /fail when the thing it watches
    #    (the API, or UR's freshness) looks wrong
    state.save()  # only writes when a transition marked it changed
    url = canary.setting(env, "HEALTHCHECK_UR_URL")
    if url:
        ping(url, failed=bool(down) or stale_now is True)
    return 0


def main(argv):
    parser = argparse.ArgumentParser(
        description="Forward UptimeRobot events and detect UR staleness.")
    parser.add_argument("--env-file", type=Path, default=canary.DEFAULT_ENV_FILE,
                        help=f"secrets file (default: {canary.DEFAULT_ENV_FILE})")
    parser.add_argument("--state-file", type=Path, default=None,
                        help="state file (default: $UR_STATE_FILE or "
                             f"{DEFAULT_STATE_FILE})")
    parser.add_argument("--dry-run", action="store_true", help="send no alerts")
    args = parser.parse_args(argv)
    env = canary.load_env_file(args.env_file)

    state_path = args.state_file or canary.setting(env, "UR_STATE_FILE",
                                                   DEFAULT_STATE_FILE)
    log = canary.Log(None)  # stdout only: Actions captures it, no file needed

    def fetch(api_key):
        timeout = int(canary.setting(env, "UR_TIMEOUT_SECONDS", "30"))
        return fetch_monitors(api_key,
                              canary.setting(env, "UR_API_URL", DEFAULT_API_URL),
                              timeout)

    def deliver(subject, body):
        canary.deliver_alerts(env, log, subject, body, args.dry_run)

    def ping(url, failed):
        ok, detail = canary.ping_healthchecks(url, failed=failed)
        log.write(f"{canary.now_utc()}         healthchecks: "
                  f"{'pinged' + (' (/fail)' if failed else '') if ok else 'FAILED: ' + detail}")

    try:
        stale_minutes = float(canary.setting(env, "UR_STALE_MINUTES", "2160"))
    except ValueError:
        stale_minutes = 2160.0

    return run_watch(env, log, UrState(state_path), fetch=fetch, deliver=deliver,
                     ping=ping, now=time.time, stale_minutes=stale_minutes)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
