# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import sys
import importlib.util
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

spec = importlib.util.spec_from_file_location("personal", Path(__file__).with_name("personal-pgo.py"))
personal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(personal)


class PersonalWorkflowTests(unittest.TestCase):
    def test_acceptance_cache_matches_exact_deployment(self):
        current = {"checksum": "same", "serial": 0, "osname": "fedora"}
        release = "7.3.8-2.yohaku.pgo.fc45.x86_64"
        report = {"status": "PASS", "kernel": release, "deployment": dict(current)}
        self.assertTrue(personal.acceptance_matches(report, current, release))
        self.assertFalse(personal.acceptance_matches(report, {**current, "serial": 1}, release))
        self.assertFalse(personal.acceptance_matches({"status": "PASS"}, current, release))
        self.assertFalse(personal.acceptance_matches({**report, "status": "FAIL"}, current, release))

    def test_memory_aware_concurrency(self):
        mib = 1024
        self.assertEqual(personal.choose_jobs(32, 11 * 1024 * mib), 14)
        self.assertEqual(personal.choose_jobs(32, 15 * 1024 * mib), 16)
        self.assertEqual(personal.choose_jobs(8, 15 * 1024 * mib), 8)
        self.assertEqual(personal.choose_jobs(32, 6 * 1024 * mib), 6)
        self.assertEqual(personal.choose_jobs(32, 12 * 1024 * mib, 20), 20)
        with self.assertRaises(RuntimeError):
            personal.choose_jobs(32, 3 * 1024 * mib)
        with self.assertRaises(RuntimeError):
            personal.choose_jobs(8, 12 * 1024 * mib, 16)

    def test_boot_phase_routing(self):
        self.assertEqual(personal.step_for("7.3.8-1.yohaku.fc45.x86_64"), "start")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64"), "afdo")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.prop.train.pgo0123456789abcdef.fc45.x86_64"), "propeller")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.propeller.pgo0123456789abcdef.fc45.x86_64"), "accept")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.pgo.fc45.x86_64"), "accept")
        with self.assertRaises(RuntimeError):
            personal.step_for("7.3.8-300.fc45.x86_64")

    def test_manifest_never_follows_external_absolute_path(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            rpm = root / "RPMS" / "x86_64" / "example.rpm"
            rpm.parent.mkdir(parents=True)
            rpm.write_bytes(b"fixture")
            manifest = root / "SHA256SUMS"
            digest = hashlib.sha256(rpm.read_bytes()).hexdigest()
            manifest.write_text(digest + "  /previous/build/RPMS/x86_64/example.rpm\n")
            self.assertEqual(personal.verify_sums(root, manifest), {rpm.relative_to(root)})
            manifest.write_text(digest + "  ../../outside\n")
            with self.assertRaises(RuntimeError):
                personal.verify_sums(root, manifest)

    def test_logged_failure_retains_complete_output(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "compiler.log"
            with self.assertRaisesRegex(RuntimeError, "complete compiler output"):
                personal.run_logged([sys.executable, "-c",
                                     "import sys; print('compiler first error'); sys.exit(1)"], log)
            self.assertIn("compiler first error", log.read_text())
            with self.assertRaises(FileExistsError):
                personal.run_logged([sys.executable, "-c", "print('overwrite')"], log)

    def test_parallelism_applies_to_fresh_and_resumed_builds(self):
        for resume in (False, True):
            with patch.object(personal, "run") as run:
                personal.image_run("sha256:fixture", "bash", "build.sh",
                                   mirror=Path("/tmp/mirror"), resume=resume, jobs=12)
                argv = run.call_args.args
                self.assertIn("YOHAKU_JOBS=12", argv)
                self.assertEqual("YOHAKU_RESUME_BUILD=1" in argv, resume)
                self.assertNotIn("YOHAKU_JOBS=4", argv)
        with patch.object(personal, "run") as run:
            personal.image_run("sha256:fixture", "bash", "build.sh",
                               mirror=Path("/tmp/mirror"), resume=True, jobs=8)
            self.assertIn("YOHAKU_JOBS=8", run.call_args.args)

    def test_existing_final_bundle_uses_cache_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            candidate = state / "final"
            candidate.mkdir()
            kver = "7.3.8-2.yohaku.lto.propeller.pgo0123456789abcdef.fc45.x86_64"
            (candidate / "pgo-kernel-release.txt").write_text(kver + "\n")
            bundle = "/var/lib/yohaku-update/candidate-test/bundle"
            (state / (kver + ".booted.bundle")).write_text(bundle + "\n")
            with patch.object(personal, "run") as run:
                personal.stage(state, candidate, {"checksum": "booted"}, False)
                self.assertEqual(run.call_args.args, ("sudo", "yohaku-update", "--bundle",
                                                       bundle, "--stage", "--cache-only"))
