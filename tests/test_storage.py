"""存储、事务、保存点与连接隔离的单元测试。"""

import unittest

from cascadestore.errors import SavepointError, TransactionError
from cascadestore.model import Database
from cascadestore.scenarios import build_normal_database, normal_rules, normal_seeds
from cascadestore.triggers import run_rounds


class TestStorageBasics(unittest.TestCase):
    def test_seed_and_read(self):
        db = build_normal_database()
        conn = db.connect("r")
        self.assertEqual(conn.read_row("department", "d1")["payroll"], 100000)
        self.assertEqual(len(conn.read_table("employee")), 3)
        self.assertEqual(len(conn.find("project", dept_id="d1")), 2)

    def test_dml_requires_transaction(self):
        db = build_normal_database()
        conn = db.connect("no-txn")
        with self.assertRaises(TransactionError):
            conn.update("employee", "e1", salary=1)

    def test_commit_visible_to_other_connection(self):
        db = build_normal_database()
        w = db.connect("w")
        r = db.connect("r")
        w.begin()
        w.update("employee", "e3", salary=51000)
        self.assertEqual(r.read_row("employee", "e3")["salary"], 50000, "未提交对读者不可见")
        w.commit()
        self.assertEqual(r.read_row("employee", "e3")["salary"], 51000, "提交后可见")
        self.assertEqual(db.version, 1)

    def test_rollback_discards_private_writes(self):
        db = build_normal_database()
        w = db.connect("w")
        w.begin()
        w.update("employee", "e1", salary=99999)
        w.rollback(reason="test")
        self.assertEqual(w.read_row("employee", "e1")["salary"], 60000)
        reader = db.connect("r")
        self.assertEqual(reader.read_row("employee", "e1")["salary"], 60000)

    def test_noop_write_returns_none(self):
        db = build_normal_database()
        conn = db.connect("c")
        conn.begin()
        self.assertIsNone(conn.update("employee", "e1", salary=60000))
        self.assertEqual(len(conn.tx.records), 0)

    def test_savepoint_undoes_cascade_writes(self):
        db = build_normal_database()
        conn = db.connect("sp")
        conn.begin()
        conn.savepoint("sp1")
        result = run_rounds(conn, normal_rules(), "t", normal_seeds())
        self.assertEqual(result.stop_reason, "drained")
        self.assertEqual(conn.read_row("department", "d1")["payroll"], 116000)

        undone = conn.rollback_to_savepoint("sp1")
        # 3 条种子 + R1 两条 + R2 两条 = 7 条；其中 4 条 trigger 来源
        self.assertEqual(len(undone), 7)
        self.assertEqual(sum(1 for r in undone if r.origin.kind == "trigger"), 4)
        self.assertEqual(conn.read_row("department", "d1")["payroll"], 100000)
        self.assertEqual(conn.read_row("project", "p1")["allocation"], 60000)
        self.assertEqual(conn.read_row("calc_line", "cl-a1")["amount"], 2800)
        self.assertEqual(conn.read_row("employee", "e1")["salary"], 60000)
        # 事务仍可继续并提交一个新写入
        conn.update("department", "d2", budget=91000)
        conn.commit()
        reader = db.connect("r")
        self.assertEqual(reader.read_row("department", "d2")["budget"], 91000)
        self.assertEqual(reader.read_row("department", "d1")["payroll"], 100000)

    def test_unknown_savepoint_raises(self):
        db = Database("x")
        db.create_table("t", [])
        conn = db.connect("c")
        conn.begin()
        with self.assertRaises(SavepointError):
            conn.rollback_to_savepoint("nope")

    def test_savepoint_restores_nested_savepoint_semantics(self):
        db = build_normal_database()
        conn = db.connect("c")
        conn.begin()
        conn.savepoint("a")
        conn.update("employee", "e1", salary=70000)
        conn.savepoint("b")
        conn.update("employee", "e1", salary=80000)
        undone = conn.rollback_to_savepoint("a")
        self.assertEqual(len(undone), 2)
        self.assertEqual(conn.read_row("employee", "e1")["salary"], 60000)
        # 回滚到 a 后 b 已被销毁
        self.assertEqual([sp.name for sp in conn.tx.savepoints], ["a"])


if __name__ == "__main__":
    unittest.main()
