#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Check or explicitly repair one installed Fedora 45 Yohaku/stock boot image.

Never installs packages, enrolls keys, changes the default, or reboots.
--repair changes only the named kernel's initramfs and boot arguments.
"""
import argparse
import importlib.util
import os
from pathlib import Path
import platform
import re
import shlex
import subprocess
import sys
import tempfile

# A sudo invocation must never create root-owned caches in the build checkout.
sys.dont_write_bytecode = True

TOOLS = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("fedora_preflight", TOOLS / "fedora-preflight.py")
preflight = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(preflight)
KVER = re.compile(r"\d+\.\d+\.\d+-(?:\d+(?:\.[1-9]\d*)?\.yohaku(?:\.pgo|\.lto(?:\.afdo(?:\.train|\.pgo[0-9a-f]{16})|\.prop\.train\.pgo[0-9a-f]{16}|\.propeller\.pgo[0-9a-f]{16})?)?|\d+)\.fc45\.x86_64")
CERT = Path("/etc/pki/akmods/certs/public_key.der")
EFI = Path("/var/lib/yohaku-signing")
NVIDIA = ("nvidia", "nvidia_modeset", "nvidia_uvm", "nvidia_drm", "nvidia_peermem")
BLACKLISTS = ("rd.driver.blacklist", "modprobe.blacklist", "module_blacklist")


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def run(*args):
    return subprocess.check_output([str(a) for a in args], text=True,
                                   env={**os.environ, "LC_ALL": "C"}).strip()


def package_names(kver):
    require(len(kver) <= 64 and KVER.fullmatch(kver) is not None, "Unsupported kernel release")
    if ".yohaku." in kver:
        if ".lto.prop.train." in kver:
            base = "kernel-yohaku-propeller-train-lto"
        elif ".lto.propeller." in kver or ".yohaku.pgo." in kver:
            base = "kernel-yohaku-propeller-lto"
        elif ".lto.afdo.train." in kver:
            base = "kernel-yohaku-afdo-train-lto"
        elif ".lto.afdo." in kver:
            base = "kernel-yohaku-afdo-lto"
        elif ".yohaku.lto." in kver:
            base = "kernel-yohaku-lto"
        else:
            base = "kernel-yohaku"
        return tuple(base + suffix for suffix in ("", "-core", "-modules", "-devel", "-devel-matched"))
    return ("kernel", "kernel-core", "kernel-modules-core",
            "kernel-modules", "kernel-modules-extra")


def image_modules(listing, kver):
    names = set()
    for line in listing.splitlines():
        match = re.search(r"/([^/\s]+)\.ko(?:\.(?:xz|zst|gz))?$", line)
        if not match:
            continue
        name = match.group(1).replace("-", "_")
        require(name != "nouveau", "Nouveau present in initramfs")
        if "lib/modules/" + kver + "/" in line:
            names.add(name)
    require(set(NVIDIA[:4]) <= names, "NVIDIA Open initramfs modules missing")
    return names


def required_args(args, directsync=False):
    values = {}
    for token in args:
        key, sep, value = token.partition("=")
        if key not in (*BLACKLISTS, "nvidia-drm.modeset", "nvidia-drm.fbdev", "tsc"):
            continue
        require(sep and key not in values, "Ambiguous boot argument: " + key)
        values[key] = value
    wanted = {}
    for key in BLACKLISTS:
        parts = [x for x in values.get(key, "").split(",") if x]
        if "nouveau" not in parts:
            parts.append("nouveau")
        wanted[key] = ",".join(parts)
    wanted.update({"nvidia-drm.modeset": "1", "nvidia-drm.fbdev": "1"})
    if directsync:
        require(values.get("tsc", "directsync") == "directsync",
                "Conflicting TSC argument; review manually")
        wanted["tsc"] = "directsync"
    return [key + "=" + val for key, val in wanted.items()
            if values.get(key) != val]


def args_for(image, initramfs):
    info = run("grubby", "--info=" + str(image))
    initrd = [line.partition("=")[2] for line in info.splitlines()
              if line.startswith("initrd=")]
    require(len(initrd) == 1 and str(initramfs) in initrd[0].strip('"').split(),
            "Target boot entry does not reference expected initramfs")
    lines = [line.partition("=")[2] for line in info.splitlines()
             if line.startswith("args=")]
    require(len(lines) == 1, "Missing or ambiguous target boot arguments")
    return shlex.split(lines[0].strip('"'))


def enrolled(cert):
    require(cert.is_file() and preflight.mok_status(str(cert)) == "enrolled",
            "MOK enrollment not verified: " + str(cert))


def validate_image(path, kver):
    require(path.is_file() and path.stat().st_size > 0, "Missing or empty initramfs")
    image_modules(run("lsinitrd", path), kver)
    modules = {line.strip() for line in run("lsinitrd", "-m", path).splitlines()}
    require({"crypt", "btrfs"} <= modules, "LUKS/Btrfs dracut modules missing")


def verify_installed(kver, image):
    for name in package_names(kver):
        run("rpm", "-q", name + "-" + kver)
    require(image.is_file() and image.stat().st_size > 0, "Missing kernel image")
    require(preflight.zstd_roundtrip(), "Host zstd roundtrip failed; repair packages first")
    enrolled(CERT)
    if ".yohaku." in kver:
        enrolled(EFI / "efi.der")
        pem = run("openssl", "x509", "-in", EFI / "efi.crt", "-noout", "-sha256", "-fingerprint")
        der = run("openssl", "x509", "-inform", "DER", "-in", EFI / "efi.der",
                  "-noout", "-sha256", "-fingerprint")
        require(pem == der, "EFI certificate mismatch")
        run("sbverify", "--cert", EFI / "efi.crt", image)
        config = Path("/boot/config-" + kver).read_text().splitlines()
        for key in ("MODULE_SIG_FORCE", "LOCK_DOWN_KERNEL_FORCE_INTEGRITY", "SECURITY_SELINUX"):
            require("CONFIG_" + key + "=y" in config, "Missing security config: " + key)
    versions = set(run("rpm", "-q", "--qf", "%{VERSION}\n",
                       "xorg-x11-drv-nvidia").splitlines())
    require(len(versions) == 1, "Ambiguous NVIDIA userspace version")
    require(run("modinfo", "-k", kver, "-F", "license", "nvidia") == "Dual MIT/GPL",
            "NVIDIA Open kernel module required")
    external = (*NVIDIA, "legion_laptop") if (".yohaku.lto." in kver or ".yohaku.pgo." in kver) else NVIDIA
    for module in ("mt7921e", "snd_hda_intel", "amdgpu", *external):
        filename = Path(run("modinfo", "-k", kver, "-F", "filename", module)).resolve()
        require(filename.is_file() and filename.is_relative_to(Path("/lib/modules", kver).resolve()),
                "Invalid target module: " + module)
        if module in NVIDIA:
            require(run("modinfo", "-k", kver, "-F", "version", module) in versions,
                    "NVIDIA kernel/userspace version mismatch: " + module)
            vermagic = run("modinfo", "-k", kver, "-F", "vermagic", module).split()
            require(vermagic and vermagic[0] == kver, "Wrong module vermagic: " + module)
            print(run(sys.executable, TOOLS / "verify-module-signature.py", filename, CERT))
        elif module == "legion_laptop":
            require(run("modinfo", "-k", kver, "-F", "vermagic", module).split()[0] == kver, "Wrong Legion vermagic")
            print(run(sys.executable, TOOLS / "verify-module-signature.py", filename, CERT))


def repair_image(initramfs, kver):
    with tempfile.TemporaryDirectory(prefix=".yohaku-initramfs-", dir="/boot") as tmp:
        new = Path(tmp) / "initramfs.img"
        run("dracut", "--force", "--kver", kver, "--add", "crypt btrfs",
            "--omit-drivers", "nouveau", "--add-drivers", " ".join(NVIDIA[:4]), new)
        validate_image(new, kver)
        backup = Path(tmp) / "previous.img"
        require(not initramfs.is_symlink(), "Unexpected initramfs symlink")
        if initramfs.exists():
            os.link(initramfs, backup)
        os.replace(new, initramfs)
        try:
            run("restorecon", initramfs)
            validate_image(initramfs, kver)
        except Exception:
            if backup.exists():
                os.replace(backup, initramfs)
            else:
                initramfs.unlink()
            raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--kernel", required=True)
    parser.add_argument("--repair", action="store_true")
    parser.add_argument("--directsync", action="store_true",
                        help="require the already-tested 7945HX Yohaku TSC argument")
    opts = parser.parse_args()
    kver = opts.kernel
    package_names(kver)
    require(os.geteuid() == 0, "Run with sudo from a reviewed checkout")
    osrel = platform.freedesktop_os_release()
    require(osrel.get("ID") == "fedora" and osrel.get("VERSION_ID") == "45"
            and platform.machine() == "x86_64" and not Path("/run/ostree-booted").exists(),
            "Conventional Fedora 45 x86_64 only")
    require("SecureBoot enabled" in run("mokutil", "--sb-state"), "Secure Boot required")
    require(run("getenforce") == "Enforcing", "SELinux Enforcing required")
    require(run("findmnt", "-n", "-o", "FSTYPE", "/") == "btrfs", "LUKS/Btrfs profile only")
    if opts.directsync:
        require(".yohaku." in kver
                and "AMD Ryzen 9 7945HX" in Path("/proc/cpuinfo").read_text()
                and "lenovo" in Path("/sys/class/dmi/id/sys_vendor").read_text().lower(),
                "directsync limited to the tested Lenovo 7945HX Yohaku profile")
    image = Path("/boot/vmlinuz-" + kver)
    initramfs = Path("/boot/initramfs-" + kver + ".img")
    default = run("grubby", "--default-kernel")
    args = args_for(image, initramfs)
    require(any(x.startswith("rd.luks.uuid=") for x in args), "LUKS boot argument not verified")
    changes = required_args(args, opts.directsync)
    verify_installed(kver, image)
    if opts.repair:
        repair_image(initramfs, kver)
        if changes:
            run("grubby", "--update-kernel=" + str(image), "--args=" + " ".join(changes))
    validate_image(initramfs, kver)
    require(not required_args(args_for(image, initramfs), opts.directsync),
            "Target boot arguments incomplete; do not boot")
    require(run("grubby", "--default-kernel") == default, "Default boot entry changed")
    print("PASS: target boot image layout, installed module signatures and boot arguments:", kver)
    print("No packages installed and no reboot performed; actual boot still requires validation.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit("FAIL: " + str(exc))
