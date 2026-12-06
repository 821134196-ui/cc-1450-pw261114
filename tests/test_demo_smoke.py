"""端到端冒烟：demo.main() 必须跑通并生成全部交付物。"""

import json
import unittest
from pathlib import Path

from cascadestore import demo

ROOT = Path(demo.__file__).resolve().parent.parent


class TestDemoArtifacts(unittest.TestCase):
    def test_demo_generates_all_artifacts(self):
        rc = demo.main()
        self.assertEqual(rc, 0)
        expected = [
            "output/comparison.md",
            "output/savepoint_demo.md",
            "output/isolation_demo.md",
            "output/index.json",
            "output/reports/normal_pointwise.md",
            "output/reports/normal_rounds.md",
            "output/reports/cycle_pointwise.md",
            "output/reports/cycle_rounds.md",
            "output/reports/cycle_abort.md",
            "output/traces/normal_pointwise.json",
            "output/traces/normal_rounds.json",
            "output/traces/cycle_pointwise.json",
            "output/traces/cycle_rounds.json",
            "output/traces/cycle_abort.json",
            "output/logs/txn_log_savepoint.jsonl",
            "output/logs/isolation_log.json",
        ]
        for rel in expected:
            path = ROOT / rel
            self.assertTrue(path.exists() and path.stat().st_size > 0, f"缺少产物 {rel}")
        index = json.loads((ROOT / "output/index.json").read_text(encoding="utf-8"))
        self.assertEqual(set(index["runs"]), {
            "normal_pointwise", "normal_rounds", "cycle_pointwise", "cycle_rounds"})
        self.assertEqual(index["runs"]["normal_rounds"]["stop_reason"], "drained")
        self.assertEqual(index["runs"]["cycle_rounds"]["stop_reason"], "cycle_break")
        iso = json.loads((ROOT / "output/logs/isolation_log.json").read_text(encoding="utf-8"))
        self.assertEqual(len(iso["acts"]), 3)


if __name__ == "__main__":
    unittest.main()
