#!/usr/bin/env python3
"""Tests for scripts/canary.py - run with:  python tests/test_canary.py -v
No network is touched: fetch is stubbed, alert channels are never called."""

import gzip
import json
import sys
import tempfile
import time
import unittest
import urllib.parse
import zlib
from email import message_from_string
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import canary  # noqa: E402


def make_result(status=200, body="ok", final_url=None, content_type="text/html",
                error="", ms=10, bytes_=None):
    return {
        "status": status,
        "final_url": final_url or "https://example.test/page/",
        "content_type": content_type,
        "bytes": bytes_ if bytes_ is not None else len(body.encode()),
        "ms": ms,
        "body": body,
        "error": error,
    }


def make_config(tmp, targets, consecutive_failures=2):
    config = {
        "user_agent": "test-agent",
        "timeout_seconds": 5,
        "consecutive_failures": consecutive_failures,
        "targets": targets,
    }
    path = Path(tmp) / "config.json"
    path.write_text(json.dumps(config), encoding="utf-8")
    return path


class TestEvaluate(unittest.TestCase):
    def test_all_good(self):
        target = {"url": "u", "markers": ["Mallard Roofing"], "final_url": "https://example.test/page/",
                  "expect_status": 200, "content_type_contains": "text/html", "min_bytes": 5}
        result = make_result(body="Mallard Roofing rocks", bytes_=100)
        self.assertEqual(canary.evaluate(target, result), [])

    def test_status_mismatch(self):
        problems = canary.evaluate({"url": "u"}, make_result(status=404))
        self.assertTrue(any("HTTP 404" in p for p in problems))

    def test_marker_missing(self):
        problems = canary.evaluate({"url": "u", "markers": ["Nope"]}, make_result())
        self.assertTrue(any('missing marker "Nope"' in p for p in problems))

    def test_unexpected_redirect(self):
        problems = canary.evaluate(
            {"url": "u", "final_url": "https://expected.test/"}, make_result())
        self.assertTrue(any("redirected to" in p for p in problems))

    def test_content_type(self):
        problems = canary.evaluate(
            {"url": "u", "content_type_contains": "text/css"},
            make_result(content_type="text/html; charset=UTF-8"))
        self.assertTrue(any("content-type" in p for p in problems))

    def test_min_bytes(self):
        problems = canary.evaluate({"url": "u", "min_bytes": 1000},
                                   make_result(body="tiny"))
        self.assertTrue(any("bytes" in p for p in problems))

    def test_error_short_circuits(self):
        problems = canary.evaluate({"url": "u", "markers": ["x"]},
                                   make_result(error="URLError: dead"))
        self.assertEqual(len(problems), 1)


class TestDecodeBody(unittest.TestCase):
    class Headers(dict):
        def get_content_charset(self):
            return "utf-8"

    def test_gzip(self):
        raw = gzip.compress("hello gzip".encode())
        text, problem = canary.decode_body(raw, self.Headers({"Content-Encoding": "gzip"}))
        self.assertIsNone(problem)
        self.assertEqual(text, "hello gzip")

    def test_zlib_deflate(self):
        raw = zlib.compress("hello deflate".encode())
        text, problem = canary.decode_body(raw, self.Headers({"Content-Encoding": "deflate"}))
        self.assertEqual(text, "hello deflate")

    def test_raw_deflate(self):
        co = zlib.compressobj(wbits=-zlib.MAX_WBITS)
        raw = co.compress(b"raw") + co.flush()
        text, _ = canary.decode_body(raw, self.Headers({"Content-Encoding": "deflate"}))
        self.assertEqual(text, "raw")

    def test_identity_and_unknown(self):
        self.assertEqual(canary.decode_body(b"plain", self.Headers({})), ("plain", None))
        text, problem = canary.decode_body(b"x", self.Headers({"Content-Encoding": "br"}))
        self.assertTrue(problem and "unsupported" in problem)


class TestStateMachine(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state_path = Path(self.dir.name) / "state.json"

    def tearDown(self):
        self.dir.cleanup()

    def test_down_requires_two_failures(self):
        state = canary.StateStore(self.state_path)
        self.assertFalse(state.record_failure("a", 2))   # fails=1, still up
        self.assertTrue(state.record_failure("a", 2))    # fails=2 -> DOWN
        self.assertEqual(state.down_names(), ["a"])

    def test_recovery_on_first_success(self):
        state = canary.StateStore(self.state_path)
        state.record_failure("a", 2)
        state.record_failure("a", 2)
        self.assertTrue(state.record_success("a"))       # down -> up
        self.assertFalse(state.record_success("a"))      # already up
        self.assertEqual(state.down_names(), [])

    def test_state_survives_restart(self):
        state = canary.StateStore(self.state_path)
        state.record_failure("a", 1)
        state.record_failure("b", 1)
        reopened = canary.StateStore(self.state_path)
        self.assertEqual(reopened.down_names(), ["a", "b"])

    def test_corrupt_state_starts_fresh(self):
        self.state_path.write_text("{not json", encoding="utf-8")
        state = canary.StateStore(self.state_path)
        self.assertEqual(state.get("a")["status"], "up")

    def test_threshold_three(self):
        state = canary.StateStore(self.state_path)
        self.assertFalse(state.record_failure("a", 3))
        self.assertFalse(state.record_failure("a", 3))
        self.assertTrue(state.record_failure("a", 3))


class TestHistory(unittest.TestCase):
    """note_result feeds the status page: latest outcome + hourly ok/fail buckets."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = canary.StateStore(Path(self.dir.name) / "state.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_note_result_records_latest_and_bucket(self):
        self.state.note_result("home", True, 250, "https://x.test/", 60)
        self.state.note_result("home", False, 9000, "https://x.test/", 60)
        entry = self.state.get("home")
        self.assertEqual(entry["url"], "https://x.test/")
        self.assertEqual(entry["every"], 60)
        self.assertFalse(entry["last_ok"])
        self.assertEqual(entry["last_ms"], 9000)
        hour = entry["last_at"][:13] + ":00:00Z"
        self.assertEqual(entry["hist"][hour], [1, 1])

    def test_old_buckets_are_pruned(self):
        stale = "2020-01-01T00:00:00Z"
        self.state.get("home")["hist"] = {stale: [5, 0]}
        self.state.dirty = True
        self.state.note_result("home", True, 10, "https://x.test/", 60)
        self.assertNotIn(stale, self.state.get("home")["hist"])
        self.assertLessEqual(len(self.state.get("home")["hist"]), canary.HISTORY_HOURS)

    def test_history_survives_restart(self):
        self.state.note_result("home", True, 250, "https://x.test/", 60)
        self.state.save()
        reopened = canary.StateStore(Path(self.dir.name) / "state.json")
        self.assertEqual(reopened.get("home")["last_ms"], 250)


class TestSeed(unittest.TestCase):
    """After a restart the rotation resumes where the state file left off."""

    def test_seed_sets_last_from_state_and_tolerates_gaps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = canary.StateStore(path)
            state.note_result("fresh", True, 10, "https://x.test/", 60)
            state.save()
            memory = canary.Memory()
            canary.seed_memory_from_state(memory, path, [{"name": "fresh"},
                                                         {"name": "never-checked"}])
            self.assertIn("fresh", memory.last)
            self.assertNotIn("never-checked", memory.last)
            # a freshly checked target is not due again for its interval
            self.assertFalse(memory.due("fresh", 900))
            self.assertTrue(memory.due("never-checked", 900))

    def test_seed_ignores_bad_timestamps(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "state.json"
            state = canary.StateStore(path)
            state.get("weird")["last_at"] = "not-a-timestamp"
            state.dirty = True
            state.save()
            memory = canary.Memory()
            canary.seed_memory_from_state(memory, path, [{"name": "weird"}])
            self.assertNotIn("weird", memory.last)


class TestPrune(unittest.TestCase):
    """Entries the current plan no longer checks leave the state (and the page)."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = canary.StateStore(Path(self.dir.name) / "state.json")

    def tearDown(self):
        self.dir.cleanup()

    def test_stale_entries_removed_recent_kept(self):
        self.state.note_result("active", True, 10, "https://x.test/", 60)
        legacy = self.state.get("legacy")          # old-format entry: no last_at
        legacy["status"] = "up"
        old = self.state.get("stale")
        old["last_at"] = "2020-01-01T00:00:00Z"    # active-plan name but ancient
        self.state.dirty = True
        self.state.prune({"active", "stale"})      # legacy is NOT in the plan
        self.assertIn("active", self.state.data["targets"])
        self.assertIn("stale", self.state.data["targets"])   # in plan: kept
        self.assertNotIn("legacy", self.state.data["targets"])
        self.state.save()
        self.assertEqual(
            canary.StateStore(Path(self.dir.name) / "state.json").data["targets"],
            self.state.data["targets"])


class TestMessages(unittest.TestCase):
    def test_failure_message_marks_new_down(self):
        failing = [("home", {"url": "https://x/"}, ["missing marker \"z\""])]
        text = canary.failure_message(failing, {"home"}, ["other"], "T")
        self.assertIn("CHECKS FAILING", text)
        self.assertIn("NEW, just went down", text)
        self.assertIn("Passed: other", text)

    def test_recovery_message(self):
        self.assertIn("RECOVERED", canary.recovery_message(["home"], "T"))

    def test_digest_message(self):
        checks = [
            {"name": "ok-one", "target": {"url": "u1"}, "result": make_result(), "problems": []},
            {"name": "bad-one", "target": {"url": "u2"}, "result": make_result(),
             "problems": ["missing marker \"q\""]},
        ]
        state = canary.StateStore(Path(tempfile.mkdtemp()) / "s.json")
        state.record_failure("bad-one", 1)
        text = canary.digest_message(checks, state, "T")
        self.assertIn("1 of 2 checks FAILING", text)
        self.assertIn("Still marked down in state: bad-one", text)

    def test_failure_message_caps_the_passed_list(self):
        failing = [("home", {"url": "https://x/"}, ["missing marker \"z\""])]
        text = canary.failure_message(failing, {"home"}, [f"page{i}" for i in range(30)], "T")
        self.assertIn("Passed: page0, page1", text)
        self.assertIn("page11 and 18 more", text)
        self.assertNotIn("page12", text)


class TestPlan(unittest.TestCase):
    """How the config and the sitemap become the list of checks, and which run per tick."""

    SITE = {"sitemap": "https://www.example.test/page-sitemap.xml", "every_seconds": 900,
            "markers": ["Brand"], "min_bytes": 1000, "stylesheets": True, "forms": True}

    def test_fast_lane_first_then_every_page_no_duplicates(self):
        config = {"site": self.SITE, "fast_lane": ["/", "/contact/"],
                  "targets": [{"name": "api", "url": "https://www.example.test/wp-json/",
                               "markers": ["Brand"], "every_seconds": 300}]}
        pages = ["https://www.example.test/", "https://www.example.test/about/",
                 "https://www.example.test/contact/"]
        targets = canary.plan_targets(config, pages, 60)
        self.assertEqual([t["name"] for t in targets], ["home", "contact", "about", "api"])
        self.assertEqual([t["every"] for t in targets], [60, 60, 900, 300])
        self.assertEqual(targets[2]["url"], "https://www.example.test/about/")
        self.assertEqual(targets[2]["markers"], ["Brand"])
        self.assertEqual(targets[2]["min_bytes"], 1000)
        self.assertTrue(targets[0]["stylesheets"] and targets[0]["forms"])

    def test_fast_lane_page_is_checked_even_if_the_sitemap_omits_it(self):
        targets = canary.plan_targets({"site": self.SITE, "fast_lane": ["/quote/"]}, [], 60)
        self.assertEqual(targets[0]["url"], "https://www.example.test/quote/")

    def test_config_with_only_extra_targets(self):
        config = {"targets": [{"name": "api", "url": "https://x.test/api", "markers": ["a"]}]}
        self.assertEqual(canary.plan_targets(config, [], 60),
                         [{"name": "api", "url": "https://x.test/api", "markers": ["a"],
                           "every": 60}])

    def test_due_targets_keeps_the_fast_lane_and_caps_the_rest(self):
        now = time.time()
        memory = canary.Memory()
        targets = ([{"name": f"fast{i}", "every": 60} for i in range(3)]
                   + [{"name": f"slow{i}", "every": 900} for i in range(8)])
        memory.last["slow7"] = now            # checked a moment ago: not due
        memory.last["slow0"] = now - 5000     # checked longest ago: first in line
        for i in range(1, 7):
            memory.last[f"slow{i}"] = now - 1000
        due = canary.due_targets(targets, memory, 60)
        self.assertEqual([t["name"] for t in due],
                         ["fast0", "fast1", "fast2", "slow0", "slow1", "slow2", "slow3",
                          "slow4", "slow5"])


class TestFetch(unittest.TestCase):
    class Headers(dict):
        def get_content_charset(self):
            return "utf-8"

    def test_asks_for_gzip_and_reports_the_plain_size(self):
        seen = {}
        headers = self.Headers({"Content-Type": "text/html", "Content-Encoding": "gzip"})

        class Response:
            status = 200

            def __init__(self):
                self.headers = headers

            def read(self):
                return gzip.compress(b"x" * 5000)

            def geturl(self):
                return "https://example.test/"

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout=None):
            seen["encoding"] = request.get_header("Accept-encoding")
            return Response()

        original = canary.urllib.request.urlopen
        canary.urllib.request.urlopen = fake_urlopen
        try:
            result = canary.fetch("https://example.test/", "test-agent", 5)
        finally:
            canary.urllib.request.urlopen = original
        self.assertEqual(seen["encoding"], "gzip")
        self.assertEqual(result["bytes"], 5000)
        self.assertEqual(result["body"], "x" * 5000)
        self.assertEqual(result["error"], "")


class TestPageRules(unittest.TestCase):
    """The rules every page gets: its linked stylesheets and the forms it showed."""

    CSS = "https://www.x.test/wp-content/uploads/elementor/css/post-9.css"

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.state = canary.StateStore(Path(self.dir.name) / "state.json")
        self.config = {"user_agent": "test-agent", "timeout_seconds": 5}
        self.responses = {}
        self.calls = []
        self._original_fetch = canary.fetch
        canary.fetch = self._fetch

    def tearDown(self):
        canary.fetch = self._original_fetch
        self.dir.cleanup()

    def _fetch(self, url, user_agent, timeout):
        self.calls.append(url)
        return self.responses[url]

    def sheet(self, size, status=200, content_type="text/css"):
        return make_result(body="." * size, status=status, content_type=content_type,
                           final_url=self.CSS)

    def test_stylesheet_links(self):
        body = ('<link href="https://www.x.test/wp-content/uploads/elementor/css/post-12.css?ver=1">'
                '<link href="https://www.x.test/wp-content/uploads/elementor/css/post-7.css">')
        self.assertEqual(canary.stylesheet_links(body),
                         ["https://www.x.test/wp-content/uploads/elementor/css/post-12.css",
                          "https://www.x.test/wp-content/uploads/elementor/css/post-7.css"])

    def test_stylesheet_must_load_as_css(self):
        self.responses[self.CSS] = self.sheet(5000, status=404)
        name, problems = canary.check_stylesheet(self.CSS, self.config, self.state)
        self.assertEqual(name, "style post-9.css")
        self.assertTrue(any("HTTP 404" in p for p in problems))
        self.responses[self.CSS] = self.sheet(5000, content_type="text/html")
        self.assertTrue(any("content-type" in p for p in
                            canary.check_stylesheet(self.CSS, self.config, self.state)[1]))

    def test_collapsed_stylesheet_alerts_then_a_redesign_is_accepted(self):
        def problems():
            return canary.check_stylesheet(self.CSS, self.config, self.state)[1]
        self.responses[self.CSS] = self.sheet(40000)
        self.assertEqual(problems(), [])                        # remembered at 40000 bytes
        self.responses[self.CSS] = self.sheet(5000)
        self.assertIn("collapsed from 40000 to 5000 bytes", problems())
        self.responses[self.CSS] = self.sheet(40000)
        self.assertEqual(problems(), [])
        self.responses[self.CSS] = self.sheet(5000)
        self.assertTrue(problems())                             # a fresh collapse, a fresh day
        # small for a whole day = a redesign, not a breakage
        self.state.set_fact("stylesheets", "style post-9.css",
                            small_since=time.time() - canary.RELEARN_SECONDS - 1)
        self.assertEqual(problems(), [])
        self.assertEqual(self.state.fact("stylesheets", "style post-9.css")["bytes"], 5000)

    def test_stylesheet_that_started_small_is_never_size_checked(self):
        self.responses[self.CSS] = self.sheet(300)              # like post-5.css on the live site
        canary.check_stylesheet(self.CSS, self.config, self.state)
        self.responses[self.CSS] = self.sheet(0)
        self.assertEqual(canary.check_stylesheet(self.CSS, self.config, self.state)[1], [])

    def test_page_fails_when_a_linked_stylesheet_is_broken(self):
        page = {"name": "home", "url": "https://www.x.test/", "final_url": "https://www.x.test/",
                "markers": ["Brand"], "every": 60, "stylesheets": True}
        body = '<a>Brand</a><link href="' + self.CSS + '?ver=2">'
        self.responses[page["url"]] = make_result(body=body, final_url=page["url"])
        self.responses[self.CSS] = self.sheet(5000)
        checks = canary.run_checks(self.config, [page, {**page, "name": "about"}])
        self.assertEqual([c["ok"] for c in checks], [True, True])
        self.assertEqual(self.calls, [page["url"], self.CSS, page["url"]])  # once for both pages

        self.responses[self.CSS] = self.sheet(5000, status=500)
        checks = canary.run_checks(self.config, [page], canary.Memory())
        self.assertIn("stylesheet post-9.css: HTTP 500 (expected 200)", checks[0]["problems"])

    def test_page_fails_when_a_remembered_form_is_gone(self):
        name, body = "contact", '<h1>Brand</h1><div id="fluentform_4"></div>'
        broken = "<h1>Brand</h1>"
        self.assertEqual(canary.form_problems(name, body, self.state), [])
        self.assertEqual(canary.form_problems(name, body, self.state), [])
        self.assertEqual(canary.form_problems(name, broken, self.state),
                         ["contact form fluentform_4 is gone"])
        self.assertEqual(canary.form_problems(name, body, self.state), [])   # it came back
        canary.form_problems(name, broken, self.state)
        # gone for a whole day = a redesign, not a breakage
        self.state.set_fact("forms", name, missing_since=time.time() - canary.RELEARN_SECONDS - 1)
        self.assertEqual(canary.form_problems(name, broken, self.state), [])

    def test_page_that_never_had_a_form_never_alerts(self):
        self.assertEqual(canary.form_problems("faq", "<h1>Brand</h1>", self.state), [])
        self.assertEqual(canary.form_problems("faq", "<h1>Brand</h1>", self.state), [])


class TestEmailBuild(unittest.TestCase):
    def test_headers_and_body(self):
        msg = canary.build_email("subj here", "body line", "from@x.test",
                                 ["a@x.test", "b@x.test"])
        self.assertEqual(msg["Subject"], "subj here")
        self.assertEqual(msg["From"], "from@x.test")
        self.assertEqual(msg["To"], "a@x.test, b@x.test")
        self.assertIn("body line", msg.get_content())

    def test_send_email_not_configured_returns_none(self):
        self.assertIsNone(canary.send_email({}, "s", "b"))

    def test_send_email_missing_recipients(self):
        env = {"SMTP_HOST": "smtp.x.test", "SMTP_PORT": "587",
               "ALERT_EMAIL_FROM": "from@x.test"}
        ok, detail = canary.send_email(env, "s", "b")
        self.assertFalse(ok)
        self.assertIn("ALERT_EMAIL_TO", detail)


class TestEndToEnd(unittest.TestCase):
    """Full main() runs with fetch stubbed - verifies the state machine wiring."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.tmp = Path(self.dir.name)
        self.ok_target = {"name": "good", "url": "https://good.test/",
                          "markers": ["hello"]}
        self.bad_target = {"name": "broken", "url": "https://bad.test/",
                           "markers": ["hello"]}
        self.config_path = make_config(self.tmp, [self.ok_target, self.bad_target])
        self.env_path = self.tmp / "empty.env"
        self.env_path.write_text("# nothing\n", encoding="utf-8")
        self.responses = {}
        self._original_fetch = canary.fetch
        canary.fetch = self._fake_fetch

    def tearDown(self):
        canary.fetch = self._original_fetch
        self.dir.cleanup()

    def _fake_fetch(self, url, user_agent, timeout):
        if url in self.responses:
            return self.responses[url]
        return make_result(body="hello world", final_url=url)

    def _argv(self, extra=()):
        return ["--config", str(self.config_path), "--env-file", str(self.env_path),
                "--log", str(self.tmp / "run.log"), "--state-file",
                str(self.tmp / "state.json"), *extra]

    def test_transitions_over_three_runs(self):
        # Run 1: one target failing -> exit 1, but no DOWN yet (1 < threshold 2)
        self.responses["https://bad.test/"] = make_result(body="mangled page")
        self.assertEqual(canary.main(self._argv(["--dry-run"])), 1)

        # Run 2: still failing -> DOWN transition (alert suppressed by --dry-run)
        self.assertEqual(canary.main(self._argv(["--dry-run"])), 1)
        state = json.loads((self.tmp / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["targets"]["broken"]["status"], "down")

        # Run 3: all green -> RECOVERY transition, exit 0
        del self.responses["https://bad.test/"]
        self.assertEqual(canary.main(self._argv(["--dry-run"])), 0)
        state = json.loads((self.tmp / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["targets"]["broken"]["status"], "up")

        log = (self.tmp / "run.log").read_text(encoding="utf-8")
        self.assertIn("up -> down", log)
        self.assertIn("down -> up", log)
        self.assertIn("dry run: alerts suppressed", log)

    def test_clean_run_is_quiet(self):
        self.assertEqual(canary.main(self._argv()), 0)
        state = json.loads((self.tmp / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["targets"]["broken"]["status"], "up")

    def test_clean_run_logs_one_line(self):
        """A healthy run must not flood the log: one summary line."""
        self.assertEqual(canary.main(self._argv(["--dry-run"])), 0)
        log = (self.tmp / "run.log").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(log), 1)
        self.assertIn("RESULT OK    all 2 checks passed", log[0])

    def test_digest_mode_sends_without_channels(self):
        # digest with no channels configured: must not crash, must log the warning
        self.assertEqual(canary.main(self._argv(["--digest"])), 0)
        log = (self.tmp / "run.log").read_text(encoding="utf-8")
        self.assertIn("RESULT DIGEST", log)
        self.assertIn("no alert channels configured", log)

    def test_realistic_alert_body(self):
        """The DOWN alert body must contain the info a human needs at 3am."""
        self.responses["https://bad.test/"] = make_result(status=500, body="error")
        for _ in range(2):  # reach the threshold
            canary.main(self._argv(["--dry-run"]))
        failing = [(c["name"], c["target"], c["problems"])
                   for c in canary.run_checks(
                       canary.load_config(make_config(self.tmp, [self.bad_target])))
                   if c["problems"]]
        text = canary.failure_message(failing, {"broken"}, ["good"], "T")
        self.assertIn("broken  <-- NEW, just went down - https://bad.test/", text)
        self.assertIn("HTTP 500", text)
        # URL-encoding used by Telegram must round-trip the payload size
        self.assertLess(len(urllib.parse.quote(text)), 4000)


class TestEnvOverrides(unittest.TestCase):
    """The vantage knobs (CANARY_STYLESHEETS / CANARY_TIMEOUT_SECONDS)."""

    def test_stylesheets_can_be_disabled(self):
        config = {"site": {"stylesheets": True, "markers": ["x"]}}
        canary.apply_env_overrides(config, {"CANARY_STYLESHEETS": "0"})
        self.assertFalse(config["site"]["stylesheets"])
        self.assertEqual(config["site"]["markers"], ["x"])

    def test_stylesheets_kept_without_the_knob(self):
        config = {"site": {"stylesheets": True}}
        canary.apply_env_overrides(config, {})
        self.assertTrue(config["site"]["stylesheets"])

    def test_timeout_override(self):
        config = {"timeout_seconds": 10}
        canary.apply_env_overrides(config, {"CANARY_TIMEOUT_SECONDS": "20"})
        self.assertEqual(config["timeout_seconds"], 20)

    def test_bad_timeout_ignored(self):
        config = {"timeout_seconds": 10}
        canary.apply_env_overrides(config, {"CANARY_TIMEOUT_SECONDS": "abc"})
        self.assertEqual(config["timeout_seconds"], 10)

    def test_no_site_key_is_harmless(self):
        config = {"targets": [{"name": "t", "url": "u"}]}
        canary.apply_env_overrides(config, {"CANARY_STYLESHEETS": "0"})
        self.assertEqual(config["targets"][0]["url"], "u")


class TestEnvFile(unittest.TestCase):
    def test_parsing(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "x.env"
            path.write_text(
                "# comment\n\nA=plain\nB=\"quoted value\"\nC='single'\nD=a=b\n",
                encoding="utf-8")
            values = canary.load_env_file(path)
            self.assertEqual(values, {"A": "plain", "B": "quoted value",
                                      "C": "single", "D": "a=b"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
