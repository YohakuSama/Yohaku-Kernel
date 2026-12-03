#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a signed local Yohaku kernel bundle; optionally stage one Atomic transaction."""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
STATE = Path("/var/lib/yohaku-update")
PARTS = ("kernel-yohaku", "kernel-yohaku-core", "kernel-yohaku-modules",
         "kernel-yohaku-devel", "kernel-yohaku-devel-matched")
KEYS = {
    "efi.key": Path("/var/lib/yohaku-signing/efi.key"),
    "efi.crt": Path("/var/lib/yohaku-signing/efi.crt"),
    "efi.der": Path("/var/lib/yohaku-signing/efi.der"),
    "private_key.priv": Path("/etc/pki/akmods/private/private_key.priv"),
    "public_key.der": Path("/etc/pki/akmods/certs/public_key.der"),
}
DRIVER = "xorg-x11-drv-nvidia"
CUDA = DRIVER + "-cuda"
STOCK = {"kernel", "kernel-core", "kernel-modules", "kernel-modules-core", "kernel-modules-extra"}

def run(*args, capture=False):
    args = [str(a) for a in args]
    return subprocess.run(args, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout

def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)

def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()

def manifest(path):
    """CI manifests contain absolute build-root names; never follow those paths."""
    result = {}
    for line in path.read_text().splitlines():
        match = re.fullmatch(r"([a-f0-9]{64}) [ *](.+)", line)
        require(match is not None, "Malformed checksum manifest")
        name = Path(match[2]).name
        require(name not in result, "Duplicate manifest basename")
        result[name] = match[1]
    return result

def rpm_info(path):
    line = run("rpm", "-qp", "--qf", "%{NAME}\t%{EPOCHNUM}\t%{VERSION}\t%{RELEASE}\t%{ARCH}",
               path, capture=True)
    name, epoch, version, release, arch = line.split("\t")
    require(arch == "x86_64", "Wrong package architecture")
    evr = (epoch + ":" if epoch != "0" else "") + version + "-" + release
    return name, evr, version + "-" + release + "." + arch

def candidate(source, dest):
    sums = manifest(source / "SHA256SUMS")
    packages = {}
    for path in sorted((source / "RPMS").rglob("*.rpm")):
        require(path.is_file() and not path.is_symlink(), "Unsafe candidate RPM")
        name, _, kver = rpm_info(path)
        require(name in PARTS and name not in packages, "Unexpected or duplicate kernel RPM")
        dst = dest / path.name
        shutil.copyfile(path, dst)
        require(dst.name in sums and sha(dst) == sums[dst.name], "Candidate digest mismatch")
        require(dst.name == name + "-" + kver + ".rpm", "Unexpected filename")
        run("rpm", "-K", "--nosignature", dst)
        packages[name] = kver
    require(set(packages) == set(PARTS) and len(set(packages.values())) == 1,
            "Incomplete or mixed-version kernel bundle")
    kver = next(iter(packages.values()))
    require(re.fullmatch(r"\d+\.\d+\.\d+-\d+\.yohaku\.fc45\.x86_64", kver),
            "Only Fedora 45 GCC Yohaku packages are accepted")
    return kver

def deployment():
    ds = json.loads(run("rpm-ostree", "status", "--json", capture=True))["deployments"]
    require(ds and ds[0].get("booted") and not ds[0].get("staged"), "Pending deployment or non-default boot; resolve it first")
    return ds[0]

def installed_driver():
    return run("rpm", "-q", "--qf", "%{EPOCH}:%{VERSION}-%{RELEASE}", DRIVER, capture=True).strip()

TSC_ARGS = {"clocksource=tsc", "tsc=directsync"}

def verify_tsc_args(current, target):
    """Preserve the machine-local workaround if it was explicitly enabled."""
    if TSC_ARGS <= set(current):
        require(TSC_ARGS <= set(target), "TSC workaround missing from pending deployment")
        require(not any(arg.startswith("clocksource=") and arg != "clocksource=tsc"
                        for arg in target), "Conflicting pending clocksource")

def preflight():
    require(os.geteuid() == 0, "Run with sudo")
    require(Path("/run/ostree-booted").exists(), "Not an Atomic host")
    os_release = Path("/etc/os-release").read_text()
    require(re.search(r'^VERSION_ID="?45"?$', os_release, re.M), "Fedora 45 only")
    require(run("uname", "-m", capture=True).strip() == "x86_64", "x86_64 only")
    require(".yohaku.fc45." in run("uname", "-r", capture=True), "Upgrade from a booted Yohaku deployment only")
    require("SecureBoot enabled" in run("mokutil", "--sb-state", capture=True), "Secure Boot must remain enabled")
    require(run("getenforce", capture=True).strip() == "Enforcing", "SELinux must remain Enforcing")
    require(Path("/sys/module/module/parameters/sig_enforce").read_text().strip() == "Y", "Module signature enforcement required")
    require("[integrity]" in Path("/sys/kernel/security/lockdown").read_text(), "Integrity lockdown required")
    cmdline = Path("/proc/cmdline").read_text().split()
    if "AMD Ryzen 9 7945HX" in Path("/proc/cpuinfo").read_text():
        if not TSC_ARGS <= set(cmdline):
            print("NOTE: 7945HX TSC workaround not enabled; see UPDATE.md for the optional machine-local fix.", flush=True)
    for name in ("rd.driver.blacklist", "modprobe.blacklist"):
        require(any(x.startswith(name + "=") and "nouveau" in x.split("=", 1)[1].split(",") for x in cmdline),
                "Missing existing Nouveau blacklist")
    for arg in ("nvidia-drm.modeset=1", "nvidia-drm.fbdev=1"):
        require(arg in cmdline, "Missing existing DRM boot parameter: " + arg)
    for key in KEYS.values():
        require(key.is_file(), "Missing existing local signing material: " + str(key))
    for key in (KEYS["efi.der"], KEYS["public_key.der"]):
        require("is already enrolled" in run("mokutil", "--test-key", key, capture=True),
                "MOK certificate not enrolled: " + str(key))
    fingerprint = run("openssl", "x509", "-in", KEYS["efi.crt"], "-noout", "-sha256", "-fingerprint", capture=True)
    require(fingerprint == run("openssl", "x509", "-inform", "DER", "-in", KEYS["efi.der"],
                               "-noout", "-sha256", "-fingerprint", capture=True),
            "EFI signing certificate does not match enrolled DER certificate")
    return deployment()

def check_driver_evr(evr):
    require(re.fullmatch(r"\d+:\d+\.\d+\.\d+-\d+\.fc45", evr), "Supply a Fedora 45 driver epoch:version-release")
    return evr

def make_bundle(source, evr, kmod_evr, initial):
    work = Path(tempfile.mkdtemp(prefix="candidate-", dir=STATE))
    print("Persistent build directory:", work, flush=True)
    input_dir, output, context = work / "input", work / "bundle", work / "context"
    for p in (input_dir, output, context):
        p.mkdir(mode=0o700)
    kver = candidate(source, input_dir)
    old = run("uname", "-r", capture=True).strip()
    require(re.fullmatch(r"\d+\.\d+\.\d+-\d+\.yohaku\.fc45\.x86_64", old), "Unknown running kernel release")
    require(kver != old, "Same kernel release; use the tested deployment or bump its release")
    # rpm's native comparator; input is restricted to numeric/version characters above.
    result = run("rpm", "--eval", "%{lua:print(rpm.vercmp('" + kver + "','" + old + "'))}", capture=True)
    require(int(result.strip()) > 0, "Kernel downgrade refused")
    shutil.copyfile(input_dir / ("kernel-yohaku-devel-" + kver + ".rpm"), context / "kernel-devel.rpm")
    # Build networked dependency image BEFORE giving a container access to signing keys.
    dockerfile = """FROM registry.fedoraproject.org/fedora:45
COPY kernel-devel.rpm /tmp/kernel-devel.rpm
RUN dnf -y --refresh distro-sync && dnf -y install \
 https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-45.noarch.rpm \
 https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-45.noarch.rpm
RUN dnf -y install fedora-workstation-repositories
ARG DRIVER_EVR
ARG KMOD_EVR
RUN dnf -y --refresh --enablerepo=rpmfusion-nonfree-nvidia-driver --setopt=install_weak_deps=False install \
 /tmp/kernel-devel.rpm akmod-nvidia-open-$KMOD_EVR.x86_64 xorg-x11-drv-nvidia-$DRIVER_EVR.x86_64 \
 gcc gcc-c++ make patch binutils bc bison flex perl elfutils-libelf-devel openssl-devel \
 kmod kmodtool dwarves pciutils dnf5-plugins zstd libzstd libzstd-devel \
 sbsigntools rpmrebuild rpm-build cpio diffutils findutils python3 openssl xz gzip
RUN dnf -y distro-sync zstd libzstd libzstd-devel && dnf clean all
"""
    (context / "Containerfile").write_text(dockerfile)
    image = "localhost/yohaku-update:" + kver
    run("podman", "build", "--layers", "--build-arg", "DRIVER_EVR=" + evr,
        "--build-arg", "KMOD_EVR=" + kmod_evr, "-t", image, context)
    require(deployment()["checksum"] == initial["checksum"], "Deployment changed during build")
    isolated_tools = work / "tools"
    isolated_tools.mkdir(mode=0o700)
    for name in ("update-container.sh", "verify-module-signature.py"):
        shutil.copyfile(TOOLS / name, isolated_tools / name)
    # Bind only copies, not the original key paths; no networking and no privileged container.
    with tempfile.TemporaryDirectory(prefix="keys-", dir=work) as tmp:
        keydir = Path(tmp)
        for name in ("efi.key", "efi.crt", "private_key.priv", "public_key.der"):
            shutil.copyfile(KEYS[name], keydir / name)
            (keydir / name).chmod(0o600)
        run("podman", "run", "--rm", "--network=none", "--cpus=16",
            "-e", "KVER=" + kver, "-e", "DRIVER_EVR=" + evr, "-e", "KMOD_EVR=" + kmod_evr,
            "-v", str(input_dir) + ":/input:ro,Z", "-v", str(output) + ":/output:Z",
            "-v", str(keydir) + ":/keys:ro,Z", "-v", str(isolated_tools) + ":/tools:ro,Z",
            image, "bash", "/tools/update-container.sh")
    sums = manifest(output / "SHA256SUMS")
    files = list(output.glob("*.rpm"))
    require(len(files) == 6 and set(sums) == {p.name for p in files}, "Incomplete local bundle")
    require(all(sha(p) == sums[p.name] for p in files), "Local bundle digest mismatch")
    info = {"kernel": kver, "driver": evr, "kmod": kmod_evr, "origin": initial["checksum"], "sha256": sums}
    (output / "VERIFIED.json").write_text(json.dumps(info, indent=2) + "\n")
    print("Verified bundle:", output, flush=True)
    return output

def load_bundle(path):
    require(path.is_dir() and path.resolve().is_relative_to(STATE.resolve()), "Use a bundle created in " + str(STATE))
    require(path.stat().st_uid == 0 and path.stat().st_mode & 0o022 == 0, "Bundle must be root-owned and protected")
    info = json.loads((path / "VERIFIED.json").read_text())
    evr = check_driver_evr(info["driver"])
    kmod_evr = check_driver_evr(info["kmod"])
    require(evr.rsplit("-", 1)[0] == kmod_evr.rsplit("-", 1)[0], "NVIDIA driver and Open module versions differ")
    kver = info["kernel"]
    require(re.fullmatch(r"\d+\.\d+\.\d+-\d+\.yohaku\.fc45\.x86_64", kver), "Invalid bundle kernel")
    files = sorted(path.glob("*.rpm"))
    expected = set(PARTS) | {"kmod-nvidia-open-" + kver}
    require(len(files) == 6 and set(info["sha256"]) == {p.name for p in files}, "Incomplete bundle")
    found = set()
    nevras = set()
    for p in files:
        require(p.is_file() and not p.is_symlink() and sha(p) == info["sha256"][p.name], "Bundle integrity failure")
        name, rpm_evr, rpm_kver = rpm_info(p)
        require(name not in found and name in expected, "Unexpected bundle package")
        found.add(name)
        if name in PARTS:
            require(rpm_kver == kver, "Mixed kernel versions")
        else:
            require(rpm_evr == kmod_evr, "Mixed NVIDIA versions")
        nevras.add(name + "-" + rpm_evr + ".x86_64")
    require(found == expected, "Missing package")
    return info, files, nevras

def plan_requests(initial, evr, current_driver):
    local = initial.get("requested-local-packages", [])
    old = []
    for name in PARTS:
        matches = [p for p in local if re.fullmatch(re.escape(name) + r"-\d+\.\d+\.\d+-\d+\.yohaku\.fc45\.x86_64", p)]
        require(len(matches) == 1, "Cannot uniquely identify old local package: " + name)
        old.extend(matches)
    matches = [p for p in local if p.startswith("kmod-nvidia-open-")]
    require(len(matches) == 1, "Cannot uniquely identify old Open kmod")
    old.extend(matches)
    new_drivers = []
    if evr != current_driver:
        requests = initial.get("requested-packages", [])
        for name in (DRIVER, CUDA):
            matches = [p for p in requests if p == name or re.fullmatch(re.escape(name) + r"-\d+:\d+\.\d+\.\d+-\d+\.fc45(?:\.x86_64)?", p)]
            require(len(matches) == 1, "Cannot uniquely identify old driver request: " + name)
            old.extend(matches)
            new_drivers.append(name + "-" + evr + ".x86_64")
    return old, new_drivers

def stage(bundle, initial):
    info, files, expected = load_bundle(bundle)
    require(deployment()["checksum"] == initial["checksum"] == info["origin"], "Booted deployment changed")
    old, drivers = plan_requests(initial, info["driver"], installed_driver())
    require(info["kernel"] != run("uname", "-r", capture=True).strip(), "Already running this kernel")
    run("ostree", "admin", "pin", "0")
    args = ["rpm-ostree", "uninstall", *old]
    for p in [*files, *drivers]:
        args += ["--install", p]
    print("Staging one transaction; no reboot will be performed.", flush=True)
    run(*args)
    try:
        pending = json.loads(run("rpm-ostree", "status", "--json", capture=True))["deployments"][0]
        require(not pending.get("booted") and pending["checksum"] != initial["checksum"], "No new pending deployment")
        current_args = Path("/proc/cmdline").read_text().split()
        if TSC_ARGS <= set(current_args):
            pending_args = run("rpm-ostree", "kargs", capture=True).split()
            verify_tsc_args(current_args, pending_args)
        listing = run("rpm-ostree", "db", "list", pending["checksum"], capture=True)
        installed = {line.strip() for line in listing.splitlines()}
        require(expected <= installed, "Pending package list does not match verified bundle")
        for name in (DRIVER, CUDA):
            require(name + "-" + info["driver"] + ".x86_64" in installed, "Wrong NVIDIA userspace version")
        for p in installed:
            require(not p.startswith("akmod-nvidia-"), "Unexpected akmod in new deployment")
            if p.startswith("kmod-nvidia-"):
                require(p in expected, "Unexpected NVIDIA kernel module")
            require(not any(re.match(re.escape(n) + r"-\d", p) for n in STOCK), "Unexpected stock kernel")
    except Exception:
        print("Pending verification failed; discarding pending deployment.", flush=True)
        run("rpm-ostree", "cleanup", "-p")
        raise
    print("PASS: verified pending Yohaku deployment. Reboot manually when ready.")
    run("rpm-ostree", "status")

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    group = ap.add_mutually_exclusive_group(required=True)
    group.add_argument("--candidate", type=Path, help="Trusted CI/local build out directory")
    group.add_argument("--bundle", type=Path, help="Previously prepared root-owned bundle")
    ap.add_argument("--driver", help="Exact RPM epoch:version-release; default currently installed driver")
    ap.add_argument("--kmod", help="Exact Open akmod EVR; default same as --driver")
    ap.add_argument("--stage", action="store_true", help="Explicitly create a pending deployment")
    args = ap.parse_args()
    require(args.bundle is None or (args.stage and args.driver is None and args.kmod is None), "Use --bundle with --stage only")
    os.environ["LC_ALL"] = "C"
    require(os.geteuid() == 0, "Run with sudo")
    STATE.mkdir(mode=0o700, exist_ok=True)
    require(STATE.stat().st_uid == 0 and STATE.stat().st_mode & 0o077 == 0, "Protect state directory (root, 0700)")
    import fcntl
    with (STATE / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initial = preflight()
        if args.candidate:
            evr = check_driver_evr(args.driver or installed_driver())
            kmod_evr = check_driver_evr(args.kmod or evr)
            require(evr.rsplit("-", 1)[0] == kmod_evr.rsplit("-", 1)[0], "NVIDIA driver and Open module versions differ")
            bundle = make_bundle(args.candidate.resolve(), evr, kmod_evr, initial)
        else:
            bundle = args.bundle.resolve()
        if args.stage:
            stage(bundle, initial)
        else:
            print("No host deployment changed. Stage separately with sudo yohaku-update --bundle", bundle, "--stage")

if __name__ == "__main__":
    main()
