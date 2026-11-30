#!/usr/bin/env python3
"""Tests for scripts/pagediff.py - run with:  python tests/test_pagediff.py -v
No network is touched: fetch and alerting are stubbed."""

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import canary  # noqa: E402
import pagediff  # noqa: E402


# Real volatile constructs, taken from the live-site probe on 2026-11-28.
CACHED_HTML = """<!doctype html><html><head>
<meta name="ti-site-data" content="eyJyIjoiMTowISJ9">
<link rel="preload" data-smush-preload as="image" href="https://x.test/wp-content/smush-webp/hero.png.webp" fetchpriority="high" />
<link rel='stylesheet' id='elementor-post-5-css' href='https://www.x.test/wp-content/uploads/elementor/css/post-5.css?ver=179572' />
</head><body>
<h1>Mallard Roofing</h1>
<input type="hidden" id="_fluentform_4_fluentformnonce" name="_fluentform_4_fluentformnonce" value="5be9ccb7a2" />
<input type='hidden' name='_wp_http_referer' value='/' />
<script>var smush_detector = {"ajax_url":"https://x.test/wp-admin/admin-ajax.php","nonce":"8b6e3f3b1a","previous_data_version":"1","previous_data_hash":"baf989017b80b7784978ce4af6d02515"};</script>
<p>Call 405-364-4501 today.</p>
<!-- Cached by WP-Optimize (gzip) - https://teamupdraft.com/wp-optimize/ - Last modified: November 28, 2026 7:16 pm (UTC:0) -->
</body></html>"""

REGENERATED_HTML = CACHED_HTML.replace(
    'content="eyJyIjoiMTowISJ9"', 'content="eyJyIjoib3RoZXIhISJ9"').replace(
    '<link rel="preload" data-smush-preload as="image" href="https://x.test/wp-content/smush-webp/hero.png.webp" fetchpriority="high" />\n', "").replace(
    "?ver=179572", "?ver=179590").replace(
    "value='/'", "value='/?nocache=999999999'").replace(
    '"previous_data_version":"1"', '"previous_data_version":"-1"').replace(
    '"previous_data_hash":"baf989017b80b7784978ce4af6d02515"', '"previous_data_hash":"no-data"').replace(
    "value=\"5be9ccb7a2\"", "value=\"0a1b2c3d4e\"").replace(
    '"nonce":"8b6e3f3b1a"', '"nonce":"77aa88bb99"').replace(
    "<!-- Cached by WP-Optimize (gzip) - https://teamupdraft.com/wp-optimize/ - Last modified: November 28, 2026 7:16 pm (UTC:0) -->",
    "<!-- WP Optimize page cache - https://teamupdraft.com/wp-optimize/ - Page not served from cache  -->")

REALLY_CHANGED_HTML = CACHED_HTML.replace(
    "<h1>Mallard Roofing</h1>", "<h1>Welcome to some other company entirely</h1>").replace(
    "<p>Call 405-364-4501 today.</p>", "")


def make_check(name="home", body=CACHED_HTML, ok=True, url="https://www.x.test/"):
    return {"name": name, "ok": ok,
            "target": {"name": name, "url": url, "every": 60},
            "result": {"body": body, "ms": 100, "bytes": len(body), "status": 200,
                       "error": "", "final_url": url}}


class TestNormalize(unittest.TestCase):
    def test_cached_and_regenerated_normalize_identical(self):
        """The whole point: the probe's two HTML variants must hash equal."""
        self.assertEqual(pagediff.sha(pagediff.normalize(CACHED_HTML)),
                         pagediff.sha(pagediff.normalize(REGENERATED_HTML)))

    def test_nonces_and_volatile_fields_are_stripped(self):
        norm = pagediff.normalize(CACHED_HTML)
        self.assertNotIn("5be9ccb7a2", norm)
        self.assertNotIn("8b6e3f3b1a", norm)
        self.assertNotIn("eyJyIjoiMTowISJ9", norm)
        self.assertNotIn("baf989017b80b7784978ce4af6d02515", norm)
        self.assertNotIn("smush-preload", norm)
        self.assertNotIn("Cached by WP-Optimize", norm)
        # the content around them survives
        self.assertIn("Mallard Roofing", norm)
        self.assertIn("405-364-4501", norm)
        self.assertIn("_fluentform_4_fluentformnonce", norm)

    def test_real_content_changes_survive_normalization(self):
        self.assertNotEqual(pagediff.sha(pagediff.normalize(CACHED_HTML)),
                            pagediff.sha(pagediff.normalize(REALLY_CHANGED_HTML)))

    def test_asset_version_stamps_are_stripped(self):
        """The 2026-11-28 alert flood: ?ver= churn on stylesheet links."""
        self.assertNotIn("179572", pagediff.normalize(CACHED_HTML))
        self.assertIn('post-5.css?ver=', pagediff.normalize(CACHED_HTML))
        # the 2026-11-30 Elementor Pro update: PLUGIN-VERSION stamps (?ver=.4.1
        # -> .4.2) bumped site-wide and fired the budget again - strip any shape
        v = pagediff.normalize('<link href="https://x.test/widget-nav-menu.min.css?ver=.4.2">x</link>')
        self.assertNotIn(".4.2", v)
        self.assertIn("widget-nav-menu.min.css?ver=", v)
        # an unrelated query parameter is left alone
        kept = pagediff.normalize('<a href="https://x.test/page/?utm_source=t">x</a>')
        self.assertIn("utm_source=t", kept)

    def test_filebird_inline_style_block_is_stripped(self):
        """The 2026-11-29 Actions finding: FileBird's static inline <style>
        appears on some responses and not others (~1 KB on ~half the pages)."""
        block = ('<style id="filebird-block-filebird-gallery-style-inline-css">'
                 'ul.filebird-block-filebird-gallery{margin:auto!important}'
                 '</style>\n')
        base = "<html>\n<head>\n<link rel=\"one\">\n</head>\n<body>content</body></html>"
        with_block = base.replace('<link rel="one">\n', '<link rel="one">\n' + block)
        self.assertEqual(pagediff.sha(pagediff.normalize(base)),
                         pagediff.sha(pagediff.normalize(with_block)))
        # single-quoted id is stripped too; real content survives
        gone = pagediff.normalize("<html>\n" + block.replace('id="', "id='")
                                  + "kept\n</html>")
        self.assertNotIn("filebird", gone)
        self.assertIn("kept", gone)


class TestSummarize(unittest.TestCase):
    def test_counts_and_samples(self):
        summary = pagediff.summarize_diff("line one\nline two\nline three",
                                          "line one\nCHANGED\nline three\nline four")
        self.assertIn("2 lines added", summary)
        self.assertIn("1 removed", summary)
        self.assertIn("+ CHANGED", summary)
        self.assertIn("+ line four", summary)
        self.assertIn("- line two", summary)

    def test_capped(self):
        summary = pagediff.summarize_diff("a\n" * 200, "b\n" * 200, max_chars=80)
        self.assertLessEqual(len(summary), 80)


class TestStore(unittest.TestCase):
    def test_round_trip_and_snapshot(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = pagediff.Store(Path(tmp))
            entry = store.page("some/page name")
            entry.update(url="https://x.test/", sha="abc", norm_size=10, checked="T")
            store.write_snapshot("some/page name", "<html>x" * 500)
            store.save()

            reopened = pagediff.Store(Path(tmp))
            self.assertEqual(reopened.data["pages"]["some/page name"]["sha"], "abc")
            self.assertIn("<html>x", reopened.read_snapshot("some/page name"))
            self.assertIsNone(reopened.read_snapshot("missing"))

    def test_corrupt_store_starts_fresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pagediff.json").write_text("{nope", encoding="utf-8")
            store = pagediff.Store(Path(tmp))
            self.assertEqual(store.data["pages"], {})


class TestObserve(unittest.TestCase):
    """The full flow: baseline silently, alert once on confirmed change, ignore blips."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state_dir = Path(self.dir.name)
        self.config = {"user_agent": "test-agent", "timeout_seconds": 5,
                       "pagediff": {"enabled": True}}
        self.env = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_CHAT_ID": "1"}
        self.alerts = []
        self._original_deliver = canary.deliver_alerts
        self._original_fetch = canary.fetch
        canary.deliver_alerts = self._deliver
        canary.fetch = self._fetch
        self.fetch_bodies = {}

    def tearDown(self):
        canary.deliver_alerts = self._original_deliver
        canary.fetch = self._original_fetch
        self.dir.cleanup()

    def _deliver(self, env, log, subject, body, dry_run):
        self.alerts.append((subject, body, dry_run))
        return True

    def _fetch(self, url, user_agent, timeout):
        import time as _time
        return {"status": 200, "final_url": url, "content_type": "text/html",
                "bytes": len(self.fetch_bodies.get(url, "")),
                "ms": 10, "body": self.fetch_bodies.get(url, ""), "error": ""}

    def _log(self):
        class Log:
            def __init__(self):
                self.lines = []

            def write(self, line):
                self.lines.append(line)

            def close(self):
                pass

        return Log()

    def _observe(self, checks, dry_run=False):
        return pagediff.observe(checks, config=self.config, env=self.env,
                                log=self._log(), state_dir=self.state_dir,
                                dry_run=dry_run)

    def test_baseline_then_change_alerts_once_then_quiet(self):
        check = make_check()
        # run 1: baseline, silent
        self.assertEqual(self._observe([check]), [])
        # run 2: identical, silent
        self.assertEqual(self._observe([make_check()]), [])
        self.assertEqual(self.alerts, [])
        # run 3: the site now serves different content (check + confirming
        # re-fetch both return it) -> one alert
        self.fetch_bodies["https://www.x.test/"] = REALLY_CHANGED_HTML
        self.assertEqual(self._observe([make_check(body=REALLY_CHANGED_HTML)]), ["home"])
        self.assertEqual(len(self.alerts), 1)
        self.assertIn("CONTENT CHANGED: home", self.alerts[0][0])
        self.assertIn("other company", self.alerts[0][1])
        # run 4: same as the new baseline, quiet
        self.assertEqual(self._observe([make_check(body=REALLY_CHANGED_HTML)]), [])
        self.assertEqual(len(self.alerts), 1)

    def test_blip_is_not_alerted_when_refetch_matches_baseline(self):
        check = make_check()
        self._observe([check])
        # one run sees different bytes (the site's cache was mid-regeneration),
        # but the confirming re-fetch returns the baseline -> no alert, and the
        # baseline still stands for later runs
        self.fetch_bodies["https://www.x.test/"] = CACHED_HTML  # refetch = baseline
        self.assertEqual(self._observe([make_check(body=REGENERATED_HTML)]), [])
        self.assertEqual(self.alerts, [])
        self.fetch_bodies.clear()
        self.assertEqual(self._observe([make_check()]), [])  # baseline unchanged
        self.assertEqual(self.alerts, [])

    def test_dry_run_stores_the_new_baseline_but_suppresses(self):
        self._observe([make_check()])
        self.fetch_bodies["https://www.x.test/"] = REALLY_CHANGED_HTML
        self.assertEqual(self._observe([make_check(body=REALLY_CHANGED_HTML)],
                                       dry_run=True), ["home"])
        self.assertTrue(self.alerts[0][2])  # dry_run flag visible
        # the baseline moved: the next run is quiet even with alerts live
        self.fetch_bodies.clear()
        self.assertEqual(self._observe([make_check(body=REALLY_CHANGED_HTML)]), [])

    def test_failing_and_tiny_checks_are_ignored(self):
        self.assertEqual(self._observe([make_check(ok=False)]), [])
        self.assertEqual(self._observe([make_check(body="<html>tiny</html>")]), [])
        store = pagediff.Store(self.state_dir)
        self.assertEqual(store.data["pages"], {})

    def test_store_records_url_and_change_count(self):
        self._observe([make_check()])
        self.fetch_bodies["https://www.x.test/"] = REALLY_CHANGED_HTML
        self._observe([make_check(body=REALLY_CHANGED_HTML)])
        store = pagediff.Store(self.state_dir)
        entry = store.data["pages"]["home"]
        self.assertEqual(entry["url"], "https://www.x.test/")
        self.assertEqual(entry["changes"], 1)

    def test_cooldown_silences_repeat_alerts_for_a_page(self):
        """A churning page must never flood the channel: after one alert,
        further confirmed changes within the cooldown update silently."""
        self._observe([make_check()])
        self.fetch_bodies["https://www.x.test/"] = REALLY_CHANGED_HTML
        self.assertEqual(self._observe([make_check(body=REALLY_CHANGED_HTML)]), ["home"])
        body_v3 = REALLY_CHANGED_HTML.replace("other company", "third variant")
        self.fetch_bodies["https://www.x.test/"] = body_v3
        log = self._log()
        confirmed = pagediff.observe([make_check(body=body_v3)], config=self.config,
                                     env=self.env, log=log, state_dir=self.state_dir,
                                     dry_run=False)
        self.assertEqual(confirmed, [])                      # cooldown: no alert
        self.assertEqual(len(self.alerts), 1)                # still just the one
        self.assertTrue(any("cooldown" in line for line in log.lines))

    def test_global_hourly_budget(self):
        saved_cooldown, saved_cap = (pagediff.ALERT_COOLDOWN_SECONDS,
                                     pagediff.MAX_ALERTS_PER_HOUR)
        pagediff.ALERT_COOLDOWN_SECONDS, pagediff.MAX_ALERTS_PER_HOUR = 0, 2
        try:
            pages = [make_check(f"p{i}", url=f"https://www.x.test/p{i}")
                     for i in (1, 2, 3)]
            self._observe(pages)
            for i in (1, 2, 3):
                self.fetch_bodies[f"https://www.x.test/p{i}"] = \
                    f"<h1>variant {i}</h1>" + CACHED_HTML
            results = self._observe([make_check(f"p{i}",
                                 body=f"<h1>variant {i}</h1>" + CACHED_HTML,
                                 url=f"https://www.x.test/p{i}") for i in (1, 2, 3)])
            self.assertEqual(results, ["p1", "p2"])          # p3 hits the budget
            self.assertEqual(len(self.alerts), 2)
        finally:
            pagediff.ALERT_COOLDOWN_SECONDS, pagediff.MAX_ALERTS_PER_HOUR = \
                saved_cooldown, saved_cap

    def test_old_version_store_is_silently_rebaselined(self):
        """Bumping STORE_VERSION (normalize rules changed) must never spam."""
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "pagediff.json").write_text(json.dumps(
                {"version": 1, "pages": {"home": {"url": "u", "sha": "old",
                                                  "norm_size": 5, "checked": "t"}}}),
                encoding="utf-8")
            confirmed = pagediff.observe([make_check()], config=self.config,
                                         env=self.env, log=self._log(),
                                         state_dir=Path(tmp), dry_run=False)
            self.assertEqual(confirmed, [])                  # baseline, not alert
            self.assertEqual(pagediff.Store(Path(tmp)).data["pages"]["home"]["sha"],
                             pagediff.sha(pagediff.normalize(CACHED_HTML)))


if __name__ == "__main__":
    unittest.main(verbosity=2)
