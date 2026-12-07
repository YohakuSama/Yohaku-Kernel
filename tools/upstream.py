#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Read-only stable-tag check; generate a reviewed lock candidate separately."""
import argparse
import json
import re
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PATTERNS = {
    "cachyos": r"cachyos-(\d+)\.(\d+)\.(\d+)-(\d+)",
    "ogc": r"v(\d+)\.(\d+)\.(\d+)-ogc(\d+)",
    "legion": r"v(\d+)\.(\d+)\.(\d+)",
    "nvidia": r"v?(\d+)\.(\d+)\.(\d+)",
}
NVIDIA = "https://github.com/NVIDIA/open-gpu-kernel-modules.git"

def tag_version(kind, tag):
    match = re.fullmatch(PATTERNS[kind], tag)
    return tuple(map(int, match.groups())) if match else None

def parse_refs(raw):
    tags = {}
    peeled = {}
    for line in raw.splitlines():
        sha, sep, ref = line.partition("\t")
        if not sep or not re.fullmatch(r"[0-9a-f]{40}", sha):
            continue
        if not ref.startswith("refs/tags/"):
            continue
        name = ref[len("refs/tags/"):]
        if name.endswith("^{}"):
            peeled[name[:-3]] = sha
        else:
            tags[name] = sha
    return {tag: peeled.get(tag, sha) for tag, sha in tags.items()}

def remote_tags(url):
    raw = subprocess.check_output(
        [
            "git",
            "-c",
            "credential.helper=",
            "-c",
            "credential.https://github.com.helper=",
            "ls-remote",
            "--tags",
            url,
        ],
        text=True,
        timeout=90,
        env={**__import__("os").environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    return parse_refs(raw)

def newest(kind, tags):
    candidates = [(tag_version(kind, name), name, sha)
                  for name, sha in tags.items() if tag_version(kind, name)]
    if not candidates:
        raise RuntimeError("No stable tags for " + kind)
    _, name, sha = max(candidates)
    return {"tag": name, "commit": sha}

def check(lock, nvidia_version=None):
    report = {}
    for kind, key in (("cachyos", "kernel"), ("ogc", "ogc"), ("legion", "legion")):
        if key not in lock and key == "legion":
            continue
        entry = lock[key]
        refs = remote_tags(entry["repository"])
        if refs.get(entry["ref"]) != entry["commit"]:
            raise RuntimeError("Locked upstream tag missing or changed: " + entry["ref"])
        latest = newest(kind, refs)
        report[kind] = {"locked": entry["ref"], "latest": latest,
                        "newer": tag_version(kind, latest["tag"]) > tag_version(kind, entry["ref"])}
    latest = newest("nvidia", remote_tags(NVIDIA))
    report["nvidia"] = {"installed": nvidia_version, "latest_source_tag": latest,
                        "newer": None if not nvidia_version else
                        tag_version("nvidia", latest["tag"]) > tag_version("nvidia", nvidia_version)}
    return report

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--lock", type=Path, default=(Path(__file__).resolve().parent / "sources.lock.json" if (Path(__file__).resolve().parent / "sources.lock.json").is_file() else ROOT / "sources.lock.json"))
    ap.add_argument("--nvidia-version", help="Installed driver version, e.g. 620.73.04")
    args = ap.parse_args()
    version = args.nvidia_version
    if version is None:
        try:
            version = subprocess.check_output(
                ["rpm", "-q", "--qf", "%{VERSION}", "xorg-x11-drv-nvidia"],
                text=True, stderr=subprocess.DEVNULL).strip()
        except (OSError, subprocess.CalledProcessError):
            pass
    if version and not tag_version("nvidia", version):
        ap.error("NVIDIA version is not a stable numeric release")
    print(json.dumps(check(json.loads(args.lock.read_text()), version), indent=2))
    print("Read-only check. An NVIDIA source tag is not proof of Fedora RPM availability.")

if __name__ == "__main__":
    main()
