# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import sys
import unittest
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
SPEC = importlib.util.spec_from_file_location("fedora_sign", TOOLS / "fedora-sign.py")
sign = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(sign)


class FedoraSignTests(unittest.TestCase):
    def test_release_from_lock(self):
        self.assertEqual(sign.expected_release({"kernel": {"version": "7.3.8"},
                                                "rpm_release": 2}),
                         "7.3.8-2.yohaku.fc45.x86_64")
        self.assertEqual(sign.expected_release({"kernel": {"version": "7.3.8"},
                                                "rpm_release": "4.1"}),
                         "7.3.8-4.1.yohaku.fc45.x86_64")

    def test_reject_invalid_release(self):
        for version, revision in [("7.3.8/evil", 2), ("7.3.8", 0),
                                  ("7.3.8", True), ("7.3.8", "2"),
                                  ("7.3.8", "4.0"), ("7.3.8", "4.01"),
                                  ("7.3.8", "4.1/evil")]:
            with self.subTest(version=version, revision=revision):
                with self.assertRaises(RuntimeError):
                    sign.expected_release({"kernel": {"version": version},
                                           "rpm_release": revision})

    def test_read_only_mount_default(self):
        self.assertEqual(sign.mount(Path("/source"), "/input"),
                         ["-v", "/source:/input:ro,Z"])
        self.assertEqual(sign.mount(Path("/out"), "/output", False),
                         ["-v", "/out:/output:Z"])


if __name__ == "__main__":
    unittest.main()
