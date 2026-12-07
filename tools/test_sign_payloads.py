# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from sign_payloads import MAGIC, copy_unsigned_payloads, payload_names, read_payload, sign_module

HERE = Path(__file__).resolve().parent
spec = importlib.util.spec_from_file_location("verify", HERE / "verify-module-signature.py")
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


class SignPayloadTests(unittest.TestCase):
    def test_only_fixed_regular_unsigned_inputs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            source, dest = root / "source", root / "dest"
            source.mkdir()
            dest.mkdir()
            for name in payload_names(False):
                (source / name).write_bytes(b"MZfixture" if name == "vmlinuz" else b"\x7fELFfixture")
            copy_unsigned_payloads(source, dest, False)
            self.assertEqual({p.name for p in dest.iterdir()}, set(payload_names(False)))
            (source / "extra").write_bytes(b"unexpected")
            with self.assertRaises(ValueError):
                copy_unsigned_payloads(source, dest, False)
            (source / "extra").unlink()
            module = source / "nvidia.ko"
            module.unlink()
            module.symlink_to(source / "vmlinuz")
            with self.assertRaises(OSError):
                read_payload(module)
            module.unlink()
            module.write_bytes(b"\x7fELFalready signed" + MAGIC)
            with self.assertRaises(ValueError):
                read_payload(module)

    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL is not available")
    def test_sign_module_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            key, cert, der = (root / name for name in ("key.pem", "cert.pem", "cert.der"))
            subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                            "-subj", "/CN=Yohaku isolated signing fixture", "-keyout", str(key),
                            "-out", str(cert), "-days", "1"],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.run(["openssl", "x509", "-in", str(cert), "-outform", "DER", "-out", str(der)], check=True)
            source, output = root / "module.ko", root / "signed.ko"
            payload = b"\x7fELFsynthetic unsigned module"
            source.write_bytes(payload)
            sign_module(source, output, key, cert)
            self.assertEqual(verify.split_signature(output.read_bytes())[0], payload)
            verify.verify(output, der)
            with self.assertRaises(FileExistsError):
                sign_module(source, output, key, cert)
