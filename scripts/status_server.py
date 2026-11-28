#!/usr/bin/env python3
"""Status page for the mallardroofing.com watchdog.

Serves a polished, screenshot-friendly dashboard on the server's public port:
  /                  the page (glass cards, bar tooltips, light/dark toggle)
  /api/status.json   the raw state, which the page polls every 30 s so it
                     updates live WITHOUT reloading
  /healthz           "ok", for probes

Data source: state/canary-state.json, written by the canary on every check
(per-target status, latest result, hourly ok/fail buckets). Read fresh on
every request. Standard library only.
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


def esc(text):
    return html.escape(str(text), quote=True)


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
    """The last n UTC hour keys, oldest first: 2026-11-28T17:00:00Z."""
    base = utcnow().replace(minute=0, second=0, microsecond=0)
    return [(base - timedelta(hours=i)).strftime("%Y-%m-%dT%H:00:00Z")
            for i in range(n - 1, -1, -1)]


def summarize():
    """Everything the template and the JS poller need, from the state file."""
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
            if o or f:
                verdict = ("all checks passed" if not f else
                           f"{o} passed · {f} failed" if o else "every check failed")
                tip = f"{hour[11:16]}–{(int(hour[11:13]) + 1) % 24:02d}:00 UTC · {verdict}"
                cls = "up" if not f else ("down" if not o else "mixed")
            else:
                tip = f"{hour[11:16]}–{(int(hour[11:13]) + 1) % 24:02d}:00 UTC · no checks ran"
                cls = "none"
            bars.append({"c": cls, "t": tip})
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


PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Mallard Roofing · Site Status</title>
<style>
:root{
  --bg:#eef2f7; --card:rgba(255,255,255,.72); --card-solid:#ffffff;
  --ink:#16202e; --muted:#5c6b80; --line:rgba(255,255,255,.65);
  --edge:rgba(22,32,46,.08);
  --green:#15a350; --green-bg:rgba(21,163,80,.12); --red:#dc2626;
  --red-bg:rgba(220,38,38,.12); --amber:#ea8f06; --amber-bg:rgba(234,143,6,.16);
  --grey:rgba(100,116,139,.35); --accent:#0f766e;
  --tip-bg:rgba(16,24,38,.92); --tip-ink:#e8eef7;
  --shadow:0 2px 6px rgba(15,23,42,.06),0 18px 44px rgba(15,23,42,.10);
}
html[data-theme="dark"]{
  --bg:#070d18; --card:rgba(19,29,48,.52); --card-solid:#0f1828;
  --ink:#e4eaf4; --muted:#8ea0b8; --line:rgba(255,255,255,.10);
  --edge:rgba(255,255,255,.08);
  --green:#4ade80; --green-bg:rgba(74,222,128,.13); --red:#f87171;
  --red-bg:rgba(248,113,113,.13); --amber:#fbbf24; --amber-bg:rgba(251,191,36,.13);
  --grey:rgba(148,163,184,.22); --accent:#2dd4bf;
  --tip-bg:rgba(8,14,26,.94); --tip-ink:#e8eef7;
  --shadow:0 2px 6px rgba(0,0,0,.35),0 18px 44px rgba(0,0,0,.35);
}
*{box-sizing:border-box}
html,body{margin:0}
body{min-height:100vh;background:var(--bg);color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased;overflow-x:hidden;
  transition:background .35s ease,color .35s ease}
/* soft colour blobs the glass cards blur against */
body::before,body::after{content:"";position:fixed;z-index:-1;border-radius:50%;
  filter:blur(90px);opacity:.55;pointer-events:none}
body::before{width:520px;height:520px;left:-140px;top:-160px;
  background:radial-gradient(circle,#5eead4 0%,rgba(94,234,212,0) 70%)}
body::after{width:620px;height:620px;right:-180px;bottom:-220px;
  background:radial-gradient(circle,#93c5fd 0%,rgba(147,197,253,0) 70%)}
html[data-theme="dark"] body::before{opacity:.30}
html[data-theme="dark"] body::after{opacity:.28}
.wrap{max-width:1080px;margin:0 auto;padding:30px 22px 52px}
header{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;flex-wrap:wrap}
h1{font-size:23px;margin:0;letter-spacing:-.02em;font-weight:700}
h1 .sep{color:var(--accent)}
.updated{color:var(--muted);font-size:12.5px;text-align:right;line-height:1.45}
.updated b{color:var(--ink);font-weight:600}
#themeBtn{margin-top:6px;width:38px;height:38px;border-radius:12px;cursor:pointer;
  border:1px solid var(--edge);background:var(--card);color:var(--ink);
  backdrop-filter:blur(14px) saturate(150%);-webkit-backdrop-filter:blur(14px) saturate(150%);
  font-size:17px;display:inline-flex;align-items:center;justify-content:center;
  transition:transform .15s ease,box-shadow .15s ease}
#themeBtn:hover{transform:translateY(-1px);box-shadow:var(--shadow)}
.banner{margin:22px 0 6px;padding:20px 24px;border-radius:18px;font-size:17.5px;
  font-weight:650;display:flex;align-items:center;gap:13px;border:1px solid var(--line);
  background:var(--card);backdrop-filter:blur(18px) saturate(160%);
  -webkit-backdrop-filter:blur(18px) saturate(160%);box-shadow:var(--shadow)}
.banner small{font-weight:450;color:var(--muted);font-size:13px;margin-left:auto;
  text-align:right}
.banner.ok{color:var(--green);background:var(--green-bg)}
.banner.bad{color:var(--red);background:var(--red-bg)}
.banner.warn{color:var(--amber);background:var(--amber-bg)}
.pulse{width:12px;height:12px;border-radius:50%;flex:none;background:currentColor;
  animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(300px,1fr));
  gap:15px;margin-top:22px}
/* NOTE: no backdrop-filter here on purpose - 48 blurred layers drag even on
   fast machines (the user reported exactly that). The translucent card over
   the blurred background blobs keeps the glass look at a fraction of the cost. */
.card{position:relative;border:1px solid var(--line);border-radius:16px;
  padding:15px 17px;background:var(--card);
  box-shadow:var(--shadow);transition:transform .18s ease,box-shadow .18s ease}
.card:hover{transform:translateY(-3px);box-shadow:0 4px 10px rgba(15,23,42,.09),
  0 26px 56px rgba(15,23,42,.14)}
.card .row{display:flex;align-items:center;gap:10px}
.card h3{font-size:14.5px;margin:0;font-weight:650;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.card .pill{margin-left:auto;font-size:11px;color:var(--muted);border:1px solid var(--edge);
  border-radius:999px;padding:2px 10px;flex:none;background:var(--card)}
.card a{color:inherit;text-decoration:none}
.card a:hover{text-decoration:underline}
.card .meta{display:flex;gap:14px;color:var(--muted);font-size:12.5px;margin:7px 0 10px;
  flex-wrap:wrap}
.card .meta b{color:var(--ink);font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.dot.up{background:var(--green)} .dot.down{background:var(--red)}
.dot.warn{background:var(--amber)}
.bars{display:flex;gap:3px;height:30px}
.bars span{position:relative;flex:1;border-radius:3.5px;background:var(--grey);
  min-width:4px;cursor:default;transition:transform .12s ease}
.bars span:hover{transform:scaleY(1.12)}
.bars .up{background:var(--green)} .bars .down{background:var(--red)}
.bars .mixed{background:var(--amber)}
.bars span::after{content:attr(data-tip);position:absolute;bottom:135%;left:50%;
  transform:translateX(-50%) scale(.96);opacity:0;pointer-events:none;
  background:var(--tip-bg);color:var(--tip-ink);font-size:11.5px;font-weight:500;
  line-height:1.35;padding:7px 11px;border-radius:9px;white-space:nowrap;
  border:1px solid var(--edge);box-shadow:0 8px 24px rgba(0,0,0,.28);
  transition:opacity .12s ease,transform .12s ease;z-index:5;
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.bars span:hover::after{opacity:1;transform:translateX(-50%) scale(1)}
.bars span::before{content:"";position:absolute;bottom:calc(135% - 5px);left:50%;
  transform:translateX(-50%) rotate(45deg);width:8px;height:8px;opacity:0;
  background:var(--tip-bg);pointer-events:none;transition:opacity .12s ease;z-index:5}
.bars span:hover::before{opacity:1}
.bars span:first-child::after{left:0;transform:none}
.bars span:first-child:hover::after{transform:scale(1)}
.bars span:first-child::before{left:6px}
.bars span:last-child::after{left:auto;right:0;transform:none}
.bars span:last-child:hover::after{transform:scale(1)}
.bars span:last-child::before{left:auto;right:6px}
.legend{display:flex;gap:16px;margin:14px 2px 0;color:var(--muted);font-size:12px;
  align-items:center;flex-wrap:wrap}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block;margin-right:5px;
  vertical-align:-1px}
section h2{font-size:13.5px;margin:32px 0 10px;color:var(--muted);font-weight:650;
  text-transform:uppercase;letter-spacing:.06em}
.events{border:1px solid var(--line);border-radius:16px;background:var(--card);
  box-shadow:var(--shadow);overflow:hidden}
.event{display:flex;gap:12px;padding:11px 17px;border-top:1px solid var(--edge);
  font-size:13.5px;align-items:center}
.event:first-child{border-top:none}
.event .when{color:var(--muted);font-size:12px;flex:none;width:150px}
.event .badge{font-size:11px;font-weight:700;border-radius:999px;padding:2px 11px;flex:none}
.event .badge.down{background:var(--red-bg);color:var(--red)}
.event .badge.up{background:var(--green-bg);color:var(--green)}
footer{margin-top:40px;color:var(--muted);font-size:12.5px;text-align:center}
@media (max-width:560px){ .wrap{padding:22px 14px 40px}
  .banner{flex-direction:column;align-items:flex-start}
  .banner small{margin-left:0;text-align:left}
  .event .when{width:auto}}
</style>
</head>
<body>
<div class="wrap">
<header>
  <h1>Mallard Roofing <span class="sep">·</span> Site Status</h1>
  <div style="display:flex;gap:14px;align-items:flex-start">
    <div class="updated">checks every 60–900 s · live without reloading<br>
      <b id="stamp">loaded: __GENERATED__ UTC</b></div>
    <button id="themeBtn" title="switch light / dark" aria-label="switch light or dark theme">◐</button>
  </div>
</header>
<div id="banner">__BANNER__</div>
<div id="content">__CONTENT__</div>
<footer>Mallard watchdog on se5.nodaroo.fun — independent of UptimeRobot (which stays primary) ·
watch-the-watcher: Healthchecks.io</footer>
</div>
<script>
(function(){
  "use strict";
  var root = document.documentElement;
  var saved = null;
  try { saved = localStorage.getItem("theme"); } catch (e) {}
  var system = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
               ? "dark" : "light";
  root.setAttribute("data-theme", saved || system);
  document.getElementById("themeBtn").addEventListener("click", function(){
    var next = root.getAttribute("data-theme") === "dark" ? "light" : "dark";
    root.setAttribute("data-theme", next);
    try { localStorage.setItem("theme", next); } catch (e) {}
  });

  function esc(s){
    return String(s == null ? "" : s).replace(/[&<>"']/g, function(c){
      return {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]; });
  }
  function fmtMs(ms){ return ms == null ? "—" : ms.toLocaleString() + " ms"; }
  function fmtEvery(every){ return every <= 60 ? "every 60 s"
                               : "every " + Math.max(1, Math.round(every / 60)) + " min"; }

  function bannerHtml(d){
    if (d.down.length){
      var names = d.down.slice(0, 6).map(function(p){ return esc(p.name); }).join(", ")
                  + (d.down.length > 6 ? "…" : "");
      return '<div class="banner bad"><span class="pulse"></span>'
        + d.down.length + (d.down.length === 1 ? " page down · " : " pages down · ")
        + names + '<small>Telegram alert already sent · a recovery alert follows '
        + 'when the pages pass again</small></div>';
    }
    if (d.degraded.length){
      var names2 = d.degraded.slice(0, 6).map(function(p){ return esc(p.name); }).join(", ");
      return '<div class="banner warn"><span class="pulse"></span>'
        + d.degraded.length + (d.degraded.length === 1 ? " check failing" : " checks failing")
        + ' (waiting on the 2-in-a-row rule)<small>' + names2 + '</small></div>';
    }
    return '<div class="banner ok"><span class="pulse"></span>All '
      + d.pages.length + ' pages are up'
      + '<small>failures in the last 24 h: 0</small></div>';
  }

  function cardHtml(p){
    var dot = p.status === "down" ? "down" : (p.failing > 0 ? "warn" : "up");
    var uptime = p.uptime == null ? "collecting data" : p.uptime + "% uptime";
    var at = (p.last_at || "").length >= 19 ? esc(p.last_at.substr(11, 8)) : "—";
    var nameHtml = esc(p.name);
    if (p.url) nameHtml = '<a href="' + esc(p.url) + '" rel="noopener">' + nameHtml + '</a>';
    var bars = p.bars.map(function(b){
      return '<span class="' + b.c + '" data-tip="' + esc(b.t) + '"></span>'; }).join("");
    return '<div class="card"><div class="row"><span class="dot ' + dot + '"></span>'
      + '<h3>' + nameHtml + '</h3><span class="pill">' + fmtEvery(p.every) + '</span></div>'
      + '<div class="meta"><span>last: <b>' + fmtMs(p.last_ms) + '</b></span>'
      + '<span>' + uptime + '</span><span>at ' + at + ' UTC</span></div>'
      + '<div class="bars" title="last 24 hours, one bar per hour">' + bars + '</div></div>';
  }

  function eventsHtml(d){
    if (!d.events.length) return "";
    var rows = d.events.map(function(e){
      var badge = e.to === "down" ? "down" : "up";
      var label = e.to === "down" ? "went DOWN" : "recovered";
      return '<div class="event"><span class="when">' + esc(e.at) + '</span>'
        + '<span class="badge ' + badge + '">' + label + '</span>'
        + '<span>' + esc(e.name) + '</span></div>'; }).join("");
    return '<section><h2>Recent incidents</h2><div class="events">' + rows + '</div></section>';
  }

  function render(d){
    if (!d.ready) return;
    var legend = '<div class="legend">'
      + '<span><i style="background:var(--green)"></i>all checks passed</span>'
      + '<span><i style="background:var(--amber)"></i>some failed</span>'
      + '<span><i style="background:var(--red)"></i>all failed</span>'
      + '<span><i style="background:var(--grey)"></i>no data</span>'
      + '<span>last 24 h · one bar per hour · hover a bar for detail</span></div>';
    document.getElementById("banner").innerHTML = bannerHtml(d);
    document.getElementById("content").innerHTML =
      '<div class="grid">' + d.pages.map(cardHtml).join("") + '</div>' + legend
      + eventsHtml(d);
    stamp = new Date().toISOString().replace("T", " ").substr(0, 19);
    paintStamp();
  }

  var stamp = "__GENERATED__".replace("T", " ");
  function paintStamp(){
    var el = document.getElementById("stamp");
    if (el) el.textContent = "live · updated " + stamp + " UTC";
  }
  paintStamp();
  setInterval(function(){
    var sec = Math.max(0, Math.round((Date.now() - lastFetch) / 1000));
    var el = document.getElementById("stamp");
    if (el && sec > 3) el.textContent = "live · updated " + sec + " s ago";
  }, 1000);

  var lastFetch = Date.now();
  function poll(){
    if (document.hidden) return;
    fetch("/api/status.json", {cache: "no-store"})
      .then(function(r){ return r.json(); })
      .then(function(d){ lastFetch = Date.now(); render(d); })
      .catch(function(){});
  }
  setInterval(poll, 30000);
  document.addEventListener("visibilitychange", function(){ if (!document.hidden) poll(); });
})();
</script>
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
        bars = "".join(f'<span class="{b["c"]}" data-tip="{esc(b["t"])}"></span>'
                       for b in p["bars"])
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
              "<span>last 24 h · one bar per hour · hover a bar for detail</span></div>")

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
