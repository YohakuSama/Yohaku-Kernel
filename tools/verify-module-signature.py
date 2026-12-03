#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-or-later
"""Verify the detached PKCS#7 signature of a Linux module against one exact cert."""
import gzip
import lzma
import subprocess
import sys
import tempfile
from pathlib import Path

MAGIC = b"~Module signature appended~\n"

def split_signature(data):
    if not data.endswith(MAGIC) or len(data) < len(MAGIC) + 12:
        raise ValueError("Module signature trailer missing")
    end = len(data) - len(MAGIC)
    header = data[end - 12:end]
    if header[2] != 2 or header[3] != 0 or header[4] != 0:
        raise ValueError("Unsupported signature format")
    length = int.from_bytes(header[8:12], "big")
    start = end - 12 - length
    if length <= 0 or start <= 0:
        raise ValueError("Invalid signature length")
    return data[:start], data[start:end - 12]

def verify(module, cert):
    if module.suffix == ".xz":
        data = lzma.decompress(module.read_bytes())
    elif module.suffix == ".gz":
        data = gzip.decompress(module.read_bytes())
    elif module.suffix == ".zst":
        data = subprocess.check_output(["zstd", "-qdc", str(module)])
    else:
        data = module.read_bytes()
    payload, signature = split_signature(data)
    with tempfile.TemporaryDirectory(prefix="verify-kmod-") as tmp:
        p = Path(tmp)
        (p / "module").write_bytes(payload)
        (p / "signature").write_bytes(signature)
        subprocess.run(["openssl", "x509", "-inform", "DER", "-in", str(cert),
                        "-out", str(p / "cert.pem")], check=True)
        subprocess.run(["openssl", "cms", "-verify", "-binary", "-inform", "DER",
                        "-in", str(p / "signature"), "-content", str(p / "module"),
                        "-certfile", str(p / "cert.pem"), "-nointern", "-noverify",
                        "-out", "/dev/null"], check=True)
    print("PASS: exact module certificate signature", module.name)

if __name__ == "__main__":
    verify(Path(sys.argv[1]), Path(sys.argv[2]))
