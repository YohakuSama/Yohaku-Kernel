# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
from pathlib import Path
import unittest

SPEC = importlib.util.spec_from_file_location(
    "fedora_boot", Path(__file__).with_name("fedora-boot.py"))
boot = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(boot)


class FedoraBootTests(unittest.TestCase):
    def test_package_families(self):
        self.assertIn("kernel-modules-extra", boot.package_names("7.3.8-300.fc45.x86_64"))
        self.assertIn("kernel-yohaku-modules", boot.package_names("7.3.8-3.yohaku.fc45.x86_64"))
        self.assertIn("kernel-yohaku-modules", boot.package_names("7.3.8-4.1.yohaku.fc45.x86_64"))
        with self.assertRaises(RuntimeError):
            boot.package_names("../invalid")

    def test_r5_pgo_families(self):
        cases = {
            "7.3.8-5.yohaku.lto.fc45.x86_64": "kernel-yohaku-lto",
            "7.3.8-5.yohaku.lto.afdo.train.fc45.x86_64": "kernel-yohaku-afdo-train-lto",
            "7.3.8-5.yohaku.lto.afdo.pgo0123456789abcdef.fc45.x86_64": "kernel-yohaku-afdo-lto",
            "7.3.8-5.yohaku.lto.prop.train.pgo0123456789abcdef.fc45.x86_64": "kernel-yohaku-propeller-train-lto",
            "7.3.8-5.yohaku.pgo.fc45.x86_64": "kernel-yohaku-propeller-lto",
        }
        for kver, base in cases.items():
            with self.subTest(kver=kver):
                self.assertEqual(boot.package_names(kver), tuple(base + suffix for suffix in
                                 ("", "-core", "-modules", "-devel", "-devel-matched")))
        for invalid in ("7.3.8-5.yohaku.pgoBAD.fc45.x86_64", "7.3.8-5.yohaku.lto.prop.train.pgo123.fc45.x86_64"):
            with self.assertRaises(RuntimeError):
                boot.package_names(invalid)

    def test_initramfs(self):
        kver = "7.3.8-300.fc45.x86_64"
        listing = "\n".join("usr/lib/modules/" + kver + "/extra/nvidia/" +
                            module.replace("_", "-") + ".ko.xz" for module in boot.NVIDIA[:4])
        self.assertTrue(set(boot.NVIDIA[:4]) <= boot.image_modules(listing, kver))
        with self.assertRaises(RuntimeError):
            boot.image_modules(listing + "\nusr/lib/modules/" + kver + "/kernel/nouveau.ko.xz", kver)
        with self.assertRaises(RuntimeError):
            boot.image_modules(listing, "7.3.8-2.yohaku.fc45.x86_64")

    def test_preserve_other_blacklists(self):
        changes = boot.required_args(["rd.driver.blacklist=foo"], True)
        self.assertIn("rd.driver.blacklist=foo,nouveau", changes)
        self.assertIn("tsc=directsync", changes)
        self.assertEqual(boot.required_args(changes, True), [])
        with self.assertRaises(RuntimeError):
            boot.required_args(["tsc=unstable"], True)


if __name__ == "__main__":
    unittest.main()
