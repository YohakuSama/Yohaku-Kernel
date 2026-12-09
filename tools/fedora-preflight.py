#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only host inventory for planning a first non-Atomic Fedora installation."""
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

MIN_BOOT_MIB = 512
CERTS = {
    "efi": "/var/lib/yohaku-signing/efi.der",
    "akmods": "/etc/pki/akmods/certs/public_key.der",
}


def probe(*args):
    try:
        p = subprocess.run(args, text=True, stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, timeout=20, check=False)
        return p.stdout.strip() if p.returncode == 0 else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def stock_versions(output):
    return sorted(set(output.splitlines())) if output else []


def rollback_candidates(versions, grubby_info, boot=Path("/boot")):
    entries = set()
    for line in (grubby_info or "").splitlines():
        if line.startswith("kernel="):
            entries.add(line.partition("=")[2].strip().strip('"'))
    return [
        {"version": version,
         "image_present": (boot / ("vmlinuz-" + version)).is_file(),
         "initramfs_present": (boot / ("initramfs-" + version + ".img")).is_file(),
         "grubby_entry": ("/boot/vmlinuz-" + version) in entries}
        for version in versions
    ]


def free_mib(path):
    try:
        return shutil.disk_usage(path).free // (1024 * 1024)
    except OSError:
        return None


def read_text(path):
    try:
        return Path(path).read_text().strip()
    except OSError:
        return None


def mok_status(path):
    if not os.access(path, os.R_OK):
        return "certificate absent or unreadable"
    try:
        p = subprocess.run(["mokutil", "--test-key", path], text=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                           env={**os.environ, "LC_ALL": "C"},
                           timeout=20, check=False)
    except (OSError, subprocess.TimeoutExpired):
        return "not verified"
    return ("enrolled" if p.returncode in (0, 1)
            and "is already enrolled" in p.stdout.lower() else "not verified")


def zstd_roundtrip():
    data = b"Yohaku host compression preflight\n" * 16
    try:
        packed = subprocess.run(["zstd", "-q", "-c"], input=data,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                timeout=20, check=True).stdout
        unpacked = subprocess.run(["zstd", "-q", "-d", "-c"], input=packed,
                                  stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                  timeout=20, check=True).stdout
        return unpacked == data
    except (OSError, subprocess.SubprocessError):
        return False


def stock_package_status(version):
    return {name: probe("rpm", "-q", name + "-" + version) is not None
            for name in ("kernel", "kernel-core", "kernel-modules-core",
                         "kernel-modules", "kernel-modules-extra")}


def main():
    try:
        os_release = platform.freedesktop_os_release()
    except OSError:
        os_release = {}
    atomic = Path("/run/ostree-booted").exists()
    arch = platform.machine()
    running = platform.release()
    versions = stock_versions(probe("rpm", "-q", "--qf",
                                   "%{VERSION}-%{RELEASE}.%{ARCH}\n", "kernel-core"))
    candidates = rollback_candidates(versions, probe("grubby", "--info=ALL"))
    for candidate in candidates:
        candidate["packages"] = stock_package_status(candidate["version"])
    compression_ok = zstd_roundtrip()
    default_kernel = probe("grubby", "--default-kernel")
    boot_free = free_mib("/boot")
    secure_boot = probe("mokutil", "--sb-state")
    selinux = probe("getenforce")
    uefi = Path("/sys/firmware/efi").is_dir()
    cpuinfo = read_text("/proc/cpuinfo") or ""
    cpu = next((line.partition(":")[2].strip() for line in cpuinfo.splitlines()
                if line.startswith("model name") and ":" in line), None)
    gpu = probe("lspci", "-nn")
    drivers = {}
    for name in ("akmod-nvidia-open", "akmod-nvidia", "xorg-x11-drv-nvidia",
                 "crun", "runc", "bluez"):
        drivers[name] = probe("rpm", "-q", name)
    certs = {name: mok_status(path) for name, path in CERTS.items()}
    blockers = []
    if atomic or os_release.get("ID") != "fedora":
        blockers.append("Not a conventional Fedora host")
    if os_release.get("VERSION_ID") != "45" or arch != "x86_64":
        blockers.append("Current candidate is limited to Fedora 45 x86_64")
    if not shutil.which("dnf"):
        blockers.append("DNF not found")
    if running not in versions:
        blockers.append("Running kernel not identified as stock Fedora kernel-core")
    if not uefi or not secure_boot or "SecureBoot enabled" not in secure_boot:
        blockers.append("UEFI Secure Boot enabled not verified")
    if selinux != "Enforcing":
        blockers.append("SELinux Enforcing not verified")
    if boot_free is None or boot_free < MIN_BOOT_MIB:
        blockers.append("Less than 512 MiB free in /boot, or space unknown")
    if not compression_ok:
        blockers.append("Host zstd compression/decompression failed")
    if not any(x["version"] == running and x["image_present"] and
               x["initramfs_present"] and x["grubby_entry"] and
               all(x["packages"].values()) for x in candidates):
        blockers.append("Running stock kernel packages, image, initramfs and boot entry not all verified")
    if default_kernel != "/boot/vmlinuz-" + running:
        blockers.append("Running stock kernel not verified as the default boot entry")
    if any(state != "enrolled" for state in certs.values()):
        blockers.append("Existing local EFI and akmods MOK enrollment not verified")
    report = {
        "status": "inventory_only_never_authorizes_install",
        "os": {key: os_release.get(key) for key in ("ID", "VERSION_ID", "VARIANT_ID")},
        "atomic": atomic,
        "architecture": arch,
        "cpu": cpu,
        "gpu": [line for line in (gpu or "").splitlines()
                if any(label in line for label in ("VGA compatible controller",
                                                   "3D controller", "Display controller"))],
        "running_kernel": running,
        "stock_kernel_candidates": candidates,
        "stock_default_matches_running": default_kernel == "/boot/vmlinuz-" + running,
        "boot_free_mib": boot_free,
        "zstd_roundtrip": compression_ok,
        "efi_free_mib": free_mib("/boot/efi") if os.path.ismount("/boot/efi") else None,
        "uefi": uefi,
        "secure_boot": secure_boot,
        "selinux": selinux,
        "mok": certs,
        "packages": drivers,
        "loaded_nvidia_version": read_text("/sys/module/nvidia/version"),
        "preliminary_blockers": blockers,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
