# SPDX-License-Identifier: GPL-3.0-or-later
import importlib.util
import os
import tempfile
import unittest
from pathlib import Path

spec = importlib.util.spec_from_file_location("benchmark", Path(__file__).with_name("benchmark-suite.py"))
bench = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bench)


class BenchmarkTests(unittest.TestCase):
    def test_topology_uses_real_cache_groups_and_not_smt(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            for cpu, group, siblings in ((4, "4,6,12,14", "4,12"), (6, "4,6,12,14", "6,14"),
                                         (12, "4,6,12,14", "4,12"), (14, "4,6,12,14", "6,14"),
                                         (20, "20,22", "20"), (22, "20,22", "22")):
                cache = root / f"cpu{cpu}/cache/index7"
                cache.mkdir(parents=True)
                for name, value in (("level", "3"), ("type", "Unified"), ("shared_cpu_list", group)):
                    (cache / name).write_text(value)
                top = root / f"cpu{cpu}/topology"
                top.mkdir()
                (top / "thread_siblings_list").write_text(siblings)
            topology = bench.discover_topology(root, {4, 6, 12, 14, 20, 22})
            self.assertEqual(topology["intra_pair"], (4, 6))
            self.assertEqual(topology["inter_pair"], (4, 20))

    def test_affinity_restored(self):
        cpus = sorted(os.sched_getaffinity(0))
        if len(cpus) < 2:
            self.skipTest("Two allowed CPUs required")
        self.assertGreater(bench.bench_pipe_pingpong(cpus[0], cpus[1], 40), 0)
        self.assertEqual(os.sched_getaffinity(0), set(cpus))
