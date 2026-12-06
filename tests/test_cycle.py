"""循环引用数据集：break 停止、abort 整体中止与回滚。"""

import unittest

from cascadestore.errors import CascadeCycleError
from cascadestore.scenarios import (
    CYCLE_POINTWISE_EXPECTED_STEPS,
    CYCLE_ROUNDS_EXPECTED,
    build_cycle_database,
    cycle_rules,
    cycle_seeds,
)
from cascadestore.trace import Trace
from cascadestore.triggers import PointwiseEngine, RoundEngine


class TestCycle(unittest.TestCase):
    def test_rounds_detects_and_breaks_cycle(self):
        db = build_cycle_database()
        conn = db.connect("c")
        conn.begin()
        trace = Trace("rounds", "cycle")
        result = RoundEngine(conn, cycle_rules(), trace, cycle_policy="break").run("cycle", cycle_seeds())
        self.assertEqual(result.stop_reason, "cycle_break")
        self.assertEqual(
            [{"round": r.round, "positions": r.positions} for r in result.rounds],
            CYCLE_ROUNDS_EXPECTED,
        )
        self.assertEqual([s.position for s in result.steps], CYCLE_POINTWISE_EXPECTED_STEPS)
        self.assertEqual(conn.read_row("signal_a", "a1")["value"], 12)
        self.assertEqual(conn.read_row("signal_b", "b1")["value"], 11)
        self.assertIn("trg_a_to_b", result.trace.cycle["loop_text"])
        conn.rollback()

    def test_pointwise_detects_and_breaks_cycle(self):
        db = build_cycle_database()
        conn = db.connect("c")
        conn.begin()
        trace = Trace("pointwise", "cycle")
        result = PointwiseEngine(conn, cycle_rules(), trace, cycle_policy="break").run("cycle", cycle_seeds())
        self.assertEqual(result.stop_reason, "cycle_break")
        self.assertEqual([s.position for s in result.steps],
                         ["signal_a[a1]", "signal_b[b1]", "signal_a[a1]"])
        stop_events = [e for e in trace.events if e.kind == "STOP_CYCLE"]
        self.assertEqual(len(stop_events), 1)
        self.assertIn("break", stop_events[0].message)
        conn.rollback()

    def test_abort_policy_raises_and_transaction_rolls_back(self):
        db = build_cycle_database()
        writer = db.connect("w")
        reader = db.connect("r")
        writer.begin()
        trace = Trace("pointwise", "cycle-abort")
        engine = PointwiseEngine(writer, cycle_rules(), trace, cycle_policy="abort")
        with self.assertRaises(CascadeCycleError) as ctx:
            engine.run("cycle-abort", cycle_seeds())
        self.assertEqual(trace.stop_reason, "cycle_abort")
        self.assertEqual(len(engine.steps), 3)
        self.assertTrue(any(e.kind == "ABORT" for e in trace.events))
        # 异常抛出时私有 overlay 仍含环上中间值，但读者看不到
        self.assertEqual(writer.read_row("signal_a", "a1")["value"], 12)
        self.assertEqual(reader.read_row("signal_a", "a1")["value"], 0)
        writer.rollback(reason=str(ctx.exception), aborted=True)
        # 回滚后所有连接只见基线
        self.assertEqual(writer.read_row("signal_a", "a1")["value"], 0)
        self.assertEqual(reader.read_row("signal_b", "b1")["value"], 0)
        log_kinds = [e.kind for e in db.txn_log.events]
        self.assertIn("TXN_ABORTED", log_kinds)

    def test_cycle_abort_trace_is_json_serializable(self):
        db = build_cycle_database()
        conn = db.connect("c")
        conn.begin()
        trace = Trace("rounds", "cycle-abort")
        engine = RoundEngine(conn, cycle_rules(), trace, cycle_policy="abort")
        with self.assertRaises(CascadeCycleError):
            engine.run("cycle-abort", cycle_seeds())
        import json
        payload = json.loads(trace.to_json())
        self.assertEqual(payload["stop_reason"], "cycle_abort")
        self.assertTrue(payload["cycle"]["loop_text"])
        conn.rollback()


if __name__ == "__main__":
    unittest.main()
