# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
from pathlib import Path
import tempfile
import unittest

SPEC = importlib.util.spec_from_file_location(
    "fedora_preflight", Path(__file__).with_name("fedora-preflight.py"))
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)


class FedoraPreflightTests(unittest.TestCase):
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
