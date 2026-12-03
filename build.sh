#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Run in a disposable Fedora 45 build environment, never on the Kinoite host.
set -euo pipefail
cd "$(dirname "$0")"
. /etc/os-release
[[ "$ID" == fedora && "$VERSION_ID" == 45 ]] || { echo "Fedora 45 build environment required"; exit 1; }
profile="${1:-gcc}"
top="$(realpath -m "${2:-$PWD/out}")"
python3 prepare.py --topdir "$top" --profile "$profile" --fetch-source
spec="$top/SPECS/kernel-yohaku.spec"
dnf -y builddep "$spec"
rpm -q gcc
# Full compilation; neither NVIDIA proprietary nor Open modules are installed on the host.
rpmbuild -ba --define "_topdir $top" --define "_smp_mflags -j$(nproc)" "$spec"
find "$top/RPMS" -type f -name '*.rpm' -print
core="$(find "$top/RPMS" -type f -name 'kernel-yohaku*-core-*.rpm' -print -quit)"
[[ -n "$core" ]] || { echo "Kernel core RPM absent"; exit 1; }
testdir="$(mktemp -d)"
trap 'rm -rf "$testdir"' EXIT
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
