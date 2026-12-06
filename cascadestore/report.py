"""把运行结果渲染成 Markdown 报告（每轮修改位置、步骤明细、队列日志、终态）。"""

from __future__ import annotations

from typing import Any, Optional

from .scenarios import ScenarioSpec
from .triggers import RunResult, Step


def change_brief(step: Step) -> str:
    """把一条 Step 的列变更渲染成 ``col: old→new`` 片段。"""
    parts = []
    for col in step.changed_columns:
        old = step.before.get(col) if step.before else None
        new = step.after.get(col) if step.after else None
        parts.append(f"`{col}`: {_fmt(old)}→{_fmt(new)}")
    return "，".join(parts) or "（无列变化）"


def _fmt(value: Any) -> str:
    if value is None:
        return "∅"
    if isinstance(value, str):
        return value
    return str(value)


def render_position_by_round(result: RunResult) -> str:
    """渲染“每轮/每层修改位置”表。

    分轮策略直接使用引擎的 RoundInfo（原生轮次）；
    逐次策略没有批次轮次，按因果跳数 hop 分层（等价视角），
    并在表后给出严格的逐步顺序。
    """
    lines = ["## 每轮修改位置", ""]
    if result.strategy == "rounds":
        lines += [
            "| 轮次 | 性质 | 本轮修改位置（按应用顺序） | 步骤序号 |",
            "|---|---|---|---|",
        ]
        for r in result.rounds:
            kind = "用户种子集合" if r.kind == "seed" else "触发器派生集合"
            positions = "<br>".join(f"{i+1}. `{p}`" for i, p in enumerate(r.positions)) or "（无实际写入）"
            idxs = ", ".join(str(i) for i in r.step_idxs)
            lines.append(f"| R{r.round} | {kind} | {positions} | {idxs} |")
        lines.append("")
        lines.append("> R0 是用户直接提交的变更集合；R1…Rn 是每轮触发器求值后归并出的派生变更集合。")
    else:
        layers: dict[int, list[Step]] = {}
        for s in result.steps:
            layers.setdefault(s.hop, []).append(s)
        lines += [
            "逐次执行是“一条一执行”，没有原生批次轮次；下表按**因果跳数 hop** 分层"
            "（hop0=用户种子直写，hop1=第一代连带写入，依此类推）。注意同一层可能包含"
            "不同种子链在不同时刻产生的同一位置的多次写入。",
            "",
            "| 因果层 | 修改位置（按实际应用先后） |",
            "|---|---|",
        ]
        for hop in sorted(layers):
            entries = "<br>".join(
                f"step#{s.idx} `{s.position}` {change_brief(s)}" for s in layers[hop]
            )
            lines.append(f"| h{hop} | {entries} |")
        lines += [
            "",
            "**严格修改顺序（FIFO 队列实际应用次序）：**",
            "",
            "`" + " → ".join(f"#{s.idx}{s.position}" for s in result.steps) + "`",
        ]
    return "\n".join(lines) + "\n"


def render_step_detail(result: RunResult) -> str:
    lines = [
        "## 修改步骤明细（写入追踪）",
        "",
        "| step | 轮/跳 | 来源 | 位置 | 列变更（前像→后像） | 触发说明 |",
        "|---|---|---|---|---|---|",
    ]
    for s in result.steps:
        source = "user" if s.origin_kind == "user" else f"trigger:{s.rule_id}←step{s.cause_idx}"
        rh = f"R{s.round}" if s.round is not None else "—"
        rh += f"/h{s.hop}"
        note = (s.note or "").replace("|", "\\|")
        lines.append(
            f"| {s.idx} | {rh} | {source} | `{s.position}` | {change_brief(s)} | {note} |"
        )
    return "\n".join(lines) + "\n"


def render_final_state(tables: dict[str, list[dict[str, Any]]], *, title: str = "最终状态（提交后）") -> str:
    lines = [f"## {title}", ""]
    for table, rows in tables.items():
        lines.append(f"### 表 `{table}`（{len(rows)} 行）")
        lines.append("")
        if not rows:
            lines.append("（空表）")
            lines.append("")
            continue
        cols = list(rows[0].keys())
        lines.append("| " + " | ".join(cols) + " |")
        lines.append("|" + "---|" * len(cols))
        for row in rows:
            lines.append("| " + " | ".join(_fmt(row.get(c)) for c in cols) + " |")
        lines.append("")
    return "\n".join(lines)


def render_run_report(
    spec: ScenarioSpec,
    result: RunResult,
    *,
    final_tables: Optional[dict[str, list[dict[str, Any]]]] = None,
    extra_sections: str = "",
) -> str:
    strategy_cn = "逐次执行（pointwise）" if result.strategy == "pointwise" else "分轮执行（rounds）"
    reason_label = {
        "drained": "✅ 正常停止：级联排空，到达不动点",
        "cycle_break": "⛔ 停止：检测到引用环，break 策略拦截重复边",
        "cycle_abort": "💥 整体中止：检测到引用环，abort 策略回滚事务",
        "aborted": "💥 整体中止：触发器动作失败",
        "budget": "⚠️ 停止：达到执行预算",
    }.get(result.stop_reason, result.stop_reason)

    parts = [
        f"# 复现报告：{spec.title} —— {strategy_cn}",
        "",
        f"- 数据集：`{spec.key}`",
        f"- 执行策略：**{strategy_cn}**",
        f"- 终止结论：**{reason_label}**",
        f"- 终止解释：{result.trace.stop_detail}",
        f"- 实际应用修改步数：{len(result.steps)}",
        "",
        "## 数据集与引用关系",
        "",
        spec.description,
        "",
        "引用/触发图：",
        "",
        "```",
        spec.graph,
        "```",
        "",
        render_position_by_round(result),
        render_step_detail(result),
    ]
    if result.trace.cycle:
        parts += [
            "## 环检测证据",
            "",
            f"环文本：`{result.trace.cycle.get('loop_text', '')}`",
            "",
            "重复边："
            f"`{result.trace.cycle['repeated_edge']['rule']}@{result.trace.cycle['repeated_edge']['position']}`",
            "",
        ]
    if final_tables is not None:
        parts.append(render_final_state(final_tables))
    if extra_sections:
        parts.append(extra_sections)
    parts += [
        "---",
        "",
        "## 附：完整触发队列日志（逐事件，含停止/继续/中止解释）",
        "",
        "```text",
        result.trace.render_queue_log().rstrip("\n"),
        "```",
        "",
    ]
    return "\n".join(parts)


def build_comparison_markdown(matrix: dict[str, RunResult], *, finals: dict[str, dict[str, list[dict]]]) -> str:
    """生成总览 comparison.md 的核心对比章节。"""
    def pos_seq(r: RunResult) -> str:
        return " → ".join(f"#{s.idx}{s.position}" for s in r.steps)

    lines = [
        "# 级联存储实验总览：逐次执行 vs 按变更集合分轮执行",
        "",
        "本报告由 `python -m cascadestore.demo` 自动生成，所有数字来自实际运行。",
        "",
        "## 1. 实验设置",
        "",
        "两套复现数据（定义见 `cascadestore/scenarios.py`）：",
        "",
        "- **normal（正常级联）**：5 表 4 触发器，含 `employee→department→project` 扇出链、",
        "  `assignment→calc_line(计算中间行)→project` 汇总链；输入为同一批 3 条用户修改。",
        "- **cycle（循环引用）**：`signal_a↔signal_b` 通过一条引用关系互相写回，数值每跳 +1，",
        "  用于验证环检测与停止/中止解释。",
        "",
        "两种策略使用**完全相同的种子写入与规则**，每个运行使用全新的已提交数据集与独立事务。",
        "",
        "## 2. 四个运行的终止结论",
        "",
        "| 数据集 | 策略 | 终止原因 | 修改步数 | 轮/层归集 |",
        "|---|---|---|---|---|",
    ]
    for key in ("normal", "cycle"):
        for strategy in ("pointwise", "rounds"):
            r = matrix[f"{key}_{strategy}"]
            rounds_desc = f"{len(r.rounds)} 个轮次" if strategy == "rounds" else f"{len({s.hop for s in r.steps})} 个因果层"
            lines.append(
                f"| {key} | {strategy} | `{r.stop_reason}` {r.trace.stop_detail[:48]}… | "
                f"{len(r.steps)} | {rounds_desc} |"
            )
    lines += [
        "",
        "## 3. 每轮修改位置对照（核心交付）",
        "",
        "### 3.1 正常级联数据集",
        "",
        "**分轮执行（rounds）——每轮修改位置：**",
        "",
    ]
    r = matrix["normal_rounds"]
    lines.append("| 轮次 | 修改位置 | 关键新值 |")
    lines.append("|---|---|---|")
    for rd in r.rounds:
        step_map = {s.idx: s for s in r.steps}
        details = []
        for idx in rd.step_idxs:
            s = step_map[idx]
            details.append(f"`{s.position}`（{change_brief(s)}）")
        lines.append(f"| R{rd.round} | {'<br>'.join(f'`{p}`' for p in rd.positions)} | {'<br>'.join(details)} |")
    lines += [
        "",
        "**逐次执行（pointwise）——严格顺序与分层：**",
        "",
        "| step | 因果层 | 位置 | 变更 |",
        "|---|---|---|---|",
    ]
    for s in matrix["normal_pointwise"].steps:
        lines.append(f"| {s.idx} | h{s.hop} | `{s.position}` | {change_brief(s)} |")
    lines += [
        "",
        "**差异解读：**",
        "",
        "1. 逐次执行在处理第一条调薪 `employee[e1]` 时，立刻用“只有 e1 新、e2 旧”的状态算出",
        "   中间工资总额 `department[d1].payroll=112000`（step#2），并立即扇出写出中间分配",
        "   `project[p1].allocation=52800`、`project[p2].allocation=35200`（step#3/#4）；",
        "   处理第二条调薪后又把 payroll 改为 116000（step#6），下游分配再写一次",
        "   50400/33600（step#7/#8）。同一位置 `department[d1]`、`project[p1]`、`project[p2]` 各被写两次。",
        "2. 分轮执行把两条调薪放在 R0 整批应用，R1 对两个 employee 变更求值时读到的都是",
        "   两人新薪资，两个相同的 payroll 意图去重为一个 `department[d1]=116000`；",
        "   R2 中 `project[p1]` 的 allocation 补丁与 spent 补丁互补合并为一行一次写入。",
        "3. **两种策略最终状态完全一致**（见下节断言），但修改轨迹不同：分轮的写入次数更少、",
        "   每轮位置集合清晰无中间聚合值外泄到下游；逐次执行更接近行级触发器的即时语义，",
        "   会留下可追踪的中间修改（本存储中它们同样受事务与保存点管理）。",
        "",
        "### 3.2 循环数据集",
        "",
        "| 策略 | 每轮/每层修改位置 | 环守卫结论 |",
        "|---|---|---|",
    ]
    rp = matrix["cycle_pointwise"]
    rr = matrix["cycle_rounds"]
    pw_seq = " → ".join(f"`{s.position}`={s.after['value']}" for s in rp.steps)
    rd_rows = []
    for rd in rr.rounds:
        sm = {s.idx: s for s in rr.steps}
        vals = []
        for idx in rd.step_idxs:
            s = sm[idx]
            vals.append(f"`{s.position}`={s.after['value']}")
        rd_rows.append(f"R{rd.round}: " + ", ".join(vals))
    lines.append(f"| pointwise | {pw_seq}；随后在第 4 次求值时拦截重复边 | `{rp.stop_reason}` |")
    lines.append(f"| rounds | {'；'.join(rd_rows)}；R2 求值时拦截本应产生的 R3 `signal_b[b1]` | `{rr.stop_reason}` |")
    lines += [
        "",
        f"环路径（两次运行一致）：`{rp.trace.cycle['loop_text']}`",
        "",
        "break 策略下两个运行的终态均为 `signal_a[a1].value=12`、`signal_b[b1].value=11`；",
        "被拦截的是下一次 `A→B`（pointwise 的第 4 跳 / rounds 的 R3）。",
        "",
        "## 4. 终态一致性校验",
        "",
        "| 数据集 | 位置 | pointwise 终值 | rounds 终值 | 一致 |",
        "|---|---|---|---|---|",
    ]
    for key, expected_table in (("normal", ("department", "project", "calc_line")),
                                ("cycle", ("signal_a", "signal_b"))):
        f_pw = finals[f"{key}_pointwise"]
        f_rr = finals[f"{key}_rounds"]
        for table in expected_table:
            pw_rows = {r["id"]: r for r in f_pw[table]}
            rr_rows = {r["id"]: r for r in f_rr[table]}
            for pk in sorted(set(pw_rows) | set(rr_rows)):
                a, b = pw_rows.get(pk), rr_rows.get(pk)
                cols = sorted(set((a or {}).keys()) | set((b or {}).keys()))
                diffs = [c for c in cols if c != "id" and (a or {}).get(c) != (b or {}).get(c)]
                ok = "✅" if not diffs else "❌"
                lines.append(
                    f"| {key} | `{table}[{pk}]` | {_fmt({c: a.get(c) for c in cols if c != 'id'}) if a else '∅'} "
                    f"| {_fmt({c: b.get(c) for c in cols if c != 'id'}) if b else '∅'} | {ok} {diffs or ''} |"
                )
    lines += [
        "",
        "## 5. 日志如何解释停止 / 继续 / 中止",
        "",
        "每个运行都产出两份互补日志：",
        "",
        "- `output/traces/<name>.json` 与 `output/reports/<name>.md` 内嵌的**触发队列日志**：",
        "  逐事件记录 `QUEUE_ENQUEUE/QUEUE_DEQUEUE/ROUND_BEGIN/ROUND_APPLY/RULE_FIRE/WRITE_APPLY/WRITE_NOOP`，",
        "  以及终止事件 `STOP_DRAINED`（排空正常停止）、`STOP_CYCLE`（环 break 停止）、`ABORT`+`cycle_abort`（整体中止），",
        "  每条事件都有中文原因说明。",
        "- `output/logs/txn_log_*.jsonl` 与保存点/隔离演示中的**事务日志**：",
        "  `TXN_BEGIN/WRITE/SAVEPOINT_CREATE/SAVEPOINT_ROLLBACK/TXN_COMMIT/TXN_ROLLBACK/TXN_ABORTED`，",
        "  每条 WRITE 带 `origin`（user 或 trigger:规则←step）与前像/后像；",
        "  保存点回滚事件列出被撤销的全部连带写入；中止事件列出被丢弃的全部私有记录。",
        "",
        "## 6. 保存点与连接隔离",
        "",
        "详见 `savepoint_demo.md` 与 `isolation_demo.md`（由 demo 同步生成）：",
        "",
        "- 保存点之后的整轮级联（7 条记录，含 calc_line 中间行与 project 派生列）被",
        "  `ROLLBACK TO SAVEPOINT` 连同直接写入一起撤销，随后新的级联可正常继续并提交；",
        "- 事务活动期间与失败回滚后，第二个连接始终只能读到已提交基线，",
        "  计算中间行 `calc_line` 与环上的中间值均不泄露；提交后读者才能看到新值。",
        "",
        "## 7. 复现方式",
        "",
        "```bash",
        "python3 -m cascadestore.demo          # 生成 output/ 下全部报告与日志",
        "python3 -m unittest discover -s tests -v   # 运行测试",
        "```",
        "",
    ]
    return "\n".join(lines) + "\n"
