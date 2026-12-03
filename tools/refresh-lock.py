#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Create source snapshots for an explicitly chosen, compatible upstream candidate."""
import argparse
import copy
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
import urllib.request
from pathlib import Path
from upstream import ROOT, remote_tags, tag_version

def require(ok, message):
    if not ok:
        raise RuntimeError(message)

def blob(data):
    return hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data).hexdigest()

def raw_file(repo, commit, path):
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Use an exact 40-character commit")
    url = "https://raw.githubusercontent.com/" + repo + "/" + commit + "/" + path
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()

def verify_directsync(tsc, sync):
    """Fail closed if the reviewed direct TSC synchronization path changes."""
    require(b'"directsync"' in tsc and b'tsc_allow_direct_sync = 1' in tsc,
            "TSC directsync boot parameter missing; review upstream changes")
    require(b'tsc_allow_direct_sync' in sync and b'write_tsc_adjustment' in sync,
            "TSC direct synchronization implementation changed; review upstream changes")

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--kernel-tag", required=True)
    ap.add_argument("--packaging-commit", required=True)
    ap.add_argument("--config-commit", required=True)
    ap.add_argument("--patch-commit", required=True)
    ap.add_argument("--ogc-tag")
    ap.add_argument("--ogc-base-commit")
    ap.add_argument("--apply", action="store_true", help="Write candidate snapshots into a clean checkout after audit")
    args = ap.parse_args()
    require(not subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip(),
            "Use a clean checkout")
    lock = json.loads((ROOT / "sources.lock.json").read_text())
    new = copy.deepcopy(lock)
    version = tag_version("cachyos", args.kernel_tag)
    require(version is not None, "Only stable CachyOS tags are accepted")
    require(version > tag_version("cachyos", lock["kernel"]["ref"]), "Choose a newer stable tag")
    tags = remote_tags(lock["kernel"]["repository"])
    require(args.kernel_tag in tags, "Unknown kernel tag")
    commit = tags[args.kernel_tag]
    verify_directsync(raw_file("CachyOS/linux", commit, "arch/x86/kernel/tsc.c"),
                      raw_file("CachyOS/linux", commit, "arch/x86/kernel/tsc_sync.c"))
    new["kernel"].update(version=".".join(map(str, version[:3])), ref=args.kernel_tag, commit=commit)
    new["rpm_release"] = (lock.get("rpm_release", 1) + 1
                          if new["kernel"]["version"] == lock["kernel"]["version"] else 1)
    ogc = lock["ogc"]
    if args.ogc_tag:
        require(args.ogc_base_commit is not None, "A reviewed OGC stable-base commit is required")
        require(tag_version("ogc", args.ogc_tag) is not None, "Only stable OGC tags are accepted")
        require(tag_version("ogc", args.ogc_tag) >= tag_version("ogc", ogc["ref"]), "OGC downgrade refused")
        refs = remote_tags(ogc["repository"])
        require(args.ogc_tag in refs, "Unknown OGC tag")
        new["ogc"].update(ref=args.ogc_tag, commit=refs[args.ogc_tag], stable_base=args.ogc_base_commit)
    else:
        require(args.ogc_base_commit is None, "Use --ogc-base-commit with --ogc-tag")
    path = new["ogc"]["selected_path"]
    before = raw_file("CachyOS/linux", commit, path)
    after = raw_file("OpenGamingCollective/linux", new["ogc"]["commit"], path)
    if args.ogc_tag:
        original = raw_file("OpenGamingCollective/linux", new["ogc"]["stable_base"], path)
    else:
        original = (ROOT / "sources/group_cpus.c.before").read_bytes()
        require(blob(original) == lock["files"]["sources/group_cpus.c.before"]["blob"],
                "Current local preimage differs from its lock")
    require(before == original and before != after,
            "OGC preimage changed or patch was integrated; review and rebase/drop patch manually")
    snapshots = {}
    refs = {
        "sources/cachyos-kernel.spec": args.packaging_commit,
        "sources/cachyos.config": args.config_commit,
        "sources/bore.patch": args.patch_commit,
        "sources/dkms-clang.patch": args.patch_commit,
        "sources/group_cpus.c.before": commit,
        "sources/group_cpus.c.ogc": new["ogc"]["commit"],
    }
    for filename, ref in refs.items():
        record = new["files"][filename]
        if filename.endswith("bore.patch") or filename.endswith("dkms-clang.patch"):
            record["path"] = re.sub(r"^\d+\.\d+/", ".".join(map(str, version[:2])) + "/", record["path"])
        data = raw_file(record["repository"], ref, record["path"])
        snapshots[filename] = data
        record.update(ref=ref, blob=blob(data))
    for shared in new["shared_identical_files"]:
        a = raw_file("CachyOS/linux", commit, shared["path"])
        b = raw_file("OpenGamingCollective/linux", new["ogc"]["commit"], shared["path"])
        require(a == b, "Shared-file equivalence changed: " + shared["path"] + "; review manually")
        shared["blob"] = blob(a)
    with tempfile.TemporaryDirectory(prefix="yohaku-lock-") as tmp:
        candidate = Path(tmp)
        shutil.copy2(ROOT / "prepare.py", candidate / "prepare.py")
        (candidate / "sources").mkdir()
        for name, data in snapshots.items():
            (candidate / name).write_bytes(data)
        (candidate / "sources.lock.json").write_text(json.dumps(new, indent=2) + "\n")
        for profile in ("gcc", "thinlto"):
            subprocess.run(["python3", str(candidate / "prepare.py"), "--topdir",
                            str(candidate / ("audit-" + profile)), "--profile", profile], check=True)
        print(json.dumps(new, indent=2))
        if args.apply:
            for name, data in snapshots.items():
                (ROOT / name).write_bytes(data)
            (ROOT / "sources.lock.json").write_text(json.dumps(new, indent=2) + "\n")
            print("Candidate written. Review git diff, then commit to trigger CI. No deployment was changed.")
        else:
            print("Dry run only. Repeat with --apply after review.")

if __name__ == "__main__":
    main()
