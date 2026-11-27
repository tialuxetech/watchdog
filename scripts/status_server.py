#!/usr/bin/env python3
"""Status page for the mallardroofing.com watchdog.

Serves a polished, screenshot-friendly dashboard on the server's public port:
  /                  the page (light + dark mode, phone-friendly)
  /api/status.json   the raw state, for anything that wants to consume it
  /healthz           "ok", for probes

Data source: state/canary-state.json, written by the canary on every check
(per-target status, latest result, hourly ok/fail buckets). Read fresh on
every request; nothing here is cached, so the page is always current.

Standard library only. Run:  python scripts/status_server.py  (PORT env wins)
"""

import html
import json
import os
import re
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
STATE_FILE = REPO_DIR / "state" / "canary-state.json"
LOG_FILE = REPO_DIR / "state" / "canary.log"
DEFAULT_PORT = 26464

STATE_LINE = re.compile(
    r"^(?P<at>\S+)  STATE (?P<name>.+?): (?P<from>up|down) -> (?P<to>up|down)")


def utcnow():
    return datetime.now(timezone.utc)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return None


def recent_events(limit=12):
    """The latest up->down / down->up lines from the canary log, newest first."""
    if not LOG_FILE.exists():
        return []
    try:
        lines = LOG_FILE.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    events = []
    for line in reversed(lines):
        match = STATE_LINE.match(line)
        if match:
            events.append({
                "at": match.group("at"),
                "name": match.group("name"),
                "to": match.group("to"),
            })
            if len(events) >= limit:
                break
    return events


def hours(n=24):
    """The last n UTC hour keys, oldest first: 2026-11-27T17:00:00Z."""
    base = utcnow().replace(minute=0, second=0, microsecond=0)
    return [(base - timedelta(hours=i)).strftime("%Y-%m-%dT%H:00:00Z")
            for i in range(n - 1, -1, -1)]


def esc(text):
    return html.escape(str(text), quote=True)


def summarize():
    """Everything the template needs, computed from the state file."""
    state = load_state()
    if not state:
        return {"ready": False}
    targets = state.get("targets", {})
    clock = hours(24)
    pages = []
    for name, entry in sorted(targets.items()):
        hist = entry.get("hist", {})
        bars, ok, fail = [], 0, 0
        for hour in clock:
            o, f = hist.get(hour, [0, 0])
            ok, fail = ok + o, fail + f
            bars.append("up" if (o and not f) else "down" if (f and not o)
                        else "mixed" if (o or f) else "none")
        total = ok + fail
        pages.append({
            "name": name,
            "url": entry.get("url", ""),
            "status": entry.get("status", "up"),
            "failing": int(entry.get("fails", 0)),
            "last_ok": entry.get("last_ok", True),
            "last_ms": entry.get("last_ms"),
            "last_at": entry.get("last_at", ""),
            "every": entry.get("every", 900),
            "uptime": round(100 * ok / total) if total else None,
            "bars": bars,
        })
    down = [p for p in pages if p["status"] == "down"]
    degraded = [p for p in pages if p["status"] != "down" and p["failing"] > 0]
    return {
        "ready": True,
        "pages": pages,
        "down": down,
        "degraded": degraded,
        "events": recent_events(),
        "generated_at": utcnow().strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


PAGE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="refresh" content="30">
<title>Mallard Roofing · Site Status</title>
<style>
:root{
  --bg:#f5f7fa; --card:#ffffff; --ink:#1a2332; --muted:#64748b;
  --line:#e2e8f0; --green:#16a34a; --green-bg:#dcfce7; --red:#dc2626;
  --red-bg:#fee2e2; --amber:#d97706; --amber-bg:#fef3c7; --grey:#cbd5e1;
  --accent:#0f766e; --shadow:0 1px 3px rgba(15,23,42,.08),0 8px 24px rgba(15,23,42,.06);
}
@media (prefers-color-scheme:dark){
  :root{ --bg:#0b1220; --card:#111a2c; --ink:#e2e8f0; --muted:#94a3b8;
    --line:#1e293b; --green:#4ade80; --green-bg:#052e16; --red:#f87171;
    --red-bg:#450a0a; --amber:#fbbf24; --amber-bg:#451a03; --grey:#334155;
    --accent:#2dd4bf; --shadow:0 1px 3px rgba(0,0,0,.4),0 8px 24px rgba(0,0,0,.3);}
}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased}
.wrap{max-width:1060px;margin:0 auto;padding:28px 20px 48px}
header{display:flex;align-items:baseline;justify-content:space-between;gap:12px;flex-wrap:wrap}
h1{font-size:22px;margin:0;letter-spacing:-.01em}
h1 .sep{color:var(--accent)}
.updated{color:var(--muted);font-size:13px;text-align:right}
.banner{margin:20px 0 8px;padding:18px 22px;border-radius:14px;font-size:17px;
  font-weight:600;display:flex;align-items:center;gap:12px;box-shadow:var(--shadow)}
.banner small{font-weight:400;color:var(--muted);font-size:13px;margin-left:auto;text-align:right}
.banner.ok{background:var(--green-bg);color:var(--green)}
.banner.bad{background:var(--red-bg);color:var(--red)}
.banner.warn{background:var(--amber-bg);color:var(--amber)}
.pulse{width:12px;height:12px;border-radius:50%;flex:none;animation:pulse 2s infinite;
  background:currentColor}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.4}}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));gap:14px;margin-top:20px}
.card{background:var(--card);border:1px solid var(--line);border-radius:12px;
  padding:14px 16px;box-shadow:var(--shadow)}
.card .row{display:flex;align-items:center;gap:10px}
.card h3{font-size:14.5px;margin:0;font-weight:600;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.card .pill{margin-left:auto;font-size:11px;color:var(--muted);border:1px solid var(--line);
  border-radius:999px;padding:1px 9px;flex:none}
.card a{color:inherit;text-decoration:none}
.card a:hover{text-decoration:underline}
.card .meta{display:flex;gap:14px;color:var(--muted);font-size:12.5px;margin:7px 0 9px;flex-wrap:wrap}
.card .meta b{color:var(--ink);font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.dot.up{background:var(--green)} .dot.down{background:var(--red)}
.dot.warn{background:var(--amber)}
.bars{display:flex;gap:3px;height:26px}
.bars span{flex:1;border-radius:3px;background:var(--grey);min-width:4px}
.bars .up{background:var(--green)} .bars .down{background:var(--red)}
.bars .mixed{background:var(--amber)}
.legend{display:flex;gap:16px;margin:14px 2px 0;color:var(--muted);font-size:12px;
  align-items:center;flex-wrap:wrap}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block;margin-right:5px;
  vertical-align:-1px}
section h2{font-size:14px;margin:30px 0 10px;color:var(--muted);font-weight:600;
  text-transform:uppercase;letter-spacing:.05em}
.events{background:var(--card);border:1px solid var(--line);border-radius:12px;
  box-shadow:var(--shadow);overflow:hidden}
.event{display:flex;gap:12px;padding:10px 16px;border-top:1px solid var(--line);
  font-size:13.5px;align-items:center}
.event:first-child{border-top:none}
.event .when{color:var(--muted);font-size:12px;flex:none;width:150px}
.event .badge{font-size:11px;font-weight:700;border-radius:999px;padding:2px 10px;flex:none}
.event .badge.down{background:var(--red-bg);color:var(--red)}
.event .badge.up{background:var(--green-bg);color:var(--green)}
footer{margin-top:36px;color:var(--muted);font-size:12.5px;text-align:center}
@media (max-width:560px){ .wrap{padding:20px 14px 36px}
  .banner{flex-direction:column;align-items:flex-start} .banner small{margin-left:0;text-align:left}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>Mallard Roofing <span class="sep">·</span> Site Status</h1>
  <div class="updated">checks every 60–900 s · page refreshes itself every 30 s<br>
  loaded: __GENERATED__ UTC</div>
</header>
__BANNER__
__CONTENT__
<footer>Mallard watchdog on se5.nodaroo.fun — independent of UptimeRobot (which stays primary) ·
watch-the-watcher: Healthchecks.io</footer>
</div>
</body></html>"""


def render(data):
    generated = utcnow().strftime("%Y-%m-%d %H:%M:%S")
    if not data.get("ready"):
        content = ('<section><h2>Starting up</h2><div class="events">'
                   '<div class="event">The watcher has not completed a check yet. '
                   "This page fills in within a minute or two.</div></div></section>")
        return PAGE.replace("__BANNER__", "").replace("__CONTENT__", content) \
                   .replace("__GENERATED__", generated)

    down, degraded, pages = data["down"], data["degraded"], data["pages"]
    if down:
        names = ", ".join(esc(p["name"]) for p in down[:6]) + ("…" if len(down) > 6 else "")
        banner = (f'<div class="banner bad"><span class="pulse"></span>'
                  f'{len(down)} page{"s" if len(down) > 1 else ""} down · {names}'
                  "<small>Telegram alert already sent · a recovery alert follows when "
                  "the pages pass again</small></div>")
    elif degraded:
        names = ", ".join(esc(p["name"]) for p in degraded[:6])
        banner = (f'<div class="banner warn"><span class="pulse"></span>'
                  f'{len(degraded)} check{"s" if len(degraded) > 1 else ""} failing '
                  f'(waiting on the 2-in-a-row rule)<small>{names}</small></div>')
    else:
        banner = (f'<div class="banner ok"><span class="pulse"></span>'
                  f"All {len(pages)} pages are up"
                  "<small>failures in the last 24 h: 0</small></div>")

    cards = []
    for p in pages:
        ms = f'{p["last_ms"]:,} ms' if p["last_ms"] is not None else "—"
        dot = "down" if p["status"] == "down" else ("warn" if p["failing"] else "up")
        uptime = f'{p["uptime"]}% uptime' if p["uptime"] is not None else "collecting data"
        every = "every 60 s" if p["every"] <= 60 else f'every {max(1, p["every"] // 60)} min'
        at = esc(p["last_at"][11:19]) if len(p["last_at"]) >= 19 else "—"
        bars = "".join(f'<span class="{b}"></span>' for b in p["bars"])
        name_html = esc(p["name"])
        if p["url"]:
            name_html = f'<a href="{esc(p["url"])}" rel="noopener">{name_html}</a>'
        cards.append(
            f'<div class="card"><div class="row"><span class="dot {dot}"></span>'
            f"<h3>{name_html}</h3><span class=\"pill\">{every}</span></div>"
            f'<div class="meta"><span>last: <b>{ms}</b></span>'
            f"<span>{uptime}</span><span>at {at} UTC</span></div>"
            f'<div class="bars" title="last 24 hours, one bar per hour">{bars}</div></div>')
    grid = f'<div class="grid">{"".join(cards)}</div>'

    legend = ('<div class="legend">'
              '<span><i style="background:var(--green)"></i>all checks passed</span>'
              '<span><i style="background:var(--amber)"></i>some failed</span>'
              '<span><i style="background:var(--red)"></i>all failed</span>'
              '<span><i style="background:var(--grey)"></i>no data</span>'
              "<span>last 24 h · one bar per hour</span></div>")

    events = ""
    if data["events"]:
        rows = []
        for e in data["events"]:
            badge = "down" if e["to"] == "down" else "up"
            label = "went DOWN" if e["to"] == "down" else "recovered"
            rows.append(f'<div class="event"><span class="when">{esc(e["at"])}</span>'
                        f'<span class="badge {badge}">{label}</span>'
                        f"<span>{esc(e['name'])}</span></div>")
        events = ('<section><h2>Recent incidents</h2><div class="events">'
                  + "".join(rows) + "</div></section>")

    return (PAGE.replace("__BANNER__", banner)
                .replace("__CONTENT__", grid + legend + events)
                .replace("__GENERATED__", generated))


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/status.json":
            body = json.dumps(summarize(), indent=1).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
        elif path == "/healthz":
            body = b"ok"
            self.send_response(200)
            self.send_header("Content-Type", "text/plain")
        elif path == "/":
            body = render(summarize()).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
        else:
            body = b"not found"
            self.send_response(404)
            self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # keep the console quiet
        pass


def main():
    port = int(os.environ.get("PORT", DEFAULT_PORT))
    server = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    print(f"status page on 0.0.0.0:{port} (state: {STATE_FILE})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
