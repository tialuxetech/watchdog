#!/usr/bin/env python3
"""pagediff.py - catch silent content changes that still return HTTP 200.

UptimeRobot and the canary both pass a page that ANSWERS; neither asks whether
the answer is still the SAME page. This module does: every canary run feeds it
the fetched bodies, it normalizes away the parts of the HTML that change on
their own (see the probe notes below), and alerts when the real content moves.

Volatile constructs measured on the live site (2026-11-28, homepage cached vs
cache-busted regeneration - after normalization the two are byte-identical):
  - WP-Optimize cache footer comment (timestamp / "not served from cache")
  - <meta name="ti-site-data"> - base64 blob that echoes the request URL
  - _wp_http_referer hidden input - echoes the request path/query
  - rotating nonces (fluentformnonce, "nonce":..., _wpnonce=)
  - smush_detector's previous_data_version / previous_data_hash
  - the intermittent <link rel="preload" data-smush-preload> tag

Storage (under $PAGEDIFF_DIR, default <repo>/state):
  pagediff.json          per-page baseline sha + sizes (tiny)
  snapshots/<page>.html.gz   the normalized page itself, for diff summaries

A change is only believed after one confirming re-fetch (guards against
fetching while the site's cache is mid-regeneration). Every confirmed change
alerts ONCE and becomes the new baseline - a legitimate content edit stops
alerting immediately; the next edit alerts again.

Standard library only; alerting is borrowed from canary.py.
"""

import difflib
import gzip
import json
import re
import time
from pathlib import Path

SNAP_DIR_NAME = "snapshots"
STORE_NAME = "pagediff.json"
STORE_VERSION = 4                 # bump when normalize() changes meaning: old baselines
                                  # (sha computed under different rules) are silently rebuilt
MIN_BODY_BYTES = 200              # below this a body is an error page, not content
MAX_SNAPSHOT_BYTES = 2 * 1024 * 1024
ALERT_COOLDOWN_SECONDS = 30 * 60  # per page: after an alert, further confirmed changes
                                  # within this window update the baseline SILENTLY, so a
                                  # churning page can never flood the alert channel
MAX_ALERTS_PER_HOUR = 10          # global budget: beyond this, changes are logged but
                                  # not sent, so real DOWN/RECOVERY alerts stay visible

# (pattern, replacement) applied in order. Keep these anchored to the specific
# plugin constructs - a broad rule could hide a real change.
VOLATILE = [
    # WP-Optimize cache footer comment (timestamp vs "not served from cache")
    (re.compile(r"<!--[^>]*WP-?\s?Optimize[^>]*-->\s*"), ""),
    # ti-site-data meta: base64 blob that echoes the request URL
    (re.compile(r'(<meta\s+name="ti-site-data"\s+content=")[^"]*(")'), r"\1\2"),
    # _wp_http_referer hidden input echoes the request path/query (both quote styles)
    (re.compile(r'(name=["\']_wp_http_referer["\']\s+value=)["\'][^"\']*["\']'), r"\1''"),
    # rotating nonces, JSON style and input style
    (re.compile(r'("nonce"\s*:\s*")[0-9a-fA-F]+(")'), r"\1\2"),
    (re.compile(r'(fluentformnonce"\s+value=")[0-9a-fA-F]+(")'), r"\1\2"),
    (re.compile(r"(_wpnonce=)[0-9a-fA-F]+"), r"\1"),
    # smush_detector's self-reported state differs between cache hits and misses
    (re.compile(r'("previous_data_version"\s*:\s*")[^"]*(")'), r"\1\2"),
    (re.compile(r'("previous_data_hash"\s*:\s*")[^"]*(")'), r"\1\2"),
    # the intermittent image-preload tag (present on cache hits, absent on regen)
    (re.compile(r"<link[^>]*data-smush-preload[^>]*>\s*"), ""),
    # Elementor/WP asset version stamps (?ver=...) churn on their own -
    # measured 2026-11-28: hex timestamps changed twice in 20 minutes across
    # 40+ pages, flooding the diff; measured 2026-11-30: an Elementor Pro
    # update bumped the PLUGIN-VERSION stamps (?ver=.4.1 -> .4.2) site-wide,
    # firing the budget again. Both are cache-busters, not content (the value
    # is a timestamp or a plugin version); the CSS files themselves are
    # guarded by the canary's stylesheet rules. So strip the whole value,
    # whatever its shape. (href comes in both quote styles on the live site.)
    (re.compile(r'((?:href|src)=["\'][^"\']*\.(?:css|js)\?ver=)[^"\']*'), r"\1"),
    # FileBird gallery's inline <style> block appears on some responses and
    # not others - measured 2026-11-29 from GitHub's runners: ~half the pages
    # gained this exact ~1 KB static block between two runs 11 min apart. Its
    # content never varies, so it carries no signal.
    (re.compile(r'<style id=["\']filebird-block-filebird-gallery-style-inline-css'
                r'["\']>.*?</style>\s*', re.DOTALL), ""),
]


def normalize(body):
    """Strip the constructs that change on their own. Everything else counts."""
    text = body
    for pattern, replacement in VOLATILE:
        text = pattern.sub(replacement, text)
    return text


def sha(text):
    import hashlib
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def safe_name(name):
    import re as _re
    return _re.sub(r"[^A-Za-z0-9_.-]", "_", name)[:80]


def summarize_diff(old_text, new_text, max_lines=6, max_chars=1100):
    """A human summary: +/- counts and the first meaningful changed lines."""
    diff = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(),
                                     n=0, lineterm=""))
    added = sum(1 for line in diff if line.startswith("+") and not line.startswith("+++"))
    removed = sum(1 for line in diff if line.startswith("-") and not line.startswith("---"))
    samples = []
    for line in diff:
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            text = line[1:].strip()
            if len(text) >= 6:            # skip whitespace-only shuffles
                samples.append(("+" if line[0] == "+" else "-") + " " + text[:140])
        if len(samples) >= max_lines:
            break
    out = f"{added} lines added, {removed} removed"
    if samples:
        out += "\n" + "\n".join(samples)
    return out[:max_chars]


class Store:
    """The baseline table + gzipped normalized snapshots, under $PAGEDIFF_DIR."""

    def __init__(self, state_dir):
        self.dir = Path(state_dir)
        self.snaps = self.dir / SNAP_DIR_NAME
        self.path = self.dir / STORE_NAME
        self.data = {"version": STORE_VERSION, "pages": {}, "alert_log": []}
        self.snaps.mkdir(parents=True, exist_ok=True)
        try:
            with open(self.path, encoding="utf-8") as handle:
                loaded = json.load(handle)
            if (isinstance(loaded, dict) and isinstance(loaded.get("pages"), dict)
                    and loaded.get("version") == STORE_VERSION):
                self.data = loaded
                self.data.setdefault("alert_log", [])
        except (OSError, ValueError):
            pass  # first run or corrupt store: start fresh
        # a version bump means baselines were computed under different rules -
        # keep nothing: every page re-baselines silently, nobody gets spammed
        if self.data.get("version") != STORE_VERSION:
            self.data = {"version": STORE_VERSION, "pages": {}, "alert_log": []}

    def page(self, name):
        return self.data["pages"].setdefault(
            name, {"url": "", "sha": "", "norm_size": 0, "checked": "", "changes": 0})

    def read_snapshot(self, name):
        try:
            with gzip.open(self.snaps / (safe_name(name) + ".html.gz"),
                           "rt", encoding="utf-8") as handle:
                return handle.read()
        except (OSError, ValueError):
            return None

    def write_snapshot(self, name, text):
        path = self.snaps / (safe_name(name) + ".html.gz")
        try:
            with gzip.open(path, "wt", encoding="utf-8", compresslevel=6) as handle:
                handle.write(text[:MAX_SNAPSHOT_BYTES])
        except OSError:
            pass

    def save(self):
        try:
            tmp = self.path.with_suffix(".tmp")
            with open(tmp, "w", encoding="utf-8") as handle:
                json.dump(self.data, handle, indent=1, sort_keys=True)
            tmp.replace(self.path)
        except OSError:
            pass


def _now():
    import canary
    return canary.now_utc()


def observe(checks, *, config, env, log, state_dir, dry_run, memory_ok=True):
    """Feed one canary run's successful page checks through the differ.

    Returns the names of pages whose confirmed change produced an alert.
    Baselines are recorded silently on first sight; a change is confirmed by
    one fresh re-fetch before it is believed.
    """
    import canary

    state_dir = Path(state_dir)
    store = Store(state_dir)
    confirmed = []

    for check in checks:
        name = check["name"]
        body = check["result"].get("body") or ""
        if not check["ok"] or len(body) < MIN_BODY_BYTES:
            continue
        norm = normalize(body)
        digest = sha(norm)
        entry = store.page(name)
        entry["url"] = check["target"]["url"]

        if not entry["sha"]:
            # first sight: record the baseline, never alert
            entry["sha"], entry["norm_size"] = digest, len(norm)
            entry["checked"] = _now()
            store.write_snapshot(name, norm)
            continue

        if digest == entry["sha"]:
            continue

        # The hash moved. Confirm with a fresh fetch before believing it -
        # the site's cache may have been mid-regeneration during the run.
        refetch = canary.fetch(entry["url"],
                               config.get("user_agent", canary.DEFAULT_USER_AGENT),
                               int(config.get("timeout_seconds", 30)))
        if refetch.get("error") or len(refetch.get("body") or "") < MIN_BODY_BYTES:
            continue  # couldn't confirm; keep the old baseline and try next tick
        refetch_norm = normalize(refetch["body"])
        refetch_sha = sha(refetch_norm)
        if refetch_sha == entry["sha"]:
            continue  # blip: baseline stands

        old_text = store.read_snapshot(name) or ""
        summary = summarize_diff(old_text, refetch_norm)

        # Rate limiting: a page that just alerted stays quiet for a while, and
        # the channel as a whole has an hourly budget - a burst of changes must
        # never bury the DOWN/RECOVERY alerts.
        now = time.time()
        last_alert = entry.get("last_alert", 0)
        budget = [ts for ts in store.data.get("alert_log", []) if now - ts < 3600]
        store.data["alert_log"] = budget
        if now - last_alert < ALERT_COOLDOWN_SECONDS:
            log.write(f"{_now()}  PAGEDIFF {name}: changed again within the "
                      f"cooldown - baseline updated silently")
        elif len(budget) >= MAX_ALERTS_PER_HOUR:
            log.write(f"{_now()}  PAGEDIFF {name}: changed (alert budget reached - "
                      "logged only, see the diff summary below)")
            log.write("  " + summary.replace("\n", " | ")[:300])
        else:
            subject = f"🟠 [watchdog] CONTENT CHANGED: {name}"
            body_text = (f"🟠 [watchdog] page content changed: {name} ({entry['url']})\n"
                         f"{summary}\n\n"
                         "If the page looks fine this was the new baseline; the next "
                         "real change will alert again.")
            canary.deliver_alerts(env, log, subject, body_text, dry_run)
            store.data["alert_log"] = budget + [now]
            confirmed.append(name)
        entry["last_alert"] = now
        log.write(f"{_now()}  PAGEDIFF {name}: content changed "
                  f"({len(old_text)} -> {len(refetch_norm)} norm bytes)"
                  f"{' [alerts suppressed: dry run]' if dry_run else ''}")
        entry["sha"], entry["norm_size"] = refetch_sha, len(refetch_norm)
        entry["checked"] = _now()
        entry["changes"] = int(entry.get("changes", 0)) + 1
        store.write_snapshot(name, refetch_norm)

    store.save()
    return confirmed
