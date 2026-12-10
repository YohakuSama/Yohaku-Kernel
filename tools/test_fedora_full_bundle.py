# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import stat
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS))
spec = importlib.util.spec_from_file_location("fedora_full", TOOLS / "fedora-full-bundle.py")
full = importlib.util.module_from_spec(spec)
spec.loader.exec_module(full)


class FullBundleTests(unittest.TestCase):
    def test_akmods_key_aliases(self):
        root = Path("/etc/pki/akmods")
        alias = root / "private/private_key.priv"
        target = alias.with_name("fedora-machine.priv")
        cert = root / "certs/public_key.der"
        cert_target = cert.with_name("fedora-machine.der")

        def entry(mode, uid=0, gid=0, links=1):
            return SimpleNamespace(st_mode=mode, st_uid=uid, st_gid=gid, st_nlink=links)

        entries = {alias: entry(stat.S_IFLNK | 0o777), target: entry(stat.S_IFREG | 0o640, gid=987),
                   cert: entry(stat.S_IFLNK | 0o777), cert_target: entry(stat.S_IFREG | 0o644)}
        def info(path):
            return entries.get(path, entry(stat.S_IFDIR | 0o755))

        with patch.object(Path, "lstat", autospec=True, side_effect=info), \
             patch.object(full.grp, "getgrnam", return_value=SimpleNamespace(gr_gid=987)), \
             patch.object(full.os, "readlink", return_value=target.name):
            self.assertEqual(full.check_akmods_file(alias, private=True), target)
            entries[target].st_mode = stat.S_IFREG | 0o644
            with self.assertRaisesRegex(RuntimeError, "Unsafe private key permissions"):
                full.check_akmods_file(alias, private=True)
            entries[target].st_mode = stat.S_IFREG | 0o640
            entries[target].st_gid = 456
            with self.assertRaisesRegex(RuntimeError, "unexpected group"):
                full.check_akmods_file(alias, private=True)
            entries[target].st_gid = 987
            entries[target].st_uid = 1000
            with self.assertRaisesRegex(RuntimeError, "root-owned regular"):
                full.check_akmods_file(alias, private=True)
            entries[target].st_uid = 0
            entries[target].st_mode = stat.S_IFLNK | 0o777
            with self.assertRaisesRegex(RuntimeError, "root-owned regular"):
                full.check_akmods_file(alias, private=True)
        with patch.object(Path, "lstat", autospec=True, side_effect=info), \
             patch.object(full.os, "readlink", return_value="/tmp/fake.priv"):
            with self.assertRaisesRegex(RuntimeError, "own directory"):
                full.check_akmods_file(alias, private=True)
        with patch.object(Path, "lstat", autospec=True, side_effect=info), \
             patch.object(full.os, "readlink", return_value=str(cert_target)):
            self.assertEqual(full.check_akmods_file(cert), cert_target)
        entries[alias] = entry(stat.S_IFREG | 0o600)
        with patch.object(Path, "lstat", autospec=True, side_effect=info):
            self.assertEqual(full.check_akmods_file(alias, private=True), alias)

    def test_akmods_pair_requires_matching_public_key_and_mok(self):
        with patch.object(full, "run", side_effect=["public-key", "public-key"]), \
             patch.object(full.u, "verify_mok_enrolled") as enrolled:
            full.verify_akmods_pair(Path("private"), Path("certificate"))
            enrolled.assert_called_once_with(Path("certificate"))
        with patch.object(full, "run", side_effect=["key-one", "key-two"]), \
             patch.object(full.u, "verify_mok_enrolled") as enrolled:
            with self.assertRaisesRegex(RuntimeError, "do not match"):
                full.verify_akmods_pair(Path("private"), Path("certificate"))
            enrolled.assert_not_called()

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
