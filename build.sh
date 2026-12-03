#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Run in a disposable Fedora 45 build environment, never on the Kinoite host.
set -euo pipefail
cd "$(dirname "$0")"
. /etc/os-release
[[ "$ID" == fedora && "$VERSION_ID" == 45 ]] || { echo "Fedora 45 build environment required"; exit 1; }
profile="${1:-gcc}"
top="$(realpath -m "${2:-$PWD/out}")"
if [[ "$profile" != gcc && "$profile" != thinlto ]]; then
    echo "Unsupported compiler profile: $profile" >&2; exit 1
fi
# Resolve build dependencies and check the compression toolchain before fetching Linux.
dnf -y --refresh distro-sync
python3 prepare.py --topdir "$top" --profile "$profile"
spec="$top/SPECS/kernel-yohaku.spec"
dnf -y builddep "$spec"
packages=(zstd libzstd libzstd-devel)
if [[ -n "${CCACHE_DIR:-}" ]]; then packages+=(ccache); fi
dnf -y install "${packages[@]}"
dnf -y distro-sync zstd libzstd libzstd-devel

# DNF may update a library without its CLI. Verify the final installed versions
# and both compression paths used by Kbuild and the RPM spec.
rpm -q "${packages[@]}" gcc | tee "$top/build-environment.txt"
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

python3 prepare.py --topdir "$top" --profile "$profile" --fetch-source
KBUILD_BUILD_TIMESTAMP="$(date -u -d "@$(<"$top/source-date-epoch")" '+%Y-%m-%d %H:%M:%S UTC')"
export KBUILD_BUILD_TIMESTAMP
args=(--define "_topdir $top" --define "_smp_mflags -j$(nproc)")
testdir=""
cleanup() {
    if [[ -n "$testdir" ]]; then rm -rf "$testdir"; fi
    if [[ -n "${CCACHE_DIR:-}" ]]; then ccache --show-stats || true; fi
}
trap cleanup EXIT
if [[ -n "${CCACHE_DIR:-}" ]]; then
    export CCACHE_MAXSIZE=3G CCACHE_COMPILERCHECK=content
    mkdir -p "$CCACHE_DIR"
    ccache --zero-stats
    compiler=gcc
    if [[ "$profile" == thinlto ]]; then compiler=clang; fi
    args+=(--define "_yohaku_cc CC=\"ccache $compiler\"")
fi
# Full compilation; neither NVIDIA proprietary nor Open modules are installed on the host.
rpmbuild -ba "${args[@]}" "$spec"
find "$top/RPMS" -type f -name '*.rpm' -print
core="$(find "$top/RPMS" -type f -name 'kernel-yohaku*-core-*.rpm' -print -quit)"
[[ -n "$core" ]] || { echo "Kernel core RPM absent"; exit 1; }
testdir="$(mktemp -d)"
( cd "$testdir"; rpm2cpio "$core" | cpio -idm --quiet )
config="$(find "$testdir" -type f -name config -print -quit)"
[[ -n "$config" ]]
for cfg in MZEN4 SCHED_BORE SCHED_CLASS_EXT MODULE_SIG_FORCE SECURITY_SELINUX LOCK_DOWN_KERNEL_FORCE_INTEGRITY; do
    grep -qx "CONFIG_$cfg=y" "$config"
done
cp "$config" "$top/verified-kernel.config"
find "$top/RPMS" "$top/SRPMS" -type f -name '*.rpm' -print0 | sort -z | xargs -0 sha256sum > "$top/SHA256SUMS"
echo "PASS: full build, RPM presence and required kernel config"
echo "EXPERIMENTAL: no trusted EFI signature, NVIDIA Open build or real-machine boot test yet."
