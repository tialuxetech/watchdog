#!/usr/bin/env python3
"""
canary.py - one checker, three homes.

Fetches each URL in config/canary-targets.json and asserts what the page must
look like: HTTP status, final URL after redirects, content type, minimum size,
and marker strings that prove the page really rendered (brand name, phone
number, the page's own Elementor stylesheet, the contact form embed).

It is deliberately standard-library-only so the SAME script runs in:
  - GitHub Actions (watch workflow, every 5 min; daily canary)
  - the Nodaroo container (python generic; --loop mode as an always-on checker)
  - any Windows/Linux box with Python 3 (manual runs)

Alerting is state-based, not fire-every-time:
  - a target only alerts when it has failed N consecutive runs (default 2,
    set "consecutive_failures" in the config) -> one DOWN alert
  - one RECOVERY alert when it starts passing again
  - --digest sends a once-daily summary through every configured channel
Run state lives in a small JSON file (state/canary-state.json); the Actions
workflows commit it back to the repo on transitions, so the git log doubles
as the incident history.

Alert channels, read from the .env file next to this repo (or the process
environment, which wins):
  TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   Telegram message on DOWN/RECOVERY
  SMTP_HOST, SMTP_PORT, SMTP_USER,
  SMTP_PASS, ALERT_EMAIL_FROM,
  ALERT_EMAIL_TO                          email via SMTP (587 STARTTLS or
                                          465 implicit TLS)
  HEALTHCHECK_PING_URL                    pinged after EVERY run (/fail on
                                          failure) - an outside service
                                          notices if this watcher itself dies
  HEALTHCHECK_DAILY_URL                   same, for the --digest job
  CANARY_LOG_FILE, CANARY_STATE_FILE      path overrides

Usage:
  canary.py                    one pass: check, update state, alert on change
  canary.py --loop             stay resident, re-check every --interval secs
  canary.py --digest           daily summary through all channels
  canary.py --dry-run          check + log, never send anything
  canary.py --test-alert       exercise every configured alert channel

Exit codes: 0 all checks passed, 1 at least one check failing, 2 bad config.
"""

import argparse
import datetime
import gzip
import json
import os
import smtplib
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from email.message import EmailMessage
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_DIR / "config" / "canary-targets.json"
DEFAULT_ENV_FILE = REPO_DIR / ".env"
DEFAULT_LOG_FILE = REPO_DIR / "state" / "canary.log"
DEFAULT_STATE_FILE = REPO_DIR / "state" / "canary-state.json"
LOG_MAX_BYTES = 5 * 1024 * 1024
DEFAULT_USER_AGENT = "MallardWatchdog-Canary/1.1"
ALERT_TIMEOUT = 15
NAME_WIDTH = 26


# ---------------------------------------------------------------- configuration

def load_env_file(path):
    """Read KEY=VALUE lines (same format docker compose and GH Action env-file use)."""
    values = {}
    try:
        with open(path, encoding="utf-8") as handle:
            for raw in handle:
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                value = value.strip()
                if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                    value = value[1:-1]
                values[key.strip()] = value
    except FileNotFoundError:
        pass
    return values


def setting(env_file_values, key, default=""):
    """A real environment variable wins over the .env file."""
    value = os.environ.get(key, env_file_values.get(key, default))
    return value if value else default


def load_config(path):
    with open(path, encoding="utf-8") as handle:
        config = json.load(handle)
    targets = config.get("targets")
    if not isinstance(targets, list) or not targets:
        raise ValueError(f"no 'targets' list found in {path}")
    for target in targets:
        if not target.get("name") or not target.get("url"):
            raise ValueError(f"every target needs a 'name' and a 'url': {target}")
    return config


# ----------------------------------------------------------------------- checks

def fetch(url, user_agent, timeout):
    """GET one URL and describe what came back. Never raises for HTTP problems."""
    result = {
        "status": None, "final_url": url, "content_type": "", "bytes": 0,
        "ms": 0, "body": "", "error": "",
    }
    request = urllib.request.Request(url, headers={
        "User-Agent": user_agent,
        "Accept": "*/*",
        # Ask for the uncompressed page so marker checks see plain text.
        "Accept-Encoding": "identity",
    })
    started = time.monotonic()
    try:
        try:
            response = urllib.request.urlopen(request, timeout=timeout)
        except urllib.error.HTTPError as err:
            response = err  # a 4xx/5xx is still a response we can describe
        with response:
            raw = response.read()
            headers = response.headers
            result["status"] = response.status
            result["final_url"] = response.geturl()
            result["content_type"] = headers.get("Content-Type", "") or ""
    except Exception as err:  # DNS, TLS, timeout, truncated body, too many redirects
        result["ms"] = int((time.monotonic() - started) * 1000)
        result["error"] = f"{type(err).__name__}: {err}"
        return result

    result["ms"] = int((time.monotonic() - started) * 1000)
    result["bytes"] = len(raw)
    body, problem = decode_body(raw, headers)
    result["body"] = body or ""
    if problem:
        result["error"] = problem
    return result


def decode_body(raw, headers):
    """Undo any transfer compression and decode to text. Returns (text, problem)."""
    encoding = (headers.get("Content-Encoding") or "").strip().lower()
    try:
        if encoding == "gzip":
            raw = gzip.decompress(raw)
        elif encoding == "deflate":
            try:
                raw = zlib.decompress(raw)
            except zlib.error:  # a few servers send raw deflate
                raw = zlib.decompress(raw, -zlib.MAX_WBITS)
        elif encoding not in ("", "identity"):
            return "", f"unsupported Content-Encoding '{encoding}'"
    except (OSError, zlib.error) as err:
        return "", f"could not decode {encoding} body: {err}"
    charset = headers.get_content_charset() or "utf-8"
    return raw.decode(charset, errors="replace"), None


def evaluate(target, result):
    """Compare one response against what the target expects. Returns problems."""
    if result["error"]:
        return [result["error"]]

    problems = []
    expected_status = target.get("expect_status", 200)
    if result["status"] != expected_status:
        problems.append(f"HTTP {result['status']} (expected {expected_status})")
    expected_url = target.get("final_url")
    if expected_url and result["final_url"] != expected_url:
        problems.append(f"redirected to {result['final_url']} (expected {expected_url})")
    expected_type = target.get("content_type_contains")
    if expected_type and expected_type.lower() not in result["content_type"].lower():
        problems.append(
            f"content-type '{result['content_type']}' (expected it to contain '{expected_type}')")
    minimum = target.get("min_bytes")
    if minimum is not None and result["bytes"] < minimum:
        problems.append(f"only {result['bytes']} bytes (expected at least {minimum})")

    # Markers only say something about a page that otherwise looks healthy, so
    # a 404 or 500 is reported on its own rather than with a pile of extras.
    if result["status"] == expected_status:
        for marker in target.get("markers", []):
            if marker not in result["body"]:
                problems.append(f'missing marker "{marker}"')
    return problems


def run_checks(config):
    """Fetch and evaluate every target. Returns a list of check dicts."""
    user_agent = config.get("user_agent", DEFAULT_USER_AGENT)
    timeout = config.get("timeout_seconds", 30)
    checks = []
    for target in config["targets"]:
        result = fetch(target["url"], user_agent, timeout)
        problems = evaluate(target, result)
        checks.append({
            "name": target["name"],
            "target": target,
            "result": result,
            "problems": problems,
            "ok": not problems,
        })
    return checks


# ------------------------------------------------------------------- run state

class StateStore:
    """Remembers each target's up/down state between runs (small JSON file)."""

    def __init__(self, path):
        self.path = Path(path)
        self.data = {"version": 1, "targets": {}}
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as handle:
                data = json.load(handle)
            if isinstance(data, dict) and isinstance(data.get("targets"), dict):
                self.data = data
        except (OSError, ValueError):
            pass  # missing or corrupt state = start fresh

    def _save(self):
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=1, sort_keys=True)
            tmp.replace(self.path)
        except OSError as err:
            print(f"warning: cannot write state file {self.path}: {err}", file=sys.stderr)

    def get(self, name):
        entry = self.data["targets"].setdefault(
            name, {"status": "up", "fails": 0, "since": None})
        return entry

    def record_failure(self, name, threshold):
        """Count one failure. Returns True the moment the target goes 'down'."""
        entry = self.get(name)
        entry["fails"] = int(entry.get("fails", 0)) + 1
        if entry["status"] != "down" and entry["fails"] >= threshold:
            entry["status"] = "down"
            entry["since"] = now_utc()
            self._save()
            return True
        self._save()
        return False

    def record_success(self, name):
        """Count one success. Returns True the moment the target recovers."""
        entry = self.get(name)
        recovered = entry.get("status") == "down"
        entry["fails"] = 0
        entry["status"] = "up"
        if recovered:
            entry["since"] = now_utc()
            self._save()
            return True
        self._save()
        return False

    def down_names(self):
        return [n for n, t in self.data["targets"].items() if t.get("status") == "down"]


# -------------------------------------------------------------------- alerting

def http_get(url, timeout):
    """One plain GET. Returns (ok, description)."""
    try:
        with urllib.request.urlopen(
                urllib.request.Request(url, headers={"User-Agent": DEFAULT_USER_AGENT}),
                timeout=timeout) as response:
            return True, f"HTTP {response.status}"
    except Exception as err:  # noqa: BLE001 - any failure just means "ping did not arrive"
        return False, f"{type(err).__name__}: {err}"


def send_telegram(token, chat_id, text):
    """Post a message with the Bot API. Returns (ok, description)."""
    url = f"https://api.telegram.org/bot{token}/sendMessage"
    data = urllib.parse.urlencode({
        "chat_id": chat_id,
        "text": text,
        "disable_web_page_preview": "true",
    }).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="POST")
    try:
        with urllib.request.urlopen(request, timeout=ALERT_TIMEOUT) as response:
            reply = json.loads(response.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as err:
        return False, f"HTTP {err.code}: {err.read().decode('utf-8', errors='replace')[:200]}"
    except Exception as err:  # noqa: BLE001
        return False, f"{type(err).__name__}: {err}"
    if reply.get("ok"):
        return True, "ok"
    return False, f"Telegram rejected the message: {reply.get('description')}"


def build_email(subject, body, from_addr, to_addrs):
    """Assemble the message (kept separate from sending so tests can inspect it)."""
    message = EmailMessage()
    message["Subject"] = subject
    message["From"] = from_addr
    message["To"] = ", ".join(to_addrs)
    message.set_content(body)
    return message


def send_email(env, subject, body):
    """Send via SMTP. Returns None if email is not configured, else (ok, detail)."""
    host = setting(env, "SMTP_HOST")
    if not host:
        return None
    try:
        port = int(setting(env, "SMTP_PORT", "587"))
    except ValueError:
        return (False, f"bad SMTP_PORT '{setting(env, 'SMTP_PORT')}'")
    user = setting(env, "SMTP_USER")
    password = setting(env, "SMTP_PASS")
    from_addr = setting(env, "ALERT_EMAIL_FROM", user)
    to_addrs = [a.strip() for a in
                setting(env, "ALERT_EMAIL_TO").replace(";", ",").split(",") if a.strip()]
    if not from_addr or not to_addrs:
        return (False, "SMTP configured but ALERT_EMAIL_FROM / ALERT_EMAIL_TO missing")

    message = build_email(subject, body, from_addr, to_addrs)
    try:
        if port == 465:  # implicit TLS from the first byte
            with smtplib.SMTP_SSL(host, port, timeout=ALERT_TIMEOUT) as smtp:
                if user and password:
                    smtp.login(user, password)
                smtp.send_message(message)
        else:  # 587 / 25: plaintext connect, then STARTTLS
            with smtplib.SMTP(host, port, timeout=ALERT_TIMEOUT) as smtp:
                smtp.ehlo()
                if setting(env, "SMTP_STARTTLS", "1") != "0":
                    smtp.starttls()
                if user and password:
                    smtp.login(user, password)
                smtp.send_message(message)
        return (True, f"sent to {len(to_addrs)} recipient(s)")
    except Exception as err:  # noqa: BLE001
        return (False, f"{type(err).__name__}: {err}")


def ping_healthchecks(base_url, failed):
    """Tell the dead-man's switch that this run happened (and how it went)."""
    return http_get(base_url.rstrip("/") + ("/fail" if failed else ""), ALERT_TIMEOUT)


# -------------------------------------------------------------------- messages

def failure_message(failing, new_downs, passed, checked_at):
    lines = [f"[watchdog] CHECKS FAILING on {socket.gethostname()} - "
             f"{len(failing)} of {len(failing) + len(passed)} checks ({checked_at})", ""]
    for name, target, problems in failing:
        mark = "  <-- NEW, just went down" if name in new_downs else ""
        lines.append(f"{name}{mark} - {target['url']}")
        for problem in problems:
            lines.append(f"  {problem}")
        lines.append("")
    if passed:
        lines.append("Passed: " + ", ".join(passed))
    return "\n".join(lines)


def recovery_message(recovered, checked_at):
    return (f"[watchdog] RECOVERED on {socket.gethostname()} ({checked_at}): "
            f"{', '.join(recovered)} - all markers present again.")


def digest_message(checks, state, checked_at):
    failing = [c for c in checks if c["problems"]]
    down_in_state = state.down_names()
    lines = [f"[watchdog] Daily report - {checked_at} - {socket.gethostname()}", ""]
    if failing:
        lines.append(f"{len(failing)} of {len(checks)} checks FAILING:")
        for check in failing:
            lines.append(f"  {check['name']} - {check['target']['url']}")
            for problem in check["problems"]:
                lines.append(f"    {problem}")
    else:
        lines.append(f"All {len(checks)} checks passed.")
    if down_in_state:
        lines.append(f"Still marked down in state: {', '.join(down_in_state)}")
    lines.append("")
    lines.append("Layers: UptimeRobot (primary) | canary (this) | pagediff | Healthchecks")
    return "\n".join(lines)


# ---------------------------------------------------------------------- logging

class Log:
    """Writes one plain-text line per check to the log file and to stdout."""

    def __init__(self, path):
        self.path = path
        self.file = None
        if path:
            try:
                path.parent.mkdir(parents=True, exist_ok=True)
                self.rotate_if_needed()
                self.file = open(path, "a", encoding="utf-8")
            except OSError as err:
                print(f"warning: cannot write log file {path}: {err}", file=sys.stderr)

    def rotate_if_needed(self):
        try:
            if self.path.stat().st_size > LOG_MAX_BYTES:
                self.path.replace(self.path.with_suffix(".log.1"))
        except OSError:
            pass

    def write(self, line):
        print(line)
        if self.file:
            self.file.write(line + "\n")
            self.file.flush()

    def close(self):
        if self.file:
            self.file.close()


def now_utc():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def status_part(result):
    return str(result["status"]) if result["status"] is not None else "---"


def log_check(log, check):
    """One plain-text line per target, same shape as the daily summary lines."""
    detail = "; ".join(check["problems"])
    log.write(f"{now_utc()}  {'FAIL' if check['problems'] else 'OK':<4}  "
              f"{check['name']:<{NAME_WIDTH}} {status_part(check['result'])}  "
              f"{check['result']['ms']:>6} ms  {check['result']['bytes']:>8} B  "
              f"{check['result']['final_url']}" + (f"  -- {detail}" if detail else ""))


def log_alert(log, channel, ok, detail):
    log.write(f"{now_utc()}         {channel}: {'sent' if ok else 'FAILED: ' + detail}")


# ------------------------------------------------------------------------ runs

def deliver_alerts(env, log, subject, body, dry_run):
    """Send one message through every configured channel. Returns True if any sent."""
    if dry_run:
        log.write(f"{now_utc()}         dry run: alerts suppressed "
                  f"(would send: {subject})")
        return False
    sent_any = False
    configured_any = False
    token = setting(env, "TELEGRAM_BOT_TOKEN")
    chat_id = setting(env, "TELEGRAM_CHAT_ID")
    if token and chat_id:
        configured_any = True
        ok, detail = send_telegram(token, chat_id, f"{subject}\n\n{body}")
        log_alert(log, "telegram", ok, detail)
        sent_any = sent_any or ok
    email_result = send_email(env, subject, body)
    if email_result is not None:
        configured_any = True
        ok, detail = email_result
        log_alert(log, "email", ok, detail)
        sent_any = sent_any or ok
    if not configured_any:
        log.write(f"{now_utc()}         NO ALERT SENT: no alert channels configured "
                  "(set TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID or SMTP_* in .env)")
    return sent_any


def run_once(args, env, config):
    """One full pass: check everything, update state, alert on transitions."""
    log_path = args.log or Path(setting(env, "CANARY_LOG_FILE", DEFAULT_LOG_FILE))
    state_path = args.state_file or Path(setting(env, "CANARY_STATE_FILE", DEFAULT_STATE_FILE))
    log = Log(log_path)
    try:
        threshold = int(config.get("consecutive_failures", 2))
        state = StateStore(state_path)
        checks = run_checks(config)
        for check in checks:
            log_check(log, check)

        new_downs, recoveries = [], []
        for check in checks:
            if check["problems"]:
                if state.record_failure(check["name"], threshold):
                    new_downs.append(check["name"])
            elif state.record_success(check["name"]):
                recoveries.append(check["name"])
        for name in new_downs:
            log.write(f"{now_utc()}  STATE {name}: up -> down "
                      f"({threshold} consecutive failures)")
        for name in recoveries:
            log.write(f"{now_utc()}  STATE {name}: down -> up (recovered)")

        failing = [c for c in checks if c["problems"]]
        passed = [c["name"] for c in checks if not c["problems"]]
        checked_at = now_utc()

        if not args.digest:
            heartbeat = setting(env, "HEALTHCHECK_PING_URL")
            if heartbeat:
                ok, detail = ping_healthchecks(heartbeat, failed=bool(failing))
                log.write(f"{now_utc()}         heartbeat: "
                          f"{'pinged' + (' (/fail)' if failing else '') if ok else 'FAILED: ' + detail}")

        if args.digest:
            subject = (f"[watchdog] daily report - {len(failing)} failing"
                       if failing else f"[watchdog] daily report - all {len(checks)} OK")
            body = digest_message(checks, state, checked_at)
            log.write(f"{now_utc()}  RESULT DIGEST  {len(failing)} failing, "
                      f"{len(passed)} OK")
            deliver_alerts(env, log, subject, body, args.dry_run)
            daily_hb = setting(env, "HEALTHCHECK_DAILY_URL")
            if daily_hb:
                ok, detail = ping_healthchecks(daily_hb, failed=bool(failing))
                log.write(f"{now_utc()}         daily heartbeat: "
                          f"{'pinged' if ok else 'FAILED: ' + detail}")
            return 1 if failing else 0

        if new_downs:
            subject = f"[watchdog] DOWN: {', '.join(new_downs)}"
            body = failure_message(
                [(c["name"], c["target"], c["problems"]) for c in failing],
                set(new_downs), passed, checked_at)
            log.write(f"{now_utc()}  RESULT FAIL  {len(failing)} of {len(checks)} "
                      f"checks failing; DOWN alert for {', '.join(new_downs)}")
            deliver_alerts(env, log, subject, body, args.dry_run)
        elif recoveries:
            subject = f"[watchdog] RECOVERED: {', '.join(recoveries)}"
            body = recovery_message(recoveries, checked_at)
            log.write(f"{now_utc()}  RESULT OK    all {len(checks)} checks passed; "
                      f"RECOVERY alert for {', '.join(recoveries)}")
            deliver_alerts(env, log, subject, body, args.dry_run)
        elif failing:
            log.write(f"{now_utc()}  RESULT FAIL  {len(failing)} of {len(checks)} "
                      f"checks failing (no alert yet - waiting for "
                      f"{threshold} consecutive failures)")
        else:
            log.write(f"{now_utc()}  RESULT OK    all {len(checks)} checks passed")
        return 1 if failing else 0
    except Exception as err:  # noqa: BLE001 - never die without leaving a trace
        message = f"{now_utc()}  ERROR canary crashed: {type(err).__name__}: {err}"
        try:
            log.write(message)
        except Exception:  # noqa: BLE001
            pass
        print(message, file=sys.stderr)
        return 2
    finally:
        log.close()


def run_forever(args, env):
    """--loop mode: stay resident, reload the config every cycle."""
    interval = max(60, args.interval)
    print(f"canary loop started: every {interval}s, Ctrl+C to stop", flush=True)
    while True:
        try:
            config = load_config(args.config)
            run_once(args, env, config)
        except (OSError, ValueError) as err:
            print(f"{now_utc()}  ERROR bad config, retrying next cycle: {err}",
                  file=sys.stderr)
        except Exception as err:  # noqa: BLE001 - a crash must not kill the loop
            print(f"{now_utc()}  ERROR loop iteration failed: "
                  f"{type(err).__name__}: {err}", file=sys.stderr)
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            print("canary loop stopped", flush=True)
            return 0


# ------------------------------------------------------------------------- main

def parse_args(argv):
    parser = argparse.ArgumentParser(
        description="Check that key pages really render, alert on state changes.")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG,
                        help=f"target list (default: {DEFAULT_CONFIG})")
    parser.add_argument("--env-file", type=Path, default=DEFAULT_ENV_FILE,
                        help=f"secrets file (default: {DEFAULT_ENV_FILE})")
    parser.add_argument("--log", type=Path, default=None,
                        help=f"log file (default: $CANARY_LOG_FILE or {DEFAULT_LOG_FILE})")
    parser.add_argument("--state-file", type=Path, default=None,
                        help=f"state file (default: $CANARY_STATE_FILE or {DEFAULT_STATE_FILE})")
    parser.add_argument("--loop", action="store_true",
                        help="stay resident and re-check every --interval seconds")
    parser.add_argument("--interval", type=int, default=900,
                        help="seconds between checks in --loop mode (min 60, default 900)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="send no alerts")
    mode.add_argument("--digest", action="store_true",
                      help="send a daily summary through every channel")
    mode.add_argument("--test-alert", action="store_true",
                      help="send a test message through every alert channel and exit")
    return parser.parse_args(argv)


def main(argv):
    args = parse_args(argv)
    env = load_env_file(args.env_file)

    if args.test_alert:
        print("alert channels: "
              f"telegram={'configured' if setting(env, 'TELEGRAM_BOT_TOKEN') and setting(env, 'TELEGRAM_CHAT_ID') else 'NOT configured'}, "
              f"email={'configured' if setting(env, 'SMTP_HOST') else 'NOT configured'}, "
              f"heartbeat={'configured' if setting(env, 'HEALTHCHECK_PING_URL') else 'not configured'}")
        text = (f"[watchdog] test alert from {socket.gethostname()} at {now_utc()} - "
                "alerting works. Nothing is wrong.")
        results = []
        token, chat_id = setting(env, "TELEGRAM_BOT_TOKEN"), setting(env, "TELEGRAM_CHAT_ID")
        if token and chat_id:
            results.append(("telegram", *send_telegram(token, chat_id, text)))
        email_result = send_email(env, "[watchdog] test alert", text)
        if email_result is not None:
            results.append(("email", *email_result))
        heartbeat = setting(env, "HEALTHCHECK_PING_URL")
        if heartbeat:
            results.append(("heartbeat ping", *ping_healthchecks(heartbeat, failed=False)))
        if not results:
            print("nothing to test: set TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID, SMTP_HOST, "
                  "or HEALTHCHECK_PING_URL in the .env file")
            return 2
        ok_all = True
        for channel, ok, detail in results:
            print(f"{channel}: {'sent' if ok else 'FAILED'} ({detail})")
            ok_all = ok_all and ok
        return 0 if ok_all else 1

    if args.loop:
        return run_forever(args, env)

    try:
        config = load_config(args.config)
    except (OSError, ValueError) as err:
        print(f"error: cannot read target list: {err}", file=sys.stderr)
        return 2
    return run_once(args, env, config)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
