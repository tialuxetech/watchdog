#!/usr/bin/env python3
"""Status page for the mallardroofing.com watchdog.

Serves a polished, screenshot-friendly dashboard on the server's public port:
  /                  the page (key-page cards on top, collapsible groups below)
  /api/status.json   the raw state, which the page polls every 30 s and applies
                     INCREMENTALLY - untouched rows are never re-rendered
  /healthz           "ok", for probes

Data sources: state/canary-state.json (status, latest result, hourly buckets)
and config/canary-targets.json (fast_lane = key pages, groups). Read fresh on
every request. Standard library only.

Rendering-cost notes (this page was measured draggy once - do not regress):
  - page weight is fine (~120 KB raw / ~7 KB gzipped);
  - no CSS filter:blur anywhere on the background (software-rendered browsers
    choke on it) - the background is layered radial-gradients, zero filters;
  - the only backdrop-filter is the single banner + the hover tooltip;
  - collapsed groups render ONE summary row each (no bars), so the common view
    is a few dozen elements, not 1400;
  - the JS poller patches per row (usually just a timestamp), never the page.
"""

import gzip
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
CONFIG_FILE = REPO_DIR / "config" / "canary-targets.json"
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


def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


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
    """The last n UTC hour keys, oldest first: 2026-11-29T17:00:00Z."""
    base = utcnow().replace(minute=0, second=0, microsecond=0)
    return [(base - timedelta(hours=i)).strftime("%Y-%m-%dT%H:00:00Z")
            for i in range(n - 1, -1, -1)]


def summarize():
    """Everything the template and the JS poller need, from state + config."""
    state = load_state()
    if not state:
        return {"ready": False}
    config = load_config()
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

    # Key pages = the fast lane (purpose: bring in a lead; checked every 60 s).
    key_paths = [str(p) for p in config.get("fast_lane", [])]
    key_names = [path.strip("/") or "home" for path in key_paths]
    by_name = {p["name"]: p for p in pages}
    key = [by_name[n] for n in key_names if n in by_name]

    # Everything else lands in the configured groups, or "Other pages".
    assigned = set(p["name"] for p in key)
    groups = []
    for group_name, paths in (config.get("groups") or {}).items():
        wanted = [str(path).strip("/") or "home" for path in paths]
        members = [by_name[n] for n in wanted if n in by_name]
        assigned.update(m["name"] for m in members)
        groups.append({"name": group_name, "pages": members})
    others = [p for p in pages if p["name"] not in assigned]
    if others:
        groups.append({"name": "Other pages", "pages": others})
    for group in groups:  # worst-status dot + down count for the summary row
        group["down"] = sum(1 for m in group["pages"] if m["status"] == "down")
        group["failing"] = sum(1 for m in group["pages"] if m["status"] != "down"
                               and m["failing"] > 0)

    down = [p for p in pages if p["status"] == "down"]
    degraded = [p for p in pages if p["status"] != "down" and p["failing"] > 0]
    return {
        "ready": True,
        "pages": pages,
        "key": key,
        "groups": groups,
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
<meta name="theme-color" content="#eef2f7">
<title>Mallard Roofing · Site Status</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Ccircle cx='12' cy='12' r='10' fill='%2315a350'/%3E%3Cpath d='m8.5 12.5 2.5 2.5 5-5.5' fill='none' stroke='white' stroke-width='2.2' stroke-linecap='round' stroke-linejoin='round'/%3E%3C/svg%3E">
<style>
:root{
  --bg:#eef2f7; --card:rgba(255,255,255,.72); --card-solid:#ffffff;
  --ink:#16202e; --muted:#5c6b80; --line:rgba(255,255,255,.65);
  --edge:rgba(22,32,46,.08);
  --green:#15a350; --green-bg:rgba(21,163,80,.12); --red:#dc2626;
  --red-bg:rgba(220,38,38,.12); --amber:#ea8f06; --amber-bg:rgba(234,143,6,.16);
  --grey:rgba(100,116,139,.35); --accent:#0f766e;
  --tip-bg:rgba(16,24,38,.92); --tip-ink:#e8eef7;
  --shadow:0 2px 5px rgba(15,23,42,.05),0 10px 22px rgba(15,23,42,.08);
}
html[data-theme="dark"]{
  --bg:#070d18; --card:rgba(19,29,48,.55); --card-solid:#0f1828;
  --ink:#e4eaf4; --muted:#8ea0b8; --line:rgba(255,255,255,.10);
  --edge:rgba(255,255,255,.08);
  --green:#4ade80; --green-bg:rgba(74,222,128,.13); --red:#f87171;
  --red-bg:rgba(248,113,113,.13); --amber:#fbbf24; --amber-bg:rgba(251,191,36,.13);
  --grey:rgba(148,163,184,.22); --accent:#2dd4bf;
  --tip-bg:rgba(8,14,26,.94); --tip-ink:#e8eef7;
  --shadow:0 2px 5px rgba(0,0,0,.3),0 10px 22px rgba(0,0,0,.3);
}
*{box-sizing:border-box}
html,body{margin:0}
/* The background is pure CSS gradients - NO filter:blur layers. Blurred fixed
   layers fall back to software rendering on some machines and drag everything. */
body{min-height:100vh;color:var(--ink);
  font:15px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
  -webkit-font-smoothing:antialiased;overflow-x:hidden;
  background:radial-gradient(900px 620px at 6% -8%,rgba(94,234,212,.5),transparent 62%),
             radial-gradient(1000px 720px at 104% 108%,rgba(147,197,253,.45),transparent 62%),
             var(--bg);
  transition:background .35s ease,color .35s ease}
html[data-theme="dark"] body{
  background:radial-gradient(900px 620px at 6% -8%,rgba(45,212,191,.14),transparent 62%),
             radial-gradient(1000px 720px at 104% 108%,rgba(96,165,250,.14),transparent 62%),
             var(--bg)}
.wrap{max-width:1120px;margin:0 auto;padding:30px 22px 52px}
header{display:flex;align-items:flex-start;justify-content:space-between;gap:14px;flex-wrap:wrap}
h1{font-size:23px;margin:0;letter-spacing:-.02em;font-weight:700}
h1 .sep{color:var(--accent)}
.updated{color:var(--muted);font-size:12.5px;text-align:right;line-height:1.45}
.updated b{color:var(--ink);font-weight:600}
/* Inline SVG icon set (sprite below <body>) - stroke icons that inherit
   currentColor, so they color themselves with the status they describe. */
.ic{width:16px;height:16px;flex:none;fill:none;stroke:currentColor;stroke-width:2;
  stroke-linecap:round;stroke-linejoin:round}
.ic.sm{width:14px;height:14px}
.ic.xs{width:12px;height:12px}
.ic.up{color:var(--green)} .ic.down{color:var(--red)} .ic.warn{color:var(--amber)}
h1 .ic{width:20px;height:20px;color:var(--accent);vertical-align:-4px;margin-right:5px}
#themeBtn{margin-top:6px;width:38px;height:38px;border-radius:12px;cursor:pointer;
  border:1px solid var(--edge);background:var(--card);color:var(--ink);
  display:inline-flex;align-items:center;justify-content:center;
  transition:transform .15s ease}
#themeBtn .ic{width:18px;height:18px}
#themeBtn .i-sun{display:none}
html[data-theme="dark"] #themeBtn .i-sun{display:block}
html[data-theme="dark"] #themeBtn .i-moon{display:none}
#themeBtn:hover{transform:translateY(-1px)}
.banner{margin:22px 0 6px;padding:20px 24px;border-radius:18px;font-size:17.5px;
  font-weight:650;display:flex;align-items:center;gap:13px;border:1px solid var(--line);
  background:var(--card);backdrop-filter:blur(18px) saturate(160%);
  -webkit-backdrop-filter:blur(18px) saturate(160%);box-shadow:var(--shadow)}
.banner small{font-weight:450;color:var(--muted);font-size:13px;margin-left:auto;
  text-align:right}
.banner.ok{color:var(--green);background:var(--green-bg)}
.banner.bad{color:var(--red);background:var(--red-bg)}
.banner.warn{color:var(--amber);background:var(--amber-bg)}
.banner>.ic{width:20px;height:20px;animation:pulse 2s infinite}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.35}}
@media (prefers-reduced-motion:reduce){ .banner>.ic{animation:none} }

/* Down / Up counter panel */
.counters{display:flex;gap:14px;margin:16px 0 4px}
.counter{flex:1;border:1px solid var(--line);border-radius:16px;padding:14px 18px;
  background:var(--card);box-shadow:var(--shadow);text-align:center}
.counter .ic{display:block;margin:0 auto 7px;width:19px;height:19px;opacity:.9}
.counter .num{font-size:30px;font-weight:750;line-height:1.1}
.counter .lbl{font-size:12px;color:var(--muted);margin-top:2px;letter-spacing:.04em}
.counter.down .num{color:var(--red)} .counter.up .num{color:var(--green)}
.counter .num.all{color:var(--ink)}

section h2{font-size:13.5px;margin:26px 0 10px;color:var(--muted);font-weight:650;
  text-transform:uppercase;letter-spacing:.06em;display:flex;align-items:center;
  justify-content:space-between}
section h2 .h2t{display:flex;align-items:center;gap:8px}
section h2 .h2t .ic{width:15px;height:15px;opacity:.8}
section h2 .btn{font:600 11.5px/1 inherit;color:var(--accent);background:var(--card);
  border:1px solid var(--edge);border-radius:999px;padding:6px 13px;cursor:pointer;
  letter-spacing:0;text-transform:none}
section h2 .btn:hover{filter:brightness(1.05)}

/* Key pages: bigger cards, always visible */
.key-grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(196px,1fr));
  gap:14px}
.card{position:relative;border:1px solid var(--line);border-radius:16px;
  padding:15px 17px;background:var(--card);box-shadow:var(--shadow);
  transition:transform .18s ease}
.card:hover{transform:translateY(-3px)}
.card.big{padding:17px 18px}
.card.big h3{font-size:15.5px}
.card.big .bars{height:34px}
.card .row{display:flex;align-items:center;gap:8px;min-width:0}
.card .row .pill{padding:2px 8px}
.card .page-ic{width:16px;height:16px}
.card h3{font-size:14.5px;margin:0;font-weight:650;overflow:hidden;
  text-overflow:ellipsis;white-space:nowrap}
.card .pill{margin-left:auto;font-size:11px;color:var(--muted);border:1px solid var(--edge);
  border-radius:999px;padding:2px 10px;flex:none;background:var(--card)}
.card a{color:inherit;text-decoration:none}
.card a:hover{text-decoration:underline}
.card .meta{display:flex;gap:12px;color:var(--muted);font-size:12.5px;margin:7px 0 10px;
  flex-wrap:wrap}
.card .meta b{color:var(--ink);font-weight:600}
.dot{width:9px;height:9px;border-radius:50%;flex:none}
.dot.up{background:var(--green)} .dot.down{background:var(--red)}
.dot.warn{background:var(--amber)}
.bars{display:flex;gap:3px;height:30px;flex:1;min-width:0}
.bars span{position:relative;flex:1;border-radius:3.5px;background:var(--grey);
  min-width:3px;cursor:default}
.card.big .bars span{border-radius:4px}
.bars .up{background:var(--green)} .bars .down{background:var(--red)}
.bars .mixed{background:var(--amber)}
.bars span::after{display:none;content:attr(data-tip);position:absolute;bottom:135%;
  left:50%;background:var(--tip-bg);color:var(--tip-ink);font-size:11.5px;font-weight:500;
  line-height:1.35;padding:7px 11px;border-radius:9px;white-space:nowrap;
  border:1px solid var(--edge);box-shadow:0 8px 24px rgba(0,0,0,.28);z-index:5;
  backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px)}
.bars span:hover::after{display:block}
.bars span::before{display:none;content:"";position:absolute;bottom:calc(135% - 5px);
  left:50%;transform:translateX(-50%) rotate(45deg);width:8px;height:8px;
  background:var(--tip-bg);pointer-events:none;z-index:5}
.bars span:hover::before{display:block}
.bars span:first-child::after{left:0}
.bars span:first-child::before{left:6px}
.bars span:last-child::after{left:auto;right:0}
.bars span:last-child::before{left:auto;right:6px}
.legend{display:flex;gap:16px;margin:14px 2px 0;color:var(--muted);font-size:12px;
  align-items:center;flex-wrap:wrap}
.legend i{width:10px;height:10px;border-radius:3px;display:inline-block;margin-right:5px;
  vertical-align:-1px}

/* Collapsible groups */
.group{border:1px solid var(--line);border-radius:16px;background:var(--card);
  box-shadow:var(--shadow);margin-top:12px;overflow:hidden}
.group-head{display:flex;align-items:center;gap:11px;padding:13px 17px;cursor:pointer;
  user-select:none}
.group-head:hover{filter:brightness(1.03)}
.group-head .caret{width:13px;height:13px;color:var(--muted);transition:transform .15s ease}
.group.open .group-head .caret{transform:rotate(90deg)}
.group-head h3{font-size:14.5px;margin:0;font-weight:650}
.group-head .count{margin-left:auto;color:var(--muted);font-size:12.5px;flex:none}
.group .rows{display:none;border-top:1px solid var(--edge)}
.group.open .rows{display:block}
.rowline{display:flex;align-items:center;gap:12px;padding:9px 17px;
  border-top:1px solid var(--edge);font-size:13.5px}
.rowline:first-child{border-top:none}
.rowline .r-name{flex:none;width:220px;overflow:hidden;text-overflow:ellipsis;
  white-space:nowrap}
.rowline .r-name a{color:inherit;text-decoration:none}
.rowline .r-name a:hover{text-decoration:underline}
.rowline .r-bars{display:flex;gap:2.5px;height:22px;flex:1;min-width:60px}
.rowline .r-bars span{position:relative;flex:1;border-radius:3px;background:var(--grey);
  min-width:2px;cursor:default}
.rowline .r-bars .up{background:var(--green)} .rowline .r-bars .down{background:var(--red)}
.rowline .r-bars .mixed{background:var(--amber)}
.rowline .r-bars span::after{display:none;content:attr(data-tip);position:absolute;
  bottom:130%;left:50%;background:var(--tip-bg);color:var(--tip-ink);font-size:11px;
  font-weight:500;line-height:1.3;padding:6px 10px;border-radius:8px;white-space:nowrap;
  border:1px solid var(--edge);box-shadow:0 8px 24px rgba(0,0,0,.28);z-index:5}
.rowline .r-bars span:hover::after{display:block}
.rowline .r-bars span::before{display:none;content:"";position:absolute;
  bottom:calc(130% - 4px);left:50%;transform:translateX(-50%) rotate(45deg);
  width:7px;height:7px;background:var(--tip-bg);z-index:5}
.rowline .r-bars span:hover::before{display:block}
.rowline .r-bars span:first-child::after{left:0}
.rowline .r-bars span:first-child::before{left:5px}
.rowline .r-bars span:last-child::after{left:auto;right:0}
.rowline .r-bars span:last-child::before{left:auto;right:5px}
.rowline .r-stat{flex:none;color:var(--muted);font-size:12px;width:64px;text-align:right}
.rowline .r-stat b{color:var(--ink);font-weight:600}
.rowline .r-last{flex:none;color:var(--muted);font-size:12px;width:96px;text-align:right}
.rowline .r-every{flex:none;font-size:11px;color:var(--muted);border:1px solid var(--edge);
  border-radius:999px;padding:2px 9px;width:78px;text-align:center}

.events{border:1px solid var(--line);border-radius:16px;background:var(--card);
  box-shadow:var(--shadow);overflow:hidden}
.event{display:flex;gap:12px;padding:11px 17px;border-top:1px solid var(--edge);
  font-size:13.5px;align-items:center}
.event:first-child{border-top:none}
.event .when{color:var(--muted);font-size:12px;flex:none;width:150px}
.event .badge{font-size:11px;font-weight:700;border-radius:999px;padding:2px 11px;
  flex:none;display:inline-flex;align-items:center;gap:5px}
.event .badge .ic{width:11px;height:11px}
.event .badge.down{background:var(--red-bg);color:var(--red)}
.event .badge.up{background:var(--green-bg);color:var(--green)}
footer{margin-top:40px;color:var(--muted);font-size:12.5px;text-align:center}
@media (max-width:760px){
  .wrap{padding:22px 14px 40px}
  .banner{flex-direction:column;align-items:flex-start}
  .banner small{margin-left:0;text-align:left}
  .key-grid{grid-template-columns:repeat(auto-fit,minmax(240px,1fr))}
  .rowline{flex-wrap:wrap}
  .rowline .r-name{width:100%;flex:none}
  .rowline .r-bars{flex:1}
  .rowline .r-last{display:none}
}
</style>
</head>
<body>
<!-- Icon sprite: one place, inlined so the page never requests anything. -->
<svg xmlns="http://www.w3.org/2000/svg" style="display:none" aria-hidden="true">
<symbol id="i-shield" viewBox="0 0 24 24"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/></symbol>
<symbol id="i-check" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m9 12 2 2 4-4"/></symbol>
<symbol id="i-x" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><path d="m15 9-6 6m0-6 6 6"/></symbol>
<symbol id="i-warn" viewBox="0 0 24 24"><path d="m10.29 3.86 1.71-2.97L13.71 3.86 21.73 18a2 2 0 0 1-1.71 3H4a2 2 0 0 1-1.71-3z"/><line x1="12" y1="9" x2="12" y2="13"/><line x1="12" y1="17" x2="12.01" y2="17"/></symbol>
<symbol id="i-octagon" viewBox="0 0 24 24"><polygon points="7.86 2 16.14 2 22 7.86 22 16.14 16.14 22 7.86 22 2 16.14 2 7.86 7.86 2"/><line x1="12" y1="8" x2="12" y2="12"/><line x1="12" y1="16" x2="12.01" y2="16"/></symbol>
<symbol id="i-activity" viewBox="0 0 24 24"><polyline points="22 12 18 12 15 21 9 3 6 12 2 12"/></symbol>
<symbol id="i-sun" viewBox="0 0 24 24"><circle cx="12" cy="12" r="5"/><line x1="12" y1="1" x2="12" y2="3"/><line x1="12" y1="21" x2="12" y2="23"/><line x1="4.22" y1="4.22" x2="5.64" y2="5.64"/><line x1="18.36" y1="18.36" x2="19.78" y2="19.78"/><line x1="1" y1="12" x2="3" y2="12"/><line x1="21" y1="12" x2="23" y2="12"/><line x1="4.22" y1="19.78" x2="5.64" y2="18.36"/><line x1="18.36" y1="5.64" x2="19.78" y2="4.22"/></symbol>
<symbol id="i-moon" viewBox="0 0 24 24"><path d="M21 12.79A9 9 0 1 1 11.21 3 7 7 0 0 0 21 12.79z"/></symbol>
<symbol id="i-chev" viewBox="0 0 24 24"><polyline points="9 18 15 12 9 6"/></symbol>
<symbol id="i-clock" viewBox="0 0 24 24"><circle cx="12" cy="12" r="10"/><polyline points="12 6 12 12 16 14"/></symbol>
<symbol id="i-home" viewBox="0 0 24 24"><path d="m3 9 9-7 9 7v11a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/><polyline points="9 22 9 12 15 12 15 22"/></symbol>
<symbol id="i-mail" viewBox="0 0 24 24"><rect x="2" y="4" width="20" height="16" rx="2"/><polyline points="22 6 12 13 2 6"/></symbol>
<symbol id="i-quote" viewBox="0 0 24 24"><path d="M14 2H6a2 2 0 0 0-2 2v16a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2V8z"/><polyline points="14 2 14 8 20 8"/><line x1="16" y1="13" x2="8" y2="13"/><line x1="16" y1="17" x2="8" y2="17"/></symbol>
<symbol id="i-inspect" viewBox="0 0 24 24"><path d="M16 4h2a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2V6a2 2 0 0 1 2-2h2"/><rect x="8" y="2" width="8" height="4" rx="1"/><path d="m9 14 2 2 4-4"/></symbol>
</svg>
<div class="wrap">
<header>
  <h1><svg class="ic"><use href="#i-shield"/></svg>Mallard Roofing <span class="sep">·</span> Site Status</h1>
  <div style="display:flex;gap:14px;align-items:flex-start">
    <div class="updated">checks every 60–900 s · live without reloading<br>
      <b id="stamp">loaded: __GENERATED__ UTC</b></div>
    <button id="themeBtn" title="switch light / dark" aria-label="switch light or dark theme"><svg class="ic i-moon"><use href="#i-moon"/></svg><svg class="ic i-sun"><use href="#i-sun"/></svg></button>
  </div>
</header>
<div id="banner">__BANNER__</div>
<div id="counters" class="counters">__COUNTERS__</div>
<section><h2><span class="h2t"><svg class="ic"><use href="#i-activity"/></svg>Key pages</span><span><button class="btn" id="expandAll" type="button">expand all groups</button></span></h2>
<div id="key" class="key-grid">__KEY__</div></section>
<div id="groups">__GROUPS__</div>
<div id="incidents">__EVENTS__</div>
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
  function barsHtml(p, cls){
    return p.bars.map(function(b){
      return '<span class="' + b.c + '" data-tip="' + esc(b.t) + '"></span>'; }).join("");
  }
  function pageSig(p){
    return [p.status, p.failing, p.last_ok, p.last_ms, p.uptime,
            p.bars.map(function(b){ return b.c; }).join("")].join("|");
  }

  /* group open/closed state, remembered between visits; groups with a down
     page force themselves open */
  var openMap = {};
  try { openMap = JSON.parse(localStorage.getItem("groupsOpen") || "{}") || {}; }
  catch (e) { openMap = {}; }
  function isOpen(name, group){
    if (group.down > 0) return true;
    return openMap[name] === true;
  }
  function setOpen(name, val){
    openMap[name] = !!val;
    try { localStorage.setItem("groupsOpen", JSON.stringify(openMap)); } catch (e) {}
  }

  /* which icon stands for a page: what the page is FOR (fast-lane pages), or
     the generic mark. Must stay in sync with the server-side card_html(). */
  var PAGE_ICONS = {
    home: "home", contact: "mail", "roof-quote-in-30-seconds": "quote",
    "free-roof-inspection": "inspect", "24-7-emergency-roof-repair": "octagon"
  };

  function bannerHtml(d){
    if (d.down.length){
      var names = d.down.slice(0, 6).map(function(p){ return esc(p.name); }).join(", ")
                  + (d.down.length > 6 ? "…" : "");
      return '<div class="banner bad"><svg class="ic"><use href="#i-octagon"/></svg>'
        + d.down.length + (d.down.length === 1 ? " page down · " : " pages down · ")
        + names + '<small>Telegram alert already sent · a recovery alert follows '
        + 'when the pages pass again</small></div>';
    }
    if (d.degraded.length){
      var names2 = d.degraded.slice(0, 6).map(function(p){ return esc(p.name); }).join(", ");
      return '<div class="banner warn"><svg class="ic"><use href="#i-warn"/></svg>'
        + d.degraded.length + (d.degraded.length === 1 ? " check failing" : " checks failing")
        + ' (waiting on the 2-in-a-row rule)<small>' + names2 + '</small></div>';
    }
    return '<div class="banner ok"><svg class="ic"><use href="#i-check"/></svg>All '
      + d.pages.length + ' pages are up'
      + '<small>failures in the last 24 h: 0</small></div>';
  }

  function cardInner(p){
    var dot = p.status === "down" ? "down" : (p.failing > 0 ? "warn" : "up");
    var ico = PAGE_ICONS[p.name] || "shield";
    var uptime = p.uptime == null ? "collecting data" : p.uptime + "% uptime";
    var at = (p.last_at || "").length >= 19 ? esc(p.last_at.substr(11, 8)) : "—";
    var nameHtml = esc(p.name);
    if (p.url) nameHtml = '<a href="' + esc(p.url) + '" rel="noopener">' + nameHtml + '</a>';
    return '<div class="row"><svg class="ic page-ic ' + dot + '"><use href="#i-' + ico + '"/></svg>'
      + '<h3>' + nameHtml + '</h3><span class="pill">' + fmtEvery(p.every) + '</span></div>'
      + '<div class="meta"><span>last: <b>' + fmtMs(p.last_ms) + '</b></span>'
      + '<span>' + uptime + '</span><span class="at">at ' + at + ' UTC</span></div>'
      + '<div class="bars" title="last 24 hours, one bar per hour">' + barsHtml(p) + '</div>';
  }

  function rowHtml(p){
    var dot = p.status === "down" ? "down" : (p.failing > 0 ? "warn" : "up");
    var uptime = p.uptime == null ? "—" : p.uptime + "%";
    var ms = p.last_ms == null ? "—" : fmtMs(p.last_ms);
    var nameHtml = esc(p.name);
    if (p.url) nameHtml = '<a href="' + esc(p.url) + '" rel="noopener">' + nameHtml + '</a>';
    return '<span class="dot ' + dot + '"></span>'
      + '<span class="r-name">' + nameHtml + '</span>'
      + '<span class="r-bars" title="last 24 hours, one bar per hour">' + barsHtml(p) + '</span>'
      + '<span class="r-stat"><b>' + uptime + '</b></span>'
      + '<span class="r-last">' + ms + '</span>'
      + '<span class="r-every">' + fmtEvery(p.every) + '</span>';
  }

  function groupHtml(g, gid){
    var worst = g.down > 0 ? "down" : (g.failing > 0 ? "warn" : "up");
    var open = isOpen(g.name, g);
    var up = g.pages.length - g.down;
    var head = '<div class="group-head">'
      + '<svg class="ic caret"><use href="#i-chev"/></svg><span class="dot ' + worst + '"></span>'
      + '<h3>' + esc(g.name) + '</h3>'
      + '<span class="count">' + up + " up · " + g.down + " down</span></div>"
      + '<div class="rows">'
      + g.pages.map(function(p){
          return '<div class="rowline" data-name="' + esc(p.name) + '">'
                 + rowHtml(p) + '</div>'; }).join("")
      + '</div>';
    return '<div class="group' + (open ? " open" : "") + '" data-gid="' + gid + '">'
           + head + '</div>';
  }

  /* Incremental rendering: only what actually changed is touched. Collapsed
     groups contribute one summary line; expanded ones get per-row patches. */
  var rowEls = {}, sigs = {}, bannerKey = null, eventsKey = null, countersKey = null;

  function renderCounters(d){
    var down = d.down.length, up = d.pages.length - down;
    var key = down + "/" + d.pages.length;
    if (key === countersKey) return;
    countersKey = key;
    document.getElementById("counters").innerHTML =
      '<div class="counter down"><svg class="ic down"><use href="#i-x"/></svg>'
      + '<div class="num">' + down + '</div><div class="lbl">DOWN</div></div>'
      + '<div class="counter up"><svg class="ic up"><use href="#i-check"/></svg>'
      + '<div class="num">' + up + '</div><div class="lbl">UP</div></div>'
      + '<div class="counter"><svg class="ic"><use href="#i-activity"/></svg>'
      + '<div class="num all">' + d.pages.length + '</div><div class="lbl">MONITORS</div></div>';
  }

  function renderKey(d){
    var wrap = document.getElementById("key");
    d.key.forEach(function(p){
      var el = wrap.querySelector('[data-name="' + esc(p.name) + '"]');
      var sig = pageSig(p);
      if (!el){
        wrap.innerHTML += '<div class="card big" data-name="' + esc(p.name) + '">'
                        + cardInner(p) + '</div>';
        sigs[p.name] = sig;
        return;
      }
      if (sig !== sigs[p.name]){
        el.innerHTML = cardInner(p);
        sigs[p.name] = sig;
      } else if ((p.last_at || "").length >= 19){
        var at = el.querySelector(".at");
        if (at) at.textContent = "at " + esc(p.last_at.substr(11, 8)) + " UTC";
      }
    });
  }

  /* open/close works through ONE delegated listener on the container: group
     names contain & and friends (so lookups use data-gid), and innerHTML +=
     would drop listeners - insertAdjacentHTML keeps existing nodes alive. */
  document.getElementById("groups").addEventListener("click", function(e){
    var head = e.target.closest && e.target.closest(".group-head");
    if (!head) return;
    var group = head.parentElement;
    var nowOpen = !group.classList.contains("open");
    group.classList.toggle("open", nowOpen);
    setOpen(group.getAttribute("data-gname") || group.querySelector("h3").textContent,
            nowOpen);
  });

  function renderGroups(d){
    var wrap = document.getElementById("groups");
    d.groups.forEach(function(g, gi){
      var el = wrap.querySelector('.group[data-gid="' + gi + '"]');
      if (!el){
        wrap.insertAdjacentHTML("beforeend", groupHtml(g, gi));
        el = wrap.querySelector('.group[data-gid="' + gi + '"]');
        el.setAttribute("data-gname", g.name);
      }
      var head = el.querySelector(".group-head");
      var up = g.pages.length - g.down;
      var worst = g.down > 0 ? "down" : (g.failing > 0 ? "warn" : "up");
      head.querySelector(".dot").className = "dot " + worst;
      head.querySelector(".count").textContent = up + " up · " + g.down + " down";
      if (g.down > 0) el.classList.add("open");
      var rows = el.querySelector(".rows");
      g.pages.forEach(function(p){
        var line = rows.querySelector('.rowline[data-name="' + esc(p.name) + '"]');
        var sig = pageSig(p);
        if (!line){
          rows.insertAdjacentHTML("beforeend",
            '<div class="rowline" data-name="' + esc(p.name) + '">' + rowHtml(p) + '</div>');
          sigs[p.name] = sig;
          return;
        }
        if (sig !== sigs[p.name]){
          line.innerHTML = rowHtml(p);
          sigs[p.name] = sig;
        } else if ((p.last_at || "").length >= 19){
          var at = line.querySelector(".r-last");
          if (at) at.textContent = fmtMs(p.last_ms);
        }
      });
      Array.prototype.forEach.call(rows.children, function(line){
        var name = line.getAttribute("data-name");
        if (!g.pages.some(function(p){ return p.name === name; })){
          line.remove(); delete rowEls[name];
        }
      });
    });
  }

  function render(d){
    if (!d.ready) return;
    var bKey = d.down.length + "/" + d.degraded.length + "/" + d.pages.length;
    if (bKey !== bannerKey){
      document.getElementById("banner").innerHTML = bannerHtml(d);
      bannerKey = bKey;
    }
    renderCounters(d);
    renderKey(d);
    renderGroups(d);
    var eKey = d.events.map(function(e){ return e.at + e.to; }).join(",");
    if (eKey !== eventsKey){
      document.getElementById("incidents").innerHTML = eventsInner(d);
      eventsKey = eKey;
    }
    stamp = new Date().toISOString().replace("T", " ").substr(0, 19);
    paintStamp();
  }

  function eventsInner(d){
    if (!d.events.length) return "";
    var rows = d.events.map(function(e){
      var badge = e.to === "down" ? "down" : "up";
      var ico = e.to === "down" ? "i-x" : "i-check";
      var label = e.to === "down" ? "went DOWN" : "recovered";
      return '<div class="event"><span class="when">' + esc(e.at) + '</span>'
        + '<span class="badge ' + badge + '"><svg class="ic"><use href="#' + ico + '"/></svg>'
        + label + '</span><span>' + esc(e.name) + '</span></div>'; }).join("");
    return '<section><h2><span class="h2t"><svg class="ic"><use href="#i-clock"/></svg>'
      + 'Recent incidents</span></h2><div class="events">' + rows + '</div></section>';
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

  document.getElementById("expandAll").addEventListener("click", function(){
    var anyClosed = Array.prototype.some.call(
      document.querySelectorAll(".group"), function(g){ return !g.classList.contains("open"); });
    Array.prototype.forEach.call(document.querySelectorAll(".group"), function(g){
      var name = g.getAttribute("data-gname") || g.querySelector("h3").textContent;
      g.classList.toggle("open", anyClosed);
      setOpen(name, anyClosed);
    });
    this.textContent = anyClosed ? "collapse all groups" : "expand all groups";
  });
})();
</script>
</body></html>"""


# which icon stands for a key page: what the page is FOR. Must stay in sync
# with the JS PAGE_ICONS in the template.
PAGE_ICONS = {
    "home": "home", "contact": "mail", "roof-quote-in-30-seconds": "quote",
    "free-roof-inspection": "inspect", "24-7-emergency-roof-repair": "octagon",
}


def card_html(p):
    """Server-side twin of the JS cardInner(), including the outer wrapper."""
    ms = f'{p["last_ms"]:,} ms' if p["last_ms"] is not None else "—"
    dot = "down" if p["status"] == "down" else ("warn" if p["failing"] else "up")
    ico = PAGE_ICONS.get(p["name"], "shield")
    uptime = f'{p["uptime"]}% uptime' if p["uptime"] is not None else "collecting data"
    every = "every 60 s" if p["every"] <= 60 else f'every {max(1, p["every"] // 60)} min'
    at = esc(p["last_at"][11:19]) if len(p["last_at"]) >= 19 else "—"
    bars = "".join(f'<span class="{b["c"]}" data-tip="{esc(b["t"])}"></span>'
                   for b in p["bars"])
    name_html = esc(p["name"])
    if p["url"]:
        name_html = f'<a href="{esc(p["url"])}" rel="noopener">{name_html}</a>'
    return (f'<div class="card big" data-name="{esc(p["name"])}">'
            f'<div class="row"><svg class="ic page-ic {dot}"><use href="#i-{ico}"/></svg>'
            f"<h3>{name_html}</h3><span class=\"pill\">{every}</span></div>"
            f'<div class="meta"><span>last: <b>{ms}</b></span>'
            f"<span>{uptime}</span><span class=\"at\">at {at} UTC</span></div>"
            f'<div class="bars" title="last 24 hours, one bar per hour">{bars}</div></div>')


def group_html(g, gid):
    """Server-side twin of the JS groupHtml(). gid is the group's stable index -
    group NAMES contain & and friends, so lookups must never use them."""
    worst = "down" if g["down"] > 0 else ("warn" if g["failing"] > 0 else "up")
    up = len(g["pages"]) - g["down"]
    open_cls = " open" if (g["down"] > 0) else ""
    rows = "".join(
        f'<div class="rowline" data-name="{esc(p["name"])}">{row_html(p)}</div>'
        for p in g["pages"])
    return (f'<div class="group{open_cls}" data-gid="{gid}">'
            f'<div class="group-head">'
            f'<svg class="ic caret"><use href="#i-chev"/></svg><span class="dot {worst}"></span>'
            f"<h3>{esc(g['name'])}</h3>"
            f'<span class="count">{up} up · {g["down"]} down</span></div>'
            f'<div class="rows">{rows}</div></div>')


def row_html(p):
    """Server-side twin of the JS rowHtml()."""
    dot = "down" if p["status"] == "down" else ("warn" if p["failing"] > 0 else "up")
    uptime = f'{p["uptime"]}%' if p["uptime"] is not None else "—"
    ms = f'{p["last_ms"]:,} ms' if p["last_ms"] is not None else "—"
    every = "every 60 s" if p["every"] <= 60 else f'every {max(1, p["every"] // 60)} min'
    bars = "".join(f'<span class="{b["c"]}" data-tip="{esc(b["t"])}"></span>'
                   for b in p["bars"])
    name_html = esc(p["name"])
    if p["url"]:
        name_html = f'<a href="{esc(p["url"])}" rel="noopener">{name_html}</a>'
    return (f'<span class="dot {dot}"></span>'
            f'<span class="r-name">{name_html}</span>'
            f'<span class="r-bars" title="last 24 hours, one bar per hour">{bars}</span>'
            f'<span class="r-stat"><b>{uptime}</b></span>'
            f'<span class="r-last">{ms}</span>'
            f'<span class="r-every">{every}</span>')


def counters_html(d):
    down = len(d["down"])
    up = len(d["pages"]) - down
    return (f'<div class="counter down"><svg class="ic down"><use href="#i-x"/></svg>'
            f'<div class="num">{down}</div><div class="lbl">DOWN</div></div>'
            f'<div class="counter up"><svg class="ic up"><use href="#i-check"/></svg>'
            f'<div class="num">{up}</div><div class="lbl">UP</div></div>'
            f'<div class="counter"><svg class="ic"><use href="#i-activity"/></svg>'
            f'<div class="num all">{len(d["pages"])}</div><div class="lbl">MONITORS</div></div>')


def render(data):
    generated = utcnow().strftime("%Y-%m-%d %H:%M:%S")
    if not data.get("ready"):
        content = ('<div class="events"><div class="event">The watcher has not '
                   "completed a check yet. This page fills in within a minute or "
                   "two.</div></div>")
        return PAGE.replace("__BANNER__", "").replace("__COUNTERS__", "") \
                   .replace("__KEY__", "").replace("__GROUPS__", "") \
                   .replace("__EVENTS__", content) \
                   .replace("__GENERATED__", generated)

    down, degraded, pages = data["down"], data["degraded"], data["pages"]
    if down:
        names = ", ".join(esc(p["name"]) for p in down[:6]) + ("…" if len(down) > 6 else "")
        banner = (f'<div class="banner bad"><svg class="ic"><use href="#i-octagon"/></svg>'
                  f'{len(down)} page{"s" if len(down) > 1 else ""} down · {names}'
                  "<small>Telegram alert already sent · a recovery alert follows when "
                  "the pages pass again</small></div>")
    elif degraded:
        names = ", ".join(esc(p["name"]) for p in degraded[:6])
        banner = (f'<div class="banner warn"><svg class="ic"><use href="#i-warn"/></svg>'
                  f'{len(degraded)} check{"s" if len(degraded) > 1 else ""} failing '
                  f'(waiting on the 2-in-a-row rule)<small>{names}</small></div>')
    else:
        banner = (f'<div class="banner ok"><svg class="ic"><use href="#i-check"/></svg>'
                  f"All {len(pages)} pages are up"
                  "<small>failures in the last 24 h: 0</small></div>")

    return (PAGE.replace("__BANNER__", banner)
                .replace("__COUNTERS__", counters_html(data))
                .replace("__KEY__", "".join(card_html(p) for p in data["key"]))
                .replace("__GROUPS__", "".join(group_html(g, gi)
                                               for gi, g in enumerate(data["groups"])))
                .replace("__EVENTS__", events_html(data))
                .replace("__GENERATED__", generated))


def events_html(data):
    if not data["events"]:
        return ""
    rows = []
    for e in data["events"]:
        badge = "down" if e["to"] == "down" else "up"
        ico = "i-x" if e["to"] == "down" else "i-check"
        label = "went DOWN" if e["to"] == "down" else "recovered"
        rows.append(f'<div class="event"><span class="when">{esc(e["at"])}</span>'
                    f'<span class="badge {badge}"><svg class="ic"><use href="#{ico}"/></svg>'
                    f'{label}</span><span>{esc(e["name"])}</span></div>')
    return ('<section><h2><span class="h2t"><svg class="ic"><use href="#i-clock"/></svg>'
            'Recent incidents</span></h2><div class="events">'
            + "".join(rows) + "</div></section>")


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
        # The route to the node can be slow; the JSON alone is ~240 KB raw and
        # compresses ~90%. Every browser sends Accept-Encoding: gzip.
        accepts_gzip = "gzip" in (self.headers.get("Accept-Encoding") or "").lower()
        if accepts_gzip and len(body) > 512:
            body = gzip.compress(body, compresslevel=6)
            self.send_header("Content-Encoding", "gzip")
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
