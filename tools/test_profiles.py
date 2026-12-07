#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of generated RPM recipes; no kernel build or fake samples."""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import prepare

class ProfileTests(unittest.TestCase):
    def test_recipes(self):
        source = prepare.read_sources()["sources/cachyos-kernel.spec"]
        releases = set()
        for profile in prepare.PROFILES:
            with self.subTest(profile=profile):
                spec = prepare.make_spec(source, profile)
                release = next(s for s in spec.splitlines() if s.startswith("Release:"))
                release = release.replace("%{?_lto_args:.lto}", "" if profile == "gcc" else ".lto")
                self.assertNotIn(release, releases)
                releases.add(release)
                for marker in ("MODULE_SIG_FORCE", "LOCK_DOWN_KERNEL_FORCE_INTEGRITY", "MZEN4", "ogc-group-cpus.patch", "SECURITY_SELINUX"):
                    self.assertIn(marker, spec)
                self.assertEqual("scripts/config -e AUTOFDO_CLANG" in spec, profile in prepare.PGO_PROFILES)
                self.assertEqual("Source90:" in spec, profile in prepare.AFDO_INPUT_PROFILES)
                self.assertEqual("Source91:" in spec, profile == "thinlto-propeller")
                self.assertEqual("scripts/config -e PROPELLER_CLANG" in spec, profile.startswith("thinlto-propeller"))
                self.assertEqual("pgo-vmlinux" in spec, profile in prepare.PGO_PROFILES)
    def test_input_requirements(self):
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            (top / "SOURCES").mkdir()
            with self.assertRaises(RuntimeError):
                prepare.stage_profiles(top, "thinlto-afdo", None, None)
            missing = top / "missing"
            with self.assertRaises(RuntimeError):
                prepare.stage_profiles(top, "thinlto-propeller", missing, missing)
            with self.assertRaises(RuntimeError):
                prepare.stage_profiles(top, "gcc", missing, None)
            with self.assertRaises(RuntimeError):
                prepare.stage_profiles(top, "thinlto-afdo-train", missing, None)
            prepare.stage_profiles(top, "thinlto-afdo-train", None, None)
            self.assertTrue((top / "pgo-inputs.json").is_file())

if __name__ == "__main__":
    unittest.main()
