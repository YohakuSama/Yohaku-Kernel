# SPDX-License-Identifier: GPL-3.0-or-later
"""Resolve exact NVIDIA userspace RPMs against Fedora Atomic host repository definitions."""
import configparser
import io
import os
from pathlib import Path
import shutil
import subprocess
import tempfile

REPO_DIRS = (Path("/etc/yum.repos.d"), Path("/etc/distro.repos.d"),
             Path("/usr/share/dnf5/repos.d"))
TESTING = "rpmfusion-nonfree-updates-testing"
SCOPED = "yohaku-nvidia-updates-testing"
MANAGED = REPO_DIRS[0] / (SCOPED + ".repo")
NVIDIA_PACKAGES = "xorg-x11-drv-nvidia*,nvidia-*,libnvidia*"
DRIVERS = ("xorg-x11-drv-nvidia", "xorg-x11-drv-nvidia-cuda")


def read_repositories(directories=REPO_DIRS):
    repos = {}
    for directory in directories:
        for path in sorted(directory.glob("*.repo")):
            parser = configparser.ConfigParser(interpolation=None, strict=False)
            try:
                parser.read(path, encoding="utf-8")
            except configparser.Error as exc:
                raise RuntimeError("Invalid repository configuration: " + str(path)) from exc
            for name in parser.sections():
                if name not in repos:
                    repos[name] = dict(parser[name])
    return repos


def scoped_testing(repos):
    if TESTING not in repos:
        raise RuntimeError("RPM Fusion testing definition not found in packaged or local repository directories; check rpm -ql rpmfusion-nonfree-release")
    source = dict(repos[TESTING])
    # Never invent a repository URL or import an unreviewed key.
    if source.get("gpgcheck") not in ("1", "true", "yes") or not source.get("gpgkey"):
        raise RuntimeError("RPM Fusion testing repository lacks enabled package signature verification")
    if not any(source.get(k) for k in ("metalink", "mirrorlist", "baseurl")):
        raise RuntimeError("RPM Fusion testing repository has no source URL")
    if source.get("includepkgs") or source.get("exclude") or source.get("excludepkgs"):
        raise RuntimeError("Existing RPM Fusion testing filters require review; refusing to widen them")
    if source.get("sslverify", "1").lower() in ("0", "false", "no"):
        raise RuntimeError("RPM Fusion testing repository disables TLS verification")
    source.update(name="Yohaku NVIDIA-only RPM Fusion testing", enabled="1",
                  gpgcheck="1", includepkgs=NVIDIA_PACKAGES, skip_if_unavailable="0")
    return {SCOPED: source}


def encode_repositories(repos):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_dict(repos)
    output = io.StringIO()
    parser.write(output)
    return output.getvalue()


def configure_testing(directories=REPO_DIRS, dest=MANAGED):
    repos = read_repositories(directories)
    contents = "# Managed by Yohaku; remove this file to disable the scoped repository.\n"
    contents += encode_repositories(scoped_testing(repos))
    if dest.exists() or dest.is_symlink():
        if dest.is_symlink() or dest.read_text() != contents:
            raise RuntimeError("Refusing to overwrite an existing repository file: " + str(dest))
        return dest
    if SCOPED in repos:
        raise RuntimeError("Conflicting Yohaku repository ID")
    dest.parent.mkdir(parents=True, exist_ok=True)
    # Atomic publication; do not follow an existing symlink.
    fd, tmp = tempfile.mkstemp(prefix=".yohaku-repo-", dir=dest.parent)
    try:
        with os.fdopen(fd, "w") as out:
            out.write(contents)
            os.fchmod(out.fileno(), 0o644)
        os.link(tmp, dest)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return dest


def check_available(evr, run, state_dir):
    """Fail before an expensive build if either exact host-visible driver RPM is absent.

    On Atomic hosts without DNF5, use a disposable Fedora image with a copy of
    the host RPM Fusion definitions only. The real rpm-ostree dry-run remains
    authoritative for dependency resolution.
    """
    repos = read_repositories()
    relevant = {
        name: opts for name, opts in repos.items()
        if (name.startswith("rpmfusion-nonfree") or name.startswith("yohaku-nvidia"))
        and not name.endswith(("-source", "-debuginfo"))
    }
    if not relevant:
        raise RuntimeError("No host RPM Fusion NVIDIA repository definitions found")
    exact = {f"{name}-{evr}.x86_64" for name in DRIVERS}
    query = ["--quiet", "--refresh", "repoquery", "--available", "--arch=x86_64",
             "--queryformat", "%{full_nevra}\\n", *DRIVERS]
    if shutil.which("dnf5"):
        output = run("dnf5", *query, capture=True)
    else:
        # Include the packaged definitions and the locally managed scoped repo.
        # Never mount the host /etc, /usr, credentials or keys into this query.
        with tempfile.TemporaryDirectory(prefix="repo-preflight-", dir=state_dir) as tmp:
            root = Path(tmp)
            (root / "rpmfusion.repo").write_text(encode_repositories(relevant))
            output = run("podman", "run", "--rm", "--pull=missing",
                         "-v", str(root) + ":/yohaku-repos:ro,Z",
                         "registry.fedoraproject.org/fedora:45", "dnf5",
                         "--releasever=45", "--setopt=reposdir=/yohaku-repos",
                         *query, capture=True)
    available = set(output.splitlines())
    missing = exact - available
    if missing:
        raise RuntimeError("Exact NVIDIA RPM unavailable to the host: " + ", ".join(sorted(missing))
                           + ". Use an available matching driver/kmod EVR or explicitly opt in with --configure-nvidia-testing. No RPMs were staged.")
    print("PASS: exact NVIDIA userspace RPM availability", flush=True)
