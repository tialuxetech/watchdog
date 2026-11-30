# Mallard Roofing site watchdog

Watches **https://www.mallardroofing.com/** from two independent places and
tells Telegram when a page stops working, silently changes, or when one of the
watchers itself stops.

Status page: **http://se5.nodaroo.fun:26464/** (48 monitors, refreshes itself)

Everything here is plain Python 3 with the standard library only (tested on
3.12 and 3.13). Nothing to install, no database, no framework.

## The four layers

| # | Layer | Where it runs | What it does |
|---|-------|---------------|--------------|
| 1 | UptimeRobot | uptimerobot.com (own account) | Primary monitor, every 5 min. Not part of this repo. |
| 2 | Canary + pagediff + status page | Nodaroo container `watchdog-1`, Stockholm | Checks every page, 60 s on the five lead pages. Watches for content changes. Serves the status page. |
| 3 | Second-opinion canary + UptimeRobot watcher | GitHub Actions (this repo) | The same page checks from another network; forwards UptimeRobot events and notices when UptimeRobot stops checking. |
| 4 | Healthchecks.io dead-man's switches | hc-ping.com | Emails you when a watcher above goes silent. |

No layer depends on another. If the container disappears, layers 1, 3 and 4
keep working and the status page is the only thing lost.

## What gets checked

The page list is the site's own `page-sitemap.xml` (47 pages, re-read every
6 h), plus `/wp-json/`. No page is a favourite: every page gets the same check.

- Fast lane (checked every 60 s because their job is to bring in a lead):
  `/`, `/contact/`, `/roof-quote-in-30-seconds/`, `/free-roof-inspection/`,
  `/24-7-emergency-roof-repair/`
- Every other page: a few per tick in rotation, so the whole site is covered
  about every 8 minutes.

For each page: HTTP 200, no redirect, at least 20 KB, the strings
"Mallard Roofing" and "405-364-4501" present. Container only: every stylesheet
file the page links must load as CSS and must not have collapsed to under a
quarter of its first-seen size; a contact form the page used to show must
still be there. A change that lasts a day counts as a redesign and is accepted.

A page is only declared **down after 2 checks in a row fail**, so one dropped
request never wakes anybody. One alert when it goes down, one when it recovers.

`pagediff` (container only) compares each page with its last saved copy after
removing the parts that change on their own (cache stamps, nonces, plugin
version numbers). A change is confirmed by a second fetch, then alerts once
and becomes the new normal. At most one alert per page per 30 minutes and ten
per hour, so a site-wide edit cannot flood the channel.

All settings live in `config/canary-targets.json`, with comments at the top.

## Alerts you may receive

| Message | Meaning | What to do |
|---------|---------|------------|
| 🛠 test alert | Sent at every container start | Nothing. It proves alerting works. |
| 🔴 DOWN / 🟢 RECOVERED: *page* | A page failed / passed 2 checks in a row | Open the status page, then the page itself |
| 🔴 DOWN / 🟢 RECOVERED (UptimeRobot): *monitor* | Forwarded from UptimeRobot | Same as UptimeRobot's own email |
| 🟠 CONTENT CHANGED: *page* | Page loads fine but its content moved; includes a short diff | Expected edit? Nothing. Unexpected? Look at the page |
| 🟠 UptimeRobot looks STALE | UptimeRobot's newest check data is over 36 h old | Log into UptimeRobot and look |
| 📊 daily report | Once a day at 15:23 UTC (09:23 US Central in winter) | Read it; lists anything failing |
| Email from Healthchecks.io | A watcher stopped reporting | See "When a watcher goes silent" |

Email (SMTP) is supported but not switched on; see `.env.example`.

## Repository map

```
app.py                     container entry point: starts the canary loop and the status page
scripts/canary.py          the checker (pages, stylesheets, forms, state, alerts)
scripts/pagediff.py        silent content-change detection
scripts/status_server.py   the status page
scripts/ur_watch.py        UptimeRobot forwarder + staleness watch (Actions only)
config/canary-targets.json all settings: markers, fast lane, groups, thresholds
tests/                     python tests/test_canary.py  (also test_pagediff, test_ur_watch)
tools/nodaroo_push.py      push a file to the container / restart it (needs an API key)
.github/workflows/         watch.yml (canary + UptimeRobot), digest.yml (daily report)
actions-state/             state written by the Actions runs, committed back to the repo
state/                     container state: not committed (git-ignored)
.env                       secrets: not committed (git-ignored). Template: .env.example
```

## Making a change

1. Edit, then run the tests: `python tests/test_canary.py`,
   `python tests/test_pagediff.py`, `python tests/test_ur_watch.py`.
2. `git push`. GitHub Actions picks the change up on its next run by itself.
3. To update the container: click **Restart** on the server in the Nodaroo
   panel. Every start pulls the repo first. You will get one 🛠 test message.

Common edits:

- Add a page to the fast lane, or sort pages into status-page groups:
  `config/canary-targets.json` (`fast_lane`, `groups`).
- Check faster or slower on the container: `DEFAULT_INTERVAL` in `app.py`.
- See what a check would say right now, without alerts:
  `python scripts/canary.py --dry-run`
- Run the Actions checks now instead of waiting: repo → Actions → *watch* →
  **Run workflow**.

## Secrets

| Name | Lives in | Used by |
|------|----------|---------|
| `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID` | container `.env` **and** GitHub secret | every alert |
| `HEALTHCHECK_PING_URL` | both | canary heartbeat |
| `HEALTHCHECK_DAILY_URL`, `HEALTHCHECK_UR_URL`, `UR_API_KEY` | GitHub secret only | daily digest, UptimeRobot watcher |
| Nodaroo client API key (`ptlc_…`) | nowhere in the repo | only `tools/nodaroo_push.py` |

GitHub: repo → Settings → Secrets and variables → Actions. Container: the
`.env` file next to `app.py`, edited in the panel's Files tab.

## Rebuilding the container

If the container is deleted or the host shuts down:

1. Nodaroo → create a server: **python generic**, any location, maximum sliders.
2. Tab **Startup**: `GIT_ADDRESS` = `https://github.com/tialuxetech/watchdog`,
   `BRANCH` = `main`, `USER_UPLOAD` = `0`, `AUTO_UPDATE` = `1`, `PY_FILE` = `app.py`.
3. **Start**. The server clones this repo and begins checking (silently: no
   secrets yet).
4. Tab **Files**: create `.env` at the server root with the three values above.
5. **Restart**. The 🛠 test message arrives; the status page is on the new
   server address.
6. If the address changed, update the name in the footer of
   `scripts/status_server.py` and this file.

Nothing else needs redoing: GitHub Actions and Healthchecks do not know or
care where the container lives.

On any other machine with Python 3:

```
git clone https://github.com/tialuxetech/watchdog
cd watchdog            # create .env here, from .env.example
PORT=8080 python3 app.py
```

## When a watcher goes silent

Healthchecks.io emails you when a check is late. Which check, which problem:

| Check | Fed by | Late means |
|-------|--------|------------|
| the first check you created | the container, every 60 s | Container down, or cannot reach the internet |
| `watchdog-daily` (1 day / 1 day) | daily digest job | GitHub's scheduler skipped the daily run, or the job failed |
| `watchdog-ur-watch` (12 h / 12 h) | UptimeRobot watcher job | GitHub's scheduler skipped many runs, or the job failed |

## Known limits (all measured, 2026-11-27 to 11-30)

- **GitHub's scheduler is unreliable.** The workflow asks for a run every
  30 minutes; in its first 20 hours it ran twice (04:09 and 16:08 UTC), both
  successfully. Treat layer 3 as a few-times-a-day second opinion. The "Run
  workflow" button always works.
- **GitHub's runners see the site differently.** The host returns 404s for the
  site's CSS files to datacenter addresses, and serves photo galleries in a
  random order to visitors without a cached copy. So stylesheet checks and
  content diffing run only on the container, where both are reliable.
- **UptimeRobot staleness is coarse.** The free plan exposes check data that
  is up to a day old, so "stale" there means 36 hours.
- **Only pages are checked.** Blog posts and archive pages listed in the other
  sitemaps are not.
- **Free hosting.** Nodaroo promises nothing; the container can vanish. That
  is what the 10-minute rebuild above is for.
