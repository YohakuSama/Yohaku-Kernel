#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a signed local Yohaku kernel bundle (NVIDIA Open + LenovoLegionLinux); optionally stage one Atomic transaction."""
import argparse
import hashlib
import json
import os
import pwd
import re
import shutil
import subprocess
import tempfile
from pathlib import Path
from sign_payloads import copy_unsigned_payloads, payload_names
from nvidia_repo import check_available, configure_testing

TOOLS = Path(__file__).resolve().parent
LOCK_PATH = (
    TOOLS / "sources.lock.json"
    if (TOOLS / "sources.lock.json").is_file()
    else TOOLS.parent / "sources.lock.json"
)
STATE = Path("/var/lib/yohaku-update")
KEY_RUNTIME = Path("/run")
KERNEL_BASES = (
    "kernel-yohaku",
    "kernel-yohaku-lto",
    "kernel-yohaku-afdo-train-lto",
    "kernel-yohaku-afdo-lto",
    "kernel-yohaku-propeller-train-lto",
    "kernel-yohaku-propeller-lto",
)
KVER_RE = re.compile(
    r"^(\d+\.\d+\.\d+-\d+(?:\.[1-9]\d*)?)\.yohaku"
    r"(?:\.pgo|\.lto(?:\.afdo(?:\.train|\.pgo[0-9a-f]{16})|\.prop\.train\.pgo[0-9a-f]{16}|\.propeller\.pgo[0-9a-f]{16})?)?"
    r"\.fc45\.x86_64$"
)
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
TSC_ARGS = {"clocksource=tsc", "tsc=directsync"}


def kernel_parts(base="kernel-yohaku"):
    require(base in KERNEL_BASES, "Unsupported Yohaku package family: " + str(base))
    return (base, base + "-core", base + "-modules", base + "-devel", base + "-devel-matched")


def infer_base_from_kver(kver):
    require(len(kver) <= 64 and KVER_RE.fullmatch(kver) is not None, "Invalid Fedora 45 Yohaku kernel release: " + str(kver))
    if ".yohaku.lto.prop.train." in kver:
        return "kernel-yohaku-propeller-train-lto"
    if ".yohaku.lto.propeller." in kver or kver.endswith(".yohaku.pgo.fc45.x86_64"):
        return "kernel-yohaku-propeller-lto"
    if ".yohaku.lto.afdo.train." in kver:
        return "kernel-yohaku-afdo-train-lto"
    if ".yohaku.lto.afdo." in kver:
        return "kernel-yohaku-afdo-lto"
    if ".yohaku.lto." in kver:
        return "kernel-yohaku-lto"
    return "kernel-yohaku"


def run(*args, capture=False):
    cmd = [str(a) for a in args]
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    if cmd and cmd[0] == "git":
        cmd = [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "credential.https://github.com.helper=",
            *cmd[1:],
        ]
    return subprocess.run(
        cmd,
        env=env,
        check=True,
        text=True,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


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
    line = run(
        "rpm",
        "-qp",
        "--qf",
        "%{NAME}\t%{EPOCHNUM}\t%{VERSION}\t%{RELEASE}\t%{ARCH}",
        path,
        capture=True,
    )
    name, epoch, version, release, arch = line.split("\t")
    require(arch == "x86_64", "Wrong package architecture")
    evr = (epoch + ":" if epoch != "0" else "") + version + "-" + release
    return name, evr, version + "-" + release + "." + arch


def rpm_vercmp(a, b):
    for val in (a, b):
        require(re.fullmatch(r"[0-9A-Za-z._+~^-]+", val) is not None, "Unsafe version string")
    out = run("rpm", "--eval", f"%{{lua:print(rpm.vercmp('{a}','{b}'))}}", capture=True)
    return int(out.strip())


def verify_version_progression(base, kver, old_kver):
    new_match = KVER_RE.fullmatch(kver)
    old_match = KVER_RE.fullmatch(old_kver)
    require(new_match is not None, "Only Fedora 45 Yohaku packages are accepted")
    require(old_match is not None, "Unknown running Yohaku kernel release")
    require(kver != old_kver, "Same kernel release; use the tested deployment or bump its release")
    old_base = infer_base_from_kver(old_kver)
    if base == old_base:
        if kver.endswith(".yohaku.pgo.fc45.x86_64") or old_kver.endswith(".yohaku.pgo.fc45.x86_64"):
            require(rpm_vercmp(new_match.group(1), old_match.group(1)) > 0,
                    "Short final PGO release requires a new numeric RPM revision")
        else:
            require(rpm_vercmp(kver, old_kver) > 0, "Kernel downgrade refused")
    else:
        # Allow switching compiler/PGO profiles (e.g. afdo-train -> afdo or gcc <-> thinlto)
        # at the same or newer numeric upstream-release while still blocking older releases.
        require(rpm_vercmp(new_match.group(1), old_match.group(1)) >= 0, "Kernel downgrade refused")


def candidate(source, dest):
    sums = manifest(source / "SHA256SUMS")
    packages = {}
    detected_base = None
    all_valid_names = {n: b for b in KERNEL_BASES for n in kernel_parts(b)}
    for path in sorted((source / "RPMS").rglob("*.rpm")):
        require(path.is_file() and not path.is_symlink(), "Unsafe candidate RPM")
        name, _, kver = rpm_info(path)
        require(name in all_valid_names and name not in packages, "Unexpected or duplicate kernel RPM: " + name)
        pkg_base = all_valid_names[name]
        if detected_base is None:
            detected_base = pkg_base
        else:
            require(pkg_base == detected_base, "Mixed compiler profile packages in candidate")
        dst = dest / path.name
        shutil.copyfile(path, dst)
        require(dst.name in sums and sha(dst) == sums[dst.name], "Candidate digest mismatch")
        require(dst.name == name + "-" + kver + ".rpm", "Unexpected filename")
        run("rpm", "-K", "--nosignature", dst)
        packages[name] = kver
    require(detected_base is not None, "No Yohaku kernel RPMs found in candidate")
    expected_parts = set(kernel_parts(detected_base))
    require(
        set(packages) == expected_parts and len(set(packages.values())) == 1,
        "Incomplete or mixed-version kernel bundle",
    )
    kver = next(iter(packages.values()))
    require(KVER_RE.fullmatch(kver) is not None, "Invalid Fedora 45 Yohaku kernel release")
    require(infer_base_from_kver(kver) == detected_base, "Package family and release suffix mismatch")
    return detected_base, kver


def booted_deployment(require_clean_pending=True):
    ds = json.loads(run("rpm-ostree", "status", "--json", capture=True))["deployments"]
    require(bool(ds), "No rpm-ostree deployments found")
    if require_clean_pending:
        require(
            ds[0].get("booted") and not ds[0].get("staged"),
            "Pending deployment or non-default boot; resolve it first",
        )
        return ds[0]
    booted = next((d for d in ds if d.get("booted")), None)
    require(booted is not None, "Could not locate booted rpm-ostree deployment")
    return booted


def deployment():
    return booted_deployment(require_clean_pending=True)


def installed_driver():
    return run("rpm", "-q", "--qf", "%{EPOCH}:%{VERSION}-%{RELEASE}", DRIVER, capture=True).strip()


def verify_tsc_args(current, target):
    """Preserve the machine-local workaround if it was explicitly enabled."""
    if TSC_ARGS <= set(current):
        require(TSC_ARGS <= set(target), "TSC workaround missing from pending deployment")
        require(
            not any(arg.startswith("clocksource=") and arg != "clocksource=tsc" for arg in target),
            "Conflicting pending clocksource",
        )


def verify_mok_enrolled(cert_path):
    probe = subprocess.run(
        ["mokutil", "--test-key", str(cert_path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
    )
    require(
        probe.returncode in (0, 1) and "is already enrolled" in probe.stdout,
        "MOK certificate not enrolled: " + str(cert_path),
    )


def preflight(require_clean_pending=True):
    require(os.geteuid() == 0, "Run with sudo")
    require(Path("/run/ostree-booted").exists(), "Not an Atomic host")
    os_release = Path("/etc/os-release").read_text()
    require(re.search(r'^VERSION_ID="?45"?$', os_release, re.M), "Fedora 45 only")
    require(run("uname", "-m", capture=True).strip() == "x86_64", "x86_64 only")
    running = run("uname", "-r", capture=True).strip()
    require(KVER_RE.fullmatch(running) is not None, "Upgrade from a booted Yohaku deployment only")
    require("SecureBoot enabled" in run("mokutil", "--sb-state", capture=True), "Secure Boot must remain enabled")
    require(run("getenforce", capture=True).strip() == "Enforcing", "SELinux must remain Enforcing")
    require(
        Path("/sys/module/module/parameters/sig_enforce").read_text().strip() == "Y",
        "Module signature enforcement required",
    )
    require("[integrity]" in Path("/sys/kernel/security/lockdown").read_text(), "Integrity lockdown required")
    cmdline = Path("/proc/cmdline").read_text().split()
    if "AMD Ryzen 9 7945HX" in Path("/proc/cpuinfo").read_text():
        if not TSC_ARGS <= set(cmdline):
            print("NOTE: 7945HX TSC workaround not enabled; see UPDATE.md for the optional machine-local fix.", flush=True)
    for name in ("rd.driver.blacklist", "modprobe.blacklist"):
        require(
            any(x.startswith(name + "=") and "nouveau" in x.split("=", 1)[1].split(",") for x in cmdline),
            "Missing existing Nouveau blacklist",
        )
    for arg in ("nvidia-drm.modeset=1", "nvidia-drm.fbdev=1"):
        require(arg in cmdline, "Missing existing DRM boot parameter: " + arg)
    for key in KEYS.values():
        require(key.is_file(), "Missing existing local signing material: " + str(key))
    for key in (KEYS["efi.der"], KEYS["public_key.der"]):
        verify_mok_enrolled(key)
    fingerprint = run("openssl", "x509", "-in", KEYS["efi.crt"], "-noout", "-sha256", "-fingerprint", capture=True)
    require(
        fingerprint
        == run(
            "openssl",
            "x509",
            "-inform",
            "DER",
            "-in",
            KEYS["efi.der"],
            "-noout",
            "-sha256",
            "-fingerprint",
            capture=True,
        ),
        "EFI signing certificate does not match enrolled DER certificate",
    )
    return booted_deployment(require_clean_pending=require_clean_pending)


def check_driver_evr(evr):
    require(re.fullmatch(r"\d+:\d+\.\d+\.\d+-\d+\.fc45", evr), "Supply a Fedora 45 driver epoch:version-release")
    return evr


def load_legion_lock():
    require(LOCK_PATH.is_file(), "Missing source lock")
    data = json.loads(LOCK_PATH.read_text())
    require("legion" in data, "Missing locked Legion source")
    return data["legion"]


def default_legion_candidates():
    candidates = []
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user:
        try:
            candidates.append(Path(pwd.getpwnam(sudo_user).pw_dir) / "LenovoLegionLinux")
        except KeyError:
            pass
    return candidates


def stage_legion_archive(dest_tar, legion_source=None):
    meta = load_legion_lock()
    commit = meta["commit"]
    require(re.fullmatch(r"[0-9a-f]{40}", commit) is not None, "Invalid locked Legion commit")
    repo_dir = None
    if legion_source is not None:
        resolved = legion_source.resolve()
        require((resolved / ".git").exists(), "Invalid --legion-source git repository: " + str(resolved))
        repo_dir = resolved
    else:
        for cand in default_legion_candidates():
            if (cand / ".git").exists():
                repo_dir = cand
                break
    if repo_dir is not None:
        got = run("git", "-C", repo_dir, "rev-parse", f"{commit}^{{commit}}", capture=True).strip()
        require(got == commit, f"Legion checkout missing locked commit {commit}")
        run("git", "-C", repo_dir, "archive", "--format=tar", "-o", dest_tar, commit)
    else:
        with tempfile.TemporaryDirectory(prefix="legion-fetch-") as tmp:
            run("git", "init", "-q", tmp)
            run("git", "-C", tmp, "fetch", "--depth=1", "--no-tags", meta["repository"], commit)
            got = run("git", "-C", tmp, "rev-parse", "FETCH_HEAD", capture=True).strip()
            require(got == commit, f"Unexpected fetched Legion commit: {got}")
            run("git", "-C", tmp, "archive", "--format=tar", "-o", dest_tar, commit)
    return {"version": meta["version"], "commit": commit}


def run_signing_pipeline(work, input_dir, output, build_image, env_args, include_legion):
    """Compile, sign, then package with disjoint mounts."""
    prepared, unsigned, signed = work / "prepared", work / "unsigned", work / "signed"
    tools_dir, signer_context, certs = work / "tools", work / "signer-context", work / "certs"
    for directory in (prepared, unsigned, signed, tools_dir, signer_context, certs):
        directory.mkdir(mode=0o700)
    for name in ("update-container.sh", "verify-module-signature.py", "sign_payloads.py"):
        shutil.copyfile(TOOLS / name, tools_dir / name)
    # No candidate RPM, compiler or third-party driver source in the signing image.
    (signer_context / "Containerfile").write_text(
        "FROM registry.fedoraproject.org/fedora:45\n"
        "RUN dnf -y --refresh install python3 openssl sbsigntools && dnf clean all\n"
    )
    signer_iid = signer_context / "image-id"
    run("podman", "build", "--layers", "--iidfile", signer_iid,
        "-t", "localhost/yohaku-signer:fc45", signer_context)
    signer_image = signer_iid.read_text().strip()
    require(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", signer_image), "Invalid signer image ID")
    common = ["podman", "run", "--rm", "--network=none", "--cpus=16",
              "--security-opt=no-new-privileges", *env_args,
              "-v", str(input_dir) + ":/input:ro,Z",
              "-v", str(tools_dir) + ":/tools:ro,Z"]
    run(*common, "-v", str(prepared) + ":/prepared:Z",
        build_image, "bash", "/tools/update-container.sh", "prepare")
    copy_unsigned_payloads(prepared / "unsigned", unsigned, include_legion)
    for name in ("efi.crt", "public_key.der"):
        shutil.copyfile(KEYS[name], certs / name)
    # Keys live in volatile /run, not in the persistent candidate work tree.
    with tempfile.TemporaryDirectory(prefix="yohaku-keys-", dir=KEY_RUNTIME) as tmp:
        keydir = Path(tmp)
        for name in ("efi.key", "private_key.priv", "efi.crt", "public_key.der"):
            shutil.copyfile(KEYS[name], keydir / name)
            (keydir / name).chmod(0o600)
        run("podman", "run", "--rm", "--network=none", "--read-only",
            "--cap-drop=ALL", "--security-opt=no-new-privileges",
            "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,mode=1777",
            "-v", str(unsigned) + ":/unsigned:ro,Z",
            "-v", str(signed) + ":/signed:Z",
            "-v", str(keydir) + ":/keys:ro,Z",
            "-v", str(tools_dir / "sign_payloads.py") + ":/sign_payloads.py:ro,Z",
            signer_image, "python3", "/sign_payloads.py",
            *(["--legion"] if include_legion else []))
    require({p.name for p in signed.iterdir()} == set(payload_names(include_legion)),
            "Incomplete isolated signing output")
    # RPM rebuild, compression and verification have public certificates only.
    run(*common, "-v", str(prepared) + ":/prepared:ro,Z",
        "-v", str(signed) + ":/signed:ro,Z",
        "-v", str(certs) + ":/certs:ro,Z",
        "-v", str(output) + ":/output:Z",
        build_image, "bash", "/tools/update-container.sh", "package")
    for directory in (prepared, unsigned, signed, tools_dir, signer_context, certs):
        shutil.rmtree(directory)


DRIVER_BUILD_PACKAGES = (
    "gcc", "gcc-c++", "make", "patch", "binutils", "bc", "bison", "flex",
    "perl", "elfutils-libelf-devel", "openssl-devel", "kmod", "kmodtool",
    "dwarves", "pciutils", "dnf5-plugins", "zstd", "libzstd", "libzstd-devel",
    "sbsigntools", "rpmrebuild", "rpm-build", "cpio", "diffutils",
    "findutils", "python3", "openssl", "xz", "gzip", "tar",
)


def driver_image_packages(base):
    return DRIVER_BUILD_PACKAGES + (() if base == "kernel-yohaku" else ("clang", "lld", "llvm"))


def compatible_driver_image(tag, base, evr, kmod_evr, akmod="akmod-nvidia-open", compiler_packages=()):
    """Only use a local root-owned image with exact NVIDIA packages and tools."""
    try:
        iid = run("podman", "image", "inspect", "--format", "{{.Id}}", tag, capture=True).strip()
        require(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", iid), "Invalid local image ID")
        run("podman", "run", "--rm", "--pull=never", "--network=none",
            "--security-opt=no-new-privileges", iid, "bash", "-ec", r'''
. /etc/os-release
[[ "$ID" == fedora && "$VERSION_ID" == 45 && "$(uname -m)" == x86_64 ]]
driver="$1"; kmod="$2"; akmod="$3"; shift 3
case "$akmod" in
    akmod-nvidia-open) src=nvidia-open-kmod;;
    akmod-nvidia) src=nvidia-kmod;;
    *) exit 1;;
esac
[[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' xorg-x11-drv-nvidia)" == "$driver" ]]
[[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' "$akmod")" == "$kmod" ]]
srpm="$(readlink -f "/usr/src/akmods/$src.latest")"
[[ -f "$srpm" && "$(rpm -qp --qf '%{NAME}' "$srpm")" == "$src" ]]
[[ "$(rpm -qp --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' "$srpm")" == "$kmod" ]]
if [[ "$akmod" == akmod-nvidia ]]; then
    [[ "$(rpm -q --qf '%{EPOCHNUM}:%{VERSION}' xorg-x11-drv-nvidia-kmodsrc)" == "${driver%-*}" ]]
fi
rpm -q "$@" >/dev/null
[[ "$(rpm -q --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n' zstd libzstd libzstd-devel | sort -u | wc -l)" -eq 1 ]]
''', "check-driver-image", evr, kmod_evr, akmod, *driver_image_packages(base), *compiler_packages)
        return iid
    except (subprocess.CalledProcessError, RuntimeError, OSError):
        return None


def prepare_driver_image(context, base, kver, old, evr, kmod_evr, akmod="akmod-nvidia-open", compiler_packages=()):
    """Reuse an exact previous driver toolchain; install only new kernel-devel."""
    require(akmod in ("akmod-nvidia-open", "akmod-nvidia"), "Unsupported NVIDIA akmod package")
    for pkg in compiler_packages:
        require(re.fullmatch(r"(?:clang|lld|llvm)-[A-Za-z0-9._+~^:-]+\.x86_64", pkg) is not None,
                "Invalid compiler package pin")
    image = "localhost/yohaku-update:" + kver
    old_image = "localhost/yohaku-update:" + old
    for tag in dict.fromkeys((image, old_image)):
        if akmod == "akmod-nvidia-open" and not compiler_packages:
            prior = compatible_driver_image(tag, base, evr, kmod_evr)
        else:
            prior = compatible_driver_image(tag, base, evr, kmod_evr, akmod, compiler_packages)
        if not prior:
            continue
        # A candidate may have the same NEVRA but different content. Always
        # reinstall the verified devel RPM, even when the target tag exists.
        # Existing packages from other kernel families remain harmless.
        print("Reusing verified NVIDIA dependency image:", tag, flush=True)
        (context / "Containerfile").write_text(
            f"FROM {prior}\n"
            "COPY kernel-devel.rpm /tmp/kernel-devel.rpm\n"
            # Fedora 45 requires a verified RPM signature by default. This
            # single locally built RPM already passed candidate() SHA256 and
            # RPM digest checks; never weaken repository or host policies.
            "RUN rpm -K --nosignature /tmp/kernel-devel.rpm && "
            "rpm -i --replacepkgs --nosignature /tmp/kernel-devel.rpm && rm /tmp/kernel-devel.rpm\n"
        )
        try:
            run("podman", "build", "--layers", "--pull=never", "--network=none",
                "-t", image, context)
        except subprocess.CalledProcessError as exc:
            raise RuntimeError("Offline kernel-devel installation failed in verified local driver image; "
                               "stopping without downloading dependencies again. "
                               "Review the RPM error above.") from exc
        return image

    # No compatible local image. Keep the common dependency layer independent
    # of the candidate RPM, and persist downloaded packages across failed RUNs.
    cache = STATE / "driver-dnf-cache"
    cache.mkdir(mode=0o700, exist_ok=True)
    require(cache.is_dir() and not cache.is_symlink() and cache.stat().st_uid == 0
            and cache.stat().st_mode & 0o077 == 0, "Unsafe driver download cache")
    dnf = "dnf -y --setopt=keepcache=True --setopt=max_parallel_downloads=8"
    packages = " ".join(driver_image_packages(base) + tuple(compiler_packages))
    kmodsrc = "xorg-x11-drv-nvidia-kmodsrc-$DRIVER_EVR.x86_64" if akmod == "akmod-nvidia" else ""
    dockerfile = f"""FROM registry.fedoraproject.org/fedora:45
RUN {dnf} --refresh distro-sync && {dnf} install \\
 https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-45.noarch.rpm \\
 https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-45.noarch.rpm
RUN {dnf} install fedora-workstation-repositories
ARG DRIVER_EVR
ARG KMOD_EVR
RUN {dnf} --refresh --enablerepo=rpmfusion-nonfree-nvidia-driver --enablerepo=rpmfusion-nonfree-updates-testing --setopt=install_weak_deps=False install \\
 {akmod}-$KMOD_EVR.x86_64 xorg-x11-drv-nvidia-$DRIVER_EVR.x86_64 {kmodsrc} {packages}
RUN {dnf} distro-sync zstd libzstd libzstd-devel
COPY kernel-devel.rpm /tmp/kernel-devel.rpm
RUN rpm -K --nosignature /tmp/kernel-devel.rpm && rpm -i --nosignature /tmp/kernel-devel.rpm && rm /tmp/kernel-devel.rpm
"""
    (context / "Containerfile").write_text(dockerfile)
    print("No compatible local driver image; using persistent DNF cache:", cache, flush=True)
    run("podman", "build", "--layers", "--volume", str(cache) + ":/var/cache/libdnf5:Z",
        "--build-arg", "DRIVER_EVR=" + evr, "--build-arg", "KMOD_EVR=" + kmod_evr,
        "-t", image, context)
    return image


def verify_driver_candidate(base, kver, running, devel):
    require(kver == running, "Driver-only operation requires the exact booted kernel candidate")
    name = base + "-devel"
    fmt = "[%{FILENAMES}\\t%{FILEDIGESTS}\\n]"
    installed = run("rpm", "-q", "--qf", fmt, name, capture=True)
    supplied = run("rpm", "-qp", "--qf", fmt, devel, capture=True)
    require(bool(installed.strip()) and sorted(installed.splitlines()) == sorted(supplied.splitlines()),
            "Candidate kernel-devel differs from the booted deployment")
    run("rpm", "-V", "--nomtime", "--noscripts", name)


def make_bundle(source, evr, kmod_evr, initial, include_legion=True, legion_source=None,
                driver_only=False, akmod="akmod-nvidia-open", origin_check=None):
    require(akmod in ("akmod-nvidia-open", "akmod-nvidia"), "Unsupported NVIDIA akmod")
    require(origin_check is not None or akmod == "akmod-nvidia-open", "Dual-mode akmod requires conventional Fedora")
    require(origin_check is None or not driver_only, "Conventional Fedora uses full bundles")
    work = Path(tempfile.mkdtemp(prefix="candidate-", dir=STATE))
    print("Persistent build directory:", work, flush=True)
    input_dir, output, context = work / "input", work / "bundle", work / "context"
    for p in (input_dir, output, context):
        p.mkdir(mode=0o700)
    base, kver = candidate(source, input_dir)
    old = run("uname", "-r", capture=True).strip()
    devel = input_dir / (base + "-devel-" + kver + ".rpm")
    if driver_only:
        require(not include_legion and legion_source is None, "Driver-only operation must preserve Legion")
        verify_driver_candidate(base, kver, old, devel)
    else:
        verify_version_progression(base, kver, old)
    legion_info = None
    if include_legion:
        legion_info = stage_legion_archive(input_dir / "legion-source.tar", legion_source)
    copied_devel = context / "kernel-devel.rpm"
    shutil.copyfile(devel, copied_devel)
    require(sha(copied_devel) == sha(devel), "Copied kernel-devel digest mismatch")
    compiler_packages = ()
    if origin_check is not None and base != "kernel-yohaku":
        environment = (source / "build-environment.txt").read_text().splitlines()
        pins = []
        for name in ("clang", "lld", "llvm"):
            matching = [line for line in environment
                        if re.fullmatch(re.escape(name) + r"-[0-9][A-Za-z0-9._+~^:-]*\.x86_64", line)]
            require(len(matching) == 1, "Missing or ambiguous frozen compiler RPM: " + name)
            pins.append(matching[0])
        compiler_packages = tuple(pins)
    if akmod == "akmod-nvidia-open" and not compiler_packages:
        image = prepare_driver_image(context, base, kver, old, evr, kmod_evr)
    else:
        image = prepare_driver_image(context, base, kver, old, evr, kmod_evr, akmod, compiler_packages)
    if origin_check is None:
        require(booted_deployment(require_clean_pending=False)["checksum"] == initial["checksum"],
                "Booted deployment changed during build")
    else:
        require(origin_check() == initial["checksum"], "Conventional Fedora boot or driver state changed")
        if base != "kernel-yohaku":
            names = ("clang", "lld", "llvm")
            expected = set((source / "build-environment.txt").read_text().splitlines())
            actual = run("podman", "run", "--rm", "--network=none", image,
                         "rpm", "-q", *names, capture=True).splitlines()
            require(len(actual) == len(names) and set(actual) <= expected,
                    "External driver toolchain differs from frozen kernel toolchain")
    env_args = [
        "-e",
        "KERNEL_BASE=" + base,
        "-e",
        "KVER=" + kver,
        "-e",
        "DRIVER_EVR=" + evr,
        "-e",
        "KMOD_EVR=" + kmod_evr,
        "-e",
        "NVIDIA_AKMOD=" + akmod,
        "-e",
        "LEGION_ENABLED=" + ("1" if legion_info else "0"),
    ]
    if legion_info:
        env_args += [
            "-e",
            "LEGION_VERSION=" + legion_info["version"],
            "-e",
            "LEGION_COMMIT=" + legion_info["commit"],
        ]
    run_signing_pipeline(work, input_dir, output, image, env_args, bool(legion_info))
    if origin_check is not None:
        require(origin_check() == initial["checksum"], "Conventional Fedora boot or driver state changed")
    sums = manifest(output / "SHA256SUMS")
    files = list(output.glob("*.rpm"))
    expected_count = 7 if legion_info else 6
    require(len(files) == expected_count and set(sums) == {p.name for p in files}, "Incomplete local bundle")
    require(all(sha(p) == sums[p.name] for p in files), "Local bundle digest mismatch")
    info = {
        "kernel_base": base,
        "kernel": kver,
        "driver": evr,
        "kmod": kmod_evr,
        "nvidia_akmod": akmod,
        "legion": legion_info,
        "origin": initial["checksum"],
        "driver_only": driver_only,
        "sha256": sums,
    }
    (output / "VERIFIED.json").write_text(json.dumps(info, indent=2) + "\n")
    # Successful builds retain only the verified bundle.
    shutil.rmtree(input_dir)
    shutil.rmtree(context)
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
    require(KVER_RE.fullmatch(kver) is not None, "Invalid bundle kernel")
    base = info.get("kernel_base") or infer_base_from_kver(kver)
    require(base == infer_base_from_kver(kver), "Bundle kernel_base does not match release")
    parts = set(kernel_parts(base))
    legion_info = info.get("legion")
    require(isinstance(info.get("driver_only", False), bool)
            and not (info.get("driver_only") and legion_info), "Invalid driver-only bundle")
    legion_pkg = "kmod-legion-laptop-" + kver
    akmod = info.get("nvidia_akmod", "akmod-nvidia-open")
    require(akmod in ("akmod-nvidia-open", "akmod-nvidia"), "Unknown NVIDIA package family")
    nvidia_pkg = akmod.replace("akmod-", "kmod-", 1) + "-" + kver
    expected = parts | {nvidia_pkg}
    if legion_info:
        expected.add(legion_pkg)
    files = sorted(path.glob("*.rpm"))
    require(len(files) == len(expected) and set(info["sha256"]) == {p.name for p in files}, "Incomplete bundle")
    found = set()
    nevras = set()
    for p in files:
        require(p.is_file() and not p.is_symlink() and sha(p) == info["sha256"][p.name], "Bundle integrity failure")
        name, rpm_evr, rpm_kver = rpm_info(p)
        require(name not in found and name in expected, "Unexpected bundle package: " + name)
        found.add(name)
        if name in parts:
            require(rpm_kver == kver, "Mixed kernel versions")
        elif name == nvidia_pkg:
            require(rpm_evr == kmod_evr, "Mixed NVIDIA versions")
        elif name == legion_pkg:
            expected_legion_evr = f"{legion_info['version']}-2.git{legion_info['commit'][:8]}.fc45"
            require(rpm_evr == expected_legion_evr, "Unexpected Legion kmod EVR: " + rpm_evr)
        nevras.add(name + "-" + rpm_evr + ".x86_64")
    require(found == expected, "Missing package")
    return info, files, nevras


def plan_requests(initial, evr, current_driver, include_legion=False):
    local = initial.get("requested-local-packages", [])
    old = []
    matched_base = None
    for cand_base in KERNEL_BASES:
        parts = kernel_parts(cand_base)
        cand_matches = []
        for name in parts:
            hits = [
                p
                for p in local
                if p.startswith(name + "-") and KVER_RE.fullmatch(p[len(name) + 1 :]) is not None
            ]
            if len(hits) == 1:
                cand_matches.extend(hits)
        if len(cand_matches) == 5:
            require(matched_base is None, "Multiple Yohaku kernel families installed simultaneously")
            matched_base = cand_base
            old.extend(cand_matches)
    require(matched_base is not None, "Cannot uniquely identify installed Yohaku kernel 5-pack")
    matches = [p for p in local if p.startswith("kmod-nvidia-open-")]
    require(len(matches) == 1, "Cannot uniquely identify old Open kmod")
    old.extend(matches)
    if include_legion:
        legion_matches = [
            p
            for p in local
            if p == "kmod-legion-laptop-yohaku" or p.startswith("kmod-legion-laptop-")
        ]
        require(len(legion_matches) <= 1, "Multiple conflicting Legion kmod packages installed")
        old.extend(legion_matches)
    new_drivers = []
    if evr != current_driver:
        requests = initial.get("requested-packages", [])
        for name in (DRIVER, CUDA):
            matches = [
                p
                for p in requests
                if p == name
                or re.fullmatch(re.escape(name) + r"-\d+:\d+\.\d+\.\d+-\d+\.fc45(?:\.x86_64)?", p)
            ]
            require(len(matches) == 1, "Cannot uniquely identify old driver request: " + name)
            old.extend(matches)
            new_drivers.append(name + "-" + evr + ".x86_64")
    return old, new_drivers


def plan_driver_only(initial, base, kver, evr, current_driver):
    old, drivers = plan_requests(initial, evr, current_driver, include_legion=False)
    kernel = {name + "-" + kver for name in kernel_parts(base)}
    require(kernel <= set(old), "Exact booted kernel requests not found")
    local = initial.get("requested-local-packages", [])
    legion = {p for p in local if p == "kmod-legion-laptop-yohaku"
              or p.startswith("kmod-legion-laptop-")}
    require(len(legion) <= 1, "Multiple Legion requests; refusing driver-only change")
    old = [p for p in old if p not in kernel]
    require(sum(p.startswith("kmod-nvidia-open-" + kver + "-") for p in old) == 1,
            "Open module does not match booted kernel")
    return old, drivers, kernel | legion


def exact_userspace_installed(evr):
    try:
        return all(run("rpm", "-q", "--qf", "%{EPOCH}:%{VERSION}-%{RELEASE}",
                       name + ".x86_64", capture=True).strip() == evr
                   for name in (DRIVER, CUDA))
    except subprocess.CalledProcessError:
        return False


def stage_args(old, files, drivers, needs_perf=False, cache_only=False):
    additions = [*files, *drivers]
    if needs_perf:
        additions.append("perf")
    if cache_only:
        # The install subcommand supports both --uninstall and --cache-only.
        args = ["rpm-ostree", "install", "--cache-only"]
        for name in old:
            args += ["--uninstall", name]
        return [*args, *additions]
    args = ["rpm-ostree", "uninstall", *old]
    for item in additions:
        args += ["--install", item]
    return args


def check_boot_space(boot=Path("/boot")):
    # Keep room for a new kernel/initramfs plus bootloader transaction overhead.
    # This is a conservative estimate, not the exact finalization requirement.
    mib = 1024 * 1024
    existing = [sum(p.stat().st_size for p in directory.rglob("*")
                    if p.is_file() and not p.is_symlink())
                for directory in (boot / "ostree").glob("*") if directory.is_dir()]
    required = max(512 * mib, max(existing, default=0) + 128 * mib)
    free = shutil.disk_usage(boot).free
    require(free >= required,
            f"Insufficient boot space: {boot} has {free // mib} MiB available; "
            f"need an estimated {required // mib} MiB. Remove obsolete pinned deployments manually.")
    print(f"PASS: boot space {free // mib} MiB available, estimated requirement {required // mib} MiB",
          flush=True)


def stage(bundle, initial, cache_only=False):
    info, files, expected = load_bundle(bundle)
    require(deployment()["checksum"] == initial["checksum"] == info["origin"], "Booted deployment changed")
    check_boot_space()
    include_legion = bool(info.get("legion"))
    running = run("uname", "-r", capture=True).strip()
    driver_only = info.get("driver_only", False)
    preserved = set()
    if driver_only:
        require(info["kernel"] == running, "Driver-only bundle does not match running kernel")
        base = infer_base_from_kver(running)
        old, drivers, preserved = plan_driver_only(initial, base, running, info["driver"], installed_driver())
        # The existing isolated pipeline also packages a temporary signed
        # kernel copy. Never reinstall it in a driver-only transaction.
        kmod_name = "kmod-nvidia-open-" + running
        files = [p for p in files if rpm_info(p)[0] == kmod_name]
        require(len(files) == 1, "Missing verified NVIDIA package")
        current_kmod = run("rpm", "-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}",
                           kmod_name, capture=True).strip()
        require(drivers or current_kmod != info["kmod"], "Exact NVIDIA driver and kmod already installed")
        # Preserve the existing kernel/Legion requests and require their
        # exact package identities in the pending deployment.
        expected |= preserved
    else:
        old, drivers = plan_requests(initial, info["driver"], installed_driver(), include_legion=include_legion)
        require(info["kernel"] != running, "Already running this kernel")
    needs_perf = not driver_only and ".train." in info["kernel"] and not shutil.which("perf")
    if cache_only:
        require(not drivers and exact_userspace_installed(info["driver"]) and not needs_perf,
                "Cache-only staging requires both exact NVIDIA userspace RPMs and any required perf already installed")
    args = stage_args(old, files, drivers, needs_perf, cache_only)
    print("Checking the exact rpm-ostree transaction before staging.", flush=True)
    run(*args, "--dry-run")
    require(deployment()["checksum"] == initial["checksum"], "Deployment changed during dry run")
    check_boot_space()
    running = run("uname", "-r", capture=True).strip()
    # Keep the pre-training fallback, but do not pin every intermediate or
    # normal update. OSTree retains the previous deployment as rollback.
    if not driver_only and ".train." in info["kernel"] and ".train." not in running:
        run("ostree", "admin", "pin", "0")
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
        if driver_only:
            require(preserved <= set(pending.get("requested-local-packages", [])),
                    "Driver-only transaction changed kernel or Legion requests")
        for name in (DRIVER, CUDA):
            require(name + "-" + info["driver"] + ".x86_64" in installed, "Wrong NVIDIA userspace version")
        if ".train." in info["kernel"]:
            require(any(re.match(r"perf-\d", p) for p in installed), "Training deployment lacks perf")
        for p in installed:
            require(not p.startswith("akmod-nvidia-"), "Unexpected akmod in new deployment")
            if p.startswith("kmod-nvidia-"):
                require(p in expected, "Unexpected NVIDIA kernel module")
            if (include_legion or driver_only) and p.startswith("kmod-legion-laptop"):
                require(p in expected, "Unexpected stale Legion kernel module: " + p)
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
    ap.add_argument("--legion-source", type=Path, help="Local LenovoLegionLinux git checkout")
    ap.add_argument("--no-legion", action="store_true", help="Omit LenovoLegionLinux kmod from bundle")
    ap.add_argument("--driver-only", action="store_true",
                    help="Use exact booted candidate; replace NVIDIA only and preserve kernel/Legion")
    ap.add_argument("--stage", action="store_true", help="Explicitly create a pending deployment")
    ap.add_argument("--cache-only", action="store_true", help="Stage an existing verified bundle using cached RPMs and metadata; no explicit refresh or availability query")
    ap.add_argument("--configure-nvidia-testing", action="store_true",
                    help="Explicit opt-in: add a GPG-checked NVIDIA-only RPM Fusion testing repo")
    args = ap.parse_args()
    require(
        args.bundle is None
        or (args.stage and args.driver is None and args.kmod is None and args.legion_source is None and not args.no_legion),
        "Use --bundle with --stage only",
    )
    require(not args.cache_only or (args.bundle is not None and args.stage),
            "--cache-only requires --bundle --stage")
    require(not (args.no_legion and args.legion_source is not None), "Cannot combine --no-legion and --legion-source")
    require(not args.driver_only or (args.candidate is not None and args.driver is not None
                                   and args.legion_source is None),
            "--driver-only requires --candidate and explicit --driver; preserve Legion")
    os.environ["LC_ALL"] = "C"
    require(os.geteuid() == 0, "Run with sudo")
    STATE.mkdir(mode=0o700, exist_ok=True)
    require(STATE.stat().st_uid == 0 and STATE.stat().st_mode & 0o077 == 0, "Protect state directory (root, 0700)")
    import fcntl

    with (STATE / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        initial = preflight(require_clean_pending=args.stage)
        if args.configure_nvidia_testing:
            path = configure_testing()
            print("Scoped NVIDIA repository:", path, flush=True)
        if args.candidate:
            if args.stage:
                check_boot_space()
            evr = check_driver_evr(args.driver or installed_driver())
            kmod_evr = check_driver_evr(args.kmod or evr)
            require(evr.rsplit("-", 1)[0] == kmod_evr.rsplit("-", 1)[0], "NVIDIA driver and Open module versions differ")
            if not exact_userspace_installed(evr):
                if args.configure_nvidia_testing:
                    run("rpm-ostree", "refresh-md")
                check_available(evr, run, STATE)
            else:
                print("PASS: exact NVIDIA userspace already installed; no availability refresh", flush=True)
            bundle = make_bundle(
                args.candidate.resolve(),
                evr,
                kmod_evr,
                initial,
                include_legion=not (args.no_legion or args.driver_only),
                legion_source=args.legion_source,
                driver_only=args.driver_only,
            )
        else:
            bundle = args.bundle.resolve()
            info, _, _ = load_bundle(bundle)
            require(info["origin"] == initial["checksum"], "Bundle belongs to a different booted deployment")
            if args.cache_only:
                require(exact_userspace_installed(info["driver"]),
                        "Cache-only staging requires exact installed NVIDIA userspace")
            elif not exact_userspace_installed(info["driver"]):
                if args.configure_nvidia_testing:
                    run("rpm-ostree", "refresh-md")
                check_available(info["driver"], run, STATE)
            else:
                print("PASS: exact NVIDIA userspace already installed; no availability refresh", flush=True)
        if args.stage:
            stage(bundle, initial, cache_only=args.cache_only)
        else:
            print("No host deployment changed. Stage separately with sudo yohaku-update --bundle", bundle, "--stage")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, ValueError, OSError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Yohaku update stopped: {exc}")
