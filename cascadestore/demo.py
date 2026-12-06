"""一键复现入口：``python3 -m cascadestore.demo``。

运行内容：
  1. 两套数据 × 两种策略（break 环策略）共 4 个矩阵运行，断言每轮位置与终值；
  2. 保存点演示：整轮级联后 ROLLBACK TO SAVEPOINT，验证连带写入全部撤销，再继续并提交；
  3. 连接隔离演示：级联产生计算中间行后失败回滚 / 环 abort，第二个连接全程不可见，
     提交后才可见；
  4. 生成 output/ 下的 Markdown 报告、JSON 轨迹与 JSONL 事务日志，并打印摘要。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .errors import CascadeCycleError
from .model import Database
from .report import build_comparison_markdown, render_run_report
from .scenarios import (
    CYCLE_EXPECTED_BREAK_FINAL,
    CYCLE_POINTWISE_EXPECTED_STEPS,
    CYCLE_ROUNDS_EXPECTED,
    NORMAL_EXPECTED_FINAL,
    NORMAL_POINTWISE_EXPECTED_STEPS,
    NORMAL_ROUNDS_EXPECTED,
    SCENARIOS,
    SeedWrite,
    cycle_rules,
    cycle_seeds,
    build_cycle_database,
    build_normal_database,
    normal_rules,
    normal_seeds,
)
from .trace import Trace
from .triggers import PointwiseEngine, RoundEngine, run_rounds

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "output"
REPORTS = OUT / "reports"
TRACES = OUT / "traces"
LOGS = OUT / "logs"


# --------------------------------------------------------------------------- #
# 小工具
# --------------------------------------------------------------------------- #

def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _snapshot(db: Database) -> dict[str, list[dict[str, Any]]]:
    reader = db.connect("snapshot-reader")
    return {table: reader.read_table(table) for table in db.tables}


def _assert(condition: bool, message: str) -> None:
    if not condition:
        raise AssertionError(f"[demo 校验失败] {message}")


def _check_normal_final(snapshot: dict[str, list[dict[str, Any]]], tag: str) -> None:
    for table, pk_map in NORMAL_EXPECTED_FINAL.items():
        rows = {r["id"]: r for r in snapshot[table]}
        for pk, expected_patch in pk_map.items():
            for col, expected in expected_patch.items():
                actual = rows[pk][col]
                _assert(actual == expected,
                        f"normal/{tag} 终值 {table}[{pk}].{col} 期望 {expected}，实际 {actual}")


def _check_cycle_final(snapshot: dict[str, list[dict[str, Any]]], tag: str,
                       expected: dict[str, dict[str, dict[str, int]]] = CYCLE_EXPECTED_BREAK_FINAL) -> None:
    for table, pk_map in expected.items():
        rows = {r["id"]: r for r in snapshot[table]}
        for pk, cols in pk_map.items():
            for col, expected_value in cols.items():
                actual = rows[pk][col]
                _assert(actual == expected_value,
                        f"cycle/{tag} 终值 {table}[{pk}].{col} 期望 {expected_value}，实际 {actual}")


# --------------------------------------------------------------------------- #
# 1. 矩阵：2 数据集 × 2 策略
# --------------------------------------------------------------------------- #

def run_matrix() -> tuple[dict[str, Any], dict[str, dict[str, list[dict]]]]:
    matrix: dict[str, Any] = {}
    finals: dict[str, dict[str, list[dict]]] = {}

    for scenario_key, spec in SCENARIOS.items():
        for strategy in ("pointwise", "rounds"):
            name = f"{scenario_key}_{strategy}"
            db = spec.database_factory()
            conn = db.connect(f"run-{name}")
            conn.begin()
            rules = spec.rules_factory()
            seeds = spec.seeds_factory()
            trace = Trace(strategy=strategy, scenario=scenario_key)
            if strategy == "pointwise":
                engine = PointwiseEngine(conn, rules, trace, cycle_policy="break")
                result = engine.run(scenario_key, seeds)
            else:
                engine = RoundEngine(conn, rules, trace, cycle_policy="break")
                result = engine.run(scenario_key, seeds)

            # ---- 基准断言：每轮/每步位置与手工核算一致 ----
            if scenario_key == "normal":
                if strategy == "pointwise":
                    actual_seq = [s.position for s in result.steps]
                    _assert(actual_seq == NORMAL_POINTWISE_EXPECTED_STEPS,
                            f"{name} 步骤顺序不符：\n期望 {NORMAL_POINTWISE_EXPECTED_STEPS}\n实际 {actual_seq}")
                else:
                    actual_rounds = [{"round": r.round, "positions": r.positions} for r in result.rounds]
                    _assert(actual_rounds == NORMAL_ROUNDS_EXPECTED,
                            f"{name} 轮次位置不符：\n期望 {NORMAL_ROUNDS_EXPECTED}\n实际 {actual_rounds}")
                _assert(result.stop_reason == "drained", f"{name} 应正常排空，实际 {result.stop_reason}")
            else:
                if strategy == "pointwise":
                    actual_seq = [s.position for s in result.steps]
                    _assert(actual_seq == CYCLE_POINTWISE_EXPECTED_STEPS,
                            f"{name} 环步骤不符：期望 {CYCLE_POINTWISE_EXPECTED_STEPS}，实际 {actual_seq}")
                else:
                    actual_rounds = [{"round": r.round, "positions": r.positions} for r in result.rounds]
                    _assert(actual_rounds == CYCLE_ROUNDS_EXPECTED,
                            f"{name} 环轮次不符：期望 {CYCLE_ROUNDS_EXPECTED}，实际 {actual_rounds}")
                _assert(result.stop_reason == "cycle_break",
                        f"{name} 应以 cycle_break 停止，实际 {result.stop_reason}")
                _assert(result.trace.cycle is not None and "trg_a_to_b" in result.trace.cycle["loop_text"],
                        f"{name} 缺少环证据")

            conn.commit()
            final = _snapshot(db)
            if scenario_key == "normal":
                _check_normal_final(final, name)
            else:
                _check_cycle_final(final, name)

            matrix[name] = result
            finals[name] = final

            # ---- 产物 ----
            _write(REPORTS / f"{name}.md", render_run_report(spec, result, final_tables=final))
            _write(TRACES / f"{name}.json",
                   result.trace.to_json(steps=result.steps_dicts(), rounds=result.rounds_dicts()))
            _write(LOGS / f"txn_log_{name}.jsonl", db.txn_log.to_jsonl())
            print(f"  ✓ {name:<22} stop={result.stop_reason:<12} steps={len(result.steps)} "
                  f"rounds={len(result.rounds)}")

    return matrix, finals


# --------------------------------------------------------------------------- #
# 2. 保存点演示：撤销追踪到的全部连带写入，然后继续
# --------------------------------------------------------------------------- #

def run_savepoint_demo() -> dict[str, Any]:
    print("▶ 保存点演示（normal 数据集 / rounds 策略）")
    db = build_normal_database()
    writer = db.connect("sp-writer")
    reader = db.connect("sp-reader")
    writer.begin()
    writer.savepoint("sp_before_cascade")

    cascade = run_rounds(writer, normal_rules(), "normal-savepoint-cascade", normal_seeds())
    _assert(cascade.stop_reason == "drained", "保存点内级联应排空")
    # 事务内可见的新值（读连接自己的 overlay）
    _assert(writer.read_row("department", "d1")["payroll"] == 116000, "保存点内 d1.payroll 应为 116000")
    _assert(writer.read_row("calc_line", "cl-a1")["amount"] == 3360, "保存点内中间行应为 3360")

    # 其他连接在 writer 提交前只能看到基线
    reader_see_cascade = {
        "department[d1].payroll": reader.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": reader.read_row("calc_line", "cl-a1")["amount"],
        "project[p1].allocation": reader.read_row("project", "p1")["allocation"],
    }
    _assert(reader_see_cascade == {"department[d1].payroll": 100000,
                                  "calc_line[cl-a1].amount": 2800,
                                  "project[p1].allocation": 60000},
            f"保存点演示中读者不应看到未提交级联：{reader_see_cascade}")

    undone = writer.rollback_to_savepoint("sp_before_cascade")
    _assert(len(undone) == 7, f"保存点应撤销 7 条记录（3 种子+2 R1+2 R2），实际 {len(undone)}")
    undone_cascade = [r for r in undone if r.origin.kind == "trigger"]
    _assert(len(undone_cascade) == 4, f"其中应有 4 条触发器连带记录，实际 {len(undone_cascade)}")
    _assert(writer.read_row("department", "d1")["payroll"] == 100000, "回滚后 d1.payroll 恢复 100000")
    _assert(writer.read_row("project", "p1")["allocation"] == 60000, "回滚后 p1.allocation 恢复 60000")
    _assert(writer.read_row("project", "p1")["spent"] == 3750, "回滚后 p1.spent 恢复 3750")
    _assert(writer.read_row("calc_line", "cl-a1")["amount"] == 2800, "回滚后中间行 cl-a1 恢复 2800")
    _assert(writer.read_row("employee", "e1")["salary"] == 60000, "回滚后 e1.salary 恢复 60000")

    # 保存点撤销后事务继续：一次新的、更小的级联（d2 预算调整 → p3 分配）
    continue_result = run_rounds(
        writer, normal_rules(), "normal-savepoint-continue",
        [SeedWrite("department", "d2", patch={"budget": 90000},
                   label="保存点撤销后的新操作：d2.budget 80000→90000")],
    )
    _assert([s.position for s in continue_result.steps] ==
            ["department[d2]", "project[p3]"], "继续级联的修改位置应为 d2 → p3")
    _assert(writer.read_row("project", "p3")["allocation"] == 40000, "新级联后 p3.allocation=40000")
    reader_see_continue = {
        "department[d2].budget": reader.read_row("department", "d2")["budget"],
        "project[p3].allocation": reader.read_row("project", "p3")["allocation"],
    }
    _assert(reader_see_continue == {"department[d2].budget": 80000, "project[p3].allocation": 30000},
            f"提交前读者仍应看到基线：{reader_see_continue}")

    writer.commit()
    after_commit = {
        "department[d2].budget": reader.read_row("department", "d2")["budget"],
        "project[p3].allocation": reader.read_row("project", "p3")["allocation"],
        "department[d1].payroll": reader.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": reader.read_row("calc_line", "cl-a1")["amount"],
    }
    _assert(after_commit == {"department[d2].budget": 90000, "project[p3].allocation": 40000,
                             "department[d1].payroll": 100000,
                             "calc_line[cl-a1].amount": 2800},
            f"提交后应只有保存点之后的新变更：{after_commit}")

    _write(LOGS / "txn_log_savepoint.jsonl", db.txn_log.to_jsonl())
    _write(TRACES / "savepoint_cascade.json",
           cascade.trace.to_json(steps=cascade.steps_dicts(), rounds=cascade.rounds_dicts()))
    _write(TRACES / "savepoint_continue.json",
           continue_result.trace.to_json(steps=continue_result.steps_dicts(),
                                         rounds=continue_result.rounds_dicts()))

    undone_rows = [
        {
            "seq": r.seq, "position": r.position, "op": r.op,
            "origin": r.origin.label(),
            "change": ", ".join(f"{c}: {r.before.get(c)!r}->{r.after.get(c)!r}"
                                for c in r.changed_columns),
        }
        for r in undone
    ]
    probes = {
        "reader_while_cascade_active": reader_see_cascade,
        "writer_after_savepoint_rollback": {
            "department[d1].payroll": writer.read_row("department", "d1")["payroll"]
            if writer.tx else None,
        },
        "reader_while_continue_active": reader_see_continue,
        "reader_after_commit": after_commit,
        "undone_records": undone_rows,
    }
    _write(LOGS / "savepoint_probes.json", json.dumps(probes, ensure_ascii=False, indent=2))

    md = [
        "# 保存点撤销连带写入演示",
        "",
        "流程（同一个事务、同一个连接 `sp-writer`，另挂只读连接 `sp-reader` 验证隔离）：",
        "",
        "1. `BEGIN` → `SAVEPOINT sp_before_cascade`；",
        "2. 用 **rounds 策略**执行正常级联的 3 条种子（e1/e2 调薪、a1 工时），共 7 条写入记录；",
        "3. 断言 `sp-reader` 在提交前只能看到基线（payroll=100000、cl-a1=2800、p1.alloc=60000）；",
        "4. `ROLLBACK TO SAVEPOINT sp_before_cascade` —— 撤销栈上该保存点之后的 **7 条记录**，",
        "   其中 **4 条是触发器连带写入**（`department[d1]`、`calc_line[cl-a1]`、`project[p1]`、`project[p2]`），",
        "   直接写入与追踪到的连带写入一起恢复；",
        "5. 事务不结束：再执行 `d2.budget 80000→90000` 的新级联，得到 `project[p3].allocation=40000`；",
        "6. `COMMIT`：读者此后只看到保存点之后的新变更（d2=90000、p3=40000），",
        "   而被撤销的调薪链终值（d1=116000、p1=50400、cl-a1=3360）**没有**落盘。",
        "",
        "## 被保存点撤销的写入（按写入顺序）",
        "",
        "| 事务记录# | 位置 | 操作 | 来源 | 列变更 |",
        "|---|---|---|---|---|",
    ]
    for row in undone_rows:
        md.append(f"| {row['seq']} | `{row['position']}` | {row['op']} | `{row['origin']}` | {row['change']} |")
    md += [
        "",
        "## 可见性探针",
        "",
        "| 时点 | 连接 | department[d1].payroll | calc_line[cl-a1].amount | project[p1].allocation | department[d2].budget | project[p3].allocation |",
        "|---|---|---|---|---|---|---|",
        f"| 级联进行中（未提交） | sp-reader | {reader_see_cascade['department[d1].payroll']} | "
        f"{reader_see_cascade['calc_line[cl-a1].amount']} | {reader_see_cascade['project[p1].allocation']} | — | — |",
        f"| 保存点回滚后 | sp-writer（本事务读） | 100000 | 2800 | 60000 | — | — |",
        f"| 新级联进行中（未提交） | sp-reader | — | — | — | {reader_see_continue['department[d2].budget']} | {reader_see_continue['project[p3].allocation']} |",
        f"| COMMIT 后 | sp-reader | {after_commit['department[d1].payroll']} | "
        f"{after_commit['calc_line[cl-a1].amount']} | — | {after_commit['department[d2].budget']} | {after_commit['project[p3].allocation']} |",
        "",
        "## 保存点内级联的每轮修改位置",
        "",
        _rounds_position_md(cascade),
        "",
        "## 保存点之后继续的新级联",
        "",
        _rounds_position_md(continue_result),
        "",
        "完整事务日志见 `output/logs/txn_log_savepoint.jsonl`（含每条 WRITE 的前像/后像与",
        "`SAVEPOINT_ROLLBACK` 事件的 undone 清单）；队列轨迹见 `output/traces/savepoint_cascade.json`。",
        "",
    ]
    _write(OUT / "savepoint_demo.md", "\n".join(md))
    print("  ✓ savepoint 撤销 7 条记录（含 4 条连带写入），继续级联并提交成功")
    return probes


def _rounds_position_md(result: Any) -> str:
    lines = ["| 轮次 | 修改位置 | 步骤 |", "|---|---|---|"]
    for rd in result.rounds:
        lines.append(f"| R{rd.round} | {'<br>'.join(f'`{p}`' for p in rd.positions)} | {', '.join(map(str, rd.step_idxs))} |")
    return "\n".join(lines)


# --------------------------------------------------------------------------- #
# 3. 连接隔离 / 失败不泄露演示
# --------------------------------------------------------------------------- #

def run_isolation_demo() -> dict[str, Any]:
    print("▶ 连接隔离与失败回滚演示")
    log: dict[str, Any] = {"acts": []}

    # ---- 幕 A：正常级联产生中间行后，语句失败 -> 整体回滚 ------------------ #
    db = build_normal_database()
    writer = db.connect("iso-writer")
    reader = db.connect("iso-reader")
    baseline = {
        "department[d1].payroll": reader.read_row("department", "d1")["payroll"],
        "employee[e1].salary": reader.read_row("employee", "e1")["salary"],
        "calc_line[cl-a1].amount": reader.read_row("calc_line", "cl-a1")["amount"],
        "project[p1].spent": reader.read_row("project", "p1")["spent"],
        "project[p1].allocation": reader.read_row("project", "p1")["allocation"],
    }
    writer.begin()
    cascade = run_rounds(writer, normal_rules(), "isolation-normal-cascade", normal_seeds())
    _assert(cascade.stop_reason == "drained", "隔离幕 A 级联应完成")

    writer_view_active = {
        "department[d1].payroll": writer.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": writer.read_row("calc_line", "cl-a1")["amount"],
        "project[p1].spent": writer.read_row("project", "p1")["spent"],
        "project[p1].allocation": writer.read_row("project", "p1")["allocation"],
    }
    reader_view_active = {
        "department[d1].payroll": reader.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": reader.read_row("calc_line", "cl-a1")["amount"],
        "project[p1].spent": reader.read_row("project", "p1")["spent"],
        "project[p1].allocation": reader.read_row("project", "p1")["allocation"],
    }
    _assert(writer_view_active == {"department[d1].payroll": 116000, "calc_line[cl-a1].amount": 3360,
                                   "project[p1].spent": 4310, "project[p1].allocation": 50400},
            f"writer 应读到自己的级联结果：{writer_view_active}")
    _assert(reader_view_active == {k: baseline[k] for k in reader_view_active},
            f"其他连接不应看到未提交中间行：{reader_view_active}")

    failure: dict[str, str] = {}
    try:
        writer.update("project", "p999-missing", spent=1)  # 不存在的行 -> KeyError
    except KeyError as exc:
        failure = {"type": type(exc).__name__, "message": str(exc)}
    _assert(failure, "应当触发一次失败语句")
    writer.rollback(reason=f"演示用失败语句：{failure['type']}: {failure['message']}", aborted=True)

    reader_after_abort = {
        "department[d1].payroll": reader.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": reader.read_row("calc_line", "cl-a1")["amount"],
        "project[p1].spent": reader.read_row("project", "p1")["spent"],
        "project[p1].allocation": reader.read_row("project", "p1")["allocation"],
    }
    writer_after_abort = {
        "department[d1].payroll": writer.read_row("department", "d1")["payroll"],
        "calc_line[cl-a1].amount": writer.read_row("calc_line", "cl-a1")["amount"],
    }
    _assert(reader_after_abort == {k: baseline[k] for k in reader_after_abort},
            f"回滚后读者应恢复基线：{reader_after_abort}")
    _assert(writer_after_abort == {"department[d1].payroll": 100000,
                                   "calc_line[cl-a1].amount": 2800},
            f"回滚后 writer 自己也应回到基线：{writer_after_abort}")
    log["acts"].append({
        "act": "A_normal_cascade_then_statement_failure",
        "baseline": baseline,
        "writer_view_while_active": writer_view_active,
        "reader_view_while_writer_txn_active": reader_view_active,
        "induced_failure": failure,
        "reader_view_after_rollback": reader_after_abort,
        "writer_view_after_rollback": writer_after_abort,
        "result": "PASS：级联中间行（含 calc_line 计算中间行）在事务期间对其他连接不可见，失败回滚后全部消失",
    })
    _write(LOGS / "txn_log_isolation_normal.jsonl", db.txn_log.to_jsonl())

    # ---- 幕 B：循环 abort -> 整体中止，环上中间值不泄露 ---------------------- #
    cdb = build_cycle_database()
    cwriter = cdb.connect("cycle-writer")
    creader = cdb.connect("cycle-reader")
    cwriter.begin()
    engine = PointwiseEngine(cwriter, cycle_rules(), Trace("pointwise", "cycle-abort"),
                             cycle_policy="abort")
    abort_error: dict[str, str] | None = None
    try:
        engine.run("cycle-abort", cycle_seeds())
    except CascadeCycleError as exc:
        abort_error = {"type": type(exc).__name__, "message": str(exc), "loop_text": exc.trace.cycle["loop_text"]}
    _assert(abort_error is not None, "cycle abort 策略应当抛出 CascadeCycleError")
    aborted_engine_result = engine.build_result("cycle-abort")
    writer_view_cycle_active = {
        "signal_a[a1].value": cwriter.read_row("signal_a", "a1")["value"],
        "signal_b[b1].value": cwriter.read_row("signal_b", "b1")["value"],
    }
    reader_view_cycle_active = {
        "signal_a[a1].value": creader.read_row("signal_a", "a1")["value"],
        "signal_b[b1].value": creader.read_row("signal_b", "b1")["value"],
    }
    _assert(writer_view_cycle_active == {"signal_a[a1].value": 12, "signal_b[b1].value": 11},
            f"abort 抛出时 writer 私有 overlay 保留环上 3 步结果：{writer_view_cycle_active}")
    _assert(reader_view_cycle_active == {"signal_a[a1].value": 0, "signal_b[b1].value": 0},
            f"环中止的中间值不得泄露给其他连接：{reader_view_cycle_active}")
    cwriter.rollback(reason=f"环策略 abort：{abort_error['message']}", aborted=True)
    reader_cycle_after = {
        "signal_a[a1].value": creader.read_row("signal_a", "a1")["value"],
        "signal_b[b1].value": creader.read_row("signal_b", "b1")["value"],
    }
    _assert(reader_cycle_after == {"signal_a[a1].value": 0, "signal_b[b1].value": 0}, "环回滚后仍为基线 0")
    # 为 abort 运行也产出一份完整可读报告（含 ABORT 队列日志与回滚后终态）
    _write(REPORTS / "cycle_abort.md", render_run_report(
        SCENARIOS["cycle"], aborted_engine_result, final_tables=_snapshot(cdb)))
    log["acts"].append({
        "act": "B_cycle_abort",
        "abort": abort_error,
        "steps_before_abort": aborted_engine_result.steps_dicts(),
        "writer_view_when_abort_raised": writer_view_cycle_active,
        "reader_view_when_writer_txn_still_open": reader_view_cycle_active,
        "reader_view_after_rollback": reader_cycle_after,
        "result": "PASS：环上中间修改仅存在于 writer 私有 overlay，abort 回滚后其他连接与 writer 均只见基线",
    })
    _write(TRACES / "cycle_abort.json",
           aborted_engine_result.trace.to_json(steps=aborted_engine_result.steps_dicts(),
                                                rounds=aborted_engine_result.rounds_dicts()))
    _write(LOGS / "txn_log_cycle_abort.jsonl", cdb.txn_log.to_jsonl())

    # ---- 幕 C：提交可见性对照（证明隔离是事务边界而非永久隐藏）-------------- #
    writer.begin()
    commit_result = run_rounds(
        writer, normal_rules(), "isolation-commit-control",
        [SeedWrite("employee", "e3", patch={"salary": 51000},
                   label="对照：Carol(e3) 50000→51000 后提交")],
    )
    _assert([s.position for s in commit_result.steps] ==
            ["employee[e3]", "department[d2]", "project[p3]"], "对照级联位置 e3→d2→p3")
    writer.commit()
    reader_view_after_commit = {
        "employee[e3].salary": reader.read_row("employee", "e3")["salary"],
        "department[d2].payroll": reader.read_row("department", "d2")["payroll"],
        "project[p3].allocation": reader.read_row("project", "p3")["allocation"],
    }
    _assert(reader_view_after_commit == {"employee[e3].salary": 51000,
                                         "department[d2].payroll": 51000,
                                         "project[p3].allocation": 29000},
            f"提交后读者应看到新值：{reader_view_after_commit}")
    log["acts"].append({
        "act": "C_commit_visibility_control",
        "reader_view_after_commit": reader_view_after_commit,
        "result": "PASS：同一连接提交后，另一连接立即读到级联新值，隔离边界 = 事务提交",
    })
    _write(LOGS / "txn_log_isolation_commit.jsonl", db.txn_log.to_jsonl())
    _write(LOGS / "isolation_log.json", json.dumps(log, ensure_ascii=False, indent=2))

    md = [
        "# 连接隔离与事务失败演示",
        "",
        "核心命题：**事务失败后用于计算的中间行不能泄露给其他连接。**",
        "实现方式：每个连接的事务持有私有 overlay 与 undo 记录；其他连接的读路径只合并",
        "`Database` 中已提交的表数据；回滚/中止直接丢弃 overlay。",
        "",
        "## 幕 A：正常级联写入计算中间行 → 模拟语句失败 → 整体回滚",
        "",
        "基线（另一连接 `iso-reader` 提交前读到的已提交值）：",
        "",
        "| 位置 | 基线值 |",
        "|---|---|",
    ]
    for k, v in baseline.items():
        md.append(f"| `{k}` | {v} |")
    md += [
        "",
        "`iso-writer` 在一个事务内用 rounds 策略跑完整正常级联（含 `calc_line` 中间行），",
        "随后对不存在的 `project[p999-missing]` 执行更新触发 `KeyError`，并以 aborted 原因回滚。",
        "",
        "| 探针时点 | 连接 | d1.payroll | cl-a1.amount | p1.spent | p1.allocation |",
        "|---|---|---|---|---|---|",
        f"| 级联完成、事务仍活动 | iso-writer（读自己） | {writer_view_active['department[d1].payroll']} | "
        f"{writer_view_active['calc_line[cl-a1].amount']} | {writer_view_active['project[p1].spent']} | "
        f"{writer_view_active['project[p1].allocation']} |",
        f"| 同一时点 | **iso-reader（其他连接）** | {reader_view_active['department[d1].payroll']} | "
        f"{reader_view_active['calc_line[cl-a1].amount']} | {reader_view_active['project[p1].spent']} | "
        f"{reader_view_active['project[p1].allocation']} |",
        f"| 失败回滚后 | iso-reader | {reader_after_abort['department[d1].payroll']} | "
        f"{reader_after_abort['calc_line[cl-a1].amount']} | {reader_after_abort['project[p1].spent']} | "
        f"{reader_after_abort['project[p1].allocation']} |",
        "",
        f"诱导失败：`{failure['type']}: {failure['message']}`。",
        "",
        "## 幕 B：循环数据集 abort 策略 → CascadeCycleError → 事务中止",
        "",
        f"异常：`{abort_error['type']}: {abort_error['message']}`",
        "",
        f"环路径：`{abort_error['loop_text']}`。异常抛出前引擎已在 writer 私有 overlay 中应用 "
        f"{len(aborted_engine_result.steps)} 步环上写入。",
        "",
        "| 探针时点 | 连接 | signal_a[a1].value | signal_b[b1].value |",
        "|---|---|---|---|",
        f"| 异常抛出、回滚前 | cycle-writer（读自己） | {writer_view_cycle_active['signal_a[a1].value']} | "
        f"{writer_view_cycle_active['signal_b[b1].value']} |",
        f"| 同一时点 | **cycle-reader（其他连接）** | {reader_view_cycle_active['signal_a[a1].value']} | "
        f"{reader_view_cycle_active['signal_b[b1].value']} |",
        f"| 回滚后 | cycle-reader | {reader_cycle_after['signal_a[a1].value']} | {reader_cycle_after['signal_b[b1].value']} |",
        "",
        "## 幕 C：提交可见性对照",
        "",
        "writer 新事务执行 `employee[e3].salary 50000→51000` 的级联（e3→d2.payroll=51000→p3.allocation=29000）并 COMMIT；",
        "此后 iso-reader 读到："
        f"`employee[e3].salary={reader_view_after_commit['employee[e3].salary']}`、"
        f"`department[d2].payroll={reader_view_after_commit['department[d2].payroll']}`、"
        f"`project[p3].allocation={reader_view_after_commit['project[p3].allocation']}`。",
        "",
        "结论：隔离边界是**事务提交**——未提交的中间行对其他连接不可见；事务失败后私有 overlay 被丢弃，",
        "中间行不会残留、不会泄露；只有成功提交的级联结果对所有连接可见。",
        "",
        "结构化探针数据：`output/logs/isolation_log.json`；事务日志：`output/logs/txn_log_isolation_normal.jsonl`、",
        "`txn_log_cycle_abort.jsonl`、`txn_log_isolation_commit.jsonl`；abort 队列轨迹：`output/traces/cycle_abort.json`。",
        "",
    ]
    _write(OUT / "isolation_demo.md", "\n".join(md))
    print("  ✓ 幕 A/B 未提交中间行对 reader 不可见且回滚后清零；幕 C 提交后可见")
    return log


# --------------------------------------------------------------------------- #
# main
# --------------------------------------------------------------------------- #

def main() -> int:
    print(f"cascadestore demo —— 输出目录 {OUT}")
    for d in (REPORTS, TRACES, LOGS):
        d.mkdir(parents=True, exist_ok=True)

    matrix, finals = run_matrix()
    savepoint_probes = run_savepoint_demo()
    isolation_log = run_isolation_demo()

    _write(OUT / "comparison.md", build_comparison_markdown(matrix, finals=finals))

    # 机器可读的总览索引
    index = {
        "runs": {
            name: {
                "strategy": r.strategy,
                "stop_reason": r.stop_reason,
                "stop_detail": r.trace.stop_detail,
                "step_count": len(r.steps),
                "rounds": r.rounds_dicts(),
                "positions_sequence": [s.position for s in r.steps],
                "report": f"reports/{name}.md",
                "trace_json": f"traces/{name}.json",
                "txn_log": f"logs/txn_log_{name}.jsonl",
            }
            for name, r in matrix.items()
        },
        "savepoint": {"probes": savepoint_probes, "report": "savepoint_demo.md"},
        "isolation": {"log": "logs/isolation_log.json", "report": "isolation_demo.md",
                      "acts": [a["act"] for a in isolation_log["acts"]]},
    }
    _write(OUT / "index.json", json.dumps(index, ensure_ascii=False, indent=2))

    print("\n全部产物已生成：")
    for p in sorted(OUT.rglob("*")):
        if p.is_file():
            print(f"  {p.relative_to(ROOT)}  ({p.stat().st_size} bytes)")
    print("\n校验全部通过 ✅  打开 output/comparison.md 查看总览。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
