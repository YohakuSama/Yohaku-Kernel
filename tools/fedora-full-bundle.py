#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a complete signed R5 bundle on conventional Fedora; never install."""
import argparse
import fcntl
import grp
import hashlib
import importlib.util
import json
import os
import platform
import shlex
import shutil
import stat
import subprocess
import sys
from pathlib import Path

# A sudo invocation must never create root-owned caches in the build checkout.
sys.dont_write_bytecode = True

TOOLS = Path(__file__).resolve().parent
ROOT = TOOLS.parent


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sign = load("fedora_sign", TOOLS / "fedora-sign.py")
pre = load("fedora_preflight", TOOLS / "fedora-preflight.py")
personal = load("personal", TOOLS / "personal-pgo.py")
u = sign.updater
require, run = u.require, u.run
STATE = Path("/var/lib/yohaku-fedora")
LOCK = ROOT / "sources.lock.json"
u.STATE = STATE
u.LOCK_PATH = LOCK


def rpm_evr(name):
    result = subprocess.run(["rpm", "-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}\n", name],
                            text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if result.returncode == 1 and "is not installed" in result.stdout:
        return None
    require(result.returncode == 0, "Cannot query " + name)
    lines = result.stdout.splitlines()
    require(len(lines) == 1, "Ambiguous installed " + name)
    return u.check_driver_evr(lines[0])


def driver_identity():
    evr = rpm_evr("xorg-x11-drv-nvidia.x86_64")
    require(evr is not None, "NVIDIA userspace missing")
    available = [(name, rpm_evr(name)) for name in ("akmod-nvidia", "akmod-nvidia-open")]
    present = [(name, value) for name, value in available if value is not None]
    require(len(present) == 1, "Exactly one NVIDIA akmod family required")
    akmod, kmod = present[0]
    require(evr.rsplit("-", 1)[0] == kmod.rsplit("-", 1)[0], "NVIDIA version mismatch")
    return evr, akmod, kmod


def origin_identity():
    driver, akmod, kmod = driver_identity()
    value = {"boot_id": Path("/proc/sys/kernel/random/boot_id").read_text().strip(),
             "kernel": platform.release(), "driver": driver, "akmod": akmod, "kmod": kmod,
             "default": run("grubby", "--default-kernel", capture=True).strip()}
    return hashlib.sha256(json.dumps(value, sort_keys=True).encode()).hexdigest()


def check_akmods_file(path, private=False, trusted_root=Path("/etc/pki/akmods")):
    """Accept the standard root-owned akmods alias, not arbitrary symlinks."""
    directory = trusted_root / ("private" if private else "certs")
    require(path.parent == directory, "Unexpected akmods key directory")
    for parent in (directory, *directory.parents):
        st = parent.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o022,
                "Unsafe akmods key directory: " + str(parent))
    alias = path.lstat()
    require(alias.st_uid == 0, "Akmods key alias must be owned by root: " + str(path))
    if stat.S_ISLNK(alias.st_mode):
        target = Path(os.readlink(path))
        if not target.is_absolute():
            target = directory / target
        require(target.parent == directory and target.name not in (path.name, "", ".", ".."),
                "Akmods key alias must point to a file in its own directory")
    else:
        target = path
    st = target.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1,
            "Expected a root-owned regular akmods key target: " + str(target))
    require(not st.st_mode & 0o022, "Writable akmods key target: " + str(target))
    if private:
        require(not st.st_mode & 0o007 and not st.st_mode & 0o110,
                "Unsafe private key permissions: " + str(target))
        if st.st_mode & 0o040:
            try:
                groups = {0, grp.getgrnam("akmods").gr_gid}
            except KeyError:
                groups = {0}
            require(st.st_gid in groups, "Private key readable by an unexpected group")
    return target


def verify_akmods_pair(private, certificate):
    # Compare public keys only; never print or export private key bytes.
    key_pub = run("openssl", "pkey", "-in", private, "-pubout", capture=True)
    cert_pub = run("openssl", "x509", "-inform", "DER", "-in", certificate,
                   "-pubkey", "-noout", capture=True)
    require(bool(key_pub.strip()) and key_pub.strip() == cert_pub.strip(),
            "Akmods private key and enrolled certificate do not match")
    u.verify_mok_enrolled(certificate)


def preflight():
    sign.preflight()
    require("AMD Ryzen 9 7945HX" in Path("/proc/cpuinfo").read_text()
            and Path("/sys/class/dmi/id/product_name").read_text().strip() == "82WM",
            "This personal PGO bundle is limited to the reviewed Lenovo 82WM")
    require(u.KVER_RE.fullmatch(platform.release()) is not None, "Boot an existing Yohaku kernel")
    require(Path("/sys/module/module/parameters/sig_enforce").read_text().strip() == "Y"
            and "[integrity]" in Path("/sys/kernel/security/lockdown").read_text(),
            "Signature enforcement and integrity lockdown required")
    require(not Path("/sys/module/nouveau").exists()
            and run("modinfo", "-F", "license", "nvidia", capture=True).strip() == "Dual MIT/GPL",
            "Running NVIDIA Open driver required")
    private = check_akmods_file(u.KEYS["private_key.priv"], private=True)
    certificate = check_akmods_file(u.KEYS["public_key.der"])
    verify_akmods_pair(private, certificate)
    require(pre.zstd_roundtrip(), "Host zstd check failed")
    require(shutil.which("perf") is not None, "Install perf from Fedora before training")
    versions = pre.stock_versions(run("rpm", "-q", "--qf", "%{VERSION}-%{RELEASE}.%{ARCH}\n",
                                      "kernel-core", capture=True))
    candidates = pre.rollback_candidates(versions, run("grubby", "--info=ALL", capture=True))
    require(any(x["image_present"] and x["initramfs_present"] and x["grubby_entry"]
                and all(pre.stock_package_status(x["version"]).values()) for x in candidates),
            "Keep a complete stock Fedora fallback and boot entry")
    default = Path(run("grubby", "--default-kernel", capture=True).strip())
    require(default.parent == Path("/boot") and default.name.startswith("vmlinuz-")
            and default.is_file(), "Default boot image missing")
    existing = sum(p.stat().st_size for p in
                   (default, Path("/boot/initramfs-" + default.name.removeprefix("vmlinuz-") + ".img"))
                   if p.is_file())
    require(shutil.disk_usage("/boot").free >= max(512 * 1024**2, existing + 128 * 1024**2),
            "Insufficient /boot space; retain known-good kernels")
    evr, akmod, kmod = driver_identity()
    require(Path("/sys/module/nvidia/version").read_text().strip() == evr.split(":")[1].rsplit("-", 1)[0],
            "Loaded NVIDIA version differs from installed userspace")
    return evr, akmod, kmod


def candidate_identity(source):
    require((source / "sources.lock.json").read_bytes() == LOCK.read_bytes(),
            "Candidate source lock differs from checkout")
    meta = personal.read_json(source / "pgo-inputs.json")
    profile = meta["profile"]
    require(profile in personal.PROFILES, "R5 full workflow accepts only its three PGO stages")
    inputs = {name: source / "SOURCES" / name for name in meta["inputs_sha256"]}
    allowed = {"yohaku.afdo", "yohaku_cc_profile.txt", "yohaku_ld_profile.txt"}
    require(set(inputs) <= allowed, "Unexpected profile inputs")
    # prepare.py stages profiles in SOURCES; verify the exact bytes used in the build.
    release = personal.verify_build(source, profile, inputs)
    config = set((source / "verified-kernel.config").read_text().splitlines())
    require({"CONFIG_CC_IS_CLANG=y", "CONFIG_LTO_CLANG_THIN=y",
             "CONFIG_AUTOFDO_CLANG=y", "CONFIG_SCHED_BORE=y", "CONFIG_MZEN4=y",
             "CONFIG_MODULE_SIG_FORCE=y", "CONFIG_SECURITY_SELINUX=y",
             "CONFIG_LOCK_DOWN_KERNEL_FORCE_INTEGRITY=y"} <= config, "Required PGO/security config missing")
    if profile != personal.PROFILES[0]:
        require("CONFIG_PROPELLER_CLANG=y" in config, "Propeller configuration missing")
    return release


def preview_command(files):
    # Local RPMs have checked hashes and isolated EFI/module signatures.
    # Do not disable GPG checks for repositories, enable erasing, or prune kernels.
    return ["sudo", "dnf", "--assumeno", "--setopt=installonly_limit=0",
            "--setopt=install_weak_deps=False", "--setopt=localpkg_gpgcheck=False",
            "install", *map(str, files)]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--candidate", type=Path)
    group.add_argument("--bundle", type=Path)
    group.add_argument("--preflight", action="store_true", help="Read-only deployment checks before a long local build")
    ap.add_argument("--legion-source", type=Path)
    args = ap.parse_args()
    os.environ["LC_ALL"] = "C"
    os.umask(0o077)
    evr, akmod, kmod = preflight()
    if args.preflight:
        print("PASS: Fedora deployment preflight, current NVIDIA Open, MOKs, fallback and boot space")
        print("Current kernel:", platform.release(), "NVIDIA:", evr, "akmod:", akmod, kmod)
        print("Default boot:", run("grubby", "--default-kernel", capture=True).strip())
        print("Free /boot MiB:", shutil.disk_usage("/boot").free // 1024**2)
        print("Read-only preflight; exact target RPM and module verification remains required.")
        return
    STATE.mkdir(mode=0o700, exist_ok=True)
    st = STATE.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o077,
            "Unsafe root-owned workspace")
    with (STATE / "full-bundle.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initial = origin_identity()
        if args.candidate:
            source = args.candidate.resolve(strict=True)
            release = candidate_identity(source)
            expected = sign.expected_release(json.loads(LOCK.read_text()))
            require(u.KVER_RE.fullmatch(release).group(1) == u.KVER_RE.fullmatch(expected).group(1),
                    "Wrong R5 release")
            u.verify_version_progression(u.infer_base_from_kver(release), release, platform.release())
            bundle = u.make_bundle(source, evr, kmod, {"checksum": initial},
                                   legion_source=args.legion_source, akmod=akmod, origin_check=origin_identity)
        else:
            bundle = args.bundle.resolve(strict=True)
        info, files, _ = u.load_bundle(bundle)
        require(info["origin"] == initial == origin_identity() and info["driver"] == evr
                and info.get("nvidia_akmod") == akmod and info["kmod"] == kmod and info["legion"],
                "Bundle belongs to a different boot, driver or platform state")
        expected = sign.expected_release(json.loads(LOCK.read_text()))
        require(u.KVER_RE.fullmatch(info["kernel"]).group(1) == u.KVER_RE.fullmatch(expected).group(1),
                "Bundle revision differs from checkout")
        u.verify_version_progression(info["kernel_base"], info["kernel"], platform.release())
        print("Verified full signed bundle:", bundle)
        print("Target kernel:", info["kernel"])
        print("Preserve default boot:", run("grubby", "--default-kernel", capture=True).strip())
        print("Preview only; review transaction and keep stock/R4.1 boot entries:")
        print(shlex.join(preview_command(files)))
        print("After reviewed installation, run before reboot:")
        print(shlex.join(["sudo", "python3", str(TOOLS / "fedora-boot.py"),
                          "--kernel", info["kernel"], "--directsync", "--repair"]))
        print("No RPM installed; no default boot entry changed; no reboot performed.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, KeyError, subprocess.CalledProcessError) as exc:
        raise SystemExit("Fedora full bundle stopped: " + str(exc))
