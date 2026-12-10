#!/usr/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Optional Lenovo 82WM workaround, not a kernel or firmware fix.
# systemd system-sleep hook: pre/post suspend. Do nothing on healthy resume.
set -euo pipefail
shopt -s nullglob
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
state=/run/yohaku-xhci-82wm.pending
pci_id=0000:06:00.0
pci=/sys/bus/pci/devices/$pci_id
driver=/sys/bus/pci/drivers/xhci_hcd
log() { printf 'yohaku-xhci: %s\n' "$*"; }
match_host() {
    [[ -r /sys/class/dmi/id/product_name && $(cat /sys/class/dmi/id/product_name) == 82WM ]] &&
    [[ -r "$pci/vendor" && $(cat "$pci/vendor") == 0x1022 ]] &&
    [[ $(cat "$pci/device") == 0x15b8 && $(cat "$pci/subsystem_vendor") == 0x17aa && $(cat "$pci/subsystem_device") == 0x382a ]] &&
    [[ $(readlink -f "$pci/driver") == "$driver" ]]
}
scan_tree() {
    local roots=("$pci"/usb*) node bus
    [[ ${#roots[@]} == 1 && -r "${roots[0]}/busnum" ]] || return 1
    bus=$(cat "${roots[0]}/busnum")
    [[ $bus =~ ^[0-9]+$ ]] || return 1
    local -a children=(/sys/bus/usb/devices/"$bus"-*)
    for node in "${children[@]}"; do
        [[ -r "$node/idVendor" && -r "$node/idProduct" ]] || continue
        printf '%s %s:%s\n' "${node##*/}" "$(cat "$node/idVendor")" "$(cat "$node/idProduct")"
    done | LC_ALL=C sort
}
expected_tree() {
    local roots=("$pci"/usb*) bus
    [[ ${#roots[@]} == 1 && -r "${roots[0]}/busnum" ]] || return 1
    bus=$(cat "${roots[0]}/busnum")
    printf '%s-1 05e3:0610\n%s-1.1 0489:e0d8\n%s-1.2 048d:c103\n' "$bus" "$bus" "$bus"
}
[[ $EUID == 0 && ${2:-} == suspend ]] || exit 0
case ${1:-} in
    pre)
        rm -f -- "$state"
        match_host || exit 0
        grep -Fq '[none]' /sys/power/pm_test || exit 0
        grep -Fq '[deep]' /sys/power/mem_sleep || exit 0
        tree=$(scan_tree) || exit 0
        expected=$(expected_tree) || exit 0
        [[ $tree == "$expected" ]] || exit 0
        cursor=$(journalctl -k -b -n 1 --show-cursor --no-pager -o cat | sed -n 's/^-- cursor: //p') || exit 0
        [[ -n $cursor ]] || exit 0
        printf '%s\n' "$cursor" > "$state"
        ;;
    post)
        [[ -f "$state" ]] || exit 0
        cursor=$(cat "$state")
        rm -f -- "$state"
        [[ -n $cursor ]] || exit 0
        match_host || exit 0
        grep -Fq '[none]' /sys/power/pm_test || exit 0
        grep -Fq '[deep]' /sys/power/mem_sleep || exit 0
        tree=$(scan_tree) || exit 0
        [[ -z $tree ]] || exit 0
        # Kernel journal records can arrive after the post hook starts.
        confirmed=no
        for attempt in 1 2 3 4 5; do
            messages=$(journalctl -k -b --after-cursor="$cursor" --no-pager -o cat) || exit 0
            if [[ $messages == *"xhci_hcd $pci_id: xHCI host not responding to stop endpoint command"* && $messages == *"xhci_hcd $pci_id: HC died; cleaning up"* ]]; then
                confirmed=yes
                break
            fi
            sleep 1
        done
        [[ $confirmed == yes ]] || exit 0
        match_host || exit 0
        tree=$(scan_tree) || exit 0
        [[ -z $tree ]] || exit 0
        log "confirmed failed controller; attempting one guarded rebind"
        if ! printf '%s\n' "$pci_id" > "$driver/unbind"; then
            log "unbind failed; no retry" >&2
            exit 1
        fi
        if ! printf '%s\n' "$pci_id" > "$driver/bind"; then
            log "bind failed; normal reboot required" >&2
            exit 1
        fi
        for attempt in 1 2 3 4 5; do
            tree=$(scan_tree) || tree=unavailable
            expected=$(expected_tree) || expected=unknown
            if [[ $tree == "$expected" ]]; then
                log "USB hub, Bluetooth and ITE devices re-enumerated"
                exit 0
            fi
            sleep 1
        done
        log "controller rebound; expected USB tree not verified" >&2
        exit 1
        ;;
    *) exit 0 ;;
esac
