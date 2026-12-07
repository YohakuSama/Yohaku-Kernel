# SPDX-License-Identifier: GPL-3.0-or-later
import hashlib
import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("personal", Path(__file__).with_name("personal-pgo.py"))
personal = importlib.util.module_from_spec(spec)
spec.loader.exec_module(personal)


class PersonalWorkflowTests(unittest.TestCase):
    def test_boot_phase_routing(self):
        self.assertEqual(personal.step_for("7.3.8-1.yohaku.fc45.x86_64"), "start")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64"), "afdo")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.propeller.train.pgo0123456789abcdef.fc45.x86_64"), "propeller")
        self.assertEqual(personal.step_for("7.3.8-2.yohaku.lto.propeller.pgo0123456789abcdef.fc45.x86_64"), "accept")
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
