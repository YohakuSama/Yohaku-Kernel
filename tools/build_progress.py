#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only progress reporting for personal Yohaku RPM builds.

Kbuild does not publish an exact total. Object counts from a compatible
completed build are a proxy, not a guarantee of completed work or total ETA.
"""
import argparse
import hashlib
import os
import re
import time
from pathlib import Path

PROFILES = ("thinlto-afdo-train", "thinlto-propeller-train", "thinlto-propeller")
OBJECT = re.compile(r"^\s*(CC|AS|RUSTC)\s+(?:\[M\]\s+)?(\S+\.o)\s*$")
MODULE = re.compile(r"^\s*LD\s+\[M\]\s+(\S+\.ko)\s*$")


def duration(seconds):
    seconds = max(0, int(seconds))
    return f"{seconds // 3600:02}:{seconds // 60 % 60:02}:{seconds % 60:02}"


def config_values(path):
    return {line for line in path.read_text().splitlines()
            if (line.startswith("CONFIG_") or line.endswith(" is not set"))
            and not re.match(r"^(?:# )?CONFIG_PROPELLER_CLANG(?:=| is not set)", line)}


def kernel_tree(target):
    candidates = sorted((target / "BUILD").glob("*/linux-*"))
    return next((p for p in candidates if (p / ".config").is_file()), None)


def object_paths(tree):
    """Count existing Kbuild objects with saved command records."""
    if tree is None:
        return set()
    result = set()
    for directory, dirs, files in os.walk(tree):
        # Ignore host tools and source control; count target Kbuild objects.
        if Path(directory) == tree:
            dirs[:] = [d for d in dirs if d not in ("tools", "scripts", ".git")]
        file_set = set(files)
        for name in files:
            if name.endswith(".o") and "." + name + ".cmd" in file_set:
                result.add((Path(directory) / name).relative_to(tree).as_posix())
    return result


def reference_objects(root, state, target, tree):
    if tree is None:
        return set()
    current_config = config_values(tree / ".config")
    if not current_config:
        return set()
    lock = (root / "sources.lock.json").read_bytes()
    for folder in (state, root / "dist"):
        for profile in PROFILES:
            candidate = folder / profile
            if candidate == target or not (candidate / "PGO-SHA256SUMS").is_file():
                continue
            try:
                if (candidate / "sources.lock.json").read_bytes() != lock:
                    continue
                if config_values(candidate / "verified-kernel.config") != current_config:
                    continue
                targets = object_paths(kernel_tree(candidate))
            except OSError:
                continue
            if targets:
                return targets
    return set()


class Progress:
    def __init__(self, log):
        self.log = log
        self.offset = 0
        self.phase = "Preflight / source preparation"
        self.objects = set()
        self.modules = set()
        self.last = ""
        self.terminal = False
        self.start = log.stat().st_mtime
        # Timestamped logs use time.time_ns(); old log files still work.
        match = re.search(r"-build-(\d{19})\.log$", log.name)
        if match:
            self.start = int(match[1]) / 1e9

    def consume(self, line):
        stripped = line.strip()
        if not stripped:
            return
        self.last = stripped
        if "PASS: full build, RPM presence and required kernel config" in line:
            self.phase = "RPM build and artifact checks passed"
            self.terminal = True
        elif "RPM build errors:" in line or "Bad exit status from" in line:
            self.phase = "RPM build failed"
            self.terminal = True
        elif self.terminal:
            return
        elif "Executing(%prep)" in line:
            self.phase = "Source extraction / patching"
        elif "Executing(%build)" in line:
            self.phase = "Kernel object compilation"
        elif "Executing(%install)" in line:
            self.phase = "Install / module compression"
        elif "Processing files:" in line or "Wrote:" in line:
            self.phase = "RPM packaging"
        elif "Executing(%clean)" in line or "Executing(rmbuild)" in line:
            self.phase = "RPM cleanup / artifact checks"
        elif self.phase in ("Kernel object compilation", "Kernel link / BTF / module link"):
            obj = OBJECT.match(line)
            mod = MODULE.match(line)
            if obj:
                self.objects.add(obj[2])
            if mod:
                self.modules.add(mod[1])
            if mod or re.search(r"^\s*(?:LTO|MODPOST|BTF)\b|\bLD\s+(?:vmlinux(?:\.o)?|\.tmp_vmlinux\S*)", line):
                self.phase = "Kernel link / BTF / module link"

    def refresh(self):
        with self.log.open("rb") as handle:
            handle.seek(self.offset)
            while True:
                pos = handle.tell()
                raw = handle.readline()
                if not raw:
                    break
                if not raw.endswith(b"\n"):
                    handle.seek(pos)
                    break
                self.consume(raw.decode("utf-8", errors="replace"))
            self.offset = handle.tell()

    def summary(self, now=None, present=None, reference=None, rate=None):
        now = time.time() if now is None else now
        age = duration(now - self.log.stat().st_mtime)
        # A passed/failed log must not keep claiming active compilation.
        elapsed_end = self.log.stat().st_mtime if self.terminal else now
        lines = [f"[Yohaku] {self.phase} | elapsed {duration(elapsed_end - self.start)}"
                 f" | last log {age} ago"]
        if self.objects or self.modules:
            lines.append(f"  This attempt: {len(self.objects):,} unique object commands, "
                         f"{len(self.modules):,} module link commands")
        if present is not None and not self.terminal:
            lines.append(f"  Objects on disk: {len(present):,} (including reused objects)")
            if reference and self.phase == "Kernel object compilation":
                done = len(present & reference)
                total = len(reference)
                pct = 100 * done / total
                bars = int(pct / 5)
                lines.append(f"  Object coverage estimate: [{'#' * bars}{'.' * (20-bars)}] "
                             f"{pct:.1f}% ({done:,}/{total:,}, reference build)")
                if rate and rate > 0 and done < total:
                    lines.append(f"  Object-phase ETA estimate: {duration((total-done)/rate)} "
                                 "(excludes linking, RPMs and deployment)")
            elif self.phase == "Kernel object compilation":
                lines.append("  No comparable completed object tree; total/ETA unknown.")
        if self.last:
            lines.append("  Last: " + self.last[:180])
        return "\n".join(lines)


def monitor(log, root, state, interval=15, stop=None, once=False):
    progress = Progress(log)
    profile = log.name.rsplit("-build-", 1)[0]
    target = state / profile
    reference = set()
    reference_checked = False
    previous = None
    while True:
        progress.refresh()
        now = time.time()
        present = None
        rate = None
        if not progress.terminal and progress.phase == "Kernel object compilation":
            tree = kernel_tree(target)
            if tree is not None:
                if not reference_checked:
                    reference = reference_objects(root, state, target, tree)
                    reference_checked = True
                present = object_paths(tree)
                if reference:
                    done = len(present & reference)
                    if previous is not None and now > previous[0] and done > previous[1]:
                        rate = (done - previous[1]) / (now - previous[0])
                    previous = (now, done)
        print(progress.summary(now, present, reference, rate), flush=True)
        if once or progress.terminal:
            return
        if stop is None:
            time.sleep(interval)
        elif stop.wait(interval):
            return


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, default=Path.cwd())
    parser.add_argument("--interval", type=int, default=10)
    parser.add_argument("--once", action="store_true")
    args = parser.parse_args()
    if args.interval < 5:
        parser.error("--interval must be at least 5 seconds")
    root = args.root.resolve()
    state = root / "dist/personal-pgo" / hashlib.sha256((root / "sources.lock.json").read_bytes()).hexdigest()[:16]
    logs = list(state.glob("thinlto-*-build-*.log"))
    if not logs:
        parser.error("No timestamped personal kernel build log found")
    log = max(logs, key=lambda p: p.stat().st_mtime_ns)
    print("Reading:", log, flush=True)
    print("Read-only monitor; Ctrl+C stops only this monitor.", flush=True)
    monitor(log, root, state, interval=args.interval, once=args.once)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
