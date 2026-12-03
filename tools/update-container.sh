#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Disposable offline container only. Never run directly on the host.
set -euo pipefail
export LC_ALL=C
shopt -s nullglob
: "${KVER:?}" "${DRIVER_EVR:?}" "${KMOD_EVR:?}"
[[ ! -e /run/ostree-booted ]]
[[ -d /input && -d /output && -d /keys ]]
version="${DRIVER_EVR#*:}"
version="${version%%-*}"
[[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' akmod-nvidia-open)" == "$KMOD_EVR" ]]
[[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' xorg-x11-drv-nvidia)" == "$DRIVER_EVR" ]]
[[ -x "/usr/src/kernels/$KVER/scripts/sign-file" ]]

extract() {
    mkdir -p "$2"
    (cd "$2"; rpm2cpio "$1" | cpio -idm --quiet)
}

# Preserve package identity, scripts, dependency sets and file metadata.
# Only the EFI image content or one explicit compatibility Provides may change.
repack() (
    set -euo pipefail
    original="$1"; action="$2"; dest="$3"
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
    extract "$original" "$scratch/original"
    cp -a "$scratch/original" "$scratch/payload"
    if [[ "$action" == efi ]]; then
        mapfile -t images < <(find "$scratch/payload" -type f -name vmlinuz)
        [[ "${#images[@]}" -eq 1 ]]
        image="${images[0]}"
        sbsign --key /keys/efi.key --cert /keys/efi.crt --output "$scratch/signed" "$image"
        sbverify --cert /keys/efi.crt "$scratch/signed"
        cat "$scratch/signed" > "$image"
    fi
    rpmrebuild --batch --package --spec-only="$scratch/raw.spec" "$original"
    awk -v payload="$scratch/payload" -v action="$action" -v evr="$KMOD_EVR" '
        /^BuildRoot:/ {next}
        /^Name[[:space:]]*:/ {
            print
            if (action == "provide") print "Provides: nvidia-kmod = " evr
            names++
            next
        }
        /^%files([[:space:]]|$)/ {
            print "%global __spec_install_post %{nil}"
            print "%install -a"
            print "mkdir -p \"$RPM_BUILD_ROOT\""
            print "cp -a " payload "/. \"$RPM_BUILD_ROOT/\""
            print ""
            files++
        }
        files && action == "efi" && /\/COPYING"?[[:space:]]*$/ && !/%license/ {
            print "%license " $0
            next
        }
        {print}
        END {if (names != 1 || files != 1) exit 1}
    ' "$scratch/raw.spec" > "$scratch/repack.spec"
    rpmbuild -bb --define "_topdir $scratch/rpm" "$scratch/repack.spec"
    built=("$scratch"/rpm/RPMS/*/*.rpm)
    [[ "${#built[@]}" -eq 1 ]]
    result="${built[0]}"
    rpm -K --nosignature "$result"
    identity='%{NAME} %{EPOCHNUM} %{VERSION} %{RELEASE} %{ARCH}'
    [[ "$(rpm -qp --qf "$identity" "$original")" == "$(rpm -qp --qf "$identity" "$result")" ]]
    diff -u <({ rpm -qp --provides "$original"; if [[ "$action" == provide ]]; then echo "nvidia-kmod = $KMOD_EVR"; fi; } | sort -u) \
        <(rpm -qp --provides "$result" | sort -u)
    for flag in --requires --conflicts --obsoletes --recommends --suggests --supplements --enhances; do
        diff -u <(rpm -qp "$flag" "$original" | sort -u) <(rpm -qp "$flag" "$result" | sort -u)
    done
    for flag in --scripts --triggers; do
        diff -u <(rpm -qp "$flag" "$original") <(rpm -qp "$flag" "$result")
    done
    fmt='[%{FILENAMES}\t%{FILEMODES}\t%{FILEUSERNAME}\t%{FILEGROUPNAME}\t%{FILEFLAGS}\t%{FILELINKTOS}\n]'
    diff -u <(rpm -qp --qf "$fmt" "$original" | sort) <(rpm -qp --qf "$fmt" "$result" | sort)
    fmt='[%{FILENAMES}\t%{FILEDIGESTS}\n]'
    if [[ "$action" == efi ]]; then
        diff -u <(rpm -qp --qf "$fmt" "$original" | grep -v $'/vmlinuz\t' | sort) \
            <(rpm -qp --qf "$fmt" "$result" | grep -v $'/vmlinuz\t' | sort)
        extract "$result" "$scratch/verify"
        mapfile -t verified < <(find "$scratch/verify" -type f -name vmlinuz)
        [[ "${#verified[@]}" -eq 1 ]]
        cmp "$scratch/signed" "${verified[0]}"
        sbverify --cert /keys/efi.crt "${verified[0]}"
    else
        diff -u <(rpm -qp --qf "$fmt" "$original" | sort) <(rpm -qp --qf "$fmt" "$result" | sort)
    fi
    cp "$result" "$dest/"
)

core="/input/kernel-yohaku-core-$KVER.rpm"
rpm -K --nosignature "$core"
extract "$core" /tmp/config-verify
mapfile -t configs < <(find /tmp/config-verify -type f -name config)
[[ "${#configs[@]}" -eq 1 ]]
for option in MZEN4 CACHY SCHED_BORE SCHED_CLASS_EXT HZ_1000 MODULE_SIG MODULE_SIG_ALL MODULE_SIG_FORCE SECURITY_LOCKDOWN_LSM LOCK_DOWN_KERNEL_FORCE_INTEGRITY SECONDARY_TRUSTED_KEYRING INTEGRITY_MACHINE_KEYRING LOAD_UEFI_KEYS EFI EFI_STUB SECURITY_SELINUX BTRFS_FS FS_VERITY IMA IMA_APPRAISE IMA_ARCH_POLICY; do
    grep -qx "CONFIG_$option=y" "${configs[0]}"
done
for option in OVERLAY_FS DM_CRYPT DM_VERITY NTSYNC; do
    grep -Eq "^CONFIG_$option=(y|m)$" "${configs[0]}"
done
grep -qx CONFIG_LTO_NONE=y "${configs[0]}"
repack "$core" efi /output
for part in "" -modules -devel -devel-matched; do
    cp "/input/kernel-yohaku$part-$KVER.rpm" /output/
done

srpm="$(readlink -f /usr/src/akmods/nvidia-open-kmod.latest)"
[[ -f "$srpm" ]]
[[ "$(rpm -qp --qf '%{NAME}' "$srpm")" == nvidia-open-kmod ]]
[[ "$(rpm -qp --qf '%{VERSION}' "$srpm")" == "$version" ]]
[[ "$(rpm -qp --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' "$srpm")" == "$KMOD_EVR" ]]
rpmbuild \
    --define "_topdir /tmp/nvidia-build" \
    --define "kernels $KVER" \
    --define "_smp_mflags -j$(nproc)" \
    --define "_kmodtool_signmodules 1" \
    --define "_kmodtool_signmodules_pubkey /keys/public_key.der" \
    --define "_kmodtool_signmodules_privkey /keys/private_key.priv" \
    --rebuild "$srpm"
packages=(/tmp/nvidia-build/RPMS/*/kmod-nvidia-open-*.rpm)
[[ "${#packages[@]}" -eq 1 ]]
original="${packages[0]}"
rpm -K --nosignature "$original"
# Preserve the original build even when a later validation gate fails.
mkdir -p /output/unverified
cp "$original" /output/unverified/
if rpm -qp --provides "$original" | grep -Fx "nvidia-kmod = $KMOD_EVR" >/dev/null; then
    cp "$original" /output/
else
    rpm -q --requires xorg-x11-drv-nvidia | grep -E '^nvidia-kmod([[:space:]]|$)'
    rpm -q --provides xorg-x11-drv-nvidia | grep -E '^nvidia-open-kmod-common([[:space:]]|$)'
    rpm -qp --provides "$original" | grep -Fx "nvidia-open-kmod = $KMOD_EVR"
    repack "$original" provide /output
fi
final=(/output/kmod-nvidia-open-*.rpm)
[[ "${#final[@]}" -eq 1 ]]
extract "${final[0]}" /tmp/verify
for name in nvidia nvidia-drm nvidia-modeset nvidia-uvm nvidia-peermem; do
    mapfile -t modules < <(find /tmp/verify -type f -name "$name.ko*")
    [[ "${#modules[@]}" -eq 1 ]]
    module="${modules[0]}"
    license="$(modinfo -F license "$module")"
    case "$name" in
        nvidia-peermem) [[ "$license" == "Dual BSD/GPL" ]] ;;
        *) [[ "$license" == "Dual MIT/GPL" ]] ;;
    esac
    vermagic="$(modinfo -F vermagic "$module")"
    [[ "${vermagic%% *}" == "$KVER" ]]
    [[ "$(modinfo -F version "$module")" == "$version" ]]
    [[ -n "$(modinfo -F sig_key "$module")" ]]
    python3 /tools/verify-module-signature.py "$module" /keys/public_key.der
    echo "PASS: $name"
done
[[ "$(find /tmp/verify -type f -name 'nvidia*.ko*' | wc -l)" -eq 5 ]]
for p in /output/*.rpm; do rpm -K --nosignature "$p"; done
(cd /output; sha256sum *.rpm > SHA256SUMS; sha256sum -c SHA256SUMS)
echo "PASS: local EFI and NVIDIA bundle"
