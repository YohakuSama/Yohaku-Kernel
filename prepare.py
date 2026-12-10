#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Prepare a fail-closed, local RPM build from reviewed source snapshots."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile

ROOT = Path(__file__).resolve().parent
LOCK = json.loads((ROOT / "sources.lock.json").read_text())
KERNEL = LOCK["kernel"]["commit"]
OGC_PATH = LOCK["ogc"]["selected_path"]
OGC_POSTIMAGE = LOCK["ogc"]["postimage_blob"]
PROFILES = (
    "gcc",
    "thinlto",
    "thinlto-afdo-train",
    "thinlto-afdo",
    "thinlto-propeller-train",
    "thinlto-propeller",
)
PGO_PROFILES = PROFILES[2:]
AFDO_INPUT_PROFILES = PROFILES[3:]
PATCH_FILES = (
    "bore.patch",
    "dkms-clang.patch",
    "ogc-group-cpus.patch",
    "sched-cache-visited-cpus.patch",
    "block-cachy-mq-default.patch",
    "dm-crypt-no-workqueue.patch",
    "mm-le9uo.patch",
    "amd-acp-hda-async.patch",
    "amdgpu-rgba8888.patch",
    "amdgpu-rgba8888-dce-crossbar.patch",
    "mt7922-hif-diagnostics.patch",
    "amdgpu-dmub-diagnostics.patch",
)


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()


def run(*args, cwd=None, capture=False):
    cmd = list(args)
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
        cwd=cwd,
        env=env,
        check=True,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def read_sources():
    result = {}
    for path, record in LOCK["files"].items():
        data = (ROOT / path).read_bytes()
        check(blob(data) == record["blob"], f"Git blob mismatch: {path}")
        result[path] = data
    return result


def replace_once(text, old, new):
    check(text.count(old) == 1, f"Spec anchor missing or ambiguous: {old}")
    return text.replace(old, new, 1)


def make_spec(source, profile, input_id=None):
    check(profile in PROFILES, "Unknown compiler profile")
    pgo = profile in PGO_PROFILES
    afdo_input = profile in AFDO_INPUT_PROFILES
    check((input_id is not None) == afdo_input, "Profile identity is required only for profile-consuming builds")
    if afdo_input:
        check(isinstance(input_id, str) and re.fullmatch(r"[0-9a-f]{16}", input_id) is not None, "Invalid profile identity")
    propeller = profile in ("thinlto-propeller-train", "thinlto-propeller")
    spec = source.decode("utf-8")
    version = re.fullmatch(r"(\d+\.\d+)\.(\d+)", LOCK["kernel"]["version"])
    check(version is not None, "Invalid locked kernel version")
    base, stable = version.groups()
    tag = re.fullmatch(r"cachyos-" + re.escape(LOCK["kernel"]["version"]) + r"-(\d+)", LOCK["kernel"]["ref"])
    check(tag is not None, "Invalid locked stable tag")
    for macro, value in (("_basekver", base), ("_stablekver", stable), ("_cachyos_release", tag[1])):
        check(
            re.findall(r"^%define[ \t]+" + macro + r"[ \t]+(.+)$", spec, re.M) == [value],
            "Spec version does not match lock: " + macro,
        )
    rpm_release = LOCK.get("rpm_release", 1)
    check(type(rpm_release) is int and rpm_release > 0, "Invalid Yohaku RPM release")
    spec = replace_once(
        spec,
        "%define make_build make %{?_lto_args} %{?_smp_mflags}",
        "%define make_build make %{?_lto_args} %{?_yohaku_cc} %{?_smp_mflags}",
    )
    spec = replace_once(spec, "%define _default_patch_fuzz 2", "%define _default_patch_fuzz 0")
    spec = replace_once(spec, "%define _build_lto 0", "%define _build_lto " + ("1" if profile != "gcc" else "0"))
    # Remove stale upstream CachyOS 6.12 cb1.0 migration Provides/Obsoletes (which also produced .lto.lto).
    spec = re.sub(r"^Provides:[ \t]+kernel-cachyos%\{\?_lto_args:-lto\} > 6\.12\.9-cb1\.0.*\n", "", spec, count=1, flags=re.M)
    spec = re.sub(r"^Obsoletes:[ \t]+kernel-cachyos%\{\?_lto_args:-lto\} <= 6\.12\.9-cb1\.0.*\n", "", spec, count=1, flags=re.M)
    spec = spec.replace("kernel-cachyos%{?_lto_args:-lto}", "kernel-yohaku%{?_lto_args:-lto}")
    release_line = re.findall(r"^Release:[ \t]+%\{_cachyos_release\}\.cachyos\d+%\{\?_lto_args:\.lto\}%\{\?dist\}$", spec, re.M)
    check(len(release_line) == 1, "Upstream RPM release format changed")
    suffix = "." + profile.removeprefix("thinlto-").replace("-", ".") if pgo else ""
    if profile == "thinlto-propeller-train":
        # Linux UTS_RELEASE is limited to 64 bytes, including the distro
        # and architecture suffix. Keep all 16 hex digits of profile identity.
        suffix = ".prop.train"
    if afdo_input:
        suffix += ".pgo" + input_id
    # Final releases use a short human-readable name. The input identity
    # remains in pgo-inputs.json, PGO-SHA256SUMS and the ELF build ID.
    # Different final builds require a new numeric RPM release.
    if profile == "thinlto-propeller":
        release = str(rpm_release) + ".yohaku.pgo"
        spec_release = release
    else:
        release = str(rpm_release) + ".yohaku" + (".lto" if profile != "gcc" else "") + suffix
        spec_release = str(rpm_release) + ".yohaku%{?_lto_args:.lto}" + suffix
    kver = LOCK["kernel"]["version"] + "-" + release + ".fc45.x86_64"
    check(len(kver.encode("ascii")) <= 64, f"Kernel release exceeds UTS_RELEASE limit: {kver}")
    spec = replace_once(spec, release_line[0], "Release:        " + spec_release + "%{?dist}")
    if pgo:
        spec = spec.replace("kernel-yohaku%{?_lto_args:-lto}", "kernel-yohaku-" + profile.removeprefix("thinlto-") + "%{?_lto_args:-lto}")
    spec = replace_once(spec, "Source0:        https://github.com/CachyOS/linux/archive/refs/tags/%{_tag}.tar.gz", "Source0:        linux-source.tar.gz")
    spec = replace_once(spec, "Source1:        https://raw.githubusercontent.com/CachyOS/linux-cachyos/master/linux-cachyos/config", "Source1:        cachyos.config")
    spec = replace_once(spec, "Patch0:         %{_patch_src}/sched/0001-bore-cachy.patch", "Patch0:         bore.patch")
    patch_block = (
        f"Patch1:         {PATCH_FILES[1]}\n"
        "%endif\n"
        + "\n".join(f"Patch{i}:         {name}" for i, name in enumerate(PATCH_FILES[2:], start=2))
    )
    spec = replace_once(spec, "Patch1:         %{_patch_src}/misc/dkms-clang.patch\n%endif", patch_block)
    spec = replace_once(spec, "%setup -q %{?SOURCE10:-b 10} -n linux-%{_tag}", "%setup -q -n linux-" + KERNEL)

    # The vendor recipe reserves Patch10+ for optional NVIDIA builds.
    # Yohaku builds only the kernel here; keep NVIDIA Open separate.
    spec = replace_once(
        spec,
        "# Indexes 0-9 are reserved for the kernel. 10-19 will be reserved for NVIDIA",
        "# Yohaku kernel patch indexes follow PATCH_FILES",
    )
    spec = replace_once(
        spec,
        "%if %{_build_nv}\nPatch10:        %{_patch_src}/misc/nvidia/0001-Enable-atomic-kernel-modesetting-by-default.patch\n%endif\n",
        "",
    )
    spec = replace_once(
        spec,
        "%if %{_build_nv}\ncd %{_builddir}/%{_nv_pkg}/kernel-open\n%patch -P 10 -p1\ncd ..\n%autopatch -p1 -v -m 11 -M 19\n%endif\n",
        "",
    )
    # A source audit alone is insufficient: the actual RPM prep must
    # apply the same ordered stack. Fail before the expensive compile.
    spec = replace_once(
        spec, "%autopatch -p1 -v -M 9",
        f"%autopatch -p1 -v -M {len(PATCH_FILES) - 1}\n"
        "    grep -Fq 'Yohaku HIF reply candidate:' drivers/net/wireless/mediatek/mt76/mt7921/mcu.c || exit 1\n"
        "    grep -Fq 'Yohaku suspended MCU RX:' drivers/net/wireless/mediatek/mt76/mt7921/mcu.c || exit 1\n"
        "    grep -Fq 'Yohaku DMUB failure:' drivers/gpu/drm/amd/display/dc/dc_dmub_srv.c || exit 1\n"
        "    grep -Fq 'SURFACE_PIXEL_FORMAT_GRPH_RGBA8888' drivers/gpu/drm/amd/display/amdgpu_dm/amdgpu_dm.c || exit 1\n"
        "    grep -Fq 'async suspend disabled to avoid ACP/HD Audio power up race' drivers/pci/quirks.c || exit 1\n"
        "    echo 'PASS: RPM prep applied R3/R4 hardware patches'",
    )

    anchor = "    # Enable Secure boot support\n"
    config = """    # Yohaku: Zen 4 Dragon Range Dual-CCD, Fedora Atomic, zram/MGLRU/le9uo, LUKS/NVMe, BBRv3, and security gates.
    scripts/config -d LOCALVERSION_AUTO -d GENERIC_CPU -e MZEN4
    scripts/config -e CACHY -e SCHED_BORE -e SCHED_CLASS_EXT -e SCHED_CACHE -e SCHED_MC -e SCHED_MC_PRIO -e SCHED_SMT
    scripts/config -e PREEMPT_DYNAMIC -e PREEMPT -d PREEMPT_LAZY
    scripts/config -d ZSWAP_DEFAULT_ON -e LRU_GEN -e LRU_GEN_ENABLED -e TRANSPARENT_HUGEPAGE_ALWAYS
    scripts/config --set-val ANON_MIN_RATIO 15 --set-val CLEAN_LOW_RATIO 0 --set-val CLEAN_MIN_RATIO 15
    scripts/config -e TCP_CONG_BBR3 -d DEFAULT_CUBIC -e DEFAULT_BBR3 --set-str DEFAULT_TCP_CONG bbr3
    scripts/config -e NET_SCH_FQ -e NET_SCH_FQ_CODEL
    scripts/config -e X86_AMD_PSTATE --set-val X86_AMD_PSTATE_DEFAULT_MODE 3 -m AMD_PMC -m AMD_PMF
    scripts/config -e AMD_IOMMU -e AMD_IOMMU_IOMMUFD
    scripts/config -e MODULE_SIG -e MODULE_SIG_ALL -e MODULE_SIG_FORCE
    scripts/config -e SECURITY_LOCKDOWN_LSM -e SECURITY_LOCKDOWN_LSM_EARLY
    scripts/config -d LOCK_DOWN_KERNEL_FORCE_NONE -e LOCK_DOWN_KERNEL_FORCE_INTEGRITY
    scripts/config -e SYSTEM_TRUSTED_KEYRING -e SECONDARY_TRUSTED_KEYRING
    scripts/config -e INTEGRITY_MACHINE_KEYRING -e LOAD_UEFI_KEYS
    scripts/config -e SECURITY_SELINUX -d DEFAULT_SECURITY_DAC -e DEFAULT_SECURITY_SELINUX
    scripts/config -e SECURITY_LANDLOCK -e BPF_LSM -d SLAB_MERGE_DEFAULT
    scripts/config -e EFI -e EFI_STUB -e BTRFS_FS -m OVERLAY_FS -m DM_CRYPT -e CRYPTO_AES_NI_INTEL
    scripts/config -e FS_VERITY -m DM_VERITY -e NTSYNC
    scripts/config --set-str CONFIG_MODULE_SIG_KEY certs/signing_key.pem
"""
    if profile != "gcc":
        config += "    scripts/config -d LTO_NONE -e LTO_CLANG_THIN\n"
    else:
        config += "    scripts/config -e LTO_NONE -d LTO_CLANG_THIN -d AUTOFDO_CLANG -d PROPELLER_CLANG\n"
    if pgo:
        config += "    scripts/config -e AUTOFDO_CLANG -e DEBUG_INFO_DWARF5 -e PERF_EVENTS\n"
        if propeller:
            config += "    scripts/config -e PROPELLER_CLANG\n"
        else:
            config += "    scripts/config -d PROPELLER_CLANG\n"
    spec = replace_once(spec, anchor, config + "\n" + anchor)

    assertions = """    for option in MZEN4 CACHY SCHED_BORE SCHED_CLASS_EXT SCHED_CACHE SCHED_MC_PRIO PREEMPT_DYNAMIC PREEMPT LRU_GEN LRU_GEN_ENABLED TRANSPARENT_HUGEPAGE_ALWAYS TCP_CONG_BBR3 DEFAULT_BBR3 CRYPTO_AES_NI_INTEL NTSYNC AMD_IOMMU AMD_IOMMU_IOMMUFD EFI EFI_STUB BTRFS_FS SECURITY_SELINUX DEFAULT_SECURITY_SELINUX MODULE_SIG MODULE_SIG_ALL MODULE_SIG_FORCE SECURITY_LOCKDOWN_LSM LOCK_DOWN_KERNEL_FORCE_INTEGRITY SECONDARY_TRUSTED_KEYRING INTEGRITY_MACHINE_KEYRING LOAD_UEFI_KEYS FS_VERITY; do
        grep -qx "CONFIG_$option=y" .config || { echo "Required CONFIG_$option missing"; exit 1; }
    done
    for option in ZSWAP_DEFAULT_ON LOCALVERSION_AUTO SLAB_MERGE_DEFAULT; do
        grep -qx "# CONFIG_$option is not set" .config || { echo "CONFIG_$option must stay disabled"; exit 1; }
    done
    grep -qx 'CONFIG_DEFAULT_TCP_CONG="bbr3"' .config || { echo "Default TCP congestion control must be bbr3"; exit 1; }
    grep -qx 'CONFIG_ANON_MIN_RATIO=15' .config || { echo "Missing le9uo ANON_MIN_RATIO"; exit 1; }
    grep -qx 'CONFIG_CLEAN_MIN_RATIO=15' .config || { echo "Missing le9uo CLEAN_MIN_RATIO"; exit 1; }
    for option in OVERLAY_FS DM_CRYPT DM_VERITY AMD_PMC AMD_PMF; do
        grep -Eq "^CONFIG_$option=(y|m)$" .config || { echo "Required CONFIG_$option missing"; exit 1; }
    done
"""
    if profile != "gcc":
        assertions += '    grep -qx "CONFIG_LTO_CLANG_THIN=y" .config || exit 1\n'
    else:
        assertions += '    grep -qx "CONFIG_LTO_NONE=y" .config || exit 1\n'
    if pgo:
        for option in ("AUTOFDO_CLANG", "DEBUG_INFO_DWARF5", "PERF_EVENTS"):
            assertions += f'    grep -qx "CONFIG_{option}=y" .config || exit 1\n'
        if propeller:
            assertions += '    grep -qx "CONFIG_PROPELLER_CLANG=y" .config || exit 1\n'
        else:
            assertions += '    grep -qx "# CONFIG_PROPELLER_CLANG is not set" .config || exit 1\n'
    spec = replace_once(spec, "    diff -u %{SOURCE1} .config || :", assertions + "\n    diff -u %{SOURCE1} .config || :")

    if afdo_input:
        spec = replace_once(
            spec,
            "Source1:        cachyos.config",
            "Source1:        cachyos.config\nSource90:       yohaku.afdo\nNoSource:       90",
        )
        spec = replace_once(
            spec,
            "%define make_build make %{?_lto_args} %{?_yohaku_cc} %{?_smp_mflags}",
            '%define make_build make %{?_lto_args} %{?_yohaku_cc} %{?_smp_mflags} CLANG_AUTOFDO_PROFILE="%{SOURCE90}"',
        )
    if profile == "thinlto-propeller":
        spec = replace_once(
            spec,
            "NoSource:       90",
            "NoSource:       90\nSource91:       yohaku_cc_profile.txt\nNoSource:       91\nSource92:       yohaku_ld_profile.txt\nNoSource:       92",
        )
        spec = replace_once(
            spec,
            'CLANG_AUTOFDO_PROFILE="%{SOURCE90}"',
            'CLANG_AUTOFDO_PROFILE="%{SOURCE90}" CLANG_PROPELLER_PROFILE_PREFIX="%{_sourcedir}/yohaku"',
        )
    if pgo:
        spec = replace_once(
            spec,
            "    %make_build EXTRAVERSION=-%{release}.%{_arch} all",
            "    %make_build EXTRAVERSION=-%{release}.%{_arch} all\n    install -m 0644 vmlinux %{_topdir}/pgo-vmlinux",
        )
    spec = replace_once(
        spec,
        "    if [ ! -e /run/ostree-booted ]; then\n        # rpm-ostree",
        "    if [ ! -e /run/ostree-booted ] && [ -d /run/systemd/system ]; then\n        # rpm-ostree",
    )
    spec = replace_once(
        spec,
        "    /bin/kernel-install remove %{_kver} || exit $?",
        "    if [ ! -e /run/ostree-booted ] && [ -d /run/systemd/system ]; then\n        /bin/kernel-install remove %{_kver} || exit $?\n    fi",
    )
    check("%define _build_nv 1" not in spec, "NVIDIA build must stay disabled until separate signed Open-module validation")
    return spec


def reconcile_resume_spec(existing, expected, profile):
    """Only migrate the exact old overlong Propeller-training Release line."""
    old = existing.read_text()
    new = expected.read_text()
    if old == new:
        return
    check(profile == "thinlto-propeller-train", "Prepared RPM recipe differs")
    # Compare the complete recipe, not just the release token. The only
    # allowed difference is the name of this unbootable training release.
    migrated, count = re.subn(
        r"(?m)^(Release:[ \t]+[^\n]*?)\.propeller\.train\.pgo([0-9a-f]{16}%\{\?dist\})$",
        r"\1.prop.train.pgo\2", old)
    check(count == 1 and migrated == new, "Prepared RPM recipe differs beyond the approved UTS_RELEASE fix")
    backup = existing.with_name(existing.name + ".pre-uts-fix")
    if backup.exists():
        check(backup.read_text() == old, "Existing pre-fix recipe backup differs")
    else:
        with backup.open("x", encoding="utf-8") as handle:
            handle.write(old)
    # Replace atomically, preserving the already-prepared kernel tree.
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=existing.parent,
                                     prefix=".recipe-", delete=False) as handle:
        temp = Path(handle.name)
        handle.write(new)
    try:
        temp.chmod(existing.stat().st_mode & 0o777)
        temp.replace(existing)
    finally:
        temp.unlink(missing_ok=True)
    print("PASS: migrated only the overlong Propeller training RPM Release; old recipe saved")


def verify_full_patch_stack(tree, commit):
    """Verify every selected Yohaku patch applies with zero fuzz against the real fetched kernel tree."""
    with tempfile.TemporaryDirectory(prefix="yohaku-stack-check-") as temp:
        work = Path(temp)
        # Collect touched paths across all patches to keep check fast and exact
        paths = set()
        for name in PATCH_FILES:
            text = (ROOT / "sources" / name).read_text()
            for m in re.finditer(r"^\+\+\+ b/(.+)$", text, re.M):
                p = m.group(1)
                if p != "/dev/null":
                    paths.add(p)
            for m in re.finditer(r"^--- a/(.+)$", text, re.M):
                p = m.group(1)
                if p != "/dev/null":
                    paths.add(p)
        for rel in sorted(paths):
            proc = subprocess.run(
                ["git", "cat-file", "-e", f"{commit}:{rel}"],
                cwd=tree,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if proc.returncode == 0:
                target = work / rel
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(run("git", "show", f"{commit}:{rel}", cwd=tree, capture=True))
        for mode in ("gcc", "clang"):
            sandbox = work / ("mode-" + mode)
            shutil.copytree(work, sandbox, ignore=shutil.ignore_patterns("mode-*"))
            run("git", "init", "-q", cwd=sandbox)
            for name in PATCH_FILES:
                if name == "dkms-clang.patch" and mode == "gcc":
                    continue
                patch_file = str(ROOT / "sources" / name)
                run("git", "apply", "--check", patch_file, cwd=sandbox)
                subprocess.run(
                    ["patch", "-d", str(sandbox), "-p1", "--fuzz=0", "--silent", "-i", patch_file],
                    check=True,
                )


def fetch_archive(out, preimage):
    repo_url = os.environ.get("YOHAKU_GIT_MIRROR") or LOCK["kernel"]["repository"]
    with tempfile.TemporaryDirectory(prefix="yohaku-kernel-") as temp:
        tree = Path(temp)
        run("git", "init", "-q", cwd=tree)
        run("git", "fetch", "--depth=1", "--no-tags", repo_url, KERNEL, cwd=tree)
        got = run("git", "rev-parse", "FETCH_HEAD", cwd=tree, capture=True).decode().strip()
        check(got == KERNEL, f"Unexpected kernel commit: {got}")
        check(run("git", "show", f"{KERNEL}:{OGC_PATH}", cwd=tree, capture=True) == preimage, "Kernel preimage drift")
        for record in LOCK["shared_identical_files"]:
            data = run("git", "show", f"{KERNEL}:{record['path']}", cwd=tree, capture=True)
            check(blob(data) == record["blob"], "Shared-file fingerprint mismatch: " + record["path"])
        verify_full_patch_stack(tree, KERNEL)
        run("git", "archive", "--format=tar.gz", f"--prefix=linux-{KERNEL}/", "-o", str(out), KERNEL, cwd=tree)
        epoch = run("git", "show", "-s", "--format=%ct", KERNEL, cwd=tree, capture=True)
        (out.parent.parent / "source-date-epoch").write_bytes(epoch)


def stage_profiles(top, profile, afdo, prefix):
    check((afdo is not None) == (profile in AFDO_INPUT_PROFILES), "AutoFDO input required only for profile-consuming builds")
    check((prefix is not None) == (profile == "thinlto-propeller"), "Propeller prefix required only for final Propeller build")
    if profile not in PGO_PROFILES:
        return None
    inputs = {}

    def copy(source, name):
        path = Path(source).resolve()
        check(path.is_file() and path.stat().st_size > 0, "Missing or empty profile: " + str(path))
        data = path.read_bytes()
        (top / "SOURCES" / name).write_bytes(data)
        inputs[name] = hashlib.sha256(data).hexdigest()

    if afdo is not None:
        copy(afdo, "yohaku.afdo")
    if prefix is not None:
        copy(str(prefix) + "_cc_profile.txt", "yohaku_cc_profile.txt")
        copy(str(prefix) + "_ld_profile.txt", "yohaku_ld_profile.txt")
    manifest = {
        "profile": profile,
        "kernel_commit": KERNEL,
        "source_lock_sha256": hashlib.sha256((ROOT / "sources.lock.json").read_bytes()).hexdigest(),
        "inputs_sha256": inputs,
    }
    identity = hashlib.sha256(json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
    manifest["input_id"] = identity
    (top / "pgo-inputs.json").write_text(json.dumps(manifest, indent=2) + "\n")
    return identity if profile in AFDO_INPUT_PROFILES else None


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--topdir", required=True, type=Path)
    p.add_argument("--profile", choices=PROFILES, default="gcc")
    p.add_argument("--afdo-profile", type=Path)
    p.add_argument("--propeller-prefix", type=Path)
    p.add_argument("--fetch-source", action="store_true")
    args = p.parse_args()
    top = args.topdir.resolve()
    for sub in ("SOURCES", "SPECS", "BUILD", "BUILDROOT", "RPMS", "SRPMS"):
        (top / sub).mkdir(parents=True, exist_ok=True)
    input_id = stage_profiles(top, args.profile, args.afdo_profile, args.propeller_prefix)
    data = read_sources()
    before = data["sources/group_cpus.c.before"]
    ogc_patch = data["sources/ogc-group-cpus.patch"]
    check(before.endswith(b"\n") and ogc_patch.endswith(b"\n"), "Unexpected source format")
    for name in ("cachyos.config", *PATCH_FILES):
        (top / "SOURCES" / name).write_bytes(data["sources/" + name])
    patch_path = top / "SOURCES/ogc-group-cpus.patch"
    with tempfile.TemporaryDirectory(prefix="yohaku-patch-test-") as temp:
        path = Path(temp) / OGC_PATH
        path.parent.mkdir(parents=True)
        path.write_bytes(before)
        run("git", "init", "-q", cwd=temp)
        run("git", "apply", "--check", str(patch_path), cwd=temp)
        run("git", "apply", str(patch_path), cwd=temp)
        check(blob(path.read_bytes()) == OGC_POSTIMAGE, "Applied group_cpus.c differs from locked postimage")
    spec = make_spec(data["sources/cachyos-kernel.spec"], args.profile, input_id)
    (top / "SPECS/kernel-yohaku.spec").write_text(spec)
    if args.fetch_source:
        fetch_archive(top / "SOURCES/linux-source.tar.gz", before)
    shutil.copyfile(ROOT / "sources.lock.json", top / "sources.lock.json")
    print("PASS: source blob checks, exact patch preflight, spec generation")
    print("Profile:", args.profile, "| source:", KERNEL)
    print("Full RPM build and signed boot have not been validated by this command.")


if __name__ == "__main__":
    main()
