#!/usr/bin/env python3
"""Tests for scripts/ur_watch.py - run with:  python tests/test_ur_watch.py -v
No network is touched: fetch/deliver/ping are stubs, time is injected."""

import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / "scripts"))

import canary  # noqa: E402
import ur_watch  # noqa: E402

NOW = 1_700_000_000.0          # fixed unix time for every test
FRESH = NOW - 120             # a datapoint 2 minutes old
STALE = NOW - 90 * 60         # a datapoint 90 minutes old


def monitor(mid=1, name="Home", status=2, rts="fresh", mtype=1):
    """One UptimeRobot monitor fixture. rts: "fresh" / "stale" / None = absent."""
    result = {"id": mid, "friendly_name": name, "type": mtype, "status": status,
              "interval": 300}
    if rts == "fresh":
        result["response_times"] = [{"datetime": int(FRESH), "value": 123}]
    elif rts == "stale":
        result["response_times"] = [{"datetime": int(STALE), "value": 123}]
    return result


def payload(*monitors):
    return {"stat": "ok", "pagination": {"limit": 50, "offset": 0, "total": len(monitors)},
            "monitors": list(monitors)}


class Harness:
    """Wires run_watch() to in-memory fakes."""

    def __init__(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state_path = Path(self.tmp.name) / "state.json"
        self.delivered = []
        self.pings = []
        self.result = payload()
        self.error = None
        self.state_on_disk = None

    def fetch(self, api_key):
        if self.error is not None:
            raise self.error
        return self.result

    def deliver(self, subject, body):
        self.delivered.append((subject, body))

    def ping(self, url, failed):
        self.pings.append((url, failed))

    def run(self, env=None):
        env = dict(env or {})
        log = canary.Log(None)
        state = ur_watch.UrState(self.state_path)
        code = ur_watch.run_watch(env, log, state, fetch=self.fetch, deliver=self.deliver,
                                  ping=self.ping, now=lambda: NOW, stale_minutes=25.0)
        if self.state_path.exists():
            with open(self.state_path, encoding="utf-8") as handle:
                self.state_on_disk = __import__("json").load(handle)
        return code

    def cleanup(self):
        self.tmp.cleanup()


class TestClassify(unittest.TestCase):
    def test_down_and_paused(self):
        down, active, age, known = ur_watch.classify(
            [monitor(1, status=9), monitor(2, status=0, rts=None), monitor(3)], NOW)
        self.assertEqual(down, {"1": "Home"})
        self.assertEqual(len(active), 2)          # paused is not active
        self.assertEqual(age, 2.0)
        self.assertTrue(known)

    def test_seems_down_is_active_not_down(self):
        down, active, _, _ = ur_watch.classify([monitor(1, status=8)], NOW)
        self.assertEqual(down, {})
        self.assertEqual(len(active), 1)

    def test_no_datapoints_is_unknown(self):
        _, _, age, known = ur_watch.classify([monitor(1, rts=None)], NOW)
        self.assertIsNone(age)
        self.assertFalse(known)

    def test_freshest_datapoint_wins(self):
        _, _, age, _ = ur_watch.classify(
            [monitor(1, rts="stale"), monitor(2, rts="fresh")], NOW)
        self.assertAlmostEqual(age, 2.0)

    def test_non_numeric_datetimes_ignored(self):
        _, _, age, known = ur_watch.classify(
            [monitor(1, rts=None) | {"response_times": [{"datetime": None}]}], NOW)
        self.assertIsNone(age)
        self.assertFalse(known)


class TestRunWatch(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.cleanup)

    def test_no_key_is_a_quiet_zero(self):
        code = self.h.run()
        self.assertEqual(code, 0)
        self.assertEqual(self.h.delivered, [])
        self.assertFalse(self.h.state_path.exists())

    def test_baseline_is_silent(self):
        self.h.result = payload(monitor(1), monitor(2, name="wp-json", mtype=2))
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 0)
        self.assertEqual(self.h.delivered, [])
        self.assertTrue(self.h.state_on_disk["initialized"])
        self.assertEqual(self.h.state_on_disk["down"], {})

    def test_baseline_records_existing_down_without_alerting(self):
        self.h.result = payload(monitor(1, status=9))
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 0)
        self.assertEqual(self.h.delivered, [])
        self.assertEqual(self.h.state_on_disk["down"], {"1": "Home"})

    def test_down_transition_alerts_once(self):
        self.h.result = payload(monitor(1))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1, status=9))
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 0)                 # the job's colour = watcher health
        self.assertEqual(len(self.h.delivered), 1)
        self.assertIn("DOWN (UptimeRobot)", self.h.delivered[0][0])
        self.assertEqual(self.h.state_on_disk["down"], {"1": "Home"})

    def test_recovery_alerts_and_clears(self):
        self.h.result = payload(monitor(1, status=9))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(len(self.h.delivered), 1)
        self.assertIn("RECOVERED (UptimeRobot)", self.h.delivered[0][0])
        self.assertEqual(self.h.state_on_disk["down"], {})

    def test_seems_down_never_alerts(self):
        self.h.result = payload(monitor(1))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1, status=8))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(self.h.delivered, [])
        self.assertEqual(self.h.state_on_disk["down"], {})

    def test_quiet_run_changes_nothing(self):
        self.h.result = payload(monitor(1))
        self.h.run({"UR_API_KEY": "ro-key"})
        before = self.h.state_on_disk
        self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(self.h.state_on_disk, before)

    def test_staleness_alerts_once_and_fails_the_heartbeat(self):
        env = {"UR_API_KEY": "ro-key", "HEALTHCHECK_UR_URL": "https://hc.test/ur"}
        self.h.result = payload(monitor(1, rts="fresh"))
        self.h.run(env)
        self.h.delivered.clear()
        self.h.pings.clear()
        self.h.result = payload(monitor(1, rts="stale"))
        code = self.h.run(env)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.h.delivered), 1)
        self.assertIn("STALE", self.h.delivered[0][0])
        self.assertEqual(self.h.pings, [("https://hc.test/ur", True)])

    def test_freshness_recovers(self):
        env = {"UR_API_KEY": "ro-key", "HEALTHCHECK_UR_URL": "https://hc.test/ur"}
        self.h.result = payload(monitor(1, rts="stale"))
        self.h.run(env)
        self.h.delivered.clear()
        self.h.pings.clear()
        self.h.result = payload(monitor(1, rts="fresh"))
        self.h.run(env)
        self.assertEqual(len(self.h.delivered), 1)
        self.assertIn("checking again", self.h.delivered[0][0])
        self.assertEqual(self.h.pings, [("https://hc.test/ur", False)])

    def test_one_fresh_monitor_proves_ur_alive(self):
        self.h.result = payload(monitor(1, rts=None), monitor(2, rts="fresh"))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1, rts="stale"), monitor(2, rts="fresh"))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(self.h.delivered, [])

    def test_no_datapoints_anywhere_is_unknown_not_stale(self):
        self.h.result = payload(monitor(1, rts=None))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1, rts=None))
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 0)
        self.assertEqual(self.h.delivered, [])

    def test_paused_only_account_has_no_staleness_opinion(self):
        self.h.result = payload(monitor(1, status=0, rts=None))
        self.h.run({"UR_API_KEY": "ro-key"})
        self.h.delivered.clear()
        self.h.result = payload(monitor(1, status=0, rts=None))
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 0)
        self.assertEqual(self.h.delivered, [])

    def test_api_failure_is_exit_1_and_fails_the_heartbeat(self):
        env = {"UR_API_KEY": "ro-key", "HEALTHCHECK_UR_URL": "https://hc.test/ur"}
        self.h.error = OSError("connection refused")
        code = self.h.run(env)
        self.assertEqual(code, 1)
        self.assertEqual(self.h.delivered, [])    # no Telegram on watcher trouble
        self.assertEqual(self.h.pings, [("https://hc.test/ur", True)])

    def test_bad_payload_is_exit_1(self):
        self.h.result = {"stat": "fail", "error": {"message": "bad api key"}}
        code = self.h.run({"UR_API_KEY": "ro-key"})
        self.assertEqual(code, 1)

    def test_down_ping_fails_heartbeat_while_down(self):
        env = {"UR_API_KEY": "ro-key", "HEALTHCHECK_UR_URL": "https://hc.test/ur"}
        self.h.result = payload(monitor(1))
        self.h.run(env)
        self.h.pings.clear()
        self.h.result = payload(monitor(1, status=9))
        self.h.run(env)
        self.assertEqual(self.h.pings, [("https://hc.test/ur", True)])


if __name__ == "__main__":
    unittest.main(verbosity=2)
