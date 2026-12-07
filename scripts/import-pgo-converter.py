#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Import a CI-tested converter image; never compile LLVM or modify deployments."""
import argparse
import hashlib
import json
import os
import platform
import re
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
REPO = "YohakuSama/Yohaku-Kernel"
WORKFLOW = ".github/workflows/pgo-prebuilt.yml"
ARTIFACT = "yohaku-verified-converter-amd64"
RECIPE = ROOT / "tools/pgo-converter.Containerfile"


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def digest(path):
    with Path(path).open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def run(*args, capture=False):
    return subprocess.run([str(a) for a in args], cwd=ROOT, check=True, text=True,
                          stdout=subprocess.PIPE if capture else None).stdout


def validate_run(data, run_id):
    require(data.get("id") == run_id and data.get("path") == WORKFLOW,
            "Run does not belong to the reviewed converter workflow")
    require(data.get("repository", {}).get("full_name") == REPO and
            data.get("head_repository", {}).get("full_name") == REPO and
            data.get("head_branch") == "main",
            "Run does not originate from the upstream main branch")
    require(data.get("status") == "completed" and data.get("conclusion") == "success",
            "Converter build and real fixture validation have not passed")
    require(re.fullmatch(r"[0-9a-f]{40}", data.get("head_sha", "")), "Invalid CI commit")


def validate_manifest(data, run_data, archive, recipe):
    require(data.get("schema") == 1 and data.get("commit") == run_data["head_sha"] and
            data.get("run_id") == run_data["id"], "Manifest does not match the trusted workflow run")
    require(data.get("architecture") == "amd64" and
            data.get("fixture") == "upstream-lbr-golden-and-module-name", "Missing converter validation")
    require(re.fullmatch(r"sha256:[0-9a-f]{64}", data.get("image_id", "")), "Invalid image ID")
    match = re.search(r"(?m)^ARG PROPELLER_COMMIT=([0-9a-f]{40})$", recipe.read_text())
    require(match and match[1] == data.get("propeller_commit"), "Propeller source pin differs")
    require(data.get("recipe_sha256") == digest(recipe), "Container recipe differs from current checkout")
    require(data.get("archive_sha256") == digest(archive), "Converter archive checksum mismatch")


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--run", type=int, required=True, help="Exact successful converter CI run ID")
    args = ap.parse_args()
    require(os.geteuid() != 0 and platform.machine() == "x86_64",
            "Run as the regular desktop user on x86_64")
    os.umask(0o077)
    require(args.run > 0, "Invalid run ID")
    info = json.loads(run("gh", "api", f"repos/{REPO}/actions/runs/{args.run}", capture=True))
    validate_run(info, args.run)
    # Must be the same reviewed history, never a foreign or unreviewed commit.
    run("git", "merge-base", "--is-ancestor", info["head_sha"], "HEAD")
    items = json.loads(run("gh", "api", f"repos/{REPO}/actions/runs/{args.run}/artifacts",
                           capture=True))["artifacts"]
    matches = [item for item in items if item.get("name") == ARTIFACT and not item.get("expired")]
    require(len(matches) == 1, "Verified converter image artifact missing or expired")
    state = ROOT / "dist/personal-pgo" / digest(ROOT / "sources.lock.json")[:16]
    state.mkdir(mode=0o700, parents=True, exist_ok=True)
    import fcntl
    with (state / "lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = state / "converter.image"
        with tempfile.TemporaryDirectory(prefix=".converter-import-", dir=state) as tmp:
            directory = Path(tmp)
            run("gh", "run", "download", args.run, "--repo", REPO, "--name", ARTIFACT, "--dir", directory)
            archive, manifest = directory / "converter.tar.zst", directory / "manifest.json"
            require(archive.is_file() and manifest.is_file(), "Incomplete image artifact")
            metadata = json.loads(manifest.read_text())
            validate_manifest(metadata, info, archive, RECIPE)
            image = metadata["image_id"]
            if marker.exists():
                require(marker.read_text().strip().removeprefix("sha256:") ==
                        image.removeprefix("sha256:"), "A different converter is already frozen; preserve PGO provenance")
            # Do not trust a mutable image tag or load the archive until after validation.
            tar = directory / "converter.tar"
            run("zstd", "-q", "-d", archive, "-o", tar)
            run("podman", "load", "-i", tar)
            actual = run("podman", "image", "inspect", "--format", "{{.Id}}", image, capture=True).strip()
            require(actual.removeprefix("sha256:") == image.removeprefix("sha256:"), "Loaded image identity mismatch")
            run("podman", "run", "--rm", "--network=none", "--pull=never", "--read-only",
                "--cap-drop=ALL", "--security-opt=no-new-privileges", image, "bash", "-ec",
                'perf --version; llvm-profgen --version; llvm-profdata --version; '
                'help=$(generate_propeller_profiles --helpfull 2>&1 || true); '
                'grep -q cc_profile <<< "$help"; grep -q ld_profile <<< "$help"; '
                'grep -q propeller_options <<< "$help"')
            staged = directory / "converter.image"
            staged.write_text(image + "\n")
            if not marker.exists():
                os.link(staged, marker)
    print("PASS: verified converter image imported; no local LLVM compilation or deployment change")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, ValueError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f"Converter import stopped: {exc}")
