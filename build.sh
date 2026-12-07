#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Run in a disposable Fedora 45 build environment, never on the Kinoite host.
set -euo pipefail
cd "$(dirname "$0")"
[[ ! -e /run/ostree-booted ]] || { echo "Refusing to build directly on an Atomic host; use a Fedora 45 container" >&2; exit 1; }
. /etc/os-release
[[ "$ID" == fedora && "$VERSION_ID" == 45 ]] || { echo "Fedora 45 build environment required"; exit 1; }
profile="${1:-gcc}"
top="$(realpath -m "${2:-$PWD/out}")"
prepare_args=(--topdir "$top" --profile "$profile")
case "$profile" in
    gcc|thinlto|thinlto-afdo-train)
        [[ $# -le 2 ]] || { echo "Unexpected profile arguments" >&2; exit 1; };;
    thinlto-afdo|thinlto-propeller-train)
        [[ $# -eq 3 && -s "$3" ]] || { echo "AutoFDO profile required" >&2; exit 1; }
        prepare_args+=(--afdo-profile "$(realpath "$3")");;
    thinlto-propeller)
        [[ $# -eq 4 && -s "$3" && -s "${4}_cc_profile.txt" && -s "${4}_ld_profile.txt" ]] || {
            echo "AutoFDO profile and both Propeller files required" >&2; exit 1;
        }
        prepare_args+=(--afdo-profile "$(realpath "$3")" --propeller-prefix "$(realpath -m "$4")");;
    *) echo "Unsupported compiler profile: $profile" >&2; exit 1;;
esac
if [[ "$profile" == thinlto-afdo || "$profile" == thinlto-propeller* ]]; then
    [[ -z "${CCACHE_DIR:-}" ]] || { echo "Unset CCACHE_DIR for profile-consuming builds" >&2; exit 1; }
fi
if [[ -e "$top" && ! -d "$top" ]]; then
    echo "Output must be a directory" >&2; exit 1
fi
if [[ -d "$top" && -n "$(find "$top" -mindepth 1 -maxdepth 1 -print -quit)" ]]; then
    echo "Every build requires an empty output directory" >&2; exit 1
fi
# Resolve build dependencies and check the compression toolchain before fetching Linux.
if [[ "${YOHAKU_SKIP_DISTRO_SYNC:-0}" != 1 ]]; then
    dnf -y --refresh distro-sync
fi
python3 prepare.py "${prepare_args[@]}"
# Freeze compiler inputs at preparation time, rather than rereading mutable
# files supplied by the caller after dependency resolution.
case "$profile" in
    thinlto-afdo|thinlto-propeller-train|thinlto-propeller)
        prepare_args=(--topdir "$top" --profile "$profile" --afdo-profile "$top/SOURCES/yohaku.afdo")
        if [[ "$profile" == thinlto-propeller ]]; then
            prepare_args+=(--propeller-prefix "$top/SOURCES/yohaku")
        fi
        cp "$top/pgo-inputs.json" "$top/pgo-inputs.initial.json";;
esac
spec="$top/SPECS/kernel-yohaku.spec"
if [[ "${YOHAKU_SKIP_BUILDDEP:-0}" != 1 ]]; then
    dnf -y builddep "$spec"
    packages=(zstd libzstd libzstd-devel)
    if [[ -n "${CCACHE_DIR:-}" ]]; then packages+=(ccache); fi
    dnf -y install "${packages[@]}"
    dnf -y distro-sync zstd libzstd libzstd-devel
else
    packages=(zstd libzstd libzstd-devel)
    if [[ -n "${CCACHE_DIR:-}" ]]; then packages+=(ccache); fi
fi

# DNF may update a library without its CLI. Verify the final installed versions
# and both compression paths used by Kbuild and the RPM spec.
rpm -q "${packages[@]}" gcc clang lld llvm rust | tee "$top/build-environment.txt"
if [[ "$profile" != gcc ]]; then
    clang --version | tee -a "$top/build-environment.txt"
    ld.lld --version | tee -a "$top/build-environment.txt"
    rustc --version | tee -a "$top/build-environment.txt"
fi
if [[ -f "$top/pgo-inputs.initial.json" ]]; then
    # Reject unreadable or empty sample profiles before the long compile.
    llvm-profdata show --sample "$top/SOURCES/yohaku.afdo" > "$top/afdo-profile-summary.txt"
    test -s "$top/afdo-profile-summary.txt"
fi
versions="$(rpm -q --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}.%{ARCH}\n' zstd libzstd libzstd-devel)"
if [[ "$(printf '%s\n' "$versions" | sort -u | wc -l)" -ne 1 ]]; then
    echo "ZSTD package versions differ after distro-sync; aborting before compilation." >&2
    dnf repoquery --available zstd libzstd libzstd-devel || true
    exit 1
fi
zstd --version
probe="yohaku-zstd-preflight"
for codec in kernel symvers; do
    if [[ "$codec" == kernel ]]; then
        result="$(printf %s "$probe" | zstd -q -T0 --ultra -22 -c | zstd -q -dc)"
    else
        result="$(printf %s "$probe" | zstdmt -q -19 -c | zstd -q -dc)"
    fi
    [[ "$result" == "$probe" ]] || { echo "ZSTD $codec round-trip failed" >&2; exit 1; }
done
echo "PASS: matched ZSTD versions and compression/decompression preflight"

python3 prepare.py "${prepare_args[@]}" --fetch-source
if [[ -f "$top/pgo-inputs.initial.json" ]]; then
    cmp "$top/pgo-inputs.initial.json" "$top/pgo-inputs.json" || {
        echo "Profile inputs changed during preparation" >&2; exit 1;
    }
fi
KBUILD_BUILD_TIMESTAMP="$(date -u -d "@$(<"$top/source-date-epoch")" '+%Y-%m-%d %H:%M:%S UTC')"
export KBUILD_BUILD_TIMESTAMP
jobs="${YOHAKU_JOBS:-$(nproc)}"
args=(--define "_topdir $top" --define "_smp_mflags -j$jobs")
testdir=""
cleanup() {
    if [[ -n "$testdir" ]]; then rm -rf "$testdir"; fi
    if [[ -n "${CCACHE_DIR:-}" ]]; then ccache --show-stats || true; fi
}
trap cleanup EXIT
if [[ -n "${CCACHE_DIR:-}" ]]; then
    export CCACHE_MAXSIZE="${CCACHE_MAXSIZE:-3G}" CCACHE_COMPILERCHECK=content
    mkdir -p "$CCACHE_DIR"
    ccache --zero-stats
    compiler=gcc
    if [[ "$profile" != gcc ]]; then compiler=clang; fi
    args+=(--define "_yohaku_cc CC=\"ccache $compiler\"")
fi
# Full compilation; neither NVIDIA proprietary nor Open modules are installed on the host.
rpmbuild -ba "${args[@]}" "$spec"
find "$top/RPMS" -type f -name '*.rpm' -print
mapfile -d '' -t cores < <(find "$top/RPMS" -type f -name 'kernel-yohaku*-core-*.rpm' -print0)
[[ ${#cores[@]} -eq 1 ]] || { echo "Expected exactly one kernel core RPM"; exit 1; }
core="${cores[0]}"
if [[ -f "$top/pgo-inputs.initial.json" ]]; then
    # Verify private PGO profiles are excluded from SRPM/NOSRPM CPIO payloads via NoSource.
    for srpm in "$top"/SRPMS/*.rpm; do
        rpm2cpio "$srpm" | cpio -t --quiet > "$top/srpm-payload-list.txt"
        if grep -Eq '(^|/)yohaku(\.afdo|_(cc|ld)_profile\.txt)$' "$top/srpm-payload-list.txt"; then
            echo "Private PGO profile leaked into SRPM payload: $srpm" >&2
            exit 1
        fi
        rm "$top/srpm-payload-list.txt"
    done
fi
testdir="$(mktemp -d)"
( cd "$testdir"; rpm2cpio "$core" | cpio -idm --quiet )
config="$(find "$testdir" -type f -name config -print -quit)"
[[ -n "$config" ]]
for cfg in MZEN4 CACHY SCHED_BORE SCHED_CLASS_EXT SCHED_CACHE TCP_CONG_BBR3 DEFAULT_BBR3 CRYPTO_AES_NI_INTEL NTSYNC AMD_IOMMU_IOMMUFD DEFAULT_SECURITY_SELINUX MODULE_SIG_FORCE SECURITY_SELINUX LOCK_DOWN_KERNEL_FORCE_INTEGRITY; do
    grep -qx "CONFIG_$cfg=y" "$config"
done
for disabled_cfg in ZSWAP_DEFAULT_ON LOCALVERSION_AUTO SLAB_MERGE_DEFAULT; do
    grep -qx "# CONFIG_$disabled_cfg is not set" "$config"
done
grep -qx 'CONFIG_ANON_MIN_RATIO=15' "$config"
cp "$config" "$top/verified-kernel.config"
if [[ "$profile" != gcc ]]; then
    grep -qx 'CONFIG_LTO_CLANG_THIN=y' "$config"
else
    grep -qx 'CONFIG_LTO_NONE=y' "$config"
fi
if [[ "$profile" == thinlto-* ]]; then
    grep -qx 'CONFIG_AUTOFDO_CLANG=y' "$config"
    grep -qx 'CONFIG_DEBUG_INFO_DWARF5=y' "$config"
    if [[ "$profile" == thinlto-propeller* ]]; then
        grep -qx 'CONFIG_PROPELLER_CLANG=y' "$config"
    fi
    test -s "$top/pgo-vmlinux"
    readelf -n "$top/pgo-vmlinux" | grep 'Build ID:' > "$top/pgo-build-id.txt"
    rpm -qp --qf '%{VERSION}-%{RELEASE}.%{ARCH}\n' "$core" > "$top/pgo-kernel-release.txt"
    zstd -q -T0 -3 --rm "$top/pgo-vmlinux"
    (cd "$top"; sha256sum pgo-vmlinux.zst pgo-inputs.json pgo-build-id.txt pgo-kernel-release.txt verified-kernel.config build-environment.txt > PGO-SHA256SUMS)
fi
(cd "$top"; find RPMS SRPMS -type f -name '*.rpm' -print0 | sort -z | xargs -0 sha256sum > SHA256SUMS)
echo "PASS: full build, RPM presence and required kernel config"
echo "Unsigned build output ready for local owner-key EFI signing + NVIDIA Open & Legion module bundling."
