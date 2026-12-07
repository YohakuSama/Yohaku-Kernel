# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("importer", Path(__file__).with_name("import-pgo-converter.py"))
imp = importlib.util.module_from_spec(spec)
spec.loader.exec_module(imp)


class ImportTests(unittest.TestCase):
    def run_data(self):
        return {"id": 123, "path": imp.WORKFLOW, "repository": {"full_name": imp.REPO},
                "head_repository": {"full_name": imp.REPO}, "head_branch": "main",
                "status": "completed", "conclusion": "success", "head_sha": "a" * 40}

    def test_run_gate(self):
        data = self.run_data()
        imp.validate_run(data, 123)
        for key, value in [("status", "in_progress"), ("conclusion", "failure"),
                           ("head_branch", "unreviewed"), ("head_repository", {"full_name": "another/repo"}),
                           ("path", "other.yml")]:
            invalid = dict(data, **{key: value})
            with self.assertRaises(RuntimeError):
                imp.validate_run(invalid, 123)

    def test_manifest_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            recipe, archive = root / "recipe", root / "archive"
            recipe.write_text("ARG PROPELLER_COMMIT=" + "b" * 40 + "\n")
            archive.write_bytes(b"fixture")
            data = {"schema": 1, "commit": "a" * 40, "run_id": 123,
                    "architecture": "amd64", "fixture": "upstream-lbr-golden-and-module-name",
                    "image_id": "sha256:" + "c" * 64, "propeller_commit": "b" * 40,
                    "recipe_sha256": imp.digest(recipe), "archive_sha256": imp.digest(archive)}
            imp.validate_manifest(data, self.run_data(), archive, recipe)
            archive.write_bytes(b"modified")
            with self.assertRaises(RuntimeError):
                imp.validate_manifest(data, self.run_data(), archive, recipe)
