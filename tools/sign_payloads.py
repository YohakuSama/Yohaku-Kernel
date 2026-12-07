#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Sign fixed raw EFI/module payloads without executing candidate code."""
import argparse
import os
import stat
import subprocess
import tempfile
from pathlib import Path

MAGIC = b"~Module signature appended~\n"
NVIDIA = ("nvidia", "nvidia-drm", "nvidia-modeset", "nvidia-uvm", "nvidia-peermem")
MAX_PAYLOAD = 256 * 1024 * 1024


def payload_names(legion):
    return ("vmlinuz", *(name + ".ko" for name in NVIDIA),
            *(("legion-laptop.ko",) if legion else ()))


def read_payload(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        st = os.fstat(stream.fileno())
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or not 0 < st.st_size <= MAX_PAYLOAD:
            raise ValueError("Unsafe signing payload: " + path.name)
        data = stream.read(MAX_PAYLOAD + 1)
    if len(data) != st.st_size:
        raise ValueError("Signing payload changed while reading: " + path.name)
    if path.name == "vmlinuz":
        if not data.startswith(b"MZ"):
            raise ValueError("Expected PE/COFF EFI image")
    elif not data.startswith(b"\x7fELF") or data.endswith(MAGIC):
        raise ValueError("Expected an unsigned ELF module: " + path.name)
    return data


def copy_unsigned_payloads(source, dest, legion):
    # The build container cannot write to the destination.
    if not source.is_dir() or source.resolve() != source.absolute():
        raise ValueError("Unsafe signing input directory")
    names = payload_names(legion)
    if {p.name for p in source.iterdir()} != set(names):
        raise ValueError("Incomplete or unexpected signing inputs")
    for name in names:
        with (dest / name).open("xb") as out:
            out.write(read_payload(source / name))


def run(*args):
    subprocess.run([str(a) for a in args], check=True)


def sign_module(source, dest, key, cert):
    payload = read_payload(source)
    with tempfile.TemporaryDirectory(prefix="yohaku-cms-") as tmp:
        work = Path(tmp)
        raw, signature = work / "module", work / "signature.der"
        raw.write_bytes(payload)
        run("openssl", "cms", "-sign", "-binary", "-in", raw,
            "-signer", cert, "-inkey", key, "-md", "sha256",
            "-outform", "DER", "-out", signature, "-nosmimecap", "-noattr", "-nocerts")
        run("openssl", "cms", "-verify", "-binary", "-inform", "DER",
            "-in", signature, "-content", raw, "-certfile", cert,
            "-nointern", "-noverify", "-out", "/dev/null")
        sig = signature.read_bytes()
        header = b"\0\0\2\0\0\0\0\0" + len(sig).to_bytes(4, "big")
        with dest.open("xb") as stream:
            stream.write(payload + sig + header + MAGIC)


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--legion", action="store_true")
    args = ap.parse_args()
    source, output, keys = Path("/unsigned"), Path("/signed"), Path("/keys")
    names = payload_names(args.legion)
    if {p.name for p in source.iterdir()} != set(names) or any(output.iterdir()):
        raise ValueError("Unexpected signing inputs or nonempty output")
    for name in names:
        read_payload(source / name)
    with tempfile.TemporaryDirectory(prefix="yohaku-cert-") as tmp:
        cert = Path(tmp) / "module.pem"
        run("openssl", "x509", "-inform", "DER", "-in", keys / "public_key.der", "-out", cert)
        run("sbsign", "--key", keys / "efi.key", "--cert", keys / "efi.crt",
            "--output", output / "vmlinuz", source / "vmlinuz")
        run("sbverify", "--cert", keys / "efi.crt", output / "vmlinuz")
        for name in names[1:]:
            sign_module(source / name, output / name, keys / "private_key.priv", cert)
    print("PASS: isolated EFI and detached PKCS#7 signing")


if __name__ == "__main__":
    main()
