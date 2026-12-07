#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Unit tests for tools/pgo-collect.py."""
import hashlib
import importlib.util
import tempfile
import unittest
from unittest.mock import patch, MagicMock
from pathlib import Path

HERE = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("pgo_collect", HERE / "pgo-collect.py")
pgo = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(pgo)


class PGOCollectTests(unittest.TestCase):
    def test_lbr_detection(self):
        zen4 = "vendor_id\t: AuthenticAMD\nflags\t\t: fpu vme avx512f amd_lbr_v2 vaes\n"
        self.assertEqual(pgo.detect_lbr_capability(zen4), "amd_lbr_v2")
        zen3 = "vendor_id\t: AuthenticAMD\nflags\t\t: fpu brs avx2\n"
        self.assertEqual(pgo.detect_lbr_capability(zen3), "amd_brs")
        none_cpu = "vendor_id\t: AuthenticAMD\nflags\t\t: fpu sse2\n"
        self.assertIsNone(pgo.detect_lbr_capability(none_cpu))

    def test_build_id_and_perf_list_parsing(self):
        bid = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
        self.assertEqual(pgo.parse_build_id(f"    Build ID: {bid}\n"), bid)
        perf_out = (
            f"{bid} [kernel.kallsyms]\n"
            "1111111111111111111111111111111111111111 /usr/lib64/libc.so.6\n"
        )
        self.assertEqual(pgo.parse_perf_kernel_build_ids(perf_out), {bid})

    def test_perf_kernel_aliases_and_strict_identity(self):
        bid = "a" * 40
        for name in ("[kernel.kallsyms]", "[kernel.kallsyms]_text",
                     "[kernel.kallsyms]_stext", "/usr/lib/debug/lib/modules/7.3.8/vmlinux",
                     "/boot/vmlinux-7.3.8"):
            self.assertEqual(pgo.parse_perf_kernel_build_ids(f"{bid} {name}\n"), {bid})
        self.assertEqual(pgo.parse_perf_kernel_build_ids(f"{bid} /lib/modules/nvidia.ko\n"), set())
        with patch.object(pgo.shutil, "which", return_value="perf"), \
             patch.object(pgo.subprocess, "check_output", return_value=
                          f"{bid} [kernel.kallsyms]\n" + "b"*40 + " vmlinux\n"):
            with self.assertRaises(RuntimeError):
                pgo.verify_perf_matches_vmlinux([Path("sample")], bid)

    def test_explicit_build_id_table(self):
        command = pgo.record_command("perf", ["-e", "r00c4:k"], 500009,
                                     Path("data"), ["sleep", "1"])
        for flag in ("-N", "--no-buildid-mmap", "--no-no-buildid", "--buildid-all", "-b"):
            self.assertIn(flag, command)
        self.assertEqual(command[-3:], ["--", "sleep", "1"])

    def test_running_build_id_cannot_be_replaced_by_uname(self):
        with patch.object(pgo.subprocess, "check_output", return_value="b"*40+"\n"):
            with self.assertRaises(RuntimeError):
                pgo.verify_running_build_id("perf", "a"*40)

    def test_probe_failure_preserves_data_without_publication(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            out = root / "accepted.data"
            def fake_record(command, **kwargs):
                Path(command[command.index("-o")+1]).write_bytes(b"rejected")
            with patch.object(pgo.subprocess, "run", side_effect=fake_record), \
                 patch.object(pgo, "verify_perf_matches_vmlinux", side_effect=RuntimeError("missing ID")), \
                 patch.dict(pgo.os.environ, {}, clear=True):
                with self.assertRaises(RuntimeError):
                    pgo.record_checked("perf", ["-e", "r00c4:k"], 500009, out,
                                       ["sleep", "1"], "a"*40, 1, probe=True)
            self.assertFalse(out.exists())
            saved = list(root.glob(".perf-probe-*/perf.data"))
            self.assertEqual(len(saved), 1)
            self.assertEqual(saved[0].read_bytes(), b"rejected")
            self.assertEqual(saved[0].stat().st_mode & 0o777, 0o600)

    def test_verify_train_dir_integrity(self):
        with tempfile.TemporaryDirectory() as d:
            top = Path(d)
            (top / "pgo-vmlinux.zst").write_bytes(b"zst-payload")
            bid = "deadbeefcafebabe00112233445566778899aabb"
            (top / "pgo-build-id.txt").write_text(f"    Build ID: {bid}\n")
            (top / "pgo-kernel-release.txt").write_text("7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64\n")
            lines = []
            for name in ("pgo-vmlinux.zst", "pgo-build-id.txt", "pgo-kernel-release.txt"):
                digest = hashlib.sha256((top / name).read_bytes()).hexdigest()
                lines.append(f"{digest}  {name}")
            (top / "PGO-SHA256SUMS").write_text("\n".join(lines) + "\n")
            vmlinux_zst, parsed_id, kver = pgo.verify_train_dir(top)
            self.assertEqual(vmlinux_zst, top / "pgo-vmlinux.zst")
            self.assertEqual(parsed_id, bid)
            self.assertEqual(kver, "7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64")
            (top / "pgo-vmlinux.zst").write_bytes(b"tampered")
            with self.assertRaises(RuntimeError):
                pgo.verify_train_dir(top)


    def test_full_build_id_required(self):
        with patch.object(pgo.shutil, "which", return_value="/usr/bin/perf"), \
             patch.object(pgo.subprocess, "check_output", return_value="a" * 20 + " [kernel.kallsyms]\n"):
            with self.assertRaises(RuntimeError):
                pgo.verify_perf_matches_vmlinux([Path("sample")], "a" * 40)

    def test_modern_propeller_flags(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            with patch.object(pgo.subprocess, "run",
                              return_value=MagicMock(stdout="cc_profile ld_profile propeller_options")):
                cmd = pgo.propeller_command("gen", root / "vmlinux", [root / "sample"],
                                            root / "cc", root / "ld", root)
            self.assertIn("--profile_type=PERF_LBR", cmd)
            self.assertIn("--propeller_options=output_module_name: true", cmd)
            self.assertIn(f"--cc_profile={root / 'cc'}", cmd)


if __name__ == "__main__":
    unittest.main()
