#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Create source snapshots for an explicitly chosen, compatible upstream candidate."""
import argparse
import copy
import hashlib
import json
import os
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


def git_run(*args, cwd=None, capture=False):
    cmd = [
        "git",
        "-c",
        "credential.helper=",
        "-c",
        "credential.https://github.com.helper=",
        *args,
    ]
    return subprocess.run(
        cmd,
        cwd=cwd,
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        check=True,
        text=capture,
        stdout=subprocess.PIPE if capture else None,
    ).stdout


def raw_file(repo, commit, path):
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Use an exact 40-character commit")
    url = "https://raw.githubusercontent.com/" + repo + "/" + commit + "/" + path
    with urllib.request.urlopen(url, timeout=60) as response:
        return response.read()


def raw_file_optional(repo, commit, path):
    require(re.fullmatch(r"[0-9a-f]{40}", commit), "Use an exact 40-character commit")
    url = "https://raw.githubusercontent.com/" + repo + "/" + commit + "/" + path
    try:
        with urllib.request.urlopen(url, timeout=60) as response:
            return response.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def verify_directsync(tsc, sync):
    """Fail closed if the reviewed direct TSC synchronization path changes."""
    require(
        b'"directsync"' in tsc and b"tsc_allow_direct_sync = 1" in tsc,
        "TSC directsync boot parameter missing; review upstream changes",
    )
    require(
        b"tsc_allow_direct_sync" in sync and b"write_tsc_adjustment" in sync,
        "TSC direct synchronization implementation changed; review upstream changes",
    )


def verify_patch_stack_remote(commit, snapshots):
    """Fetch touched files at the candidate commit and verify zero-fuzz patch application."""
    patch_names = [
        name
        for name in (
            "sources/bore.patch",
            "sources/dkms-clang.patch",
            "sources/ogc-group-cpus.patch",
            "sources/sched-cache-visited-cpus.patch",
            "sources/block-cachy-mq-default.patch",
            "sources/dm-crypt-no-workqueue.patch",
            "sources/mm-le9uo.patch",
        )
        if name in snapshots
    ]
    paths = set()
    for name in patch_names:
        text = snapshots[name].decode("utf-8")
        for marker in (r"^\+\+\+ b/(.+)$", r"^--- a/(.+)$"):
            for m in re.finditer(marker, text, re.M):
                rel = m.group(1)
                if rel != "/dev/null":
                    paths.add(rel)
    fetched = {}
    for rel in sorted(paths):
        content = raw_file_optional("CachyOS/linux", commit, rel)
        if content is not None:
            fetched[rel] = content
    with tempfile.TemporaryDirectory(prefix="yohaku-refresh-stack-") as tmp:
        base = Path(tmp) / "base"
        base.mkdir()
        for rel, content in fetched.items():
            dest = base / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(content)
        patch_dir = Path(tmp) / "patches"
        patch_dir.mkdir()
        for name in patch_names:
            (patch_dir / Path(name).name).write_bytes(snapshots[name])
        for mode in ("gcc", "clang"):
            sandbox = Path(tmp) / ("mode-" + mode)
            shutil.copytree(base, sandbox)
            git_run("init", "-q", cwd=sandbox)
            for name in patch_names:
                pname = Path(name).name
                if pname == "dkms-clang.patch" and mode == "gcc":
                    continue
                pfile = str(patch_dir / pname)
                git_run("apply", "--check", pfile, cwd=sandbox)
                subprocess.run(
                    ["patch", "-d", str(sandbox), "-p1", "--fuzz=0", "--silent", "-i", pfile],
                    check=True,
                )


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
    require(
        not git_run("status", "--porcelain", cwd=ROOT, capture=True).strip(),
        "Use a clean checkout",
    )
    lock = json.loads((ROOT / "sources.lock.json").read_text())
    new = copy.deepcopy(lock)
    version = tag_version("cachyos", args.kernel_tag)
    require(version is not None, "Only stable CachyOS tags are accepted")
    require(version > tag_version("cachyos", lock["kernel"]["ref"]), "Choose a newer stable tag")
    tags = remote_tags(lock["kernel"]["repository"])
    require(args.kernel_tag in tags, "Unknown kernel tag")
    commit = tags[args.kernel_tag]
    verify_directsync(
        raw_file("CachyOS/linux", commit, "arch/x86/kernel/tsc.c"),
        raw_file("CachyOS/linux", commit, "arch/x86/kernel/tsc_sync.c"),
    )
    new["kernel"].update(version=".".join(map(str, version[:3])), ref=args.kernel_tag, commit=commit)
    revision = lock.get("rpm_release", 1)
    require((type(revision) is int and revision > 0)
            or (type(revision) is str and re.fullmatch(r"[1-9][0-9]*\.[1-9][0-9]*", revision)),
            "Invalid source lock revision")
    if new["kernel"]["version"] != lock["kernel"]["version"]:
        new["rpm_release"] = 1
    elif type(revision) is int:
        new["rpm_release"] = revision + 1
    else:
        major, minor = map(int, revision.split("."))
        new["rpm_release"] = f"{major}.{minor + 1}"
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
    if args.ogc_tag:
        original = raw_file("OpenGamingCollective/linux", new["ogc"]["stable_base"], path)
    else:
        original = (ROOT / "sources/group_cpus.c.before").read_bytes()
        require(
            blob(original) == lock["files"]["sources/group_cpus.c.before"]["blob"],
            "Current local preimage differs from its lock",
        )
    require(
        before == original,
        "group_cpus.c preimage changed upstream; review and rebase/drop ogc-group-cpus.patch manually",
    )
    snapshots = {}
    remote_refs = {
        "sources/cachyos-kernel.spec": args.packaging_commit,
        "sources/cachyos.config": args.config_commit,
        "sources/bore.patch": args.patch_commit,
        "sources/dkms-clang.patch": args.patch_commit,
        "sources/group_cpus.c.before": commit,
    }
    for filename, record in new["files"].items():
        if filename in remote_refs:
            ref = remote_refs[filename]
            if filename.endswith("bore.patch") or filename.endswith("dkms-clang.patch"):
                record["path"] = re.sub(r"^\d+\.\d+/", ".".join(map(str, version[:2])) + "/", record["path"])
            data = raw_file(record["repository"], ref, record["path"])
            snapshots[filename] = data
            record.update(ref=ref, blob=blob(data))
        else:
            local_data = (ROOT / filename).read_bytes()
            require(blob(local_data) == lock["files"][filename]["blob"], f"Local patch modified: {filename}")
            snapshots[filename] = local_data
    for shared in new["shared_identical_files"]:
        a = raw_file("CachyOS/linux", commit, shared["path"])
        b = raw_file("OpenGamingCollective/linux", new["ogc"]["commit"], shared["path"])
        require(a == b, "Shared-file equivalence changed: " + shared["path"] + "; review manually")
        shared["blob"] = blob(a)
    verify_patch_stack_remote(commit, snapshots)
    with tempfile.TemporaryDirectory(prefix="yohaku-lock-") as tmp:
        candidate = Path(tmp)
        shutil.copy2(ROOT / "prepare.py", candidate / "prepare.py")
        (candidate / "sources").mkdir()
        for name, data in snapshots.items():
            (candidate / name).write_bytes(data)
        (candidate / "sources.lock.json").write_text(json.dumps(new, indent=2) + "\n")
        for profile in ("gcc", "thinlto", "thinlto-afdo-train"):
            subprocess.run(
                [
                    "python3",
                    str(candidate / "prepare.py"),
                    "--topdir",
                    str(candidate / ("audit-" + profile)),
                    "--profile",
                    profile,
                ],
                check=True,
            )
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
