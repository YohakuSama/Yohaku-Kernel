# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import subprocess

SPEC = importlib.util.spec_from_file_location(
    "fedora_preflight", Path(__file__).with_name("fedora-preflight.py"))
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


class FedoraPreflightTests(unittest.TestCase):
    def test_mok_success_with_exit_one(self):
        with patch.object(preflight.os, "access", return_value=True), \
             patch.object(preflight.subprocess, "run",
                          return_value=subprocess.CompletedProcess([], 1, "key is already enrolled", "")):
            self.assertEqual(preflight.mok_status("/test.der"), "enrolled")

    def test_missing_stock_modules_detected(self):
        with patch.object(preflight, "probe",
                          side_effect=lambda *args: None if args[-1].startswith("kernel-modules-extra-") else "installed"):
            status = preflight.stock_package_status("7.3.8-300.fc45.x86_64")
            self.assertFalse(status["kernel-modules-extra"])
            self.assertTrue(status["kernel-modules"])

    def test_zstd_failure(self):
        with patch.object(preflight.subprocess, "run", side_effect=FileNotFoundError):
            self.assertFalse(preflight.zstd_roundtrip())

    def test_empty_rpm_query(self):
        self.assertEqual(preflight.stock_versions(None), [])
        self.assertEqual(preflight.stock_versions(""), [])

    def test_stock_versions(self):
        self.assertEqual(preflight.stock_versions("b\na\nb"), ["a", "b"])

    def test_rollback_requires_independent_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            boot = Path(directory)
            version = "7.3.8-1.fc45.x86_64"
            (boot / ("vmlinuz-" + version)).touch()
            result = preflight.rollback_candidates([version], None, boot)[0]
            self.assertTrue(result["image_present"])
            self.assertFalse(result["initramfs_present"])
            self.assertFalse(result["grubby_entry"])
            (boot / ("initramfs-" + version + ".img")).touch()
            result = preflight.rollback_candidates(
                [version], 'kernel="/boot/vmlinuz-' + version + '"', boot)[0]
            self.assertTrue(result["initramfs_present"])
            self.assertTrue(result["grubby_entry"])


if __name__ == "__main__":
    unittest.main()
