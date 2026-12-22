import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import URLError


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wait_for_medlens import IST, RelayUnavailable, probe_relay, wait_for_relay


class ReadinessTests(unittest.TestCase):
    def check_relay(self, reply):
        with patch('wait_for_medlens.read_response', side_effect=[(200, {'value': 'token'}), reply]) as request:
            try:
                probe_relay(None, 'https://seller.mymedisaathi.com/_ops/medlens/hot',
                            'https://oidc.example/token?run=1', 'test')
            finally:
                relay_request = request.call_args.args[1]
                self.assertEqual(relay_request.get_method(), 'GET')
                self.assertEqual(relay_request.get_header('Authorization'), 'Bearer token')

    def test_authenticated_missing_run_means_relay_is_ready(self):
        self.check_relay((409, {'status': 'no matching trigger for this run'}))

    def test_unreachable_or_gateway_error_can_retry(self):
        for reply in (URLError(ConnectionRefusedError()), (524, {})):
            with self.subTest(reply=reply), self.assertRaises(RelayUnavailable):
                self.check_relay(reply)

    def test_auth_and_identity_provider_errors_do_not_retry(self):
        for reply in ((401, {}), (503, {'status': 'identity provider unavailable'})):
            with self.subTest(reply=reply), self.assertRaisesRegex(RuntimeError, 'rejected'):
                self.check_relay(reply)


class RetryWindowTests(unittest.TestCase):
    def start_at(self, hour, minute):
        self.current = datetime(2026, 12, 18, hour, minute, tzinfo=IST)
        self.waits = []

    def now(self):
        return self.current

    def wait(self, seconds):
        self.waits.append(seconds)
        self.current += timedelta(seconds=seconds)

    def test_recovers_later_the_same_ist_day(self):
        self.start_at(15, 0)
        probe = Mock(side_effect=[RelayUnavailable(), RelayUnavailable(), None])
        wait_for_relay(probe, self.now, self.wait)
        self.assertEqual(probe.call_count, 3)
        self.assertEqual(self.waits, [1800, 3600])
        self.assertEqual(self.current.hour, 16)
        self.assertEqual(self.current.minute, 30)

    def test_late_runs_do_not_retry_into_shutdown_window(self):
        self.start_at(21, 20)
        probe = Mock(side_effect=RelayUnavailable())
        with self.assertRaisesRegex(RuntimeError, 'same-day IST window'):
            wait_for_relay(probe, self.now, self.wait)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual(self.waits, [1800])

    def test_delayed_evening_vendor_run_can_probe_before_its_cutoff(self):
        self.start_at(22, 37)
        probe = Mock()
        wait_for_relay(probe, self.now, self.wait, task="vendor-salt")
        probe.assert_called_once_with()
        self.assertEqual(self.waits, [])

    def test_vendor_cutoff_and_other_job_cutoff_remain_enforced(self):
        for task, hour, minute in (("vendor-salt", 23, 0), ("catalogue", 22, 37)):
            with self.subTest(task=task):
                self.start_at(hour, minute)
                probe = Mock()
                with self.assertRaisesRegex(RuntimeError, "No Azure relay probe or scrape"):
                    wait_for_relay(probe, self.now, self.wait, task=task)
                probe.assert_not_called()
                self.assertEqual(self.waits, [])

    def test_vendor_retries_never_cross_vendor_cutoff(self):
        self.start_at(22, 37)
        probe = Mock(side_effect=RelayUnavailable())
        with self.assertRaisesRegex(RuntimeError, "same-day IST window"):
            wait_for_relay(probe, self.now, self.wait, task="vendor-salt")
        probe.assert_called_once_with()
        self.assertEqual(self.waits, [])

    def test_after_midnight_runs_outside_retry_budget_do_not_start(self):
        self.start_at(1, 24)
        probe = Mock()
        with self.assertRaisesRegex(RuntimeError, 'same-day IST window'):
            wait_for_relay(probe, self.now, self.wait)
        probe.assert_not_called()
        self.assertEqual(self.waits, [])

    def test_early_arrival_waits_for_opening(self):
        self.start_at(7, 5)
        probe = Mock()
        wait_for_relay(probe, self.now, self.wait)
        probe.assert_called_once_with()
        self.assertEqual(self.waits, [1500])

    def test_permanent_failure_stops_immediately(self):
        self.start_at(15, 0)
        probe = Mock(side_effect=RuntimeError('identity rejected'))
        with self.assertRaisesRegex(RuntimeError, 'identity rejected'):
            wait_for_relay(probe, self.now, self.wait)
        probe.assert_called_once_with()
        self.assertEqual(self.waits, [])
