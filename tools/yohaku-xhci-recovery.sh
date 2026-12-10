#!/usr/bin/bash
# SPDX-License-Identifier: GPL-3.0-or-later
# Yohaku R4.1 candidate 2: Lenovo 82WM local recovery workaround.
# No kernel or firmware change. Only S3 suspend on the known PCI function.
set -euo pipefail
shopt -s nullglob
PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 077
state=/run/yohaku-xhci-82wm.pending
lock=/run/yohaku-xhci-82wm.lock
pci_id=0000:06:00.0
pci=/sys/bus/pci/devices/$pci_id
driver=/sys/bus/pci/drivers/xhci_hcd
watch_seconds=60
log() { printf 'yohaku-xhci: %s\n' "$*"; }
match_host() {
    [[ -r /sys/class/dmi/id/product_name && $(cat /sys/class/dmi/id/product_name) == 82WM ]] &&
    [[ -r "$pci/vendor" && $(cat "$pci/vendor") == 0x1022 ]] &&
    [[ $(cat "$pci/device") == 0x15b8 && $(cat "$pci/subsystem_vendor") == 0x17aa && $(cat "$pci/subsystem_device") == 0x382a ]] &&
    [[ $(readlink -f "$pci/driver") == "$driver" ]]
}
match_sleep() {
    grep -Fq '[none]' /sys/power/pm_test && grep -Fq '[deep]' /sys/power/mem_sleep
}
# usbmon is a sibling of usbN on some hosts, not a root hub.
root_bus() {
    local root name bus
    local -a roots=()
    for root in "$pci"/usb[0-9]*; do
        name=${root##*/}
        [[ $name =~ ^usb[0-9]+$ ]] || continue
        [[ -d "$root" && -r "$root/busnum" ]] || return 1
        roots+=("$root")
    done
    [[ ${#roots[@]} == 1 ]] || return 1
    bus=$(cat "${roots[0]}/busnum") || return 1
    [[ $bus =~ ^[0-9]+$ && ${roots[0]##*/} == "usb$bus" ]] || return 1
    printf '%s\n' "$bus"
}
scan_tree() {
    local node bus v p
    local -a rows=()
    bus=$(root_bus) || return 1
    local -a children=(/sys/bus/usb/devices/"$bus"-*)
    for node in "${children[@]}"; do
        [[ ${node##*/} =~ ^[0-9]+-[0-9]+(\.[0-9]+)*$ ]] || continue
        [[ -r "$node/idVendor" && -r "$node/idProduct" ]] || return 1
        v=$(cat "$node/idVendor") || return 1
        p=$(cat "$node/idProduct") || return 1
        [[ $v =~ ^[0-9a-f]{4}$ && $p =~ ^[0-9a-f]{4}$ ]] || return 1
        rows+=("${node##*/} $v:$p")
    done
    if ((${#rows[@]})); then printf '%s\n' "${rows[@]}" | LC_ALL=C sort; fi
}
expected_tree() {
    local bus
    bus=$(root_bus) || return 1
    printf '%s-1 05e3:0610\n%s-1.1 0489:e0d8\n%s-1.2 048d:c103\n' "$bus" "$bus" "$bus"
}
known_tree_only() {
    local line
    while IFS= read -r line; do
        [[ -z $line || $'\n'$2$'\n' == *$'\n'"$line"$'\n'* ]] || return 1
    done <<< "$1"
}
read_state() {
    local -a data=()
    [[ -f $state ]] || return 1
    mapfile -t data < "$state" || return 1
    [[ ${#data[@]} == 2 && ${data[0]} =~ ^[0-9a-f-]{36}$ && -n ${data[1]} ]] || return 1
    state_token=${data[0]}
    state_cursor=${data[1]}
}
confirmed_fault() {
    local messages
    messages=$(journalctl -k -b --after-cursor="$1" --no-pager -o cat) || return 1
    [[ $messages == *"xhci_hcd $pci_id: xHCI host not responding to stop endpoint command"* && $messages == *"xhci_hcd $pci_id: HC died; cleaning up"* ]]
}
[[ $EUID == 0 && ${2:-} == suspend ]] || exit 0
case ${1:-} in pre|post|worker) ;; *) exit 0 ;; esac
exec 9>"$lock"
case $1 in
    pre)
        # Serialize a new suspend with a recovery already in progress.
        flock -x 9
        rm -f -- "$state"
        match_host || { log "pre skipped: host or PCI guard mismatch"; exit 0; }
        match_sleep || { log "pre skipped: sleep mode guard mismatch"; exit 0; }
        tree=$(scan_tree) || { log "pre skipped: USB root or tree unavailable"; exit 0; }
        expected=$(expected_tree) || { log "pre skipped: expected USB tree unavailable"; exit 0; }
        [[ $tree == "$expected" ]] || { log "pre skipped: USB tree mismatch"; exit 0; }
        cursor=$(journalctl -k -b -n 1 --show-cursor --no-pager -o cat | sed -n 's/^-- cursor: //p') || { log "pre skipped: journal query failed"; exit 0; }
        [[ -n $cursor ]] || { log "pre skipped: journal cursor unavailable"; exit 0; }
        token=$(cat /proc/sys/kernel/random/uuid) || { log "pre skipped: generation token unavailable"; exit 0; }
        printf '%s\n%s\n' "$token" "$cursor" > "$state"
        log "pre-suspend armed for $pci_id"
        ;;
    post)
        flock -x 9
        read_state || { log "post skipped: no valid armed state"; exit 0; }
        match_host && match_sleep || { rm -f -- "$state"; log "post skipped: host or sleep guard mismatch"; exit 0; }
        hook=$(readlink -f -- "$0") || { rm -f -- "$state"; log "post failed: hook path unavailable" >&2; exit 1; }
        # Start after systemd-suspend.service. No synchronous wait in the sleep hook.
        if systemd-run --quiet --no-block --collect \
            --unit="yohaku-xhci-recovery-$state_token.service" \
            --property=After=systemd-suspend.service \
            --property=Type=oneshot --property=TimeoutStartSec=120s \
            -- /usr/bin/bash "$hook" worker suspend "$state_token"; then
            log "post-suspend monitor queued"
        else
            rm -f -- "$state"
            log "failed to queue post-suspend monitor" >&2
            exit 1
        fi
        ;;
    worker)
        token=${3:-}
        flock -x 9
        read_state && [[ $state_token == "$token" ]] || exit 0
        cursor=$state_cursor
        # A later pre hook invalidates this generation. Never remove a newer state.
        cleanup() {
            flock -x 9 || return 0
            if read_state && [[ $state_token == "$token" ]]; then rm -f -- "$state"; fi
            flock -u 9 || true
        }
        trap cleanup EXIT
        flock -u 9
        log "monitor started ($watch_seconds s; guarded recovery only)"
        # Check at t=0 through t=60, including the known delayed failure window.
        for ((attempt=0; attempt<=watch_seconds; attempt++)); do
            read_state && [[ $state_token == "$token" ]] || { log "monitor superseded"; exit 0; }
            match_host && match_sleep || { log "host or sleep guard changed; no rebind"; exit 0; }
            if tree=$(scan_tree) && expected=$(expected_tree); then
                known_tree_only "$tree" "$expected" || { log "unexpected USB device; no rebind"; exit 0; }
                if [[ -z $tree ]] && confirmed_fault "$cursor"; then
                    # Revalidate under lock; claim the recovery before touching hardware.
                    flock -x 9
                    read_state && [[ $state_token == "$token" ]] || exit 0
                    match_host && match_sleep || exit 0
                    tree=$(scan_tree) || exit 0
                    [[ -z $tree ]] || exit 0
                    rm -f -- "$state"
                    log "confirmed failed controller; attempting one guarded rebind"
                    if ! printf '%s\n' "$pci_id" > "$driver/unbind"; then
                        log "unbind failed; no retry" >&2
                        exit 1
                    fi
                    if ! printf '%s\n' "$pci_id" > "$driver/bind"; then
                        log "bind failed; normal reboot required" >&2
                        exit 1
                    fi
                    for ((verify=0; verify<=10; verify++)); do
                        if match_host && tree=$(scan_tree) && expected=$(expected_tree) && [[ $tree == "$expected" ]]; then
                            log "USB hub, Bluetooth and ITE devices re-enumerated"
                            exit 0
                        fi
                        if ((verify<10)); then sleep 1; fi
                    done
                    log "controller rebound; expected USB tree not verified" >&2
                    exit 1
                fi
            fi
            if ((attempt<watch_seconds)); then sleep 1; fi
        done
        if match_host && tree=$(scan_tree) && expected=$(expected_tree) && [[ $tree == "$expected" ]]; then
            log "monitor completed; expected USB tree present; no rebind"
        else
            log "monitor completed; USB tree not verified; no authorized rebind" >&2
            exit 1
        fi
        ;;
esac
