# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import json
import shutil
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch
import upstream

HERE = Path(__file__).resolve().parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, HERE / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


update = load("update", "yohaku-update.py")
verify = load("verify", "verify-module-signature.py")
refresh = load("refresh", "refresh-lock.py")


class UpstreamTests(unittest.TestCase):
    def test_numeric_tag_order_and_peeled_commit(self):
        a, b, c = "a" * 40, "b" * 40, "c" * 40
        tags = upstream.parse_refs(
            f"{a}\trefs/tags/cachyos-7.3.9-1\n"
            f"{b}\trefs/tags/cachyos-7.3.10-2\n"
            f"{c}\trefs/tags/cachyos-7.3.10-2^{{}}\n"
            f"{a}\trefs/tags/cachyos-7.4-rc1-1"
        )
        self.assertEqual(upstream.newest("cachyos", tags), {"tag": "cachyos-7.3.10-2", "commit": c})
        self.assertIsNone(upstream.tag_version("ogc", "v7.4-rc1-ogc1"))
        self.assertEqual(upstream.tag_version("legion", "v0.1.10"), (0, 1, 10))

    def test_reject_retag(self):
        lock = {"kernel": {"repository": "fake", "ref": "cachyos-7.3.7-2", "commit": "a" * 40}}
        with patch.object(upstream, "remote_tags", return_value={"cachyos-7.3.7-2": "b" * 40}):
            with self.assertRaises(RuntimeError):
                upstream.check(lock)


class TSCTests(unittest.TestCase):
    def test_directsync_source_gate(self):
        source = b'if (!strcmp(str, "directsync")) tsc_allow_direct_sync = 1;'
        sync = b"if (tsc_allow_direct_sync) write_tsc_adjustment(0);"
        refresh.verify_directsync(source, sync)
        with self.assertRaises(RuntimeError):
            refresh.verify_directsync(b"", sync)
        with self.assertRaises(RuntimeError):
            refresh.verify_directsync(source, b"")

    def test_preserve_opted_in_tsc_arguments(self):
        current = ["quiet", "clocksource=tsc", "tsc=directsync"]
        update.verify_tsc_args(current, current)
        update.verify_tsc_args(["quiet"], ["quiet"])
        with self.assertRaises(RuntimeError):
            update.verify_tsc_args(current, ["quiet", "clocksource=tsc"])
        with self.assertRaises(RuntimeError):
            update.verify_tsc_args(current, current + ["clocksource=hpet"])


class BundleTests(unittest.TestCase):
    def test_manifest_relocation_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "SHA256SUMS"
            p.write_text("a" * 64 + "  /work/out/RPMS/x86_64/example.rpm\n")
            self.assertEqual(update.manifest(p), {"example.rpm": "a" * 64})
            p.write_text(p.read_text() + "b" * 64 + "  /other/example.rpm\n")
            with self.assertRaises(RuntimeError):
                update.manifest(p)

    def test_profile_inference_and_progression(self):
        cases = {
            "7.3.8-2.yohaku.fc45.x86_64": "kernel-yohaku",
            "7.3.8-2.yohaku.lto.fc45.x86_64": "kernel-yohaku-lto",
            "7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64": "kernel-yohaku-afdo-train-lto",
            "7.3.8-2.yohaku.lto.afdo.pgo0123456789abcdef.fc45.x86_64": "kernel-yohaku-afdo-lto",
            "7.3.8-2.yohaku.lto.prop.train.pgo0123456789abcdef.fc45.x86_64": "kernel-yohaku-propeller-train-lto",
            "7.3.8-2.yohaku.lto.propeller.pgo0123456789abcdef.fc45.x86_64": "kernel-yohaku-propeller-lto",
            "7.3.8-2.yohaku.pgo.fc45.x86_64": "kernel-yohaku-propeller-lto",
        }
        for kver, expected_base in cases.items():
            self.assertEqual(update.infer_base_from_kver(kver), expected_base)
        for kver in cases:
            self.assertLessEqual(len(kver.encode("ascii")), 64)
        with self.assertRaises(RuntimeError):
            update.infer_base_from_kver("7.3.8-2.yohaku.lto.propeller.train.pgo0123456789abcdef.fc45.x86_64")
        self.assertEqual(update.infer_base_from_kver("7.3.8-4.1.yohaku.fc45.x86_64"), "kernel-yohaku")
        # Upgrade GCC 7.3.8-1 -> 7.3.8-2
        update.verify_version_progression(
            "kernel-yohaku",
            "7.3.8-2.yohaku.fc45.x86_64",
            "7.3.8-1.yohaku.fc45.x86_64",
        )
        # Transition afdo-train -> afdo at same 7.3.8-2 base
        update.verify_version_progression(
            "kernel-yohaku-afdo-lto",
            "7.3.8-2.yohaku.lto.afdo.pgo0123456789abcdef.fc45.x86_64",
            "7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64",
        )
        # Transition thinlto -> gcc at same 7.3.8-2 base
        update.verify_version_progression(
            "kernel-yohaku",
            "7.3.8-2.yohaku.fc45.x86_64",
            "7.3.8-2.yohaku.lto.fc45.x86_64",
        )
        # Reject downgrade 7.3.8-2 -> 7.3.7-1 even across profiles
        with self.assertRaises(RuntimeError):
            update.verify_version_progression(
                "kernel-yohaku-lto",
                "7.3.7-1.yohaku.lto.fc45.x86_64",
                "7.3.8-2.yohaku.fc45.x86_64",
            )

    def test_short_final_release_requires_revision_bump(self):
        base = "kernel-yohaku-propeller-lto"
        legacy = "7.3.8-2.yohaku.lto.propeller.pgo0123456789abcdef.fc45.x86_64"
        short = "7.3.8-2.yohaku.pgo.fc45.x86_64"
        with patch.object(update, "rpm_vercmp", return_value=0):
            with self.assertRaisesRegex(RuntimeError, "new numeric RPM revision"):
                update.verify_version_progression(base, short, legacy)
        with patch.object(update, "rpm_vercmp", return_value=1) as compare:
            update.verify_version_progression(base, "7.3.8-3.yohaku.pgo.fc45.x86_64", legacy)
            compare.assert_called_once_with("7.3.8-3", "7.3.8-2")

    def test_mokutil_nonzero_enrolled(self):
        ok_proc = MagicMock(returncode=1, stdout="/etc/pki/akmods/certs/public_key.der is already enrolled\n")
        with patch.object(subprocess, "run", return_value=ok_proc):
            update.verify_mok_enrolled(Path("/etc/pki/akmods/certs/public_key.der"))
        bad_proc = MagicMock(returncode=1, stdout="/etc/pki/akmods/certs/public_key.der is NOT enrolled\n")
        with patch.object(subprocess, "run", return_value=bad_proc):
            with self.assertRaises(RuntimeError):
                update.verify_mok_enrolled(Path("/etc/pki/akmods/certs/public_key.der"))

    def test_booted_deployment_with_staged_entry(self):
        payload = json.dumps(
            {
                "deployments": [
                    {"checksum": "staged123", "booted": False, "staged": True},
                    {"checksum": "booted456", "booted": True, "staged": False},
                ]
            }
        )
        with patch.object(update, "run", return_value=payload):
            self.assertEqual(
                update.booted_deployment(require_clean_pending=False)["checksum"],
                "booted456",
            )
            with self.assertRaises(RuntimeError):
                update.booted_deployment(require_clean_pending=True)

    def test_module_trailer(self):
        sig = b"signature"
        header = b"\0\0\2\0\0\0\0\0" + len(sig).to_bytes(4, "big")
        self.assertEqual(verify.split_signature(b"module" + sig + header + verify.MAGIC), (b"module", sig))
        with self.assertRaises(ValueError):
            verify.split_signature(b"bad")

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL not available")
    def test_module_signature_cryptographic(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)

            def cmd(*args):
                subprocess.run(
                    ["openssl", *map(str, args)],
                    check=True,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )

            cmd(
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-subj",
                "/CN=Yohaku test only",
                "-keyout",
                p / "key.pem",
                "-out",
                p / "cert.pem",
                "-days",
                "1",
            )
            cmd("x509", "-in", p / "cert.pem", "-outform", "DER", "-out", p / "cert.der")
            payload = b"synthetic module payload"
            (p / "data").write_bytes(payload)
            cmd(
                "cms",
                "-sign",
                "-binary",
                "-in",
                p / "data",
                "-signer",
                p / "cert.pem",
                "-inkey",
                p / "key.pem",
                "-outform",
                "DER",
                "-out",
                p / "sig",
                "-nosmimecap",
                "-noattr",
                "-nocerts",
            )
            sig = (p / "sig").read_bytes()
            header = b"\0\0\2\0\0\0\0\0" + len(sig).to_bytes(4, "big")
            mod = p / "test.ko"
            mod.write_bytes(payload + sig + header + verify.MAGIC)
            verify.verify(mod, p / "cert.der")
            mod.write_bytes(b"tampered" + payload + sig + header + verify.MAGIC)
            with self.assertRaises(subprocess.CalledProcessError):
                verify.verify(mod, p / "cert.der")

    def test_current_request_plan_gcc_and_lto_and_legion(self):
        kver = "7.3.8-1.yohaku.fc45.x86_64"
        evr = "3:620.85.02-1.fc45"
        local = [
            *(x + "-" + kver for x in update.kernel_parts()),
            "kmod-nvidia-open-" + kver + "-" + evr + ".x86_64",
            "kmod-legion-laptop-yohaku",
            "FlClash-other",
        ]
        req = [update.DRIVER + "-" + evr + ".x86_64", update.CUDA + "-" + evr + ".x86_64", "fish"]
        d = {"requested-local-packages": local, "requested-packages": req}
        old, new = update.plan_requests(d, evr, evr, include_legion=False)
        self.assertEqual(len(old), 6)
        self.assertNotIn("kmod-legion-laptop-yohaku", old)
        self.assertEqual(new, [])

        old_legion, _ = update.plan_requests(d, evr, evr, include_legion=True)
        self.assertEqual(len(old_legion), 7)
        self.assertIn("kmod-legion-laptop-yohaku", old_legion)

        # Also test upgrading FROM a ThinLTO deployment
        lto_kver = "7.3.8-2.yohaku.lto.fc45.x86_64"
        lto_local = [
            *(x + "-" + lto_kver for x in update.kernel_parts("kernel-yohaku-lto")),
            "kmod-nvidia-open-" + lto_kver + "-" + evr + ".x86_64",
            f"kmod-legion-laptop-{lto_kver}-0.1.10-2.git68286faa.fc45.x86_64",
        ]
        d_lto = {"requested-local-packages": lto_local, "requested-packages": req}
        old_lto, new_drv = update.plan_requests(d_lto, "3:620.85.02-2.fc45", evr, include_legion=True)
        self.assertEqual(len(old_lto), 9)
        self.assertEqual(len(new_drv), 2)
        self.assertNotIn("fish", old_lto)
        with self.assertRaises(RuntimeError):
            update.plan_requests({"requested-local-packages": []}, evr, evr)

    @unittest.skipUnless(shutil.which("git"), "git is not available")
    def test_stage_legion_archive_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "source"
            repo.mkdir()
            subprocess.run(["git", "init", "-q", str(repo)], check=True)
            (repo / "kernel_module").mkdir()
            (repo / "kernel_module/legion-laptop.c").write_text("/* fixture */\n")
            (repo / "LICENSE").write_text("fixture\n")
            subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(repo), "-c", "user.name=Test",
                            "-c", "user.email=test@example.invalid", "commit", "-qm", "fixture"], check=True)
            commit = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
            (repo / "kernel_module/legion-laptop.ko").write_bytes(b"untracked build output")
            tar_path = root / "legion-source.tar"
            with patch.object(update, "load_legion_lock", return_value={"version": "0.1.10", "commit": commit}):
                info = update.stage_legion_archive(tar_path, repo)
            self.assertEqual(info["commit"], commit)
            with tarfile.open(tar_path) as tf:
                names = set(tf.getnames())
            self.assertIn("kernel_module/legion-laptop.c", names)
            self.assertIn("LICENSE", names)
            self.assertNotIn("kernel_module/legion-laptop.ko", names)

    def test_driver_only_plan_preserves_kernel_and_legion(self):
        kver = "7.3.8-2.yohaku.pgo.fc45.x86_64"
        base = "kernel-yohaku-propeller-lto"
        current = "3:620.85.02-1.fc45"
        target = "3:615.78.08-1.fc45"
        kernel = {n + "-" + kver for n in update.kernel_parts(base)}
        legion = "kmod-legion-laptop-" + kver + "-0.1.10-2.git68286faa.fc45.x86_64"
        old_kmod = "kmod-nvidia-open-" + kver + "-3:620.85.02-2.fc45.x86_64"
        d = {"requested-local-packages": [*kernel, legion, old_kmod],
             "requested-packages": [n + "-" + current + ".x86_64" for n in (update.DRIVER, update.CUDA)]}
        old, new, preserved = update.plan_driver_only(d, base, kver, target, current)
        self.assertEqual(preserved, kernel | {legion})
        self.assertEqual(set(old), {old_kmod, *d["requested-packages"]})
        self.assertEqual(new, [n + "-" + target + ".x86_64" for n in (update.DRIVER, update.CUDA)])
        with self.assertRaisesRegex(RuntimeError, "Exact booted kernel"):
            update.plan_driver_only(d, base, kver.replace("7.3.8", "7.3.9"), target, current)

    def test_driver_only_candidate_requires_identical_devel(self):
        base = "kernel-yohaku-propeller-lto"
        kver = "7.3.8-2.yohaku.pgo.fc45.x86_64"
        with patch.object(update, "run", side_effect=["/a hash\\n", "/a hash\\n", ""]) as run:
            update.verify_driver_candidate(base, kver, kver, Path("/candidate/devel.rpm"))
            self.assertEqual(run.call_args.args, ("rpm", "-V", "--nomtime", "--noscripts", base + "-devel"))
        with patch.object(update, "run", side_effect=["/a hash1", "/a hash2"]):
            with self.assertRaisesRegex(RuntimeError, "differs"):
                update.verify_driver_candidate(base, kver, kver, Path("/candidate/devel.rpm"))
        with self.assertRaisesRegex(RuntimeError, "exact booted kernel"):
            update.verify_driver_candidate(base, kver, "other", Path("/candidate/devel.rpm"))

    def test_boot_space_guard(self):
        mib = 1024 * 1024
        with tempfile.TemporaryDirectory() as tmp:
            boot = Path(tmp)
            payload = boot / "ostree" / "fedora-example"
            payload.mkdir(parents=True)
            with (payload / "initramfs.img").open("wb") as f:
                f.truncate(450 * mib)
            with patch.object(update.shutil, "disk_usage", return_value=MagicMock(free=550 * mib)):
                with self.assertRaisesRegex(RuntimeError, "Insufficient boot space"):
                    update.check_boot_space(boot)
            with patch.object(update.shutil, "disk_usage", return_value=MagicMock(free=1100 * mib)):
                update.check_boot_space(boot)

    def test_cache_only_stage_arguments(self):
        args = update.stage_args(["old-kernel", "old-kmod"], ["/bundle/new.rpm"], [], cache_only=True)
        self.assertEqual(args, ["rpm-ostree", "install", "--cache-only", "--uninstall",
                                "old-kernel", "--uninstall", "old-kmod", "/bundle/new.rpm"])
        self.assertEqual(update.stage_args(["old"], ["/bundle/new.rpm"], ["driver"], True),
                         ["rpm-ostree", "uninstall", "old", "--install", "/bundle/new.rpm",
                          "--install", "driver", "--install", "perf"])

    def test_exact_userspace_checks_both_packages(self):
        evr = "3:620.85.02-1.fc45"
        with patch.object(update, "run", side_effect=[evr, evr]) as run:
            self.assertTrue(update.exact_userspace_installed(evr))
            self.assertEqual(run.call_count, 2)
            self.assertIn(update.CUDA + ".x86_64", run.call_args.args)
        with patch.object(update, "run", side_effect=[evr, "3:620.85.02-2.fc45"]):
            self.assertFalse(update.exact_userspace_installed(evr))
        with patch.object(update, "run", side_effect=subprocess.CalledProcessError(1, ["rpm", "-q"])):
            self.assertFalse(update.exact_userspace_installed(evr))

    def test_driver_image_reuses_previous_toolchain_offline(self):
        old = "7.3.8-2.yohaku.lto.afdo.train.fc45.x86_64"
        new = "7.3.8-2.yohaku.lto.prop.train.pgo0123456789abcdef.fc45.x86_64"
        with tempfile.TemporaryDirectory() as tmp:
            context = Path(tmp)
            with patch.object(update, "compatible_driver_image", side_effect=[None, "sha256:" + "a" * 64]), \
                 patch.object(update, "run") as run:
                self.assertEqual(update.prepare_driver_image(context, "kernel-yohaku-propeller-train-lto",
                                 new, old, "3:620.85.02-1.fc45", "3:620.85.02-2.fc45"),
                                 "localhost/yohaku-update:" + new)
                self.assertIn("--network=none", run.call_args.args)
                self.assertIn("--pull=never", run.call_args.args)
                recipe = (context / "Containerfile").read_text()
                self.assertIn("rpm -K --nosignature /tmp/kernel-devel.rpm", recipe)
                self.assertIn("rpm -i --replacepkgs --nosignature /tmp/kernel-devel.rpm", recipe)
                self.assertNotIn("--nodigest", recipe)
                self.assertNotIn("dnf", recipe)

    def test_verified_driver_image_failure_never_falls_back_online(self):
        with tempfile.TemporaryDirectory() as tmp:
            context = Path(tmp)
            with patch.object(update, "compatible_driver_image", return_value="sha256:" + "a" * 64), \
                 patch.object(update, "run", side_effect=subprocess.CalledProcessError(1, ["podman", "build"])) as run:
                with self.assertRaisesRegex(RuntimeError, "stopping without downloading"):
                    update.prepare_driver_image(context, "kernel-yohaku-propeller-lto",
                                                "new", "old", "3:620.85.02-1.fc45", "3:620.85.02-2.fc45")
                self.assertEqual(run.call_count, 1)
                self.assertIn("--network=none", run.call_args.args)

    def test_driver_image_rejects_incompatible_packages(self):
        with patch.object(update, "run", side_effect=["sha256:" + "a" * 64,
                subprocess.CalledProcessError(1, ["podman", "run"])]) as run:
            self.assertIsNone(update.compatible_driver_image("localhost/yohaku-update:test",
                              "kernel-yohaku-lto", "3:620.85.02-1.fc45", "3:620.85.02-2.fc45"))
            self.assertIn("--network=none", run.call_args.args)
            self.assertIn("clang", run.call_args.args)

    def test_driver_dependency_layer_precedes_kernel_copy(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            context = root / "context"
            context.mkdir()
            with patch.object(update, "STATE", root), patch.object(update.os, "getuid", return_value=root.stat().st_uid), \
                 patch.object(update, "compatible_driver_image", return_value=None), patch.object(update, "run") as run:
                # The production cache must be root-owned. CI may run unprivileged.
                cache = root / "driver-dnf-cache"
                cache.mkdir(mode=0o700)
                if cache.stat().st_uid != 0:
                    self.skipTest("root-owned cache requires root")
                update.prepare_driver_image(context, "kernel-yohaku-lto", "new", "old",
                                            "3:620.85.02-1.fc45", "3:620.85.02-2.fc45")
                recipe = (context / "Containerfile").read_text()
                self.assertLess(recipe.index("akmod-nvidia-open-$KMOD_EVR"), recipe.index("COPY kernel-devel.rpm"))
                self.assertIn("keepcache=True", recipe)
                self.assertNotIn("dnf clean all", recipe)
                self.assertIn(str(cache) + ":/var/cache/libdnf5:Z", run.call_args.args)

    def test_signing_pipeline_mount_isolation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work, input_dir, output, runtime = (root / n for n in ("work", "input", "output", "run"))
            for p in (work, input_dir, output, runtime):
                p.mkdir()
            keys = {}
            for name in ("efi.key", "private_key.priv", "efi.crt", "public_key.der"):
                keys[name] = root / name
                keys[name].write_bytes(b"test key material")
            calls = []

            def fake_run(*args, **kwargs):
                args = [str(a) for a in args]
                calls.append(args)
                if args[1] == "build":
                    Path(args[args.index("--iidfile") + 1]).write_text("sha256:" + "a" * 64)
                elif args[-1] == "prepare":
                    dest = work / "prepared/unsigned"
                    dest.mkdir()
                    for name in update.payload_names(True):
                        (dest / name).write_bytes(b"MZfixture" if name == "vmlinuz" else b"\x7fELFfixture")
                elif "/sign_payloads.py" in args:
                    for name in update.payload_names(True):
                        (work / "signed" / name).write_bytes(b"signed fixture")

            with patch.object(update, "KEYS", keys), patch.object(update, "KEY_RUNTIME", runtime), \
                 patch.object(update, "run", side_effect=fake_run):
                update.run_signing_pipeline(work, input_dir, output, "build-image", [], True)
            containers = [args for args in calls if args[1] == "run"]
            self.assertEqual(len(containers), 3)
            prepare, sign, package = containers
            for args in containers:
                self.assertIn("--network=none", args)
            self.assertEqual(prepare[-1], "prepare")
            self.assertEqual(package[-1], "package")
            self.assertTrue(any(":/keys:ro,Z" in arg for arg in sign))
            self.assertFalse(any(":/keys" in arg for arg in prepare + package))
            self.assertFalse(any(":/input" in arg or ":/prepared" in arg for arg in sign))
            self.assertIn("--read-only", sign)
            self.assertIn("--cap-drop=ALL", sign)
            self.assertFalse(any(runtime.iterdir()))


if __name__ == "__main__":
    unittest.main()
