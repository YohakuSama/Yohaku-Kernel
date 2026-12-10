#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Offline build/package container. No private keys may be mounted.
set -euo pipefail
export LC_ALL=C
shopt -s nullglob
: "${KVER:?}"
KERNEL_ONLY="${KERNEL_ONLY:-0}"
[[ "$KERNEL_ONLY" == 0 || "$KERNEL_ONLY" == 1 ]]
if [[ "$KERNEL_ONLY" == 0 ]]; then
    : "${DRIVER_EVR:?}" "${KMOD_EVR:?}"
else
    KMOD_EVR=""
    [[ "${LEGION_ENABLED:-0}" == 0 ]]
fi
KERNEL_BASE="${KERNEL_BASE:-kernel-yohaku}"
case "$KERNEL_BASE" in kernel-yohaku|kernel-yohaku-lto|kernel-yohaku-afdo-train-lto|kernel-yohaku-afdo-lto|kernel-yohaku-propeller-train-lto|kernel-yohaku-propeller-lto) ;; *) exit 1;; esac
NVIDIA_AKMOD="${NVIDIA_AKMOD:-akmod-nvidia-open}"
case "$NVIDIA_AKMOD" in
    akmod-nvidia-open) nvidia_source=nvidia-open-kmod; nvidia_pkg=kmod-nvidia-open; open_flags=();;
    akmod-nvidia) nvidia_source=nvidia-kmod; nvidia_pkg=kmod-nvidia; open_flags=(--with kmod_nvidia_open);;
    *) exit 1;;
esac
LEGION_ENABLED="${LEGION_ENABLED:-0}"
[[ ! -e /run/ostree-booted ]]
phase="${1:?Specify prepare or package}"
[[ "$phase" == prepare || "$phase" == package ]]
[[ -d /input && -d /prepared && ! -e /keys ]]
nvidia_names=(nvidia nvidia-drm nvidia-modeset nvidia-uvm nvidia-peermem)
if [[ "$KERNEL_ONLY" == 0 ]]; then
    version="${DRIVER_EVR#*:}"
    version="${version%%-*}"
    [[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' "$NVIDIA_AKMOD")" == "$KMOD_EVR" ]]
    [[ "$(rpm -q --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' xorg-x11-drv-nvidia)" == "$DRIVER_EVR" ]]
    [[ -x "/usr/src/kernels/$KVER/scripts/sign-file" ]]
fi

extract() {
    mkdir -p "$2"
    (cd "$2"; rpm2cpio "$1" | cpio -idm --quiet)
}

read_module() {
    case "$1" in
        *.ko) cat "$1";;
        *.ko.xz) xz -dc "$1";;
        *.ko.gz) gzip -dc "$1";;
        *.ko.zst) zstd -qdc "$1";;
        *) return 1;;
    esac
}

write_module() {
    case "$2" in
        *.ko) cat "$1" > "$2";;
        *.ko.xz) xz -c "$1" > "$2";;
        *.ko.gz) gzip -n -c "$1" > "$2";;
        *.ko.zst) zstd -q -c "$1" > "$2";;
        *) return 1;;
    esac
}

# Preserve package identity, scripts, dependency sets and file metadata.
# Only signed payloads and the explicit compatibility Provides may change.
repack() (
    set -euo pipefail
    original="$1"; action="$2"; dest="$3"; add_provide="${4:-0}"
    scratch="$(mktemp -d)"
    trap 'rm -rf -- "$scratch"' EXIT
    extract "$original" "$scratch/original"
    cp -a "$scratch/original" "$scratch/payload"
    : > "$scratch/changed"
    if [[ "$action" == efi ]]; then
        mapfile -t images < <(find "$scratch/payload" -type f -name vmlinuz)
        [[ "${#images[@]}" -eq 1 ]]
        image="${images[0]}"
        cmp "$image" /prepared/unsigned/vmlinuz
        sbverify --cert /certs/efi.crt /signed/vmlinuz
        cat /signed/vmlinuz > "$image"
        printf '/%s\n' "${image#"$scratch/payload/"}" >> "$scratch/changed"
    elif [[ "$action" == nvidia ]]; then
        for name in "${nvidia_names[@]}"; do
            mapfile -t modules < <(find "$scratch/payload" -type f -name "$name.ko*")
            [[ "${#modules[@]}" -eq 1 ]]
            module="${modules[0]}"
            read_module "$module" | cmp - "/prepared/unsigned/$name.ko"
            python3 /tools/verify-module-signature.py "/signed/$name.ko" /certs/public_key.der
            write_module "/signed/$name.ko" "$module"
            printf '/%s\n' "${module#"$scratch/payload/"}" >> "$scratch/changed"
        done
    else
        exit 1
    fi
    rpmrebuild --batch --package --spec-only="$scratch/raw.spec" "$original"
    awk -v payload="$scratch/payload" -v action="$action" -v add_provide="$add_provide" -v evr="$KMOD_EVR" '
        /^BuildRoot:/ {next}
        /^Name[[:space:]]*:/ {
            print
            if (add_provide == 1) print "Provides: nvidia-kmod = " evr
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
    diff -u <({ rpm -qp --provides "$original"; if [[ "$add_provide" == 1 ]]; then echo "nvidia-kmod = $KMOD_EVR"; fi; } | sort -u) \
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
    other_digests() {
        rpm -qp --qf "$fmt" "$1" | awk -F '\t' 'NR==FNR {skip[$0]=1;next} !($1 in skip)' "$scratch/changed" - | sort
    }
    diff -u <(other_digests "$original") <(other_digests "$result")
    if [[ "$action" == efi ]]; then
        extract "$result" "$scratch/verify"
        mapfile -t verified < <(find "$scratch/verify" -type f -name vmlinuz)
        [[ "${#verified[@]}" -eq 1 ]]
        cmp /signed/vmlinuz "${verified[0]}"
        sbverify --cert /certs/efi.crt "${verified[0]}"
    fi
    cp "$result" "$dest/"
)

core="/input/${KERNEL_BASE}-core-$KVER.rpm"
rpm -K --nosignature "$core"
extract "$core" /tmp/config-verify
mapfile -t configs < <(find /tmp/config-verify -type f -name config)
[[ "${#configs[@]}" -eq 1 ]]
for option in MZEN4 CACHY SCHED_BORE SCHED_CLASS_EXT SCHED_CACHE TCP_CONG_BBR3 DEFAULT_BBR3 CRYPTO_AES_NI_INTEL NTSYNC HZ_1000 MODULE_SIG MODULE_SIG_ALL MODULE_SIG_FORCE SECURITY_LOCKDOWN_LSM LOCK_DOWN_KERNEL_FORCE_INTEGRITY SECONDARY_TRUSTED_KEYRING INTEGRITY_MACHINE_KEYRING LOAD_UEFI_KEYS EFI EFI_STUB SECURITY_SELINUX BTRFS_FS FS_VERITY IMA IMA_APPRAISE IMA_ARCH_POLICY; do
    grep -qx "CONFIG_$option=y" "${configs[0]}"
done
for disabled_opt in ZSWAP_DEFAULT_ON LOCALVERSION_AUTO SLAB_MERGE_DEFAULT; do
    grep -qx "# CONFIG_$disabled_opt is not set" "${configs[0]}"
done
for option in OVERLAY_FS DM_CRYPT DM_VERITY; do
    grep -Eq "^CONFIG_$option=(y|m)$" "${configs[0]}"
done
if [[ "$KERNEL_BASE" == "kernel-yohaku" ]]; then
    grep -qx 'CONFIG_CC_IS_GCC=y' "${configs[0]}"
    grep -qx 'CONFIG_LTO_NONE=y' "${configs[0]}"
    is_clang=0
else
    grep -qx 'CONFIG_CC_IS_CLANG=y' "${configs[0]}"
    grep -qx 'CONFIG_LTO_CLANG_THIN=y' "${configs[0]}"
    is_clang=1
fi
case "$KERNEL_BASE" in
    kernel-yohaku-afdo*|kernel-yohaku-propeller*) grep -qx "CONFIG_AUTOFDO_CLANG=y" "${configs[0]}";;
esac
case "$KERNEL_BASE" in
    kernel-yohaku-propeller*) grep -qx "CONFIG_PROPELLER_CLANG=y" "${configs[0]}";;
esac
if [[ "$KERNEL_ONLY" == 1 ]]; then
    grep -qx 'CONFIG_DRM_NOUVEAU=m' "${configs[0]}"
    grep -qx 'CONFIG_DRM_AMDGPU=m' "${configs[0]}"
    rpm -qpl "/input/${KERNEL_BASE}-modules-$KVER.rpm" > /tmp/modules-files
    grep -Eq '/nouveau\.ko(\.(xz|gz|zst))?$' /tmp/modules-files
    grep -Eq '/amdgpu\.ko(\.(xz|gz|zst))?$' /tmp/modules-files
fi
if [[ "$phase" == prepare ]]; then
    [[ ! -e /signed && ! -e /certs && ! -e /output ]]
    mkdir /prepared/unsigned
    mapfile -t images < <(find /tmp/config-verify -type f -name vmlinuz)
    [[ "${#images[@]}" -eq 1 ]]
    cp "${images[0]}" /prepared/unsigned/vmlinuz
    if [[ "$KERNEL_ONLY" == 1 ]]; then
        echo "PASS: kernel-only EFI extraction, Nouveau and AMDGPU package paths"
        exit 0
    fi
srpm="$(readlink -f "/usr/src/akmods/$nvidia_source.latest")"
[[ -f "$srpm" ]]
[[ "$(rpm -qp --qf '%{NAME}' "$srpm")" == "$nvidia_source" ]]
[[ "$(rpm -qp --qf '%{VERSION}' "$srpm")" == "$version" ]]
[[ "$(rpm -qp --qf '%{EPOCH}:%{VERSION}-%{RELEASE}' "$srpm")" == "$KMOD_EVR" ]]
smp_mflags="-j$(nproc)"
if [[ "$is_clang" -eq 1 ]]; then
    export LLVM=1 LLVM_IAS=1 CC=clang CXX=clang++ LD=ld.lld
    smp_mflags="-j$(nproc) LLVM=1 LLVM_IAS=1 CC=clang CXX=clang++ LD=ld.lld"
fi
rpmbuild \
    --define "_topdir /tmp/nvidia-build" \
    --define "kernels $KVER" \
    --define "_smp_mflags $smp_mflags" \
    --define "_kmodtool_signmodules 0" \
    "${open_flags[@]}" \
    --rebuild "$srpm"
packages=(/tmp/nvidia-build/RPMS/*/"$nvidia_pkg-$KVER"-*.rpm)
[[ "${#packages[@]}" -eq 1 ]]
original="${packages[0]}"
[[ "$(rpm -qp --qf '%{NAME}' "$original")" == "$nvidia_pkg-$KVER" ]]
[[ "$(rpm -qp --qf '%{EPOCHNUM}:%{VERSION}-%{RELEASE}' "$original")" == "$KMOD_EVR" ]]
rpm -K --nosignature "$original"
    cp "$original" /prepared/nvidia.rpm
    extract "$original" /tmp/unsigned-nvidia
    for name in "${nvidia_names[@]}"; do
        mapfile -t modules < <(find /tmp/unsigned-nvidia -type f -name "$name.ko*")
        [[ "${#modules[@]}" -eq 1 ]]
        module="${modules[0]}"
        [[ -z "$(modinfo -F signer "$module")" ]]
        case "$name" in
            nvidia-peermem) [[ "$(modinfo -F license "$module")" == "Dual BSD/GPL" ]];;
            *) [[ "$(modinfo -F license "$module")" == "Dual MIT/GPL" ]];;
        esac
        vermagic="$(modinfo -F vermagic "$module")"
        [[ "${vermagic%% *}" == "$KVER" ]]
        [[ "$(modinfo -F version "$module")" == "$version" ]]
        read_module "$module" > "/prepared/unsigned/$name.ko"
    done
    [[ "$(find /tmp/unsigned-nvidia -type f -name 'nvidia*.ko*' | wc -l)" -eq 5 ]]
if [[ "$LEGION_ENABLED" == "1" ]]; then
    : "${LEGION_VERSION:?}" "${LEGION_COMMIT:?}"
    [[ -f /input/legion-source.tar ]]
    legion_work="/tmp/legion-build"
    mkdir -p "$legion_work"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS,src}
    tar -xf /input/legion-source.tar -C "$legion_work/src"
    headers="/usr/src/kernels/$KVER"
    [[ "$(cat "$headers/include/config/kernel.release")" == "$KVER" ]]
    if [[ "$is_clang" -eq 1 ]]; then
        make -j"$(nproc)" -C "$headers" M="$legion_work/src/kernel_module" LLVM=1 LLVM_IAS=1 CC=clang LD=ld.lld modules
    else
        make -j"$(nproc)" -C "$headers" M="$legion_work/src/kernel_module" LLVM= modules
    fi
    legion_ko="$legion_work/SOURCES/legion-laptop.ko"
    cp "$legion_work/src/kernel_module/legion-laptop.ko" "$legion_ko"
    [[ "$(modinfo -F name "$legion_ko")" == "legion_laptop" ]]
    [[ "$(modinfo -F license "$legion_ko")" == "GPL" ]]
    legion_vermagic="$(modinfo -F vermagic "$legion_ko")"
    [[ "${legion_vermagic%% *}" == "$KVER" ]]
    [[ -z "$(modinfo -F signer "$legion_ko")" ]]
    cp "$legion_ko" /prepared/unsigned/legion-laptop.ko
    cp "$legion_work/src/LICENSE" /prepared/legion-LICENSE
fi
    echo "PASS: unsigned driver build and EFI extraction"
    exit 0
fi

[[ -d /signed && -d /certs && -d /output ]]
repack "$core" efi /output
for part in "" -modules -devel -devel-matched; do
    cp "/input/${KERNEL_BASE}${part}-$KVER.rpm" /output/
done
if [[ "$KERNEL_ONLY" == 1 ]]; then
    for p in /output/*.rpm; do rpm -K --nosignature "$p"; done
    (cd /output; sha256sum *.rpm > SHA256SUMS; sha256sum -c SHA256SUMS)
    echo "PASS: verified kernel-only EFI bundle (no external modules)"
    exit 0
fi
original=/prepared/nvidia.rpm
rpm -K --nosignature "$original"
add_provide=0
if ! rpm -qp --provides "$original" | grep -Fx "nvidia-kmod = $KMOD_EVR" >/dev/null; then
    [[ "$NVIDIA_AKMOD" == akmod-nvidia-open ]]
    rpm -q --requires xorg-x11-drv-nvidia | grep -E '^nvidia-kmod([[:space:]]|$)'
    rpm -q --provides xorg-x11-drv-nvidia | grep -E '^nvidia-open-kmod-common([[:space:]]|$)'
    rpm -qp --provides "$original" | grep -Fx "nvidia-open-kmod = $KMOD_EVR"
    add_provide=1
fi
repack "$original" nvidia /output "$add_provide"
final=(/output/"$nvidia_pkg-$KVER"-*.rpm)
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
    python3 /tools/verify-module-signature.py "$module" /certs/public_key.der
    read_module "$module" | cmp - "/signed/$name.ko"
    echo "PASS: $name"
done
[[ "$(find /tmp/verify -type f -name 'nvidia*.ko*' | wc -l)" -eq 5 ]]

if [[ "$LEGION_ENABLED" == "1" ]]; then
    : "${LEGION_VERSION:?}" "${LEGION_COMMIT:?}"
    legion_work=/tmp/legion-package
    mkdir -p "$legion_work"/{BUILD,BUILDROOT,RPMS,SOURCES,SPECS,SRPMS}
    legion_ko="$legion_work/SOURCES/legion-laptop.ko"
    cp /signed/legion-laptop.ko "$legion_ko"
    cp /prepared/legion-LICENSE "$legion_work/SOURCES/LICENSE"
    [[ "$(modinfo -F name "$legion_ko")" == "legion_laptop" ]]
    [[ "$(modinfo -F license "$legion_ko")" == "GPL" ]]
    legion_vermagic="$(modinfo -F vermagic "$legion_ko")"
    [[ "${legion_vermagic%% *}" == "$KVER" ]]
    python3 /tools/verify-module-signature.py "$legion_ko" /certs/public_key.der
    short_commit="${LEGION_COMMIT:0:8}"
    cat > "$legion_work/SPECS/legion.spec" <<'SPEC'
%global debug_package %{nil}
%global __os_install_post %{nil}
%global _build_id_links none
%global _binary_filedigest_algorithm 8
Name: kmod-legion-laptop-%{target_kernel}
Version: %{legion_version}
Release: 2.git%{legion_short}%{?dist}
Summary: Locally signed Lenovo Legion Linux kernel module for Yohaku Kernel
License: GPL-2.0-only
URL: https://github.com/johnfanv2/LenovoLegionLinux
Source0: legion-laptop.ko
Source1: LICENSE
AutoReqProv: no
Provides: installonlypkg(kernel-module)
Provides: legion-laptop-kmod = %{version}-%{release}
Requires: kernel-uname-r = %{target_kernel}
Requires: kmod
Conflicts: kmod-legion-laptop-yohaku
Conflicts: akmod-legion-laptop

%description
Signed Lenovo Legion Linux platform driver matched to kernel %{target_kernel},
including deterministic WMI probe ordering ahead of lenovo_wmi_gamezone.

%install
install -D -m 0644 %{SOURCE0} %{buildroot}/usr/lib/modules/%{target_kernel}/extra/legion-laptop/legion-laptop.ko
install -d %{buildroot}/usr/lib/modules-load.d %{buildroot}/usr/lib/modprobe.d
printf 'legion_laptop\n' > %{buildroot}/usr/lib/modules-load.d/legion.conf
printf '# Ensure legion_laptop claims Legion WMI GameZone before lenovo_wmi_gamezone\nsoftdep lenovo_wmi_gamezone pre: legion_laptop\n' > %{buildroot}/usr/lib/modprobe.d/legion-laptop.conf
install -D -m 0644 %{SOURCE1} %{buildroot}/usr/share/licenses/%{name}/LICENSE

%post
/usr/sbin/depmod -a %{target_kernel}

%postun
if [ -d /usr/lib/modules/%{target_kernel} ]; then
    /usr/sbin/depmod -a %{target_kernel}
fi

%files
/usr/lib/modules/%{target_kernel}/extra/legion-laptop/legion-laptop.ko
/usr/lib/modules-load.d/legion.conf
/usr/lib/modprobe.d/legion-laptop.conf
%license /usr/share/licenses/%{name}/LICENSE
SPEC
    rpmbuild -bb \
        --define "_topdir $legion_work" \
        --define "target_kernel $KVER" \
        --define "legion_version $LEGION_VERSION" \
        --define "legion_short $short_commit" \
        --define "dist .fc45" \
        "$legion_work/SPECS/legion.spec"
    legion_rpms=("$legion_work"/RPMS/*/kmod-legion-laptop-*.rpm)
    [[ "${#legion_rpms[@]}" -eq 1 ]]
    legion_pkg="${legion_rpms[0]}"
    rpm -K --nosignature "$legion_pkg"
    expected_ko_sha="$(sha256sum "$legion_ko" | awk '{print $1}')"
    packaged_ko_sha="$(rpm -qp --qf '[%{FILENAMES}\t%{FILEDIGESTS}\n]' "$legion_pkg" | awk -F '\t' '$1 ~ /\/legion-laptop\.ko$/ {print $2}')"
    [[ "$expected_ko_sha" == "$packaged_ko_sha" ]]
    cp "$legion_pkg" /output/
    echo "PASS: legion_laptop signed and packaged"
fi

for p in /output/*.rpm; do rpm -K --nosignature "$p"; done
(cd /output; sha256sum *.rpm > SHA256SUMS; sha256sum -c SHA256SUMS)
echo "PASS: verified local EFI, NVIDIA Open, and platform kmod bundle"
