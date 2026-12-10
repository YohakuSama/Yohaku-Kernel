#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Tests of generated RPM recipes, patch stack invariants, and PGO profile gating."""
import hashlib
import json
import re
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
                self.assertRegex(
                    release.split(":", 1)[1].strip().replace("%{?dist}", ".fc45"),
                    r"^[0-9A-Za-z._+~^]+$",
                )
                expanded = release.split(":", 1)[1].strip().replace("%{?dist}", ".fc45")
                kver = prepare.LOCK["kernel"]["version"] + "-" + expanded + ".x86_64"
                self.assertLessEqual(len(kver.encode("ascii")), 64, kver)
                if profile == "thinlto-propeller-train":
                    self.assertIn(".prop.train.pgo" + input_id, kver)
                    self.assertNotIn(".propeller.train.", kver)
                self.assertNotIn(release, releases)
                releases.add(release)
                if profile == "thinlto-propeller":
                    self.assertEqual(kver, f"{prepare.LOCK['kernel']['version']}-{prepare.LOCK.get('rpm_release', 1)}.yohaku.pgo.fc45.x86_64")
                    self.assertNotIn(input_id, kver)
                elif input_id:
                    self.assertIn(".pgo" + input_id, release)
                for marker in (
                    "MODULE_SIG_FORCE",
                    "LOCK_DOWN_KERNEL_FORCE_INTEGRITY",
                    "MZEN4",
                    "SCHED_CACHE",
                    "SCHED_MC_PRIO",
                    "TCP_CONG_BBR3",
                    "DEFAULT_BBR3",
                    "CRYPTO_AES_NI_INTEL",
                    "NTSYNC",
                    "ANON_MIN_RATIO 15",
                    "CLEAN_MIN_RATIO 15",
                    "-d ZSWAP_DEFAULT_ON",
                    "-d SLAB_MERGE_DEFAULT",
                    "bore.patch",
                    "dkms-clang.patch",
                    "ogc-group-cpus.patch",
                    "sched-cache-visited-cpus.patch",
                    "block-cachy-mq-default.patch",
                    "dm-crypt-no-workqueue.patch",
                    "mm-le9uo.patch",
                    "amd-acp-hda-async.patch",
                    "amdgpu-rgba8888.patch",
                    "amdgpu-rgba8888-dce-crossbar.patch",
                    "SECURITY_SELINUX",
                ):
                    self.assertIn(marker, spec)
                declared = re.findall(r"^Patch(\d+):\s+(\S+)$", spec, re.M)
                self.assertEqual(declared, [(str(i), name) for i, name in enumerate(prepare.PATCH_FILES)])
                prep = spec.split("\n%prep\n", 1)[1].split("\n%build\n", 1)[0]
                autopatches = re.findall(r"^%autopatch .+$", prep, re.M)
                self.assertEqual(autopatches, [f"%autopatch -p1 -v -M {len(prepare.PATCH_FILES) - 1}"])
                self.assertNotIn("%patch -P 10", prep)
                self.assertNotIn("Enable-atomic-kernel-modesetting-by-default.patch", spec)
                for marker in ("SURFACE_PIXEL_FORMAT_GRPH_RGBA8888",
                               "async suspend disabled to avoid ACP/HD Audio power up race"):
                    self.assertIn(marker, prep)
                self.assertIn("PASS: RPM prep applied retained hardware patches", prep)
                self.assertNotIn("mt7922-hif-diagnostics.patch", spec)
                self.assertNotIn("amdgpu-dmub-diagnostics.patch", spec)
                self.assertNotIn("Yohaku HIF reply candidate:", prep)
                self.assertNotIn("Yohaku DMUB failure:", prep)
                self.assertNotIn("6.12.9-cb1.0", spec)
                self.assertNotIn(".lto.lto", spec)
                self.assertEqual(
                    "scripts/config -d LTO_NONE -e LTO_CLANG_THIN" in spec,
                    profile != "gcc",
                )
                self.assertEqual(
                    "scripts/config -e AUTOFDO_CLANG" in spec,
                    profile in prepare.PGO_PROFILES,
                )
                self.assertEqual("Source90:" in spec, profile in prepare.AFDO_INPUT_PROFILES)
                self.assertEqual("NoSource:       90" in spec, profile in prepare.AFDO_INPUT_PROFILES)
                self.assertEqual("Source91:" in spec, profile == "thinlto-propeller")
                self.assertEqual("NoSource:       91" in spec, profile == "thinlto-propeller")
                self.assertEqual("NoSource:       92" in spec, profile == "thinlto-propeller")
                self.assertEqual(
                    "scripts/config -e PROPELLER_CLANG" in spec,
                    profile.startswith("thinlto-propeller"),
                )
                self.assertEqual("pgo-vmlinux" in spec, profile in prepare.PGO_PROFILES)

    @unittest.skipUnless(shutil.which("git"), "git is not installed")
    def test_prepare_cli_smoke(self):
        for profile in ("gcc", "thinlto", "thinlto-afdo-train"):
            with self.subTest(profile=profile), tempfile.TemporaryDirectory() as d:
                subprocess.run(
                    [sys.executable, str(Path(prepare.__file__)), "--topdir", d, "--profile", profile],
                    check=True,
                    stdout=subprocess.DEVNULL,
                )
                self.assertTrue((Path(d) / "SPECS/kernel-yohaku.spec").is_file())
                self.assertTrue((Path(d) / "SOURCES/ogc-group-cpus.patch").is_file())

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
                    output = subprocess.check_output(
                        [
                            "rpmspec",
                            "--define",
                            "fedora 45",
                            "--define",
                            "dist .fc45",
                            "-q",
                            "--srpm",
                            "--qf",
                            "%{NAME}\t%{VERSION}-%{RELEASE}\n",
                            str(spec),
                        ],
                        text=True,
                    ).strip()
                    name, version = output.split("\t")
                    self.assertNotIn(name, names)
                    self.assertNotIn(version, versions)
                    self.assertTrue(name.startswith("kernel-yohaku"))
                    self.assertTrue(version.endswith(".fc45"))
                    if profile == "thinlto-propeller":
                        self.assertTrue(version.endswith(".yohaku.pgo.fc45"))
                    self.assertLessEqual(len((version + ".x86_64").encode("ascii")), 64)
                    names.add(name)
                    versions.add(version)

    def test_resume_uts_release_migration(self):
        source = prepare.read_sources()["sources/cachyos-kernel.spec"]
        new = prepare.make_spec(source, "thinlto-propeller-train", "0123456789abcdef")
        old = new.replace(".prop.train.pgo", ".propeller.train.pgo")
        self.assertNotEqual(old, new)
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            original = top / "existing.spec"
            expected = top / "expected.spec"
            expected.write_text(new)
            original.write_text(old + "\n# unrelated change\n")
            with self.assertRaises(RuntimeError):
                prepare.reconcile_resume_spec(original, expected, "thinlto-propeller-train")
            self.assertEqual(original.read_text(), old + "\n# unrelated change\n")
            original.write_text(old)
            with self.assertRaises(RuntimeError):
                prepare.reconcile_resume_spec(original, expected, "thinlto-propeller")
            prepare.reconcile_resume_spec(original, expected, "thinlto-propeller-train")
            self.assertEqual(original.read_text(), new)
            self.assertEqual((top / "existing.spec.pre-uts-fix").read_text(), old)
            prepare.reconcile_resume_spec(original, expected, "thinlto-propeller-train")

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
            self.assertEqual(
                first,
                prepare.stage_profiles(top, "thinlto-afdo", top / "SOURCES/yohaku.afdo", None),
            )
            metadata = json.loads((top / "pgo-inputs.json").read_text())
            self.assertEqual(
                metadata["inputs_sha256"]["yohaku.afdo"],
                hashlib.sha256(sample.read_bytes()).hexdigest(),
            )
            sample.write_bytes(b"test fixture B")
            second = prepare.stage_profiles(top, "thinlto-afdo", sample, None)
            self.assertNotEqual(first, second)
            spec = prepare.read_sources()["sources/cachyos-kernel.spec"]
            self.assertNotEqual(
                prepare.make_spec(spec, "thinlto-afdo", first),
                prepare.make_spec(spec, "thinlto-afdo", second),
            )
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
            self.assertEqual(
                first,
                prepare.stage_profiles(
                    top,
                    "thinlto-propeller",
                    top / "SOURCES/yohaku.afdo",
                    top / "SOURCES/yohaku",
                ),
            )
            ld.write_bytes(b"changed linker fixture")
            self.assertNotEqual(first, prepare.stage_profiles(top, "thinlto-propeller", afdo, prefix))


if __name__ == "__main__":
    unittest.main()
