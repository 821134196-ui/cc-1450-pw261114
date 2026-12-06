"""触发队列的可解释轨迹（trace）。

:class:`Trace` 是触发队列的“日志”：引擎在入队、出队、规则匹配、
写入应用、去重/合并以及三种终止决策处都写一条 :class:`TraceEvent`，
每条事件都带中文 ``message`` 解释**为什么**继续、停止或中止。

终止原因码（报告与测试统一使用）：

* ``drained``      —— 队列清空 / 下一轮变更集合为空，级联到达不动点（正常停止）；
* ``cycle_break``  —— 因果路径上重放了同一条引用边，环策略为 break，停止重复触发；
* ``cycle_abort``   —— 检测到环且策略为 abort，抛出 :class:`CascadeCycleError`，整体中止；
* ``budget``        —— 达到步数/轮数预算的兜底停止。
"""

from __future__ import annotations

import dataclasses
import json
from dataclasses import dataclass, field
from typing import Any, Optional


# 事件种类 -> 中文说明模板（message 本身仍会写具体细节）
KIND_LABELS: dict[str, str] = {
    "RUN_START": "运行开始",
    "SEED_APPLY": "种子写入（用户直改）",
    "QUEUE_ENQUEUE": "队列入队（继续）",
    "QUEUE_DEQUEUE": "队列出队（求值）",
    "ROUND_BEGIN": "新一轮开始",
    "ROUND_APPLY": "本轮变更集合整体应用",
    "RULE_MATCH": "触发器命中",
    "RULE_SKIP": "触发器未命中",
    "RULE_FIRE": "触发器执行，产出写入意图",
    "INTENT_COLLECT": "收集本轮写入意图",
    "INTENT_DEDUP": "同一轮内重复意图去重",
    "INTENT_MERGE": "同位置补丁合并",
    "WRITE_APPLY": "连带写入已应用",
    "WRITE_NOOP": "写入值无变化（抑制）",
    "CYCLE_DETECTED": "检测到引用环",
    "STOP_DRAINED": "停止：级联排空",
    "STOP_CYCLE": "停止：引用环守卫",
    "STOP_BUDGET": "停止：达到预算",
    "ABORT": "整体中止",
}

STOP_REASON_LABELS = {
    "drained": "级联排空（无更多变更，到达不动点）",
    "cycle_break": "检测到引用环，按 break 策略停止环上重复触发",
    "cycle_abort": "检测到引用环，按 abort 策略中止整个事务",
    "aborted": "触发器动作失败，级联整体中止",
    "budget": "达到执行预算，强制停止",
}


@dataclass
class TraceEvent:
    seq: int
    kind: str
    message: str
    strategy: str = ""          # 'pointwise' | 'rounds'
    round: Optional[int] = None
    hop: Optional[int] = None
    rule_id: Optional[str] = None
    position: Optional[str] = None
    queue_len: Optional[int] = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)


class Trace:
    def __init__(self, strategy: str, scenario: str) -> None:
        self.strategy = strategy
        self.scenario = scenario
        self.events: list[TraceEvent] = []
        self._seq = 0
        self.stop_reason: Optional[str] = None
        self.stop_detail: str = ""
        self.cycle: Optional[dict[str, Any]] = None

    def add(
        self,
        kind: str,
        message: str,
        *,
        round: Optional[int] = None,
        hop: Optional[int] = None,
        rule_id: Optional[str] = None,
        position: Optional[str] = None,
        queue_len: Optional[int] = None,
        data: Optional[dict[str, Any]] = None,
    ) -> TraceEvent:
        self._seq += 1
        event = TraceEvent(
            seq=self._seq,
            kind=kind,
            message=message,
            strategy=self.strategy,
            round=round,
            hop=hop,
            rule_id=rule_id,
            position=position,
            queue_len=queue_len,
            data=data or {},
        )
        self.events.append(event)
        return event

    def finish(self, reason: str, detail: str, *, cycle: Optional[dict[str, Any]] = None) -> None:
        self.stop_reason = reason
        self.stop_detail = detail
        if cycle is not None:
            self.cycle = cycle

    # -- 渲染 --------------------------------------------------------------- #

    def to_json(self, *, steps: Optional[list[dict[str, Any]]] = None,
                rounds: Optional[list[dict[str, Any]]] = None) -> str:
        payload = {
            "scenario": self.scenario,
            "strategy": self.strategy,
            "stop_reason": self.stop_reason,
            "stop_reason_label": STOP_REASON_LABELS.get(self.stop_reason or "", ""),
            "stop_detail": self.stop_detail,
            "cycle": self.cycle,
            "events": [e.to_dict() for e in self.events],
            "steps": steps or [],
            "rounds": rounds or [],
        }
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=False)

    def render_queue_log(self) -> str:
        """渲染成可读的“触发队列日志”文本（每步都有决策解释）。"""
        mode_cn = "逐次执行（pointwise：一条写入立即应用并驱动 FIFO 队列）" \
            if self.strategy == "pointwise" else \
            "分轮执行（rounds：按变更集合整轮应用，再统一求值触发器）"
        lines = [
            f"# 触发队列日志 —— 数据集 {self.scenario} / {mode_cn}",
            "",
            f"终止原因：[{self.stop_reason}] {STOP_REASON_LABELS.get(self.stop_reason or '', '')}",
            f"说明：{self.stop_detail}",
            "",
            "| # | 轮/跳 | 事件 | 位置/规则 | 队列长 | 解释 |",
            "|---|---|---|---|---|---|",
        ]
        for e in self.events:
            loc = e.position or ""
            if e.rule_id:
                loc = f"{loc} @{e.rule_id}" if loc else f"@{e.rule_id}"
            rh = ""
            if e.round is not None:
                rh += f"R{e.round}"
            if e.hop is not None:
                rh += ("/" if rh else "") + f"h{e.hop}"
            ql = "" if e.queue_len is None else str(e.queue_len)
            msg = e.message.replace("|", "\\|").replace("\n", " ")
            lines.append(f"| {e.seq} | {rh} | {e.kind} | {loc} | {ql} | {msg} |")
        lines += [
            "",
            "## 决策口径",
            "",
            "- `QUEUE_ENQUEUE / ROUND_BEGIN`：**继续**——新变更进入队列/下一轮变更集合，触发器尚未到达不动点。",
            "- `WRITE_NOOP / INTENT_DEDUP`：该写入不会改变状态，不产生新的触发，队列继续处理其余事件。",
            "- `STOP_DRAINED`：**正常停止**——队列空（逐次）或下一轮意图集为空（分轮）。",
            "- `STOP_CYCLE`：**停止（环守卫）**——因果路径重放同一引用边；break 策略保留已产生的写入并结束。",
            "- `ABORT` + `CascadeCycleError`：**整体中止**——abort 策略下异常上抛，事务回滚，全部私有写入丢弃。",
        ]
        if self.cycle:
            lines += ["", "## 环路径", "", "`" + self.cycle.get("loop_text", "") + "`"]
        return "\n".join(lines) + "\n"
