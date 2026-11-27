#!/usr/bin/env python3
"""Tests for scripts/canary.py - run with:  python tests/test_canary.py -v
No network is touched: fetch is stubbed, alert channels are never called."""

import gzip
import json
import sys
import tempfile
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
