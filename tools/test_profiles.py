#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of generated RPM recipes; no kernel build or fake samples."""
import hashlib
import json
import shutil
import subprocess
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
                input_id = "0123456789abcdef" if profile in prepare.AFDO_INPUT_PROFILES else None
                spec = prepare.make_spec(source, profile, input_id)
                release = next(s for s in spec.splitlines() if s.startswith("Release:"))
                release = release.replace("%{?_lto_args:.lto}", "" if profile == "gcc" else ".lto")
                self.assertRegex(release.split(":", 1)[1].strip().replace("%{?dist}", ".fc45"), r"^[0-9A-Za-z._+~^]+$")
                self.assertNotIn(release, releases)
                releases.add(release)
                if input_id:
                    self.assertIn(".pgo" + input_id, release)
                for marker in ("MODULE_SIG_FORCE", "LOCK_DOWN_KERNEL_FORCE_INTEGRITY", "MZEN4", "ogc-group-cpus.patch", "SECURITY_SELINUX"):
                    self.assertIn(marker, spec)
                self.assertEqual("scripts/config -e AUTOFDO_CLANG" in spec, profile in prepare.PGO_PROFILES)
                self.assertEqual("Source90:" in spec, profile in prepare.AFDO_INPUT_PROFILES)
                self.assertEqual("Source91:" in spec, profile == "thinlto-propeller")
                self.assertEqual("scripts/config -e PROPELLER_CLANG" in spec, profile.startswith("thinlto-propeller"))
                self.assertEqual("pgo-vmlinux" in spec, profile in prepare.PGO_PROFILES)
    @unittest.skipUnless(shutil.which("rpmspec"), "Fedora rpmspec is not installed")
    def test_native_rpm_parse(self):
        source = prepare.read_sources()["sources/cachyos-kernel.spec"]
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            names = set()
            versions = set()
            for profile in prepare.PROFILES:
                with self.subTest(profile=profile):
                    input_id = "0123456789abcdef" if profile in prepare.AFDO_INPUT_PROFILES else None
                    spec = top / (profile + ".spec")
                    spec.write_text(prepare.make_spec(source, profile, input_id))
                    output = subprocess.check_output(["rpmspec", "--define", "fedora 45", "--define", "dist .fc45", "-q", "--srpm", "--qf", "%{NAME}\\t%{VERSION}-%{RELEASE}\\n", str(spec)], text=True).strip()
                    name, version = output.split("\t")
                    self.assertNotIn(name, names)
                    self.assertNotIn(version, versions)
                    self.assertTrue(name.startswith("kernel-yohaku"))
                    self.assertTrue(version.endswith(".fc45"))
                    names.add(name)
                    versions.add(version)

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

    def test_profile_content_identity(self):
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            (top / "SOURCES").mkdir()
            sample = top / "input.afdo"
            sample.write_bytes(b"test fixture A")
            first = prepare.stage_profiles(top, "thinlto-afdo", sample, None)
            self.assertEqual(first, prepare.stage_profiles(top, "thinlto-afdo", top / "SOURCES/yohaku.afdo", None))
            metadata = json.loads((top / "pgo-inputs.json").read_text())
            self.assertEqual(metadata["inputs_sha256"]["yohaku.afdo"], hashlib.sha256(sample.read_bytes()).hexdigest())
            sample.write_bytes(b"test fixture B")
            second = prepare.stage_profiles(top, "thinlto-afdo", sample, None)
            self.assertNotEqual(first, second)
            spec = prepare.read_sources()["sources/cachyos-kernel.spec"]
            self.assertNotEqual(prepare.make_spec(spec, "thinlto-afdo", first), prepare.make_spec(spec, "thinlto-afdo", second))
            with self.assertRaises(RuntimeError):
                prepare.make_spec(spec, "thinlto-afdo")
            with self.assertRaises(RuntimeError):
                prepare.make_spec(spec, "gcc", first)
            with self.assertRaises(RuntimeError):
                prepare.make_spec(spec, "thinlto-afdo", "invalid")

    def test_propeller_pair_identity(self):
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            (top / "SOURCES").mkdir()
            afdo = top / "input.afdo"
            afdo.write_bytes(b"test sample fixture")
            prefix = top / "prop"
            cc = top / "prop_cc_profile.txt"
            ld = top / "prop_ld_profile.txt"
            cc.write_bytes(b"test compiler fixture")
            with self.assertRaises(RuntimeError):
                prepare.stage_profiles(top, "thinlto-propeller", afdo, prefix)
            ld.write_bytes(b"test linker fixture")
            first = prepare.stage_profiles(top, "thinlto-propeller", afdo, prefix)
            self.assertEqual(first, prepare.stage_profiles(top, "thinlto-propeller", top / "SOURCES/yohaku.afdo", top / "SOURCES/yohaku"))
            ld.write_bytes(b"changed linker fixture")
            self.assertNotEqual(first, prepare.stage_profiles(top, "thinlto-propeller", afdo, prefix))

if __name__ == "__main__":
    unittest.main()
