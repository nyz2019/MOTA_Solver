import hashlib
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from mota.datasets import benchmark, build
from mota.ir import StaticTowerIR
from mota.lightq_sample import Node
from mota.static_solver import solve_tower


class DatasetBenchmarkTests(unittest.TestCase):
    def run_fixture(self, *, blocked=False, suite=None, second_case=False):
        floors = [[[1] * 15 for _ in range(15)] for _ in range(3)]
        floors[0][14][7:10] = [0, 5, 2]
        floors[1][14][9:12] = [3, 6, 2]
        floors[2][14][11:14] = [3, 1 if blocked else 15, 9]
        source = "".join(f"STOREY{i} = {rows!r}\n" for i, rows in enumerate(floors, 1))
        monsters = [{"hp": 3, "atk": 7, "def": 0, "money": 1}] * 6
        source += f"MONSTERS = {monsters!r}\n"
        work = {
            "id": "fixture",
            "title": "Fixture",
            "repository": "fixture/fixture",
            "revision": "abc123",
            "license": "MIT",
            "split": "test",
            "adapter": "gaodebuchou",
            "entry": "MagicTower.py",
            "files": [{"path": "MagicTower.py", "sha256": hashlib.sha256(source.encode()).hexdigest()}],
        }
        with TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "sources.json"
            works = [work, dict(work, id="train-fixture", split="train")]
            suites = {"basic": ["fixture"], "regression": ["train-fixture"]}
            if second_case:
                works.append(dict(work, id="second-fixture"))
                suites["basic"].append("second-fixture")
            manifest.write_text(json.dumps({
                "works": works,
                "benchmark_suites": suites,
            }), encoding="utf-8")
            cache = root / "cache"
            for work_id in suites[suite or "basic"]:
                path = cache / work_id / work["revision"] / work["entry"]
                path.parent.mkdir(parents=True)
                path.write_bytes(source.encode())
            output = io.StringIO()
            with patch.object(build, "MANIFEST", manifest), redirect_stdout(output):
                args = ["benchmark", "--offline", "--cache", str(cache), "--seconds", "1", "--width", "30"]
                if suite is not None:
                    args.extend(["--suite", suite])
                try:
                    build.main(args)
                except SystemExit as error:
                    return error.code, output.getvalue()
            return 0, output.getvalue()

    def test_basic_suite_reports_a_replay_verified_complete_route(self):
        code, output = self.run_fixture()
        self.assertEqual(code, 0)
        report = json.loads(output)
        self.assertEqual(report["suite"], "basic")
        self.assertEqual(report["budget"], {"seconds": 1, "width": 30})
        self.assertEqual(report["summary"], {"cases": 1, "verified": 1})
        case, = report["cases"]
        self.assertEqual((case["work_id"], case["revision"], case["split"]), ("fixture", "abc123", "test"))
        self.assertEqual((case["scope"], case["status"]), ("full_tower", "verified"))
        self.assertEqual((case["final_hp"], case["minimum_hp"]), (40, 40))
        self.assertGreaterEqual(case["elapsed_seconds"], 0)

    def test_unsolved_case_is_reported_with_a_failing_exit_code(self):
        code, output = self.run_fixture(blocked=True, suite="regression")
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["summary"], {"cases": 1, "verified": 0})
        case, = report["cases"]
        self.assertEqual((case["work_id"], case["split"], case["status"]), ("train-fixture", "train", "unsolved"))
        self.assertIsNone(case["final_hp"])
        self.assertIsNone(case["minimum_hp"])
        self.assertIsInstance(case["best_near_req"], int)
        self.assertIn(case["best_near_hp"], (None, 50))

    def test_oracle_rejection_is_reported_without_credit_for_the_route(self):
        with patch.object(StaticTowerIR, "verify_records", side_effect=ValueError("different stair landing")):
            code, output = self.run_fixture()
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["summary"]["verified"], 0)
        case, = report["cases"]
        self.assertEqual(case["status"], "replay_error")
        self.assertIn("different stair landing", case["error"])
        self.assertIsNone(case["final_hp"])

    def test_incomplete_replay_does_not_discard_remaining_cases(self):
        def incomplete_then_real(tower, **budget):
            if next(incomplete):
                return Node(tower.initial), {}
            return solve_tower(tower, **budget)

        incomplete = iter((True, False))
        with patch.object(benchmark, "solve_tower", side_effect=incomplete_then_real):
            code, output = self.run_fixture(second_case=True)
        self.assertEqual(code, 1)
        report = json.loads(output)
        self.assertEqual(report["summary"], {"cases": 2, "verified": 1})
        self.assertEqual([case["status"] for case in report["cases"]], ["replay_error", "verified"])
