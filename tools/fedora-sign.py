#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare an EFI-signed Yohaku bundle without external modules or installation."""
import argparse
import importlib.util
import json
import os
import platform
import re
import shutil
import stat
import tempfile
from pathlib import Path

import sys

# A sudo invocation must never create root-owned caches in the build checkout.
sys.dont_write_bytecode = True

from sign_payloads import read_payload

TOOLS = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("atomic_updater", TOOLS / "yohaku-update.py")
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)
run, require = updater.run, updater.require
STATE = Path("/var/lib/yohaku-fedora")
KEYS = Path("/var/lib/yohaku-signing")
BASE = "registry.fedoraproject.org/fedora:45"


def expected_release(lock):
    version, revision = lock["kernel"]["version"], lock["rpm_release"]
    require(isinstance(version, str) and re.fullmatch(r"\d+\.\d+\.\d+", version)
            and ((type(revision) is int and revision > 0)
                 or (type(revision) is str and re.fullmatch(r"[1-9][0-9]*\.[1-9][0-9]*", revision))),
            "Invalid source lock")
    return f"{version}-{revision}.yohaku.fc45.x86_64"


def check_root_file(path, private=False):
    st = path.lstat()
    require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1,
            "Expected a root-owned regular signing file: " + str(path))
    require(not st.st_mode & (0o077 if private else 0o022),
            "Unsafe permissions on signing file: " + str(path))


def preflight():
    require(os.geteuid() == 0, "Run from a reviewed checkout with sudo")
    release = platform.freedesktop_os_release()
    require(release.get("ID") == "fedora" and release.get("VERSION_ID") == "45"
            and platform.machine() == "x86_64" and not Path("/run/ostree-booted").exists(),
            "Conventional Fedora 45 x86_64 only")
    require("SecureBoot enabled" in run("mokutil", "--sb-state", capture=True),
            "Secure Boot must remain enabled")
    require(run("getenforce", capture=True).strip() == "Enforcing",
            "SELinux must remain Enforcing")
    for name in ("efi.key", "efi.crt", "efi.der"):
        check_root_file(KEYS / name, private=name == "efi.key")
    updater.verify_mok_enrolled(KEYS / "efi.der")
    pem = run("openssl", "x509", "-in", KEYS / "efi.crt", "-noout",
              "-sha256", "-fingerprint", capture=True)
    der = run("openssl", "x509", "-inform", "DER", "-in", KEYS / "efi.der",
              "-noout", "-sha256", "-fingerprint", capture=True)
    require(pem == der, "EFI certificate mismatch")


def image(work, name, packages):
    context = work / name
    context.mkdir(mode=0o700)
    (context / "Containerfile").write_text(
        f"FROM {BASE}\nRUN dnf -y --refresh install {packages} && dnf clean all\n")
    iid = context / "image-id"
    run("podman", "build", "--layers", "--iidfile", iid,
        "-t", f"localhost/yohaku-fedora-{name}:fc45", context)
    image_id = iid.read_text().strip()
    require(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", image_id),
            "Invalid container image ID")
    return image_id


def mount(path, target, readonly=True):
    return ["-v", f"{path}:{target}:" + ("ro,Z" if readonly else "Z")]


def verify_bundle(inputs, output, kver):
    base = updater.infer_base_from_kver(kver)
    names = {name + "-" + kver + ".rpm" for name in updater.kernel_parts(base)}
    core = base + "-core-" + kver + ".rpm"
    require({p.name for p in output.iterdir()} == names | {"SHA256SUMS"},
            "Unexpected bundle files")
    sums = updater.manifest(output / "SHA256SUMS")
    require(set(sums) == names, "Unexpected bundle manifest")
    for name in sorted(names):
        p = output / name
        require(p.is_file() and not p.is_symlink(), "Unsafe output RPM")
        require(updater.sha(p) == sums[name], "Output digest mismatch")
        require(updater.rpm_info(p) == updater.rpm_info(inputs / name),
                "Package identity changed")
        if name != core:
            require(updater.sha(p) == updater.sha(inputs / name),
                    "Non-core package changed: " + name)
        run("rpm", "-K", "--nosignature", p)
    require(updater.sha(output / core) != updater.sha(inputs / core),
            "Core RPM did not change")


def make_bundle(source):
    lock_path = TOOLS.parent / "sources.lock.json"
    require((source / "sources.lock.json").read_bytes() == lock_path.read_bytes(),
            "Candidate source lock differs from checkout")
    expected = expected_release(json.loads(lock_path.read_text()))
    STATE.mkdir(mode=0o700, exist_ok=True)
    st = STATE.lstat()
    require(stat.S_ISDIR(st.st_mode) and st.st_uid == 0 and not st.st_mode & 0o077,
            "Unsafe signing workspace")
    work = Path(tempfile.mkdtemp(prefix="candidate-", dir=STATE))
    print("Local signing workspace:", work, flush=True)
    inputs, prepared, unsigned, signed, certs, output, tools = (
        work / n for n in ("input", "prepared", "unsigned", "signed",
                           "certs", "bundle", "tools"))
    for path in (inputs, prepared, unsigned, signed, certs, output, tools):
        path.mkdir(mode=0o700)
    base, kver = updater.candidate(source, inputs)
    require(updater.KVER_RE.fullmatch(kver).group(1) == updater.KVER_RE.fullmatch(expected).group(1),
            "Expected current source-lock revision")
    shutil.copyfile(TOOLS / "update-container.sh", tools / "update-container.sh")
    shutil.copyfile(KEYS / "efi.crt", certs / "efi.crt")
    packer = image(work, "packer",
                   "rpmrebuild rpm-build cpio diffutils findutils sbsigntools gawk coreutils")
    signer = image(work, "signer", "sbsigntools")
    common = ["podman", "run", "--rm", "--network=none",
              "--security-opt=no-new-privileges", "-e", "KERNEL_ONLY=1",
              "-e", f"KVER={kver}", "-e", f"KERNEL_BASE={base}",
              "-e", "LEGION_ENABLED=0",
              *mount(inputs, "/input"), *mount(tools, "/tools")]
    run(*common, *mount(prepared, "/prepared", False),
        packer, "bash", "/tools/update-container.sh", "prepare")
    raw = prepared / "unsigned"
    require({p.name for p in raw.iterdir()} == {"vmlinuz"},
            "Unexpected signing inputs")
    (unsigned / "vmlinuz").write_bytes(read_payload(raw / "vmlinuz"))
    with tempfile.TemporaryDirectory(prefix="yohaku-efi-", dir="/run") as tmp:
        keydir = Path(tmp)
        for name in ("efi.key", "efi.crt"):
            shutil.copyfile(KEYS / name, keydir / name)
            (keydir / name).chmod(0o600)
        run("podman", "run", "--rm", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,mode=1777",
            *mount(unsigned, "/unsigned"), *mount(signed, "/signed", False),
            *mount(keydir, "/keys"), signer,
            "sh", "-ec",
            "sbsign --key /keys/efi.key --cert /keys/efi.crt "
            "--output /signed/vmlinuz /unsigned/vmlinuz; "
            "sbverify --cert /keys/efi.crt /signed/vmlinuz")
    require({p.name for p in signed.iterdir()} == {"vmlinuz"},
            "Unexpected signed outputs")
    run(*common, *mount(prepared, "/prepared"), *mount(signed, "/signed"),
        *mount(certs, "/certs"), *mount(output, "/output", False),
        packer, "bash", "/tools/update-container.sh", "package")
    verify_bundle(inputs, output, kver)
    for path in (inputs, prepared, unsigned, signed, certs, tools):
        shutil.rmtree(path)
    (work / "VERIFIED.json").write_text(json.dumps({
        "kernel_release": kver,
        "mode": "kernel-only",
        "manifest_sha256": updater.sha(output / "SHA256SUMS"),
        "packer_image": packer,
        "signer_image": signer,
    }, indent=2) + "\n")
    print("PASS: EFI-signed kernel-only bundle:", output, flush=True)
    print("Not installed. No boot entry or host driver was changed.", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--candidate", type=Path, required=True)
    args = parser.parse_args()
    os.umask(0o077)
    preflight()
    make_bundle(args.candidate.resolve(strict=True))


if __name__ == "__main__":
    main()
