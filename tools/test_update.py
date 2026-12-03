# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import json
import tempfile
import subprocess
import shutil
import unittest
from pathlib import Path
from unittest.mock import patch
import upstream

HERE = Path(__file__).resolve().parent
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, HERE / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module

update = load("update", "yohaku-update.py")
verify = load("verify", "verify-module-signature.py")
refresh = load("refresh", "refresh-lock.py")

class UpstreamTests(unittest.TestCase):
    def test_numeric_tag_order_and_peeled_commit(self):
        a, b, c = "a"*40, "b"*40, "c"*40
        tags = upstream.parse_refs(f"{a}\trefs/tags/cachyos-7.3.9-1\n{b}\trefs/tags/cachyos-7.3.10-2\n{c}\trefs/tags/cachyos-7.3.10-2^{{}}\n{a}\trefs/tags/cachyos-7.4-rc1-1")
        self.assertEqual(upstream.newest("cachyos", tags), {"tag":"cachyos-7.3.10-2","commit":c})
        self.assertIsNone(upstream.tag_version("ogc", "v7.4-rc1-ogc1"))
    def test_reject_retag(self):
        lock = {"kernel":{"repository":"fake","ref":"cachyos-7.3.7-2","commit":"a"*40}}
        with patch.object(upstream, "remote_tags", return_value={"cachyos-7.3.7-2":"b"*40}):
            with self.assertRaises(RuntimeError):
                upstream.check(lock)

class TSCTests(unittest.TestCase):
    def test_directsync_source_gate(self):
        source = b'if (!strcmp(str, "directsync")) tsc_allow_direct_sync = 1;'
        sync = b'if (tsc_allow_direct_sync) write_tsc_adjustment(0);'
        refresh.verify_directsync(source, sync)
        with self.assertRaises(RuntimeError):
            refresh.verify_directsync(b"", sync)
        with self.assertRaises(RuntimeError):
            refresh.verify_directsync(source, b"")
    def test_preserve_opted_in_tsc_arguments(self):
        current = ["quiet", "clocksource=tsc", "tsc=directsync"]
        update.verify_tsc_args(current, current)
        update.verify_tsc_args(["quiet"], ["quiet"])
        with self.assertRaises(RuntimeError):
            update.verify_tsc_args(current, ["quiet", "clocksource=tsc"])
        with self.assertRaises(RuntimeError):
            update.verify_tsc_args(current, current + ["clocksource=hpet"])

class BundleTests(unittest.TestCase):
    def test_manifest_relocation_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)/"SHA256SUMS"
            p.write_text("a"*64+"  /work/out/RPMS/x86_64/example.rpm\n")
            self.assertEqual(update.manifest(p), {"example.rpm":"a"*64})
            p.write_text(p.read_text()+"b"*64+"  /other/example.rpm\n")
            with self.assertRaises(RuntimeError):
                update.manifest(p)
    def test_module_trailer(self):
        sig = b"signature"
        header = b"\0\0\2\0\0\0\0\0"+len(sig).to_bytes(4,"big")
        self.assertEqual(verify.split_signature(b"module"+sig+header+verify.MAGIC),(b"module",sig))
        with self.assertRaises(ValueError):
            verify.split_signature(b"bad")
    @unittest.skipUnless(shutil.which("openssl"), "OpenSSL not available")
    def test_module_signature_cryptographic(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp)
            def cmd(*args):
                subprocess.run(["openssl", *map(str,args)], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            cmd("req","-x509","-newkey","rsa:2048","-nodes","-subj","/CN=Yohaku test only",
                "-keyout",p/"key.pem","-out",p/"cert.pem","-days","1")
            cmd("x509","-in",p/"cert.pem","-outform","DER","-out",p/"cert.der")
            payload=b"synthetic module payload"
            (p/"data").write_bytes(payload)
            cmd("cms","-sign","-binary","-in",p/"data","-signer",p/"cert.pem","-inkey",p/"key.pem",
                "-outform","DER","-out",p/"sig","-nosmimecap","-noattr","-nocerts")
            sig=(p/"sig").read_bytes()
            header=b"\0\0\2\0\0\0\0\0"+len(sig).to_bytes(4,"big")
            mod=p/"test.ko"
            mod.write_bytes(payload+sig+header+verify.MAGIC)
            verify.verify(mod,p/"cert.der")
            mod.write_bytes(b"tampered"+payload+sig+header+verify.MAGIC)
            with self.assertRaises(subprocess.CalledProcessError):
                verify.verify(mod,p/"cert.der")
    def test_current_request_plan(self):
        kver = "7.3.7-1.yohaku.fc45.x86_64"
        evr = "3:620.73.04-1.fc45"
        local = [x+"-"+kver for x in update.PARTS]+["kmod-nvidia-open-"+kver+"-"+evr+".x86_64","FlClash-other"]
        req = [update.DRIVER+"-"+evr+".x86_64",update.CUDA+"-"+evr+".x86_64","fish"]
        d = {"requested-local-packages":local,"requested-packages":req}
        old,new = update.plan_requests(d,evr,evr)
        self.assertEqual(len(old),6)
        self.assertEqual(new,[])
        old,new = update.plan_requests(d,"3:620.73.04-2.fc45",evr)
        self.assertEqual(len(old),8)
        self.assertEqual(len(new),2)
        self.assertNotIn("fish",old)
        with self.assertRaises(RuntimeError):
            update.plan_requests({"requested-local-packages":[]},evr,evr)

if __name__ == "__main__":
    unittest.main()
