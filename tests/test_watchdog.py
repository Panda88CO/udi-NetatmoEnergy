"""Unit tests for external RESTART command and webhook-safe watchdog timer."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from tests.mock_udi import MockPolyglot, install_mock_udi_interface

install_mock_udi_interface()
from udiNetatmoEnergy import NetatmoController  # noqa: E402


class _FakeThread:
    def __init__(self, alive: bool = True):
        self._alive = alive

    def is_alive(self) -> bool:
        return self._alive


class TestRestartAndWatchdog(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory()
        self.state_file = Path(self.tmpdir.name) / ".watchdog_restarts.json"
        self.poly = MockPolyglot()
        with patch("time.sleep"):
            self.ctrl = NetatmoController(self.poly, "controller", "controller", "Netatmo Energy")
        self.ctrl._watchdog_state_file = self.state_file
        self.ctrl.nodeDefineDone = True
        self.ctrl.message_thread = _FakeThread(alive=True)

    def tearDown(self):
        self.ctrl.stopHandler()
        self.tmpdir.cleanup()

    def test_restart_command_uses_timer_calls_poly_restart_and_clears_watchdog_state(self):
        self.state_file.write_text(json.dumps([1000.0, 1001.0]), encoding="utf-8")
        self.poly.Notices["watchdog"] = "Watchdog paused"
        captured_timers = []

        class _ImmediateTimer:
            def __init__(self, interval, function, args=()):
                self.interval = interval
                self.function = function
                self.args = args
                self.daemon = False
                self.cancelled = False
                captured_timers.append(self)

            def start(self):
                pass

            def cancel(self):
                self.cancelled = True

        with patch("threading.Timer", side_effect=_ImmediateTimer):
            self.assertTrue(self.ctrl.restart())
            # Duplicate call while restarting must be ignored
            self.assertFalse(self.ctrl.restart())

        self.assertFalse(self.state_file.exists())
        self.assertNotIn("watchdog", self.poly.Notices)
        self.assertEqual(len(captured_timers), 1)
        self.assertEqual(captured_timers[0].interval, 2.0)

        captured_timers[0].function(*captured_timers[0].args)
        self.assertEqual(self.poly.restart_calls, 1)

    def test_execute_restart_falls_back_to_os_execv_without_poly_restart(self):
        class _LegacyPoly:
            Notices = {}

            def nodes(self):
                return []

            def stop(self):
                pass

        self.ctrl.poly = _LegacyPoly()
        with patch("os.execv") as mock_execv:
            self.ctrl._execute_restart("IoX RESTART command", escalate_on_hang=False)
        mock_execv.assert_called_once_with(sys.executable, [sys.executable] + sys.argv)

    def test_watchdog_ignores_startup_grace_oauth_wait_and_zero_webhooks(self):
        self.ctrl._watchdog_started_ts = 1000.0
        self.ctrl._last_pg3_activity_ts = 1000.0
        self.ctrl._worker_loop_ts = 1000.0

        # Inside startup grace period
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=1100.0, now_wall=2000.0))

        # Waiting for OAuth authentication refreshes activity and does not trigger
        self.ctrl.myNetatmo._access_token = None
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=5000.0, now_wall=6000.0))
        self.assertEqual(self.ctrl._last_pg3_activity_ts, 5000.0)

        # Authenticated with ZERO webhooks for hours, as long as shortPoll and worker loop stay alive
        self.ctrl.myNetatmo._access_token = "mock-access-token"
        self.ctrl._last_pg3_activity_ts = 10000.0
        self.ctrl._worker_loop_ts = 10195.0
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=10200.0, now_wall=11200.0))

    def test_watchdog_triggers_on_stuck_poll_worker_hang_and_missed_short_poll(self):
        self.ctrl._watchdog_started_ts = 1000.0
        self.ctrl._last_pg3_activity_ts = 1500.0
        self.ctrl._worker_loop_ts = 1500.0

        # 1. Stuck in-flight poll (> op_timeout=180s)
        self.ctrl._active_poll_started_ts = 1300.0
        self.ctrl._active_op_name = "systemPoll(shortPoll)"
        reason = self.ctrl._check_watchdog_once(now_mono=1500.0, now_wall=2000.0)
        self.assertIsNotNone(reason)
        self.assertIn("systemPoll(shortPoll)", reason)
        self.ctrl._active_poll_started_ts = None

        # 2. Dead webhook worker thread
        self.ctrl.message_thread = _FakeThread(alive=False)
        reason = self.ctrl._check_watchdog_once(now_mono=1500.0, now_wall=2000.0)
        self.assertIsNotNone(reason)
        self.assertIn("died", reason)

        # 3. Unresponsive webhook worker loop (> op_timeout=180s)
        self.ctrl.message_thread = _FakeThread(alive=True)
        self.ctrl._worker_loop_ts = 1200.0
        reason = self.ctrl._check_watchdog_once(now_mono=1500.0, now_wall=2000.0)
        self.assertIsNotNone(reason)
        self.assertIn("unresponsive", reason)

        # 4. Missed PG3x polls using dynamic shortPoll=600 -> threshold 1800s
        self.ctrl.poly._config["shortPoll"] = 600
        self.ctrl._worker_loop_ts = 3200.0
        self.ctrl._last_pg3_activity_ts = 1500.0
        # 1750s elapsed < 1800s threshold
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=3250.0, now_wall=4000.0))
        # 1850s elapsed > 1800s threshold
        reason = self.ctrl._check_watchdog_once(now_mono=3350.0, now_wall=4100.0)
        self.assertIsNotNone(reason)
        self.assertIn("1800s", reason)

    def test_watchdog_timeout_override_and_disable(self):
        self.ctrl._watchdog_started_ts = 0.0
        self.ctrl._last_pg3_activity_ts = 0.0
        self.ctrl._worker_loop_ts = 1000.0

        # Disable with WATCHDOG_TIMEOUT=0
        self.ctrl.myNetatmo.customParameters["WATCHDOG_TIMEOUT"] = "0"
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=1000.0, now_wall=2000.0))

        # Custom override of 600s triggers at 650s even with default shortPoll=300 (900s)
        self.ctrl.myNetatmo.customParameters["WATCHDOG_TIMEOUT"] = "600"
        reason = self.ctrl._check_watchdog_once(now_mono=650.0, now_wall=2000.0)
        self.assertIsNotNone(reason)
        self.assertIn("600s", reason)

    def test_watchdog_bootloop_cap_and_healthy_uptime_reset(self):
        now_wall = 10000.0
        with patch.object(self.ctrl, "_schedule_restart", return_value=True) as mock_sched:
            self.assertTrue(self.ctrl._handle_watchdog_trigger("hang 1", now_wall=now_wall))
            self.assertTrue(self.ctrl._handle_watchdog_trigger("hang 2", now_wall=now_wall + 60))
            self.assertTrue(self.ctrl._handle_watchdog_trigger("hang 3", now_wall=now_wall + 120))
            self.assertEqual(mock_sched.call_count, 3)

            # 4th trigger within the hour is suppressed and posts a PG3 notice
            self.assertFalse(self.ctrl._handle_watchdog_trigger("hang 4", now_wall=now_wall + 180))
            self.assertEqual(mock_sched.call_count, 3)
            self.assertIn("watchdog", self.poly.Notices)

        # Running healthy for healthy_reset_seconds (600s) clears the state file and notice
        self.ctrl._watchdog_started_ts = 1000.0
        self.ctrl._last_pg3_activity_ts = 1650.0
        self.ctrl._worker_loop_ts = 1650.0
        self.assertIsNone(self.ctrl._check_watchdog_once(now_mono=1650.0, now_wall=now_wall + 700))
        self.assertFalse(self.state_file.exists())
        self.assertNotIn("watchdog", self.poly.Notices)

    def test_escalation_timer_calls_execv_when_poly_restart_hangs(self):
        captured_timers = []

        class _ManualTimer:
            def __init__(self, interval, function, args=()):
                self.interval = interval
                self.function = function
                self.args = args
                self.daemon = False
                captured_timers.append(self)

            def start(self):
                pass

            def cancel(self):
                pass

        with patch("threading.Timer", side_effect=_ManualTimer):
            self.ctrl._execute_restart("watchdog: hang", escalate_on_hang=True)

        self.assertEqual(self.poly.restart_calls, 1)
        self.assertEqual(len(captured_timers), 1)
        self.assertEqual(captured_timers[0].interval, 15.0)
        with patch("os.execv") as mock_execv:
            captured_timers[0].function(*captured_timers[0].args)
        mock_execv.assert_called_once_with(sys.executable, [sys.executable] + sys.argv)


if __name__ == "__main__":
    unittest.main()
