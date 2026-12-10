# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location("fedora_full", TOOLS / "fedora-full-bundle.py")
full = importlib.util.module_from_spec(spec)
spec.loader.exec_module(full)


class FullBundleTests(unittest.TestCase):
    def test_preview_preserves_kernels_and_never_automatically_installs(self):
        command = full.preview_command([Path("/var/lib/yohaku-fedora/test.rpm")])
        self.assertIn("--assumeno", command)
        self.assertIn("--setopt=installonly_limit=0", command)
        self.assertNotIn("--allowerasing", command)
        self.assertNotIn("--nogpgcheck", command)
        self.assertNotIn("-y", command)
        self.assertEqual(command[-1], "/var/lib/yohaku-fedora/test.rpm")

    def test_driver_family_and_exact_version(self):
        for family in ("akmod-nvidia", "akmod-nvidia-open"):
            with self.subTest(family=family), patch.object(full, "rpm_evr", side_effect=lambda name:
                    "3:620.85.02-1.fc45" if name in ("xorg-x11-drv-nvidia.x86_64", family) else None):
                self.assertEqual(full.driver_identity(), ("3:620.85.02-1.fc45", family, "3:620.85.02-1.fc45"))
        with patch.object(full, "rpm_evr", return_value="3:620.85.02-1.fc45"):
            with self.assertRaisesRegex(RuntimeError, "Exactly one"):
                full.driver_identity()
        with patch.object(full, "rpm_evr", side_effect=["3:620.85.02-1.fc45", "3:620.73.04-1.fc45", None]):
            with self.assertRaisesRegex(RuntimeError, "version mismatch"):
                full.driver_identity()

    def test_revision_5_is_locked_and_final_family_is_distinct(self):
        self.assertEqual(full.u.infer_base_from_kver("7.3.8-5.yohaku.pgo.fc45.x86_64"),
                         "kernel-yohaku-propeller-lto")
        self.assertEqual(full.u.infer_base_from_kver("7.3.8-4.1.yohaku.fc45.x86_64"),
                         "kernel-yohaku")
