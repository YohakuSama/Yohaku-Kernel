# SPDX-License-Identifier: GPL-3.0-or-later
import tempfile
import unittest
from pathlib import Path

import nvidia_repo as repo


class RepoTests(unittest.TestCase):
    def test_relocated_repo_and_scoped_configuration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            etc, usr = root / "etc", root / "usr"
            etc.mkdir()
            usr.mkdir()
            (usr / "nonfree.repo").write_text(
                "[rpmfusion-nonfree-updates-testing]\n"
                "enabled=0\nmetalink=https://example.invalid/testing\n"
                "gpgcheck=1\ngpgkey=file:///usr/share/pki/rpm-gpg/test\n")
            dest = etc / "yohaku.repo"
            self.assertEqual(repo.configure_testing((etc, usr), dest), dest)
            self.assertEqual(repo.configure_testing((etc, usr), dest), dest)
            result = repo.read_repositories((etc, usr))
            self.assertEqual(result[repo.TESTING]["enabled"], "0")
            self.assertEqual(result[repo.SCOPED]["gpgcheck"], "1")
            self.assertEqual(result[repo.SCOPED]["includepkgs"], repo.NVIDIA_PACKAGES)
            dest.write_text("user config")
            with self.assertRaises(RuntimeError):
                repo.configure_testing((etc, usr), dest)

    def test_reject_untrusted_or_missing_testing_source(self):
        with self.assertRaises(RuntimeError):
            repo.scoped_testing({})
        with self.assertRaises(RuntimeError):
            repo.scoped_testing({repo.TESTING: {"gpgcheck": "0", "baseurl": "https://example.invalid"}})
