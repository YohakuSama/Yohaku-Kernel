#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""One-session functional acceptance for the personal 7945HX/RTX 4060 kernel."""
import argparse
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import time
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("benchmark", TOOLS / "benchmark-suite.py")
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


def command(*args, timeout=90):
    p = subprocess.run([str(a) for a in args], stdout=subprocess.PIPE,
                       stderr=subprocess.STDOUT, text=True, timeout=timeout,
                       env={**os.environ, "LC_ALL": "C"})
    if p.returncode:
        raise RuntimeError(f"{args[0]} exited {p.returncode}: {p.stdout.strip()}")
    return p.stdout.strip()


def read(path):
    return Path(path).read_text().strip()


def verify(ok, detail):
    if not ok:
        raise RuntimeError(str(detail))
    return detail


def kernel_config(kver, candidate):
    installed = Path("/usr/lib/modules") / kver / "config"
    if not installed.is_file():
        installed = Path("/boot") / ("config-" + kver)
    config = read(installed).splitlines()
    source = read(candidate / "verified-kernel.config").splitlines()
    required = [
        "CONFIG_MZEN4=y", "CONFIG_LTO_CLANG_THIN=y", "CONFIG_AUTOFDO_CLANG=y",
        "CONFIG_PROPELLER_CLANG=y", "CONFIG_MODULE_SIG_FORCE=y", "CONFIG_SECURITY_SELINUX=y",
        "CONFIG_LOCK_DOWN_KERNEL_FORCE_INTEGRITY=y", "CONFIG_SCHED_BORE=y",
        "CONFIG_SCHED_CLASS_EXT=y", "CONFIG_SCHED_CACHE=y", "CONFIG_LRU_GEN_ENABLED=y",
        "CONFIG_TCP_CONG_BBR3=y", "CONFIG_NTSYNC=y",
        "# CONFIG_ZSWAP_DEFAULT_ON is not set", "CONFIG_ANON_MIN_RATIO=15",
        "CONFIG_CLEAN_MIN_RATIO=15", "# CONFIG_SLAB_MERGE_DEFAULT is not set",
    ]
    verify(config == source and set(required) <= set(config), "Installed kernel config differs or lacks required options")
    if kver.endswith(".yohaku.pgo.fc45.x86_64"):
        # The short release omits the sample hash; verify the running ELF.
        match = re.fullmatch(r"\s*Build ID:\s*([0-9a-f]{20,64})\s*", read(candidate / "pgo-build-id.txt"))
        verify(match is not None, "Missing candidate ELF Build ID")
        verify(command("sudo", "perf", "buildid-list", "--kernel") == match[1],
               "Running final ELF Build ID differs from candidate")
    return str(installed)


def package_check(kver, conventional=False):
    base = "kernel-yohaku-propeller-lto"
    names = [base + suffix for suffix in ("", "-core", "-modules", "-devel", "-devel-matched")]
    for name in names:
        exact = name + "-" + kver if conventional else name
        result = command("rpm", "-q", "--qf", "%{VERSION}-%{RELEASE}.%{ARCH}", exact)
        verify(result == kver, f"{name}: {result}")
    if conventional:
        names = [name + "-" + kver for name in names]
        nvidia = []
        for family in ("kmod-nvidia-", "kmod-nvidia-open-"):
            try:
                command("rpm", "-q", family + kver)
            except RuntimeError:
                continue
            nvidia.append(family + kver)
        verify(len(nvidia) == 1, "Expected exactly one target NVIDIA kmod package")
        names += nvidia + ["kmod-legion-laptop-" + kver]
    else:
        names += ["kmod-nvidia-open-" + kver, "kmod-legion-laptop-" + kver]
    # Only OSTree normalizes file mtimes. Conventional Fedora checks them too.
    command("sudo", "rpm", "-V", "--noscripts", *([] if conventional else ["--nomtime"]), *names, timeout=600)
    return names


def secure_boot():
    result = {
        "secure_boot": command("mokutil", "--sb-state"),
        "selinux": command("getenforce"),
        "lockdown": read("/sys/kernel/security/lockdown"),
        "sig_enforce": read("/sys/module/module/parameters/sig_enforce"),
    }
    verify("SecureBoot enabled" in result["secure_boot"] and result["selinux"] == "Enforcing"
           and "[integrity]" in result["lockdown"] and result["sig_enforce"] == "Y", result)
    for cert in ("/var/lib/yohaku-signing/efi.der", "/etc/pki/akmods/certs/public_key.der"):
        probe = subprocess.run(["sudo", "mokutil", "--test-key", cert], text=True,
                               stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=60,
                               env={**os.environ, "LC_ALL": "C"})
        verify(probe.returncode in (0, 1) and "is already enrolled" in probe.stdout, "MOK certificate not enrolled")
    return result


def efi_signature(kver):
    image = Path("/usr/lib/modules") / kver / "vmlinuz"
    verify(image.is_file(), "Installed vmlinuz missing")
    # The trusted local signer image is built from Fedora, not from the candidate.
    # Copy public material only; do not relabel the immutable system or mount keys.
    script = r'''
set -euo pipefail
d=$(mktemp -d /run/yohaku-efi-verify.XXXXXXXX)
trap 'rm -rf -- "$d"' EXIT
cp -- "$1" "$d/vmlinuz"
cp -- /var/lib/yohaku-signing/efi.crt "$d/efi.crt"
if command -v sbverify >/dev/null; then
    sbverify --cert "$d/efi.crt" "$d/vmlinuz"
else
    podman run --rm --network=none --pull=never --read-only --cap-drop=ALL \
        --security-opt=no-new-privileges -v "$d:/verify:ro,Z" \
        localhost/yohaku-signer:fc45 sbverify --cert /verify/efi.crt /verify/vmlinuz
fi
'''
    return command("sudo", "bash", "-ec", script, "verify", image, timeout=120)


def modules(kver):
    result = {}
    for name in ("nvidia", "nvidia_drm", "nvidia_modeset", "nvidia_uvm", "nvidia_peermem", "legion_laptop"):
        path = command("modinfo", "-k", kver, "-n", name)
        signer = command("modinfo", "-F", "signer", path)
        vermagic = command("modinfo", "-F", "vermagic", path)
        verify(signer and vermagic.split()[0] == kver, f"{name} signer/vermagic mismatch")
        command("sudo", "python3", TOOLS / "verify-module-signature.py",
                path, "/etc/pki/akmods/certs/public_key.der", timeout=120)
        result[name] = {"signer": signer, "vermagic": vermagic,
                        "loaded": (Path("/sys/module") / name).exists()}
    verify(all(result[n]["loaded"] for n in ("nvidia", "nvidia_drm", "nvidia_modeset", "legion_laptop")),
           "Required graphics/Legion modules not loaded")
    verify(not Path("/sys/module/nouveau").exists(), "Unexpected loaded Nouveau module")
    verify(command("modinfo", "-k", kver, "-F", "license", "nvidia") == "Dual MIT/GPL", "NVIDIA Open required")
    return result


def gpu():
    info = command("nvidia-smi", "--query-gpu=name,driver_version,temperature.gpu,memory.total",
                   "--format=csv,noheader,nounits")
    version = command("rpm", "-q", "--qf", "%{VERSION}", "xorg-x11-drv-nvidia")
    verify("RTX 4060" in info and read("/sys/module/nvidia/version") == version
           and version in info, "NVIDIA GPU or loaded driver version differs")
    return info


def storage():
    filesystem = command("findmnt", "-n", "-o", "FSTYPE", "-T", Path.home())
    source = command("findmnt", "-n", "-o", "SOURCE", "-T", Path.home()).split("[", 1)[0]
    ancestors = command("lsblk", "-s", "-n", "-r", "-o", "KNAME,TYPE", source)
    rows = [line.split() for line in ancestors.splitlines()]
    verify(filesystem == "btrfs" and any(len(row) == 2 and row[1] == "crypt" for row in rows),
           "Home workload is not on encrypted Btrfs")
    nvme = [row[0] for row in rows if len(row) == 2 and row[1] == "disk" and row[0].startswith("nvme")]
    verify(nvme, "No NVMe backing the home filesystem")
    schedulers = {name: read(f"/sys/block/{name}/queue/scheduler") for name in nvme}
    verify(all("[none]" in value for value in schedulers.values()), schedulers)
    crypt = next(row[0] for row in rows if len(row) == 2 and row[1] == "crypt")
    mapping = read(f"/sys/class/block/{crypt}/dm/name")
    status = command("sudo", "cryptsetup", "status", mapping)
    flags = [line.strip() for line in status.splitlines() if "flags:" in line.lower()]
    verify(all(flag in " ".join(flags).split() for flag in
               ("no_read_workqueue", "no_write_workqueue")),
           "Expected both dm-crypt workqueue bypass flags: " + str(flags))
    return {"filesystem": filesystem, "schedulers": schedulers, "cryptsetup_flags": flags}


def storage_policy():
    # Do not expose crypttab key fields or arbitrary mount options.
    result = storage()
    source = command("findmnt", "-n", "-o", "SOURCE", "-T", Path.home()).split("[", 1)[0]
    rows = [line.split() for line in command("lsblk", "-s", "-n", "-r", "-o",
                                             "KNAME,TYPE", source).splitlines()]
    crypt = next(row[0] for row in rows if len(row) == 2 and row[1] == "crypt")
    mapping = read(f"/sys/class/block/{crypt}/dm/name")
    options = ""
    if Path("/etc/crypttab").is_file():
        options = command("sudo", "awk", "-v", "name=" + mapping,
                          '$1 == name {print $4}', "/etc/crypttab")
    result["host_crypttab_explicit_bypass"] = {
        flag: flag in options.replace("\n", ",").split(",")
        for flag in ("no-read-workqueue", "no-write-workqueue")}
    # This does not establish that the boot initramfs carries these options.
    result["initramfs_options_verified"] = False
    return result


def memory():
    swap = command("swapon", "--show=NAME", "--noheadings")
    result = {
        "swap": swap, "zswap": read("/sys/module/zswap/parameters/enabled"),
        "anon_min_ratio": read("/proc/sys/vm/anon_min_ratio"),
        "clean_min_ratio": read("/proc/sys/vm/clean_min_ratio"),
        "zram_mm_stat": read("/sys/block/zram0/mm_stat"),
    }
    verify("/dev/zram0" in swap and result["zswap"] == "N"
           and result["anon_min_ratio"] == "15" and result["clean_min_ratio"] == "15", result)
    return result


def memory_policy():
    result = memory()
    result["workingset_protection"] = read("/proc/sys/vm/workingset_protection")
    result["clean_low_ratio"] = read("/proc/sys/vm/clean_low_ratio")
    result["psi"] = read("/proc/pressure/memory")
    result["memory_available"] = [line for line in read("/proc/meminfo").splitlines()
                                  if line.startswith(("MemAvailable:", "SwapFree:"))]
    result["reclaim_counters"] = [line for line in read("/proc/vmstat").splitlines()
                                  if line.startswith(("oom_kill ", "pgscan_", "pgsteal_", "pswpin ", "pswpout "))]
    result["scope"] = "snapshot only; no memory pressure A/B claim"
    return result


def network():
    devices = command("nmcli", "-t", "-f", "TYPE,STATE", "device", "status")
    verify(any(line == "wifi:connected" for line in devices.splitlines()), "Connect Wi-Fi for the network acceptance check")
    result = {"wifi": devices, "tcp_congestion": read("/proc/sys/net/ipv4/tcp_congestion_control"),
              "qdisc": read("/proc/sys/net/core/default_qdisc")}
    verify(result["tcp_congestion"] == "bbr3", result)
    return result


def network_data():
    # Test the user's existing network/proxy path; do not modify DNS or routing.
    host = "fedoraproject.org"
    addresses = command("getent", "ahostsv4", host, timeout=20)
    verify(bool(addresses), "IPv4 resolver returned no addresses")
    response = command("curl", "--ipv4", "--fail", "--silent", "--show-error",
                       "--connect-timeout", "8", "--max-time", "20",
                       "--output", "/dev/null", "--write-out",
                       "%{http_code} %{remote_ip} %{size_download}",
                       "https://" + host + "/", timeout=25).split()
    verify(len(response) == 3 and response[0].startswith(("2", "3"))
           and int(response[2]) > 0, "HTTPS transfer did not return data: " + str(response))
    route = json.loads(command("ip", "-j", "-4", "route", "get", response[1]))
    verify(bool(route) and bool(route[0].get("dev")), "No route to HTTPS peer")
    links = json.loads(command("ip", "-j", "-d", "link", "show"))
    tunnels = [link["ifname"] for link in links
               if link.get("linkinfo", {}).get("info_kind") in ("tun", "wireguard", "tap")]
    return {"host": host, "http_status": response[0], "bytes": int(response[2]),
            "route_device": route[0]["dev"], "tunnel_devices": tunnels,
            "route_uses_tunnel": route[0]["dev"] in tunnels,
            "scope": "one IPv4 resolver/HTTPS probe; route lookup is not packet capture"}


def bluetooth():
    result = {"controller": command("bluetoothctl", "show"),
              "service": command("systemctl", "is-active", "bluetooth")}
    verify(result["service"] == "active" and
           re.search(r"^\s*Powered: yes\s*$", result["controller"], re.M),
           "Enable Bluetooth and verify the controller is powered")
    return result


def power():
    ac = []
    for supply in Path("/sys/class/power_supply").glob("*"):
        if bench.read_text_opt(supply / "type") == "Mains":
            ac.append(bench.read_text_opt(supply / "online"))
    verify("1" in ac, "Connect AC power")
    profile = read("/sys/firmware/acpi/platform_profile")
    epp = read("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference")
    scaling = read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver")
    verify(scaling.startswith("amd-pstate"), scaling)
    verify("performance" in (epp, profile), "Select the performance power profile before testing")
    verify(read("/sys/devices/system/clocksource/clocksource0/current_clocksource") == "tsc",
           "TSC clocksource not active")
    sensors = bench.sample_thermals_and_power()
    verify(sensors.get("cpu_temp_c") and sensors.get("gpu"), "Missing CPU/GPU telemetry")
    return {"profile": profile, "epp": epp, "scaling_driver": scaling, "telemetry": sensors}


def mains_online():
    values = [bench.read_text_opt(supply / "online")
              for supply in Path("/sys/class/power_supply").glob("*")
              if bench.read_text_opt(supply / "type") == "Mains"]
    verify(bool(values) and all(v in ("0", "1") for v in values), "No readable AC power supply")
    return "1" in values


def wait_for_power_state(predicate, message, attempts=21):
    # Allow ACPI/EC notifications to settle after the user presses Enter.
    for attempt in range(attempts):
        if predicate():
            return
        if attempt + 1 < attempts:
            time.sleep(0.5)
    raise RuntimeError(message)


def battery_transition():
    battery = Path("/sys/class/power_supply/BAT0")
    verify(read(battery / "type") == "Battery", "Expected internal BAT0 battery")
    verify(mains_online(), "Start the battery transition with AC connected")
    input("Disconnect AC power, then press Enter. ")
    try:
        wait_for_power_state(lambda: not mains_online() and read(battery / "status") == "Discharging",
                             "AC disconnect/internal battery discharge not observed within 10 seconds")
        batteries = [{"name": battery.name, "status": read(battery / "status"),
                      "capacity": read(battery / "capacity")}]
        result = {"batteries": batteries,
                  "platform_profile": read("/sys/firmware/acpi/platform_profile"),
                  "epp": read("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
                  "scaling_driver": read("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver"),
                  "clocksource": read("/sys/devices/system/clocksource/clocksource0/current_clocksource")}
        verify(result["scaling_driver"].startswith("amd-pstate")
               and result["clocksource"] == "tsc", result)
    finally:
        input("Reconnect AC power, then press Enter. ")
        wait_for_power_state(mains_online, "AC power was not restored within 10 seconds")
    result["ac_restored"] = True
    return result


def deployment_identity(require_clean=True, conventional=False):
    if conventional:
        return {"type": "conventional-fedora", "boot_id": read("/proc/sys/kernel/random/boot_id"),
                "kernel": platform.release(), "driver": command("rpm", "-q", "xorg-x11-drv-nvidia.x86_64")}
    ds = json.loads(command("rpm-ostree", "status", "--json"))["deployments"]
    booted = [d for d in ds if d.get("booted")]
    verify(len(booted) == 1, "Cannot uniquely identify the booted deployment")
    if require_clean:
        verify(ds[0].get("booted") and not ds[0].get("staged"),
               "Resolve pending deployments before full acceptance")
    return {key: booted[0].get(key) for key in ("checksum", "serial", "osname")}


def topology():
    result = bench.discover_topology()
    verify(len(result["allowed_cpus"]) == 32 and len(result["l3_groups"]) == 2
           and result["inter_pair"], "Expected 32 threads and two separate LLC groups")
    return result


def suspend_resume():
    verify("[deep]" in read("/sys/power/mem_sleep"), "Expected deep/S3 sleep")
    input("Press Enter to suspend; wake the laptop normally. ")
    start = time.time()
    elapsed_before = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic()
    command("systemctl", "suspend")
    input("After waking and restoring the desktop, press Enter. ")
    slept = time.clock_gettime(time.CLOCK_BOOTTIME) - time.monotonic() - elapsed_before
    log = command("sudo", "journalctl", "-k", "-b", "--since", "@" + str(int(start)),
                  "--no-pager", "-o", "cat")
    verify(slept >= 1 and re.search(r"PM: suspend entry \(deep\)", log) and "PM: suspend exit" in log,
           "No verified deep sleep/resume evidence")
    verify(input("Are the screen, input devices and desktop responding normally? [y/N] ").lower() == "y",
           "Desktop recovery not confirmed")
    return {"seconds_asleep": round(slept, 2), "gpu": gpu(), "network": network(),
            "bluetooth": bluetooth(), "power": power()}


def journal():
    lines = [line for line in command("sudo", "journalctl", "-k", "-b", "--no-pager",
                                      "-o", "short-monotonic", "-p", "err").splitlines()
             if line.strip() not in ("", "-- No entries --")]
    all_lines = command("sudo", "journalctl", "-k", "-b", "--no-pager", "-o", "short-monotonic").splitlines()
    critical = [i for i, line in enumerate(all_lines) if re.search(
        r"kernel panic|\bBUG:|\bOops:|Call Trace:|WARNING:.*\bat\s|"
        r"soft lockup|hard lockup|NVRM: Xid|GPU has fallen off|I/O error|"
        r"Hardware Error|machine check|BTRFS.*(?:error|corrupt)|RCU.*stall|"
        r"Flip event timeout|nv_flip == NULL", line, re.I)]
    if critical:
        context = sorted({j for i in critical
                          for j in range(max(0, i - 30), min(len(all_lines), i + 41))})
        raise RuntimeError("\n".join(f"{j + 1}: {all_lines[j]}" for j in context)
                           + "\nOther kernel errors (including any repeated above):\n" + "\n".join(lines))
    # Other kernel errors need human review; do not silently relabel them as pass.
    failed = command("systemctl", "--failed", "--no-legend", "--plain")
    return {"other_kernel_errors": lines, "failed_system_units": [
        line for line in failed.splitlines() if re.search(r"\bfailed\b", line)]}


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--fedora", action="store_true", help="Conventional Fedora 45 acceptance")
    ap.add_argument("--expected", required=True)
    ap.add_argument("--candidate", required=True, type=Path)
    ap.add_argument("--output", required=True, type=Path)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--suspend", action="store_true", help="Complete workload and physical sleep acceptance")
    mode.add_argument("--supplemental", action="store_true", help="Targeted additional checks without repeating workload/sleep")
    args = ap.parse_args()
    if os.geteuid() == 0:
        ap.error("Run as desktop user; only individual verification commands use sudo")
    if args.supplemental and (args.output.name == "acceptance.json" or args.output.exists()
                             or args.output.with_suffix(".md").exists()):
        ap.error("Use a new separate supplemental report path; preserve earlier acceptance evidence")
    if platform.release() != args.expected or not re.fullmatch(r"\d+\.\d+\.\d+-\d+(?:\.[1-9]\d*)?\.yohaku\.(?:pgo|lto\.propeller\.pgo[0-9a-f]{16})\.fc45\.x86_64", args.expected):
        ap.error("Boot the exact final AutoFDO + Propeller kernel before acceptance")
    if args.fedora == Path("/run/ostree-booted").exists():
        ap.error("Use --fedora only on conventional Fedora; omit on Atomic")
    command("sudo", "-v")
    report = {"kernel": platform.release(), "deployment": deployment_identity(require_clean=not args.supplemental, conventional=args.fedora),
              "scope": ("supplemental checks only; prior acceptance remains unchanged" if args.supplemental else
                        "personal functional acceptance; no game or comparative performance claim"),
              "checks": {}, "benchmark": None}
    checks = report["checks"]

    def check(name, fn):
        try:
            result = fn()
            checks[name] = {"status": "PASS", "detail": result}
            print("PASS:", name, flush=True)
        except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as exc:
            checks[name] = {"status": "FAIL", "detail": str(exc)}
            print("FAIL:", name, exc, flush=True)

    if args.supplemental:
        check("kernel_config", lambda: kernel_config(args.expected, args.candidate))
        check("memory_policy", memory_policy)
        check("storage_policy", storage_policy)
        check("network_data", network_data)
        check("bluetooth_controller", bluetooth)
        check("battery_transition", battery_transition)
    else:
        check("kernel_config", lambda: kernel_config(args.expected, args.candidate))
        check("rpm_integrity", lambda: package_check(args.expected, conventional=args.fedora))
        check("secure_boot_selinux", secure_boot)
        check("efi_signature", lambda: efi_signature(args.expected))
        check("external_module_signatures", lambda: modules(args.expected))
        check("cpu_dual_llc", topology)
        check("gpu", gpu)
        check("memory_zram", memory_policy)
        check("storage_luks_btrfs_nvme", storage_policy)
        check("wifi_bbr3", network)
        check("bluetooth_controller", bluetooth)
        check("ac_thermal_clock", power)
        # Do not run long load or sleep if static integrity checks already failed.
        if all(item["status"] == "PASS" for item in checks.values()):
            bench_out = args.output.with_name("benchmark.json")

            def workload():
                subprocess.run(["python3", str(TOOLS / "benchmark-suite.py"), "--repeats", "5",
                                "--training-seconds", "120", "--io-dir", str(Path.home()), "--output", str(bench_out)],
                               check=True, timeout=1800)
                result = json.loads(bench_out.read_text())
                verify(result["system"]["kernel"] == args.expected, "Benchmark kernel mismatch")
                gpu_result = result["gpu_egl_gles3_2560x1600"]
                verify("NVIDIA" in (gpu_result["renderer"] or "") and not gpu_result["errors"]
                       and gpu_result["cpu_16t_contended_p99_ms"], "GPU benchmark did not complete")
                verify(result["storage_luks_btrfs_nvme"]["direct_read_128m_mib_s"] is not None
                       and not result["storage_luks_btrfs_nvme"]["direct_read_errors"], "Direct storage read unsupported")
                report["benchmark"] = result
                return str(bench_out)

            check("mixed_load", workload)
            if checks["mixed_load"]["status"] == "PASS":
                check("deep_sleep_resume", suspend_resume)
                check("network_data", network_data)
                check("battery_transition", battery_transition)
    check("kernel_journal", journal)
    required = ({"memory_policy", "storage_policy", "network_data", "bluetooth_controller", "battery_transition"}
                if args.supplemental else {"mixed_load", "deep_sleep_resume", "network_data", "battery_transition"})
    passed = required <= checks.keys() and all(item["status"] == "PASS" for item in checks.values())
    review = checks.get("kernel_journal", {}).get("detail", {})
    needs_review = isinstance(review, dict) and bool(review.get("other_kernel_errors") or review.get("failed_system_units"))
    report["status"] = "REVIEW" if passed and needs_review else ("PASS" if passed else "FAIL")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2, ensure_ascii=False) + "\n")
    md = ["# Yohaku supplemental checks" if args.supplemental else "# Yohaku personal kernel acceptance",
          "", "Kernel: " + args.expected,
          "Result: " + report["status"], "", "| Check | Status |", "|---|---|"]
    md += [f"| {name} | {result['status']} |" for name, result in checks.items()]
    md += ["", "Raw evidence: " + args.output.name, "",
           ("Supplemental checks only; original acceptance remains unchanged." if args.supplemental else
            "Synthetic workload only; no comparison against GCC or actual game FPS.")]
    args.output.with_suffix(".md").write_text("\n".join(md) + "\n")
    print("Acceptance:", report["status"], args.output)
    raise SystemExit(0 if report["status"] == "PASS" else 1)


if __name__ == "__main__":
    main()
