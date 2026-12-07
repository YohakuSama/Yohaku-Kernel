# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("progress", Path(__file__).with_name("build_progress.py"))
progress = importlib.util.module_from_spec(spec)
spec.loader.exec_module(progress)


class BuildProgressTests(unittest.TestCase):
    def test_stages_and_counts(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "fixture.log"
            log.write_text("Executing(%build): /bin/sh\n  CC [M] a.o\n  CC [M] a.o\n  AS b.o\n")
            tracker = progress.Progress(log)
            tracker.refresh()
            self.assertEqual(len(tracker.objects), 2)
            self.assertIn("total/ETA unknown", tracker.summary(present={"a.o"}))
            self.assertIn("50.0%", tracker.summary(present={"a.o"}, reference={"a.o", "b.o"}, rate=1))
            with log.open("a") as output:
                output.write("  LD vmlinux.o\n  LD [M] c.ko\nExecuting(%install): /bin/sh\n")
            tracker.refresh()
            self.assertEqual(tracker.phase, "Install / module compression")
            self.assertEqual(tracker.modules, {"c.ko"})
            with log.open("a") as output:
                output.write("Processing files: kernel-yohaku\nWrote: output.rpm\nPASS: full build, RPM presence and required kernel config\n")
            tracker.refresh()
            self.assertTrue(tracker.terminal)
            self.assertIn("passed", tracker.phase)

    def test_failure_and_partial_line(self):
        with tempfile.TemporaryDirectory() as d:
            log = Path(d) / "fixture.log"
            log.write_text("Executing(%build): /bin/sh\n  CC a")
            tracker = progress.Progress(log)
            tracker.refresh()
            self.assertFalse(tracker.objects)
            with log.open("a") as output:
                output.write(".o\nRPM build errors:\n")
            tracker.refresh()
            self.assertEqual(tracker.objects, {"a.o"})
            self.assertTrue(tracker.terminal)
            self.assertIn("failed", tracker.phase)

    def test_disk_objects_need_kbuild_command_record(self):
        with tempfile.TemporaryDirectory() as d:
            tree = Path(d)
            (tree / "driver").mkdir()
            (tree / "driver/a.o").touch()
            (tree / "driver/.a.o.cmd").touch()
            (tree / "driver/b.o").touch()
            (tree / "tools").mkdir()
            (tree / "tools/host.o").touch()
            (tree / "tools/.host.o.cmd").touch()
            self.assertEqual(progress.object_paths(tree), {"driver/a.o"})
