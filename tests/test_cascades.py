"""正常级联数据集：两种策略的轮次位置、步骤顺序与终值一致性。"""

import unittest

from cascadestore.scenarios import (
    NORMAL_POINTWISE_EXPECTED_STEPS,
    NORMAL_ROUNDS_EXPECTED,
    build_normal_database,
    normal_rules,
    normal_seeds,
)
from cascadestore.triggers import PointwiseEngine, RoundEngine, Trace


def _run(strategy: str, *, policy: str = "break"):
    db = build_normal_database()
    conn = db.connect(f"test-{strategy}")
    conn.begin()
    trace = Trace(strategy=strategy, scenario="normal")
    if strategy == "pointwise":
        engine = PointwiseEngine(conn, normal_rules(), trace, cycle_policy=policy)
        result = engine.run("normal", normal_seeds())
    else:
        engine = RoundEngine(conn, normal_rules(), trace, cycle_policy=policy)
        result = engine.run("normal", normal_seeds())
    return db, conn, result


class TestNormalCascade(unittest.TestCase):
    def test_rounds_positions_match_expected(self):
        _, conn, result = _run("rounds")
        self.assertEqual(result.stop_reason, "drained")
        actual = [{"round": r.round, "positions": r.positions} for r in result.rounds]
        self.assertEqual(actual, NORMAL_ROUNDS_EXPECTED)
        self.assertEqual(len(result.steps), 7)
        conn.rollback()

    def test_pointwise_step_sequence_matches_expected(self):
        _, conn, result = _run("pointwise")
        self.assertEqual(result.stop_reason, "drained")
        self.assertEqual([s.position for s in result.steps], NORMAL_POINTWISE_EXPECTED_STEPS)
        self.assertEqual(len(result.steps), 11)
        conn.rollback()

    def test_pointwise_intermediate_values_are_observable(self):
        _, conn, result = _run("pointwise")
        by_idx = {s.idx: s for s in result.steps}
        # step#2 是第一条调薪后的中间 payroll=112000（此时 e2 尚未改）
        self.assertEqual(by_idx[2].position, "department[d1]")
        self.assertEqual(by_idx[2].after["payroll"], 112000)
        # step#6 是第二条调薪后的最终 payroll=116000
        self.assertEqual(by_idx[6].after["payroll"], 116000)
        # 下游先写中间分配 52800/35200，再写最终 50400/33600
        self.assertEqual(by_idx[3].after["allocation"], 52800)
        self.assertEqual(by_idx[4].after["allocation"], 35200)
        self.assertEqual(by_idx[7].after["allocation"], 50400)
        self.assertEqual(by_idx[8].after["allocation"], 33600)
        conn.rollback()

    def test_both_strategies_converge_to_same_committed_state(self):
        db_pw, c_pw, r_pw = _run("pointwise")
        db_rd, c_rd, r_rd = _run("rounds")
        c_pw.commit()
        c_rd.commit()
        for table in ("department", "employee", "project", "assignment", "calc_line"):
            pw = {r["id"]: r for r in db_pw.tables[table].rows.values()}
            rd = {r["id"]: r for r in db_rd.tables[table].rows.values()}
            self.assertEqual(set(pw), set(rd), f"{table} 主键集合不同")
            for pk in pw:
                self.assertEqual(pw[pk], rd[pk], f"{table}[{pk}] 终值不一致")
        # 关键终值
        reader = db_rd.connect("r")
        self.assertEqual(reader.read_row("department", "d1")["payroll"], 116000)
        self.assertEqual(reader.read_row("project", "p1")["allocation"], 50400)
        self.assertEqual(reader.read_row("project", "p1")["spent"], 4310)
        self.assertEqual(reader.read_row("project", "p2")["allocation"], 33600)
        self.assertEqual(reader.read_row("calc_line", "cl-a1")["amount"], 3360)

    def test_rounds_merges_same_position_patches_in_one_write(self):
        _, conn, result = _run("rounds")
        p1_steps = [s for s in result.steps if s.position == "project[p1]"]
        # R2 中 allocation 与 spent 互补补丁合并为一次写入
        self.assertEqual(len(p1_steps), 1)
        self.assertEqual(set(p1_steps[0].changed_columns), {"allocation", "spent"})
        conn.rollback()

    def test_cross_chain_same_rule_refire_is_not_cycle(self):
        # 两条种子链都触发 trg_alloc@department[d1]，路径作用域守卫不得误判环
        _, conn, result = _run("pointwise")
        cycle_events = [e for e in result.trace.events if e.kind == "CYCLE_DETECTED"]
        self.assertEqual(cycle_events, [])
        self.assertEqual(result.stop_reason, "drained")
        d1_writes = [s for s in result.steps if s.position == "department[d1]"]
        self.assertEqual([s.after["payroll"] for s in d1_writes], [112000, 116000])
        conn.rollback()

    def test_trace_has_explicit_continue_and_stop_explanations(self):
        _, conn, result = _run("rounds")
        kinds = {e.kind for e in result.trace.events}
        for required in ("ROUND_BEGIN", "ROUND_APPLY", "RULE_FIRE", "WRITE_APPLY", "STOP_DRAINED"):
            self.assertIn(required, kinds)
        stop = [e for e in result.trace.events if e.kind == "STOP_DRAINED"][0]
        self.assertIn("不动点", stop.message)
        conn.rollback()


if __name__ == "__main__":
    unittest.main()
