#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Hardware LBR sampling and offline AutoFDO / Propeller profile conversion for Yohaku Kernel."""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


def sha256_file(path):
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def parse_build_id(text):
    match = re.search(r"Build ID:\s*([0-9a-f]{20,64})", text)
    require(match is not None, "Missing ELF Build ID")
    return match.group(1)


def parse_perf_kernel_build_ids(text):
    ids = set()
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and re.fullmatch(r"[0-9a-f]{20,64}", parts[0]):
            name = parts[1]
            if (name in ("[kernel.kallsyms]", "[kernel.kallsyms]_text",
                         "[kernel.kallsyms]_stext")
                    or re.fullmatch(r"vmlinux(?:-[0-9][^/]*)?", Path(name).name)):
                ids.add(parts[0])
    return ids


def verify_train_dir(train_dir):
    sums_path = train_dir / "PGO-SHA256SUMS"
    require(sums_path.is_file(), "Missing PGO-SHA256SUMS in training build directory")
    entries = {}
    for line in sums_path.read_text().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line.strip())
        require(match is not None, "Malformed PGO-SHA256SUMS line")
        digest, rel = match.groups()
        require("/" not in rel and rel not in entries, "Invalid filename in PGO-SHA256SUMS")
        target = train_dir / rel
        require(target.is_file() and sha256_file(target) == digest, f"Training artifact digest mismatch: {rel}")
        entries[rel] = target
    for needed in ("pgo-vmlinux.zst", "pgo-build-id.txt", "pgo-kernel-release.txt"):
        require(needed in entries, f"Missing required training artifact: {needed}")
    build_id = parse_build_id(entries["pgo-build-id.txt"].read_text())
    kver = entries["pgo-kernel-release.txt"].read_text().strip()
    return entries["pgo-vmlinux.zst"], build_id, kver


def detect_lbr_capability(cpuinfo_text):
    flags = set()
    for line in cpuinfo_text.splitlines():
        if line.startswith("flags"):
            _, _, rest = line.partition(":")
            flags.update(rest.split())
    if "amd_lbr_v2" in flags:
        return "amd_lbr_v2"
    if "brs" in flags:
        return "amd_brs"
    if "arch_lbr" in flags or "Intel" in cpuinfo_text:
        return "intel_lbr"
    return None


def select_perf_branch_args(capability, perf_bin="perf"):
    if capability == "intel_lbr":
        return ["-e", "BR_INST_RETIRED.NEAR_TAKEN:k"]
    help_out = subprocess.run(
        [perf_bin, "record", "-h"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    ).stdout
    if "--pfm-events" in help_out:
        return ["--pfm-events", "RETIRED_TAKEN_BRANCH_INSTRUCTIONS:k"]
    # AMD Zen 4 PMU Event 0x0C4 UMask 0x00 = ex_ret_brn_tkn (Retired Taken Branch Instructions)
    list_out = subprocess.run(
        [perf_bin, "list", "branch"],
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        check=False,
    ).stdout
    if "ex_ret_brn_tkn" in list_out:
        return ["-e", "ex_ret_brn_tkn:k"]
    return ["-e", "r00c4:k"]


def cmd_check_host(_args):
    cpuinfo = Path("/proc/cpuinfo").read_text()
    cap = detect_lbr_capability(cpuinfo)
    require(cap is not None, "CPU lacks supported hardware branch sampling (amd_lbr_v2 / Intel LBR)")
    perf_bin = shutil.which("perf")
    uname_r = subprocess.check_output(["uname", "-r"], text=True).strip()
    event_args = select_perf_branch_args(cap, perf_bin) if perf_bin else ["-e", "ex_ret_brn_tkn:k"]
    print(f"LBR capability: {cap}")
    print(f"Running kernel: {uname_r}")
    print(f"perf available: {bool(perf_bin)} ({perf_bin or 'not installed'})")
    print(f"Recommended perf branch event: {' '.join(event_args)}")


def record_command(perf_bin, event_args, period, data, workload):
    # Newer perf defaults to buildid-mmap, which can omit HEADER_BUILD_ID.
    # Explicitly retain the conventional table understood by offline converters.
    # -N disables the local cache only, not the build-ID table.
    return [perf_bin, "record", *event_args, "-a", "-N", "--no-buildid-mmap",
            "--no-no-buildid", "--buildid-all", "-b", "-c", str(period),
            "-o", str(data), "--", *workload]


def verify_running_build_id(perf_bin, expected):
    # This verifies the running kernel, independently of its uname string.
    # It cannot substitute for the Build ID embedded in each recorded sample.
    actual = subprocess.check_output([perf_bin, "buildid-list", "--kernel"],
                                     text=True).strip()
    require(actual == expected,
            f"Running kernel Build ID {actual!r} differs from training ELF {expected}")


def preserve_sample_access(path):
    os.chmod(path, 0o700 if path.is_dir() else 0o600)
    if os.environ.get("SUDO_UID") and os.environ.get("SUDO_GID"):
        os.chown(path, int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"]))


def record_checked(perf_bin, event_args, period, out, workload, expected, minimum, probe=False):
    # Retain rejected data under a separate private directory for diagnosis.
    # Never expose a failed sample under the validated output filename.
    work = Path(tempfile.mkdtemp(prefix=".perf-probe-" if probe else ".perf-record-",
                                 dir=out.parent))
    data = work / "perf.data"
    try:
        subprocess.run(record_command(perf_bin, event_args, period, data, workload), check=True)
        verify_perf_matches_vmlinux([data], expected)
        count = count_branch_samples(perf_bin, data)
        require(count >= minimum, f"Only {count} branch-stack samples; required {minimum}")
        verify_running_build_id(perf_bin, expected)
        if not probe:
            preserve_sample_access(data)
            os.link(data, out)
    except Exception:
        for path in work.iterdir():
            preserve_sample_access(path)
        preserve_sample_access(work)
        print(f"REJECTED sample retained privately at {work}", flush=True)
        raise
    else:
        shutil.rmtree(work)
        print(f"PASS: {'probe' if probe else 'training'}: {count} verified branch-stack samples, kernel Build ID {expected}", flush=True)


def cmd_record(args):
    require(os.geteuid() == 0, "Hardware kernel LBR sampling requires root (sudo)")
    _, expected_build_id, expected_kver = verify_train_dir(args.train_dir.resolve())
    uname_r = subprocess.check_output(["uname", "-r"], text=True).strip()
    require(
        uname_r == expected_kver,
        f"Booted kernel ({uname_r}) does not match training build ({expected_kver})",
    )
    cap = detect_lbr_capability(Path("/proc/cpuinfo").read_text())
    require(cap is not None, "CPU lacks hardware LBR support")
    perf_bin = shutil.which("perf")
    require(perf_bin is not None, "Install perf before recording hardware profiles")
    event_args = select_perf_branch_args(cap, perf_bin)
    verify_running_build_id(perf_bin, expected_build_id)
    out = args.output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    require(not out.exists(), "Refusing to overwrite an existing perf sample")
    require(args.period > 0, "Invalid sampling period")
    workload = list(args.workload)
    if workload and workload[0] == "--":
        workload = workload[1:]
    require(bool(workload), "Specify a workload command after '--' (e.g. -- sleep 60)")
    # Prove recording, Build ID persistence and branch decoding before spending
    # minutes on the full mixed workload. A short single-thread syscall loop
    # is not used as training data.
    print("Checking live kernel Build ID and short LBR probe before full workload", flush=True)
    probe_workload = ["python3", "-c",
                      "import os,time; end=time.monotonic()+6\nwhile time.monotonic()<end: os.stat('/dev/null')"]
    record_checked(perf_bin, event_args, args.period, out, probe_workload,
                   expected_build_id, 1, probe=True)
    record_checked(perf_bin, event_args, args.period, out, workload,
                   expected_build_id, 1000)


def count_branch_samples(perf_bin, path):
    """Count actual sampled branch stacks, not file size or advertised CPU flags."""
    command = [perf_bin, "script", "-i", str(path), "-F", "ip,brstack"]
    count = 0
    with subprocess.Popen(command, stdout=subprocess.PIPE, text=True) as proc:
        for line in proc.stdout:
            if re.search(r"(?:0x)?[0-9a-f]+/(?:0x)?[0-9a-f]+/", line, re.I):
                count += 1
        require(proc.wait() == 0, "perf cannot decode recorded branch stacks")
    return count


def verify_perf_matches_vmlinux(perf_files, expected_build_id):
    perf_bin = shutil.which("perf")
    require(perf_bin is not None, "perf is required to validate sample Build IDs")
    for pf in perf_files:
        buildids = subprocess.check_output([perf_bin, "buildid-list", "-i", str(pf)], text=True)
        recorded_ids = parse_perf_kernel_build_ids(buildids)
        require(recorded_ids == {expected_build_id},
                f"Profile {pf} kernel Build ID {sorted(recorded_ids)} mismatches training vmlinux {expected_build_id}. "
                f"Inspect exact recorded IDs with: perf buildid-list -i {pf}")


def validate_samples(perf_files, expected_build_id):
    verify_perf_matches_vmlinux(perf_files, expected_build_id)
    perf_bin = shutil.which("perf")
    count = sum(count_branch_samples(perf_bin, path) for path in perf_files)
    require(count >= 1000, f"Insufficient hardware branch stacks: {count}")
    return count


def cmd_convert_afdo(args):
    vmlinux_zst, expected_build_id, _ = verify_train_dir(args.train_dir.resolve())
    perf_files = [p.resolve() for p in args.perf_data]
    for pf in perf_files:
        require(pf.is_file() and pf.stat().st_size > 0, f"Missing or empty perf.data: {pf}")
    validate_samples(perf_files, expected_build_id)
    profgen = shutil.which("llvm-profgen")
    create_prof = shutil.which("create_llvm_prof")
    profdata = shutil.which("llvm-profdata")
    require(profgen is not None or create_prof is not None, "Install llvm (llvm-profgen) or autofdo (create_llvm_prof)")
    require(profdata is not None, "Install llvm (llvm-profdata) to validate AutoFDO output")
    out = args.output.resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    require(not out.exists(), "Refusing to overwrite AutoFDO profile")
    with tempfile.TemporaryDirectory(prefix=".yohaku-afdo-conv-", dir=out.parent) as tmp:
        work = Path(tmp)
        vmlinux = work / "vmlinux"
        subprocess.run(["zstd", "-qdc", str(vmlinux_zst), "-o", str(vmlinux)], check=True)
        notes = subprocess.check_output(["readelf", "-n", str(vmlinux)], text=True)
        require(parse_build_id(notes) == expected_build_id, "Decompressed vmlinux Build ID mismatch")
        partials = []
        for idx, pf in enumerate(perf_files):
            part = work / f"part-{idx}.afdo"
            if profgen is not None:
                subprocess.run(
                    [
                        profgen,
                        "--kernel",
                        f"--binary={vmlinux}",
                        f"--perfdata={pf}",
                        "--format=extbinary",
                        "-o",
                        str(part),
                    ],
                    check=True,
                )
            else:
                subprocess.run(
                    [
                        create_prof,
                        f"--binary={vmlinux}",
                        f"--profile={pf}",
                        "--format=extbinary",
                        f"--out={part}",
                    ],
                    check=True,
                )
            partials.append(part)
        result = work / "result.afdo"
        if len(partials) == 1:
            shutil.copyfile(partials[0], result)
        else:
            subprocess.run(
                [profdata, "merge", "--sample", "--extbinary", "-o", str(result), *map(str, partials)],
                check=True,
            )
        summary = subprocess.check_output([profdata, "show", "--sample", "--all-functions", str(result)], text=True)
        require(result.stat().st_size > 0 and bool(re.search(r"(?m)^Function: .*: [1-9]\d*,", summary)),
                "Generated AutoFDO profile contains no reported samples")
        os.chmod(result, 0o600)
        os.link(result, out)
    print(f"PASS: verified AutoFDO profile {out} (sha256={sha256_file(out)})")


def cmd_convert_propeller(args):
    vmlinux_zst, expected_build_id, _ = verify_train_dir(args.train_dir.resolve())
    perf_files = [p.resolve() for p in args.perf_data]
    for pf in perf_files:
        require(pf.is_file() and pf.stat().st_size > 0, f"Missing or empty perf.data: {pf}")
    validate_samples(perf_files, expected_build_id)
    gen_prop = shutil.which("generate_propeller_profiles") or shutil.which("create_llvm_prof")
    require(gen_prop is not None, "Install llvm-propeller (generate_propeller_profiles) for Propeller conversion")
    prefix = Path(os.path.abspath(args.output_prefix))
    prefix.parent.mkdir(parents=True, exist_ok=True)
    cc_out = Path(str(prefix) + "_cc_profile.txt")
    ld_out = Path(str(prefix) + "_ld_profile.txt")
    require(not cc_out.exists() and not ld_out.exists(), "Refusing to overwrite Propeller profiles")
    with tempfile.TemporaryDirectory(prefix=".yohaku-prop-conv-", dir=prefix.parent) as tmp:
        work = Path(tmp)
        vmlinux = work / "vmlinux"
        subprocess.run(["zstd", "-qdc", str(vmlinux_zst), "-o", str(vmlinux)], check=True)
        notes = subprocess.check_output(["readelf", "-n", str(vmlinux)], text=True)
        require(parse_build_id(notes) == expected_build_id, "Decompressed vmlinux Build ID mismatch")
        cc_tmp, ld_tmp = work / "cc.txt", work / "ld.txt"
        subprocess.run(propeller_command(gen_prop, vmlinux, perf_files, cc_tmp, ld_tmp, work), check=True)
        for path in (cc_tmp, ld_tmp):
            require(path.is_file() and path.stat().st_size > 0 and bool(path.read_text().strip()),
                    "Empty Propeller profile: " + path.name)
            os.chmod(path, 0o600)
        os.link(cc_tmp, cc_out)
        try:
            os.link(ld_tmp, ld_out)
        except Exception:
            cc_out.unlink()
            raise
    print(f"PASS: verified Propeller profiles {cc_out} and {ld_out}")


def propeller_command(tool, vmlinux, perf_files, cc, ld, work):
    help_text = subprocess.run([tool, "--helpfull"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, text=True, check=False).stdout
    if "cc_profile" in help_text and "ld_profile" in help_text:
        # Current standalone google/llvm-propeller CLI.
        require("propeller_options" in help_text, "Unsupported standalone Propeller CLI")
        require(all("," not in str(p) for p in perf_files), "Comma in profile path")
        return [tool, f"--binary={vmlinux}", "--profile=" + ",".join(map(str, perf_files)),
                "--profile_type=PERF_LBR", "--propeller_options=output_module_name: true",
                f"--cc_profile={cc}", f"--ld_profile={ld}"]
    if len(perf_files) == 1:
        arg = str(perf_files[0])
    else:
        listing = work / "perf.list"
        listing.write_text("\n".join(map(str, perf_files)) + "\n")
        arg = "@" + str(listing)
    return [tool, f"--binary={vmlinux}", f"--profile={arg}", "--format=propeller",
            "--propeller_output_module_name", f"--out={cc}", f"--propeller_symorder={ld}"]


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    sub = ap.add_subparsers(dest="subcommand", required=True)

    p_check = sub.add_parser("check-host", help="Verify CPU LBR support and perf branch events")
    p_check.set_defaults(func=cmd_check_host)

    p_rec = sub.add_parser("record", help="Record hardware LBR samples on a booted training kernel")
    p_rec.add_argument("--train-dir", required=True, type=Path, help="Build output dir of *-train profile")
    p_rec.add_argument("--output", required=True, type=Path, help="Output perf.data path")
    p_rec.add_argument("--period", type=int, default=500009, help="Prime sample period (default: 500009)")
    p_rec.add_argument("workload", nargs=argparse.REMAINDER, help="Workload command after '--'")
    p_rec.set_defaults(func=cmd_record)

    p_afdo = sub.add_parser("convert-afdo", help="Convert LBR perf.data + pgo-vmlinux.zst into yohaku.afdo")
    p_afdo.add_argument("--train-dir", required=True, type=Path)
    p_afdo.add_argument("--perf-data", required=True, nargs="+", type=Path)
    p_afdo.add_argument("--output", required=True, type=Path)
    p_afdo.set_defaults(func=cmd_convert_afdo)

    p_prop = sub.add_parser("convert-propeller", help="Convert LBR perf.data into Propeller CC/LD profiles")
    p_prop.add_argument("--train-dir", required=True, type=Path)
    p_prop.add_argument("--perf-data", required=True, nargs="+", type=Path)
    p_prop.add_argument("--output-prefix", required=True, type=Path)
    p_prop.set_defaults(func=cmd_convert_propeller)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
