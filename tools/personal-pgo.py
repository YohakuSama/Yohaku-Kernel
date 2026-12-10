#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Advance the local 7945HX PGO workflow by one boot; never reboot automatically."""
import argparse
import hashlib
import json
import os
import platform
import pwd
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"
PROFILES = ("thinlto-afdo-train", "thinlto-propeller-train", "thinlto-propeller")
LOCK = ROOT / "sources.lock.json"


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def run(*args, capture=False):
    return subprocess.run([str(a) for a in args], cwd=ROOT, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text())


def inside(path):
    return "/work/" + path.resolve().relative_to(ROOT).as_posix()


def verify_sums(root, manifest):
    require(manifest.is_file(), f"Missing manifest: {manifest}")
    seen = set()
    for line in manifest.read_text().splitlines():
        match = re.fullmatch(r"([0-9a-f]{64}) [ *](.+)", line)
        require(match is not None, "Malformed manifest")
        checksum, filename = match.groups()
        path = Path(filename)
        # Older local builds recorded absolute /work paths; relocate only RPM
        # paths, never follow the original build machine's absolute path.
        if path.is_absolute():
            indexes = [i for i, part in enumerate(path.parts) if part in ("RPMS", "SRPMS")]
            require(len(indexes) == 1, "Unexpected absolute manifest path")
            path = Path(*path.parts[indexes[0]:])
        require(".." not in path.parts and path not in seen, "Unsafe or duplicate manifest path")
        seen.add(path)
        dest = root / path
        require(dest.is_file() and not dest.is_symlink() and dest.resolve().is_relative_to(root.resolve())
                and digest(dest) == checksum, f"Artifact verification failed: {dest}")
    require(seen, "Empty manifest")
    return seen


def verify_build(root, profile, inputs):
    require(digest(root / "sources.lock.json") == digest(LOCK), "Build source lock differs")
    seen = verify_sums(root, root / "SHA256SUMS")
    actual = {p.relative_to(root) for folder in ("RPMS", "SRPMS") for p in (root / folder).rglob("*.rpm")}
    require(actual == seen and len(list((root / "RPMS").rglob("*.rpm"))) == 5,
            "Incomplete or unexpected RPM set")
    pgo = verify_sums(root, root / "PGO-SHA256SUMS")
    require({Path(n) for n in ("pgo-vmlinux.zst", "pgo-build-id.txt", "pgo-kernel-release.txt",
                              "pgo-inputs.json", "verified-kernel.config", "build-environment.txt")} <= pgo,
            "Incomplete PGO training artifacts")
    metadata = read_json(root / "pgo-inputs.json")
    require(metadata["profile"] == profile and metadata["source_lock_sha256"] == digest(LOCK),
            "Wrong PGO build profile or source lock")
    require(metadata["inputs_sha256"] == {name: digest(path) for name, path in inputs.items()},
            "PGO input lineage mismatch")
    release = (root / "pgo-kernel-release.txt").read_text().strip()
    patterns = {
        PROFILES[0]: r"\.yohaku\.lto\.afdo\.train\.fc45\.x86_64$",
        PROFILES[1]: r"\.yohaku\.lto\.prop\.train\.pgo[0-9a-f]{16}\.fc45\.x86_64$",
        PROFILES[2]: r"\.yohaku\.(?:pgo|lto\.propeller\.pgo[0-9a-f]{16})\.fc45\.x86_64$",
    }
    require(re.search(patterns[profile], release), "Unexpected training/final release")
    lock = read_json(LOCK)
    prefix = f"{lock['kernel']['version']}-{lock.get('rpm_release', 1)}.yohaku."
    require(release.startswith(prefix) and len(release.encode("ascii")) <= 64,
            "PGO build release does not match current locked revision")
    expected_inputs = {PROFILES[0]: set(), PROFILES[1]: {"yohaku.afdo"},
                       PROFILES[2]: {"yohaku.afdo", "yohaku_cc_profile.txt", "yohaku_ld_profile.txt"}}
    require(set(inputs) == expected_inputs[profile], "Incomplete or unexpected PGO inputs")
    config = set((root / "verified-kernel.config").read_text().splitlines())
    require({"CONFIG_CC_IS_CLANG=y", "CONFIG_LTO_CLANG_THIN=y", "CONFIG_AUTOFDO_CLANG=y",
             "CONFIG_MZEN4=y", "CONFIG_SCHED_BORE=y", "CONFIG_MODULE_SIG_FORCE=y",
             "CONFIG_SECURITY_SELINUX=y", "CONFIG_LOCK_DOWN_KERNEL_FORCE_INTEGRITY=y"} <= config,
            "Required compiler, performance or security configuration missing")
    if profile != PROFILES[0]:
        require("CONFIG_PROPELLER_CLANG=y" in config, "Propeller not enabled")
    if inputs:
        identity = metadata["input_id"]
        payload = {key: value for key, value in metadata.items() if key != "input_id"}
        expected_id = hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()).hexdigest()[:16]
        require(identity == expected_id, "PGO input identity mismatch")
        if profile == PROFILES[2] and release.endswith(".yohaku.pgo.fc45.x86_64"):
            lock = read_json(LOCK)
            expected_release = f"{lock['kernel']['version']}-{lock.get('rpm_release', 1)}.yohaku.pgo.fc45.x86_64"
            require(release == expected_release, "Short final release differs from source lock")
        else:
            require(".pgo" + identity + "." in release, "PGO input ID differs from RPM release")
    return release


def ensure_image(state, name, dockerfile, builder=False):
    marker = state / (name + ".image")
    if marker.is_file():
        iid = marker.read_text().strip()
        require(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", iid), "Invalid saved image ID")
        run("podman", "image", "exists", iid)
        return iid
    with tempfile.TemporaryDirectory(prefix="yohaku-context-") as tmp:
        context = Path(tmp)
        shutil.copyfile(dockerfile, context / "Containerfile")
        if builder:
            for name2 in ("prepare.py", "sources.lock.json"):
                shutil.copyfile(ROOT / name2, context / name2)
            shutil.copytree(ROOT / "sources", context / "sources")
        iidfile = context / "iid"
        log = state / (name + "-build.log")
        # Keep the actual compiler failure across temporary context cleanup.
        command = ["podman", "build", "--layers", "-f", str(context / "Containerfile"),
                   "--iidfile", str(iidfile), str(context)]
        with log.open("w", encoding="utf-8") as output:
            with subprocess.Popen(command, cwd=ROOT, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace") as process:
                for line in process.stdout:
                    output.write(line)
                    output.flush()
                    print(line, end="", flush=True)
                status = process.wait()
        require(status == 0, f"{name} image build failed; complete output: {log}")
        iid = iidfile.read_text().strip()
        require(re.fullmatch(r"(?:sha256:)?[0-9a-f]{64}", iid), "Invalid built image ID")
        marker.write_text(iid + "\n")
        return iid


def ensure_mirror(state):
    mirror = state / "kernel.git"
    lock = read_json(LOCK)["kernel"]
    if not mirror.exists():
        run("git", "init", "--bare", mirror)
    # Exact fetch, no credentials. A successful fetch is reused after reboot.
    check = subprocess.run(["git", "-C", str(mirror), "cat-file", "-e", lock["commit"] + "^{commit}"],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    if check.returncode:
        run("git", "-c", "credential.helper=", "-C", mirror, "fetch", "--depth=1", "--no-tags",
            lock["repository"], lock["commit"])
        require(run("git", "-C", mirror, "rev-parse", "FETCH_HEAD", capture=True).strip() == lock["commit"],
                "Wrong fetched kernel commit")
    run("git", "-C", mirror, "update-ref", "refs/heads/locked", lock["commit"])
    return mirror


def run_logged(command, log, show_progress=False):
    # Use exclusive creation so no failed compiler log is overwritten.
    with log.open("x", encoding="utf-8") as output:
        # Monitoring is optional, read-only and never controls the build.
        import threading
        stop = threading.Event()
        watcher = None
        if show_progress:
            def watch():
                try:
                    from build_progress import monitor
                    monitor(log, ROOT, log.parent, interval=30, stop=stop)
                except (OSError, ValueError) as exc:
                    print(f"Progress display unavailable: {exc}", flush=True)
            watcher = threading.Thread(target=watch, daemon=True)
            watcher.start()
        try:
            with subprocess.Popen([str(a) for a in command], cwd=ROOT, stdout=subprocess.PIPE,
                                  stderr=subprocess.STDOUT, text=True, errors="replace") as process:
                for line in process.stdout:
                    output.write(line)
                    output.flush()
                    print(line, end="", flush=True)
                status = process.wait()
        finally:
            stop.set()
            if watcher is not None:
                watcher.join(timeout=1)
    require(status == 0, f"Kernel build failed; complete compiler output: {log}")


def image_run(image, *args, mirror=None, resume=False, log=None, jobs=12):
    mounts = ["-v", str(ROOT) + ":/work:Z", "-w", "/work"]
    if mirror:
        mounts += ["-v", str(mirror) + ":/mirror:ro,Z",
                   "-e", "YOHAKU_GIT_MIRROR=/mirror", "-e", "YOHAKU_SKIP_DISTRO_SYNC=1",
                   "-e", "YOHAKU_SKIP_BUILDDEP=1", "-e", f"YOHAKU_JOBS={jobs}"]
        if resume:
            mounts += ["-e", "YOHAKU_RESUME_BUILD=1"]
    command = ["podman", "run", "--rm", "--network=none", *mounts, image, *args]
    if log is None:
        run(*command)
    else:
        run_logged(command, log, show_progress=True)


def toolchain(image):
    return run("podman", "run", "--rm", "--network=none", image, "rpm", "-q",
               "zstd", "libzstd", "libzstd-devel", "gcc", "clang", "lld", "llvm", "rust",
               capture=True).splitlines()


def build(state, image, mirror, profile, inputs, resume=False, jobs=12):
    target = state / profile
    resuming = False
    # Reuse the user's earlier AutoFDO training build only when all checks,
    # source lock and exact compiler package versions match the frozen image.
    candidates = [target]
    if profile == PROFILES[0]:
        candidates.append(ROOT / "dist" / profile)
    versions = set(toolchain(image))
    for path in candidates:
        if not path.exists():
            continue
        try:
            verify_build(path, profile, inputs)
            require(versions <= set((path / "build-environment.txt").read_text().splitlines()),
                    "Compiler/toolchain differs")
            print("Reusing verified build:", path, flush=True)
            return path
        except (RuntimeError, OSError, ValueError) as exc:
            if path == target:
                # Preserve failed output instead of deleting a user's artifacts.
                if resume:
                    resuming = True
                    break
                raise RuntimeError(f"Partial or mismatched build {path}: {exc}. Inspect logs and use --resume-build for an eligible prepared tree.") from exc
            print("Existing external training build not reused:", exc, flush=True)
    arguments = [profile, inside(target)]
    if inputs:
        arguments.append(inside(inputs["yohaku.afdo"]))
    if profile == PROFILES[2]:
        arguments.append(inside(inputs["yohaku_cc_profile.txt"]).removesuffix("_cc_profile.txt"))
    # Store each attempt outside the output tree so it remains empty on a new build.
    import time
    log = state / f"{profile}-build-{time.time_ns()}.log"
    print(f"Kernel build: {jobs} parallel jobs (resume={resuming}); log: {log}", flush=True)
    image_run(image, "bash", "build.sh", *arguments, mirror=mirror, resume=resuming, log=log, jobs=jobs)
    verify_build(target, profile, inputs)
    require(versions <= set((target / "build-environment.txt").read_text().splitlines()), "Build toolchain changed")
    return target


def booted():
    deployments = json.loads(run("rpm-ostree", "status", "--json", capture=True))["deployments"]
    require(deployments and deployments[0].get("booted") and not deployments[0].get("staged"),
            "Finish or cancel the pending deployment before advancing")
    return deployments[0]


def acceptance_matches(report, current, release):
    identity = {key: current.get(key) for key in ("checksum", "serial", "osname")}
    return (all(value is not None for value in identity.values())
            and report.get("status") == "PASS" and report.get("kernel") == release
            and report.get("deployment") == identity)


def stage(state, candidate, current, configure):
    kver = (candidate / "pgo-kernel-release.txt").read_text().strip()
    marker = state / (kver + "." + current["checksum"] + ".bundle")
    configure_args = ["--configure-nvidia-testing"] if configure else []
    print("[Yohaku] Preparing and signing kernel, NVIDIA and Legion packages", flush=True)
    run("sudo", "bash", TOOLS / "install-updater.sh")
    if marker.is_file():
        bundle = marker.read_text().strip()
    else:
        driver = run("rpm", "-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}",
                     "xorg-x11-drv-nvidia", capture=True).strip()
        kmod = run("rpm", "-q", "--qf", "%{EPOCHNUM}:%{VERSION}-%{RELEASE}",
                   "kmod-nvidia-open-" + platform.release(), capture=True).strip()
        command = ["sudo", "yohaku-update", "--candidate", str(candidate), "--driver", driver,
                   "--kmod", kmod, *configure_args]
        bundle = None
        with subprocess.Popen(command, stdout=subprocess.PIPE, text=True, cwd=ROOT) as proc:
            for line in proc.stdout:
                print(line, end="", flush=True)
                if line.startswith("Verified bundle: "):
                    bundle = line.partition(": ")[2].strip()
            require(proc.wait() == 0, "Local signed bundle preparation failed")
        require(bundle and bundle.startswith("/var/lib/yohaku-update/candidate-") and bundle.endswith("/bundle"),
                "Missing verified bundle path")
        marker.write_text(bundle + "\n")
    args = ["sudo", "yohaku-update", "--bundle", bundle, "--stage", *configure_args]
    # Personal PGO keeps the installed NVIDIA userspace EVR. Once perf is
    # present (or the candidate is final), no new network package is intended.
    # Preserve the verified bundle marker if cache-only resolution fails.
    if ".train." not in kver or shutil.which("perf"):
        args.append("--cache-only")
    print("[Yohaku] Staging signed Atomic deployment" +
          (" (cache-only)" if "--cache-only" in args else ""), flush=True)
    run(*args)
    print("Pending deployment verified:", kver, flush=True)
    print("Reboot manually, then run this same command again.", flush=True)


def record(state, train, name, seconds, conventional=False):
    release = (train / "pgo-kernel-release.txt").read_text().strip()
    require(platform.release() == release, "Boot the exact training kernel")
    run("nvidia-smi")
    if conventional:
        require(shutil.which("perf") is not None, "Install Fedora perf before training")
        require(not Path("/sys/module/nouveau").exists() and
                run("modinfo", "-F", "license", "nvidia", capture=True).strip() == "Dual MIT/GPL",
                "NVIDIA Open required for PGO training")
        collector = ("python3", TOOLS / "pgo-collect.py")
    else:
        run("sudo", "bash", TOOLS / "install-updater.sh")
        collector = ("yohaku-pgo-collect",)
    raw = state / (name + ".perf.data")
    if not raw.exists():
        user = pwd.getpwuid(os.getuid()).pw_name
        print("Recording real system-wide kernel branches. Use your desktop normally during sampling.", flush=True)
        run("sudo", *collector, "record", "--train-dir", train, "--output", raw,
            "--", "runuser", "-u", user, "--", "python3", TOOLS / "benchmark-suite.py",
            "--repeats", "1", "--training-seconds", str(seconds), "--io-dir", Path.home(),
            "--output", state / (name + "-workload.json"))
    return raw


def profile_provenance(state, train, raw, outputs, converter):
    marker = state / (raw.name + ".provenance.json")
    data = {
        "training_kernel": (train / "pgo-kernel-release.txt").read_text().strip(),
        "training_build_id": (train / "pgo-build-id.txt").read_text().strip(),
        "source_lock": digest(LOCK),
        "sample_sha256": digest(raw),
        "converter_image": converter,
        "profiles": {path.name: digest(path) for path in outputs},
    }
    if marker.exists():
        require(read_json(marker) == data, "Profile/sample lineage differs from saved provenance")
    else:
        # Only the caller who has just converted the sample may create this
        # record; do not retroactively trust unknown existing profiles.
        marker.write_text(json.dumps(data, indent=2) + "\n")


def convert(state, train, raw, outputs, converter, *arguments):
    marker = state / (raw.name + ".provenance.json")
    present = [p.is_file() for p in outputs]
    if any(present):
        require(all(present) and marker.is_file(), "Incomplete or unproven existing profile output")
    else:
        require(not marker.exists(), "Missing profiles for existing provenance record")
        image_run(converter, "python3", "/work/tools/pgo-collect.py", *arguments)
    profile_provenance(state, train, raw, outputs, converter)


def choose_jobs(cpus, available_kib, requested=None):
    """Bound compile concurrency by CPU affinity and a conservative RAM budget."""
    require(cpus > 0, "No CPUs available")
    limit = min(32, cpus)
    if requested is not None:
        require(1 <= requested <= limit, "Explicit jobs exceed available CPUs (max 32)")
        return requested
    # Keep 2 GiB free for the desktop, linker and filesystem overhead.
    # 640 MiB/job is a starting estimate, not an OOM guarantee. Avoid
    # oversubscribing SMT on this 16-GiB laptop even when zram is available.
    require(available_kib >= 4 * 1024**2, "Less than 4 GiB RAM available; close heavy applications")
    return max(1, min(limit, 16, (available_kib - 2 * 1024**2) // (640 * 1024)))


def available_memory_kib():
    match = re.search(r"(?m)^MemAvailable:\s+(\d+) kB$", Path("/proc/meminfo").read_text())
    require(match is not None, "Cannot read available physical memory")
    return int(match[1])


def step_for(kver):
    if re.fullmatch(r"\d+\.\d+\.\d+-\d+(?:\.[1-9]\d*)?\.yohaku\.(?:pgo|lto\.propeller\.pgo[0-9a-f]{16})\.fc45\.x86_64", kver):
        return "accept"
    if ".lto.prop.train." in kver:
        return "propeller"
    if ".lto.afdo.train." in kver:
        return "afdo"
    if ".yohaku." in kver and ".pgo" not in kver and ".train." not in kver:
        return "start"
    raise RuntimeError("Unsupported running kernel for this personal workflow: " + kver)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--configure-nvidia-testing", action="store_true",
                    help="Explicitly allow a scoped NVIDIA-only testing source")
    ap.add_argument("--fedora", action="store_true",
                    help="Conventional Fedora 45; sign full bundles and print DNF preview, never install")
    ap.add_argument("--build-only", action="store_true",
                    help="Build the current PGO stage without signing or deploying its output")
    ap.add_argument("--training-seconds", type=int, default=180)
    ap.add_argument("--jobs", type=int, help="Explicit compile jobs; default chooses up to 16 based on available RAM and CPU affinity")
    ap.add_argument("--suspend", action="store_true", help="Include real sleep/wake in final acceptance")
    ap.add_argument("--resume-build", action="store_true",
                    help="Explicitly resume an incomplete prepared RPM tree after checking frozen inputs")
    args = ap.parse_args()
    cpus = len(os.sched_getaffinity(0))
    available = available_memory_kib()
    args.jobs = choose_jobs(cpus, available, args.jobs)
    print(f"Local build budget: {cpus} available logical CPUs, {available / 1024**2:.1f} GiB available RAM, {args.jobs} compile jobs", flush=True)
    require(os.geteuid() != 0, "Run as the desktop user, not sudo")
    require(args.training_seconds >= 120, "Use at least 120 seconds of mixed load per training stage")
    require("AMD Ryzen 9 7945HX" in Path("/proc/cpuinfo").read_text() and
            "amd_lbr_v2" in Path("/proc/cpuinfo").read_text(), "This workflow is for the 7945HX with AMD LBR v2")
    atomic = Path("/run/ostree-booted").exists()
    os_release = platform.freedesktop_os_release()
    require(os_release.get("ID") == "fedora" and os_release.get("VERSION_ID") == "45"
            and platform.machine() == "x86_64", "Fedora 45 x86_64 required")
    require(atomic != args.fedora, "Use --fedora only on conventional Fedora; omit on Atomic")
    require(not (args.fedora and args.configure_nvidia_testing),
            "Conventional Fedora keeps installed driver and existing repository configuration")
    os.umask(0o077)
    state = ROOT / "dist/personal-pgo" / digest(LOCK)[:16]
    state.mkdir(parents=True, exist_ok=True)
    state.chmod(0o700)
    import fcntl
    with (state / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        current = {} if args.fedora else booted()
        step = step_for(platform.release())
        phase = {"start": "1/4 Prepare AutoFDO training kernel", "afdo": "2/4 AutoFDO / Propeller training kernel",
                 "propeller": "3/4 Propeller / final optimized kernel", "accept": "4/4 Final acceptance"}[step]
        print("[Yohaku] Workflow stage " + phase, flush=True)
        def finish(candidate):
            if args.build_only:
                print("Verified local unsigned candidate:", candidate, flush=True)
                if args.fedora:
                    import shlex
                    print(shlex.join(["sudo", "python3", str(TOOLS / "fedora-full-bundle.py"),
                                      "--candidate", str(candidate)]), flush=True)
                return
            if args.fedora:
                run("sudo", "python3", TOOLS / "fedora-full-bundle.py", "--candidate", candidate)
            else:
                stage(state, candidate, current, args.configure_nvidia_testing)

        afdo = state / "yohaku.afdo"
        cc = state / "yohaku_cc_profile.txt"
        ld = state / "yohaku_ld_profile.txt"
        final_inputs = {"yohaku.afdo": afdo, "yohaku_cc_profile.txt": cc, "yohaku_ld_profile.txt": ld}
        if step == "accept":
            require(not args.build_only, "Final kernel already booted; omit --build-only for acceptance")
            final = state / PROFILES[2]
            release = verify_build(final, PROFILES[2], final_inputs)
            require(platform.release() == release, "Wrong final optimized kernel")
            require(args.suspend, "Pass --suspend to include the required physical sleep/wake check")
            report = state / "acceptance.json"
            if not args.fedora and report.is_file() and acceptance_matches(read_json(report), current, release):
                print("Acceptance already passed for this deployment:", report)
                return
            run("python3", TOOLS / "release-check.py", "--expected", release, "--candidate", final,
                "--output", report, "--suspend", *(["--fedora"] if args.fedora else []))
            return

        # Freeze the builder now; defer the converter until before the first sampling.
        image = ensure_image(state, "builder", TOOLS / "pgo-builder.Containerfile", builder=True)
        mirror = ensure_mirror(state)
        train = build(state, image, mirror, PROFILES[0], {}, resume=args.resume_build, jobs=args.jobs)
        if step == "start":
            finish(train)
            return
        converter = ensure_image(state, "converter", TOOLS / "pgo-converter.Containerfile")
        if step == "afdo":
            raw = record(state, train, "afdo", args.training_seconds, conventional=args.fedora)
            convert(state, train, raw, [afdo], converter, "convert-afdo",
                    "--train-dir", inside(train), "--perf-data", inside(raw), "--output", inside(afdo))
            prop_train = build(state, image, mirror, PROFILES[1], {"yohaku.afdo": afdo}, resume=args.resume_build, jobs=args.jobs)
            finish(prop_train)
            return
        prop_train = state / PROFILES[1]
        verify_build(prop_train, PROFILES[1], {"yohaku.afdo": afdo})
        raw = record(state, prop_train, "propeller", args.training_seconds, conventional=args.fedora)
        require((state / "afdo.perf.data.provenance.json").is_file(), "Missing AutoFDO provenance")
        profile_provenance(state, train, state / "afdo.perf.data", [afdo], converter)
        convert(state, prop_train, raw, [cc, ld], converter, "convert-propeller",
                "--train-dir", inside(prop_train), "--perf-data", inside(raw),
                "--output-prefix", inside(state / "yohaku"))
        final = build(state, image, mirror, PROFILES[2], final_inputs, resume=args.resume_build, jobs=args.jobs)
        finish(final)


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Personal PGO stopped without rebooting: {exc}")
