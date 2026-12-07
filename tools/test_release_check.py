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

    def test_call_trace_retains_context_and_fails(self):
        with patch.object(check, "command", side_effect=["", "WARNING: test driver\nCall Trace:\n driver_function+0x1/0x2"]):
            with self.assertRaisesRegex(RuntimeError, "driver_function"):
                check.journal()
