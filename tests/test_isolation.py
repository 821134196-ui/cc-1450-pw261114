"""多连接隔离：未提交的级联中间行（含 calc_line）不泄露；提交后可见。"""

import unittest

from cascadestore.scenarios import build_normal_database, normal_rules, normal_seeds
from cascadestore.triggers import SeedWrite, run_pointwise, run_rounds


class TestConnectionIsolation(unittest.TestCase):
    def setUp(self):
        self.db = build_normal_database()
        self.writer = self.db.connect("writer")
        self.reader = self.db.connect("reader")

    def test_uncommitted_cascade_invisible_to_other_connection(self):
        self.writer.begin()
        result = run_rounds(self.writer, normal_rules(), "iso", normal_seeds())
        self.assertEqual(result.stop_reason, "drained")
        # writer 自己看到完整级联
        self.assertEqual(self.writer.read_row("department", "d1")["payroll"], 116000)
        self.assertEqual(self.writer.read_row("calc_line", "cl-a1")["amount"], 3360)
        # reader 始终只读已提交基线
        self.assertEqual(self.reader.read_row("department", "d1")["payroll"], 100000)
        self.assertEqual(self.reader.read_row("calc_line", "cl-a1")["amount"], 2800)
        self.assertEqual(self.reader.read_row("project", "p1")["spent"], 3750)
        # reader 的整表读取也不含私有行（本例无新行，重点是值不被覆盖）
        d1 = [r for r in self.reader.read_table("department") if r["id"] == "d1"][0]
        self.assertEqual(d1["payroll"], 100000)
        self.writer.rollback(reason="test")
        self.assertEqual(self.reader.read_row("calc_line", "cl-a1")["amount"], 2800)

    def test_failed_transaction_intermediate_rows_discarded(self):
        self.writer.begin()
        run_pointwise(self.writer, normal_rules(), "iso-fail", normal_seeds())
        # 级联产生的计算中间行只在 writer overlay
        self.assertIsNotNone(self.writer.read_row("calc_line", "cl-a1"))
        self.assertEqual(self.reader.read_row("calc_line", "cl-a1")["amount"], 2800)
        # 模拟事务失败
        with self.assertRaises(KeyError):
            self.writer.update("project", "ghost", spent=1)
        self.writer.rollback(reason="failure", aborted=True)
        # writer 与 reader 都回到基线，中间计算结果不残留
        self.assertEqual(self.writer.read_row("calc_line", "cl-a1")["amount"], 2800)
        self.assertEqual(self.reader.read_row("project", "p1")["allocation"], 60000)

    def test_commit_makes_cascade_visible(self):
        self.writer.begin()
        seeds = [SeedWrite("employee", "e3", patch={"salary": 51000})]
        run_rounds(self.writer, normal_rules(), "iso-commit", seeds)
        self.writer.commit()
        self.assertEqual(self.reader.read_row("employee", "e3")["salary"], 51000)
        self.assertEqual(self.reader.read_row("department", "d2")["payroll"], 51000)
        self.assertEqual(self.reader.read_row("project", "p3")["allocation"], 29000)

    def test_three_connections_have_independent_views(self):
        c1 = self.db.connect("c1")
        c2 = self.db.connect("c2")
        c1.begin()
        c1.update("employee", "e1", salary=77777)
        # c2 未开事务，读已提交
        self.assertEqual(c2.read_row("employee", "e1")["salary"], 60000)
        # c1 回滚后 c1 自己也读基线
        c1.rollback()
        self.assertEqual(c1.read_row("employee", "e1")["salary"], 60000)
        # c2 开事务后同样看不到别人（c1 已回滚），自己的写入与 c1 互不干扰
        c2.begin()
        c2.update("employee", "e1", salary=88888)
        self.assertEqual(c2.read_row("employee", "e1")["salary"], 88888)
        c3 = self.db.connect("c3")
        self.assertEqual(c3.read_row("employee", "e1")["salary"], 60000)
        c2.rollback()


if __name__ == "__main__":
    unittest.main()
