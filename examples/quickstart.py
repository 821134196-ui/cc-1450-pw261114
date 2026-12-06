#!/usr/bin/env python3
"""最小 API 示例：正常级联 + 保存点撤销 + 双连接隔离。

运行：``python3 examples/quickstart.py``（仅需标准库）。
完整实验与报告请运行 ``python3 -m cascadestore.demo``。
"""

from __future__ import annotations

import sys
from pathlib import Path

# 允许从仓库根目录直接运行本脚本：python3 examples/quickstart.py
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from cascadestore import run_rounds, SeedWrite  # noqa: E402
from cascadestore.scenarios import (  # noqa: E402
    build_normal_database,
    normal_rules,
    normal_seeds,
)


def main() -> None:
    db = build_normal_database()
    writer = db.connect("quick-writer")
    reader = db.connect("quick-reader")

    writer.begin()
    writer.savepoint("sp_cascade")

    result = run_rounds(writer, normal_rules(), "quickstart", normal_seeds())
    print("== 分轮级联的每轮修改位置 ==")
    for r in result.rounds:
        print(f"  R{r.round} ({r.kind}): {r.positions}")
    print(f"终止: {result.stop_reason} —— {result.trace.stop_detail}")
    print(f"writer 可见 d1.payroll = {writer.read_row('department', 'd1')['payroll']}")
    print(f"reader 未提交时可见 d1.payroll = {reader.read_row('department', 'd1')['payroll']} "
          f"（仍是基线 100000）")

    undone = writer.rollback_to_savepoint("sp_cascade")
    cascade_undone = [r for r in undone if r.origin.kind == "trigger"]
    print(f"\n== ROLLBACK TO SAVEPOINT：撤销 {len(undone)} 条写入，"
          f"其中连带写入 {len(cascade_undone)} 条 ==")
    for r in undone:
        print(f"  - {r.origin.label():<28} {r.summary()}")
    print(f"回滚后 writer 可见 d1.payroll = {writer.read_row('department', 'd1')['payroll']}（恢复 100000）")

    writer.commit()
    print(f"提交后 reader 可见 d1.payroll = {reader.read_row('department', 'd1')['payroll']} "
          f"（保存点内级联已撤销，仍为 100000）")
    print("\n完成。更多输出见 output/ 目录与 output/comparison.md。")


if __name__ == "__main__":
    main()
