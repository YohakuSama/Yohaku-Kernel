# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

spec = importlib.util.spec_from_file_location("release_check", Path(__file__).with_name("release-check.py"))
check = importlib.util.module_from_spec(spec)
spec.loader.exec_module(check)


class AcceptanceTests(unittest.TestCase):
    def test_atomic_package_verification_skips_only_mtime(self):
        kver = "7.3.8-2.yohaku.pgo.fc45.x86_64"
        with patch.object(check, "command", side_effect=[kver] * 5 + [""]) as run:
            names = check.package_check(kver)
            self.assertEqual(len(names), 7)
            self.assertEqual(run.call_args.args,
                             ("sudo", "rpm", "-V", "--noscripts", "--nomtime", *names))
        with patch.object(check, "command", side_effect=[kver] * 5 + [RuntimeError("..5...... vmlinuz")]):
            with self.assertRaisesRegex(RuntimeError, "vmlinuz"):
                check.package_check(kver)

    def test_bluetooth_controller_requires_power_and_active_service(self):
        with patch.object(check, "command", side_effect=["Controller example\n\tPowered: yes\n", "active"]):
            self.assertEqual(check.bluetooth()["service"], "active")
        with patch.object(check, "command", side_effect=["Controller example\n\tPowered: no\n", "active"]):
            with self.assertRaisesRegex(RuntimeError, "Enable Bluetooth"):
                check.bluetooth()

    def test_network_data_records_actual_peer_route(self):
        with patch.object(check, "command", side_effect=[
                "192.0.2.1 STREAM example", "200 192.0.2.1 100",
                '[{"dev":"tun0"}]', '[{"ifname":"tun0","linkinfo":{"info_kind":"tun"}}]']):
            result = check.network_data()
            self.assertTrue(result["route_uses_tunnel"])
            self.assertEqual(result["bytes"], 100)
        with patch.object(check, "command", side_effect=["192.0.2.1 STREAM example", "200 192.0.2.1 0"]):
            with self.assertRaisesRegex(RuntimeError, "did not return data"):
                check.network_data()

    def test_journal_flip_timeout_without_trace_still_fails(self):
        with patch.object(check, "command", side_effect=["Bluetooth: Opcode failed", "Flip event timeout on head 0"]):
            with self.assertRaisesRegex(RuntimeError, "Bluetooth: Opcode failed"):
                check.journal()

    def test_supplemental_identifies_booted_even_with_pending(self):
        data = '{"deployments":[{"staged":true},{"booted":true,"checksum":"current","serial":1,"osname":"fedora"}]}'
        with patch.object(check, "command", return_value=data):
            self.assertEqual(check.deployment_identity(require_clean=False),
                             {"checksum": "current", "serial": 1, "osname": "fedora"})
            with self.assertRaisesRegex(RuntimeError, "pending deployments"):
                check.deployment_identity()

    def test_power_state_waits_for_delayed_notification(self):
        with patch.object(check.time, "sleep") as sleep:
            states = iter([False, False, True])
            check.wait_for_power_state(lambda: next(states), "timeout")
            self.assertEqual(sleep.call_count, 2)
            with self.assertRaisesRegex(RuntimeError, "timeout"):
                check.wait_for_power_state(lambda: False, "timeout", attempts=3)

    def test_empty_error_journal_is_not_an_error(self):
        with patch.object(check, "command", side_effect=["-- No entries --", "boot OK", ""]):
            self.assertEqual(check.journal()["other_kernel_errors"], [])

    def test_journal_does_not_match_debug_as_bug(self):
        with patch.object(check, "command", side_effect=["", "debug: informational message", ""]):
            self.assertEqual(check.journal()["other_kernel_errors"], [])

    def test_call_trace_retains_context_and_fails(self):
        with patch.object(check, "command", side_effect=["", "WARNING: test driver\nCall Trace:\n driver_function+0x1/0x2"]):
            with self.assertRaisesRegex(RuntimeError, "driver_function"):
                check.journal()
