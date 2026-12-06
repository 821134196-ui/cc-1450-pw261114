"""日志可解释性：触发队列轨迹与事务日志的内容与序列化。"""

import json
import unittest

from cascadestore.scenarios import build_normal_database, normal_rules, normal_seeds
from cascadestore.triggers import run_rounds


class TestLogs(unittest.TestCase):
    def test_txn_log_records_full_lifecycle_and_cause(self):
        db = build_normal_database()
        conn = db.connect("log-w")
        conn.begin()
        conn.savepoint("sp")
        result = run_rounds(conn, normal_rules(), "log", normal_seeds())
        conn.rollback_to_savepoint("sp")
        conn.commit()

        kinds = [e.kind for e in db.txn_log.events]
        self.assertEqual(kinds[0], "TXN_BEGIN")
        self.assertIn("SAVEPOINT_CREATE", kinds)
        self.assertIn("SAVEPOINT_ROLLBACK", kinds)
        self.assertEqual(kinds[-1], "TXN_COMMIT")

        write_events = [e for e in db.txn_log.events if e.kind == "WRITE"]
        trigger_writes = [e for e in write_events if e.data["record"]["origin"]["kind"] == "trigger"]
        self.assertTrue(trigger_writes, "事务日志应包含触发器连带写入记录")
        for e in trigger_writes:
            self.assertTrue(e.data["record"]["origin"]["rule_id"])
            self.assertIsNotNone(e.data["record"]["origin"]["cause_step"])

        sp_rollback = [e for e in db.txn_log.events if e.kind == "SAVEPOINT_ROLLBACK"][0]
        undone = sp_rollback.data["undone"]
        self.assertEqual(len(undone), 7)
        self.assertEqual(sp_rollback.data["cascade_writes"], 4)

        # JSONL 可逐行解析
        lines = [json.loads(line) for line in db.txn_log.to_jsonl().splitlines()]
        self.assertEqual(len(lines), len(db.txn_log.events))

    def test_trace_json_contains_human_reasons(self):
        db = build_normal_database()
        conn = db.connect("log-t")
        conn.begin()
        result = run_rounds(conn, normal_rules(), "log-trace", normal_seeds())
        payload = json.loads(result.trace.to_json(
            steps=result.steps_dicts(), rounds=result.rounds_dicts()))
        self.assertEqual(payload["stop_reason"], "drained")
        messages = " ".join(e["message"] for e in payload["events"])
        self.assertIn("继续", messages)
        self.assertIn("不动点", messages)
        for step in payload["steps"]:
            self.assertIn("position", step)
            self.assertIn("before", step)
            self.assertIn("after", step)
        conn.rollback()

    def test_queue_log_text_lists_each_round_positions(self):
        db = build_normal_database()
        conn = db.connect("log-q")
        conn.begin()
        result = run_rounds(conn, normal_rules(), "log-q", normal_seeds())
        text = result.trace.render_queue_log()
        self.assertIn("触发队列日志", text)
        self.assertIn("ROUND_BEGIN", text)
        self.assertIn("department[d1]", text)
        self.assertIn("calc_line[cl-a1]", text)
        self.assertIn("STOP_DRAINED", text)
        conn.rollback()


if __name__ == "__main__":
    unittest.main()
