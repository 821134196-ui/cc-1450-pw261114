"""核心存储模型：表结构、共享已提交状态、连接私有事务覆盖层与事务日志。

隔离模型（见需求“事务失败后用于计算的中间行不能泄露给其他连接”）：

* :class:`Database` 只保存**已提交**的表数据与一个只增的事务日志；
* 每个 :class:`Connection` 在 ``BEGIN`` 后拥有自己的 :class:`Transaction`，
  所有写入（用户直写 + 触发器连带写入）都先进入该事务的私有 overlay，
  并在 undo 栈上留一条带前像的 :class:`WriteRecord`；
* 其他连接的读路径只合并 ``Database`` 的已提交数据，永远看不到别人的 overlay；
* ``COMMIT`` 时才把 overlay 合并回共享表并推进版本号；
* ``ROLLBACK`` / 失败中止时直接丢弃 overlay，连带写入与计算中间行一并消失。

保存点 :meth:`Connection.rollback_to_savepoint` 按 undo 栈逆序恢复前像，
因此保存点之后发生的**所有**写入——包括被追踪到的触发器连带写入——都会被撤销。
"""

from __future__ import annotations

import itertools
import time
import uuid
from dataclasses import dataclass, field
from copy import deepcopy
from typing import Any, Optional

from .errors import SavepointError, TransactionError

_MISSING = object()
_TOMBSTONE = object()  # overlay 中表示“本事务删除了该行”


# --------------------------------------------------------------------------- #
# Schema
# --------------------------------------------------------------------------- #

@dataclass(frozen=True)
class Column:
    name: str
    ctype: str = "text"  # int | float | text


@dataclass(frozen=True)
class TableSchema:
    name: str
    columns: tuple[Column, ...]
    pk: str = "id"

    @property
    def column_names(self) -> tuple[str, ...]:
        return tuple(c.name for c in self.columns)

    def validate(self, row: dict[str, Any]) -> None:
        unknown = set(row) - set(self.column_names)
        if unknown:
            raise ValueError(f"表 {self.name} 存在未知列: {sorted(unknown)}")
        if self.pk not in row:
            raise ValueError(f"表 {self.name} 缺少主键列 {self.pk!r}")
        for col in self.columns:
            if col.name not in row or row[col.name] is None:
                continue
            value = row[col.name]
            if col.ctype == "int" and not isinstance(value, int):
                raise TypeError(f"表 {self.name}.{col.name} 需要 int，得到 {type(value).__name__}: {value!r}")
            if col.ctype == "float" and not isinstance(value, (int, float)):
                raise TypeError(f"表 {self.name}.{col.name} 需要 number，得到 {type(value).__name__}")
            if col.ctype == "text" and not isinstance(value, str):
                raise TypeError(f"表 {self.name}.{col.name} 需要 str，得到 {type(value).__name__}")


class Table:
    """一张表的已提交存储：主键 -> 行 dict。"""

    def __init__(self, schema: TableSchema) -> None:
        self.schema = schema
        self.rows: dict[Any, dict[str, Any]] = {}

    @property
    def name(self) -> str:
        return self.schema.name

    def seed(self, row: dict[str, Any]) -> None:
        self.schema.validate(row)
        self.rows[row[self.schema.pk]] = deepcopy(row)


# --------------------------------------------------------------------------- #
# Transaction log
# --------------------------------------------------------------------------- #

@dataclass
class TxnLogEvent:
    seq: int
    ts: float
    kind: str
    conn: str
    txn_id: Optional[str]
    message: str
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "ts": self.ts,
            "kind": self.kind,
            "conn": self.conn,
            "txn_id": self.txn_id,
            "message": self.message,
            "data": self.data,
        }


class TxnLog:
    """只增的事务日志：BEGIN / SAVEPOINT / WRITE / ROLLBACK TO / COMMIT / ABORT。

    它与触发队列日志（``trace.Trace``）互补：队列日志解释级联每一步
    为何入队、继续、停止或中止；事务日志解释这些写入在事务层面的
    归属、保存点撤销与最终提交/回滚。
    """

    def __init__(self) -> None:
        self._seq = itertools.count(1)
        self.events: list[TxnLogEvent] = []

    def append(self, kind: str, conn: str, message: str, *, txn_id: Optional[str] = None,
               data: Optional[dict[str, Any]] = None) -> TxnLogEvent:
        event = TxnLogEvent(
            seq=next(self._seq),
            ts=time.time(),
            kind=kind,
            conn=conn,
            txn_id=txn_id,
            message=message,
            data=data or {},
        )
        self.events.append(event)
        return event

    def to_jsonl(self) -> str:
        import json

        return "\n".join(json.dumps(e.to_dict(), ensure_ascii=False, sort_keys=True) for e in self.events) + "\n"


# --------------------------------------------------------------------------- #
# Write records / savepoints / transactions
# --------------------------------------------------------------------------- #

@dataclass
class Origin:
    """一次写入的来源。"""

    kind: str = "user"          # 'user' | 'trigger'
    rule_id: Optional[str] = None
    cause_step: Optional[int] = None   # 触发它的那一步（引擎 Step.seq）
    hop: int = 0                        # 因果跳数：用户直写为 0

    def label(self) -> str:
        if self.kind == "user":
            return "user"
        return f"trigger:{self.rule_id}<-step{self.cause_step}"


@dataclass
class WriteRecord:
    """一条写入的 undo 记录（前像 + 后像 + 来源）。"""

    seq: int                         # 事务内单调序号
    table: str
    pk: Any
    op: str                          # 'insert' | 'update' | 'delete'
    before: Optional[dict[str, Any]]
    after: Optional[dict[str, Any]]
    changed_columns: tuple[str, ...]
    origin: Origin
    trace_seq: Optional[int] = None

    @property
    def position(self) -> str:
        return f"{self.table}[{self.pk}]"

    def summary(self) -> str:
        if self.op == "insert":
            return f"INSERT {self.position} ({','.join(self.changed_columns)})"
        if self.op == "delete":
            return f"DELETE {self.position}"
        changes = ", ".join(
            f"{c}: {self.before.get(c)!r}->{self.after.get(c)!r}" for c in self.changed_columns
        )
        return f"UPDATE {self.position} {changes}"

    def to_dict(self) -> dict[str, Any]:
        return {
            "seq": self.seq,
            "table": self.table,
            "pk": self.pk,
            "op": self.op,
            "before": self.before,
            "after": self.after,
            "changed_columns": list(self.changed_columns),
            "origin": {"kind": self.origin.kind, "rule_id": self.origin.rule_id,
                       "cause_step": self.origin.cause_step, "hop": self.origin.hop},
            "trace_seq": self.trace_seq,
            "summary": self.summary(),
        }


@dataclass
class Savepoint:
    name: str
    undo_len: int       # 创建时 Transaction.records 的长度
    index: int


class Transaction:
    def __init__(self, txn_id: str, conn_name: str, log: TxnLog) -> None:
        self.id = txn_id
        self.conn_name = conn_name
        self.log = log
        # key=(table, pk) -> 该事务可见的最新行；_TOMBSTONE 表示删除
        self.overlay: dict[tuple[str, Any], Any] = {}
        self.records: list[WriteRecord] = []
        self.savepoints: list[Savepoint] = []
        self.status = "active"  # active | committed | rolled_back | aborted
        self._rec_seq = itertools.count(1)

    def next_record_seq(self) -> int:
        return next(self._rec_seq)


# --------------------------------------------------------------------------- #
# Database + Connection
# --------------------------------------------------------------------------- #

class Database:
    """共享的已提交数据库。多个 :class:`Connection` 挂在同一个 Database 上。"""

    def __init__(self, name: str = "db") -> None:
        self.name = name
        self.tables: dict[str, Table] = {}
        self.txn_log = TxnLog()
        self.version = 0
        self._conn_seq = itertools.count(1)

    def create_table(self, name: str, columns: list[Column] | tuple[Column, ...], pk: str = "id") -> Table:
        schema = TableSchema(name=name, columns=tuple(columns), pk=pk)
        table = Table(schema)
        self.tables[name] = table
        return table

    def seed(self, table: str, rows: list[dict[str, Any]]) -> None:
        for row in rows:
            self.tables[table].seed(row)

    def connect(self, name: Optional[str] = None) -> "Connection":
        conn_name = name or f"conn-{next(self._conn_seq)}"
        return Connection(self, conn_name)

    def committed_snapshot(self) -> dict[str, list[dict[str, Any]]]:
        return {t: [deepcopy(r) for r in tbl.rows.values()] for t, tbl in self.tables.items()}


class Connection:
    """一个数据库连接。同一 Database 上的多个连接彼此隔离未提交写入。"""

    def __init__(self, db: Database, name: str) -> None:
        self.db = db
        self.name = name
        self.tx: Optional[Transaction] = None

    # -- 事务控制 ----------------------------------------------------------- #

    def begin(self) -> Transaction:
        if self.tx is not None and self.tx.status == "active":
            raise TransactionError(f"连接 {self.name} 已存在活动事务 {self.tx.id}")
        txn = Transaction(f"txn-{uuid.uuid4().hex[:8]}", self.name, self.db.txn_log)
        self.tx = txn
        self.db.txn_log.append(
            "TXN_BEGIN", self.name,
            f"连接 {self.name} 开启事务 {txn.id}（隔离级别：read-committed 快照 + 私有 overlay）",
            txn_id=txn.id,
            data={"isolation": "private-overlay-read-committed"},
        )
        return txn

    def commit(self) -> None:
        txn = self._require_active_txn()
        # 将 overlay 合并回共享已提交表。
        for (table_name, pk), state in txn.overlay.items():
            tbl = self.db.tables[table_name]
            if state is _TOMBSTONE:
                tbl.rows.pop(pk, None)
            else:
                tbl.rows[pk] = deepcopy(state)
        self.db.version += 1
        cascade = sum(1 for r in txn.records if r.origin.kind == "trigger")
        self.db.txn_log.append(
            "TXN_COMMIT", self.name,
            f"事务 {txn.id} 提交：{len(txn.records)} 条写入落盘（其中触发器连带写入 {cascade} 条），"
            f"数据库版本 -> v{self.db.version}，其他连接此后可见",
            txn_id=txn.id,
            data={"records": [r.to_dict() for r in txn.records], "version": self.db.version,
                  "cascade_writes": cascade},
        )
        txn.status = "committed"
        self.tx = None

    def rollback(self, reason: Optional[str] = None, *, aborted: bool = False) -> None:
        if self.tx is None:
            return
        txn = self.tx
        cascade = sum(1 for r in txn.records if r.origin.kind == "trigger")
        kind = "TXN_ABORTED" if aborted else "TXN_ROLLBACK"
        verb = "中止" if aborted else "回滚"
        self.db.txn_log.append(
            kind, self.name,
            f"事务 {txn.id} {verb}" + (f"，原因：{reason}" if reason else "") +
            f"：丢弃 {len(txn.records)} 条私有写入（含 {cascade} 条追踪到的连带写入/计算中间行），"
            "其他连接自始至终看不到这些行",
            txn_id=txn.id,
            data={"reason": reason, "discarded_records": [r.to_dict() for r in txn.records],
                  "cascade_writes": cascade},
        )
        txn.status = "aborted" if aborted else "rolled_back"
        self.tx = None

    def savepoint(self, name: str) -> Savepoint:
        txn = self._require_active_txn()
        if any(sp.name == name for sp in txn.savepoints):
            raise SavepointError(f"保存点 {name!r} 已存在")
        sp = Savepoint(name=name, undo_len=len(txn.records), index=len(txn.savepoints))
        txn.savepoints.append(sp)
        self.db.txn_log.append(
            "SAVEPOINT_CREATE", self.name,
            f"建立保存点 {name!r}：当前 undo 栈长度 {sp.undo_len}，此后的全部写入（含连带写入）均可整体撤销",
            txn_id=txn.id,
            data={"name": name, "undo_len": sp.undo_len},
        )
        return sp

    def rollback_to_savepoint(self, name: str) -> list[WriteRecord]:
        """回滚到保存点：逆序恢复前像，撤销其后的**所有**写入。

        返回被撤销的 :class:`WriteRecord` 列表（按写入顺序），
        调用方/报告可据此证明连带写入也被一并撤掉。
        """
        txn = self._require_active_txn()
        matches = [sp for sp in txn.savepoints if sp.name == name]
        if not matches:
            raise SavepointError(f"保存点 {name!r} 不存在")
        sp = matches[-1]
        undone = txn.records[sp.undo_len:]
        # 逆序 undo：每条记录的 before 是该写入之前的可见状态。
        for rec in reversed(undone):
            key = (rec.table, rec.pk)
            if rec.before is None:
                # 该行是保存点之后新插入的 -> 直接移除 overlay 键。
                txn.overlay.pop(key, None)
            else:
                txn.overlay[key] = deepcopy(rec.before)
        del txn.records[sp.undo_len:]
        # ROLLBACK TO SAVEPOINT 会销毁该保存点之后建立的保存点，目标保存点保留。
        txn.savepoints = txn.savepoints[: sp.index + 1]
        cascade = sum(1 for r in undone if r.origin.kind == "trigger")
        self.db.txn_log.append(
            "SAVEPOINT_ROLLBACK", self.name,
            f"回滚到保存点 {name!r}：撤销 {len(undone)} 条写入（含 {cascade} 条触发器连带写入）；"
            "连带追踪与直接写入一起恢复到保存点时刻，事务可继续",
            txn_id=txn.id,
            data={"name": name,
                  "undone": [r.to_dict() for r in undone],
                  "cascade_writes": cascade},
        )
        return list(undone)

    # -- 读路径（合并私有 overlay）------------------------------------------ #

    def read_row(self, table: str, pk: Any) -> Optional[dict[str, Any]]:
        tbl = self.db.tables[table]
        key = (table, pk)
        if self.tx is not None and key in self.tx.overlay:
            state = self.tx.overlay[key]
            if state is _TOMBSTONE:
                return None
            return deepcopy(state)
        row = tbl.rows.get(pk)
        return deepcopy(row) if row is not None else None

    def read_table(self, table: str) -> list[dict[str, Any]]:
        tbl = self.db.tables[table]
        result: list[dict[str, Any]] = []
        if self.tx is None:
            return [deepcopy(r) for r in tbl.rows.values()]
        for pk, row in tbl.rows.items():
            key = (table, pk)
            if key in self.tx.overlay:
                state = self.tx.overlay[key]
                if state is _TOMBSTONE:
                    continue
                result.append(deepcopy(state))
            else:
                result.append(deepcopy(row))
        for (t_name, pk), state in self.tx.overlay.items():
            if t_name == table and pk not in tbl.rows and state is not _TOMBSTONE:
                result.append(deepcopy(state))
        # 按主键排序，保证遍历/聚合确定性。
        pk_col = tbl.schema.pk
        result.sort(key=lambda r: str(r.get(pk_col)))
        return result

    def find(self, table: str, **filters: Any) -> list[dict[str, Any]]:
        rows = self.read_table(table)
        if not filters:
            return rows
        return [r for r in rows if all(r.get(k) == v for k, v in filters.items())]

    # -- 写路径（用户 DML 与引擎共用）--------------------------------------- #

    def write(
        self,
        table: str,
        pk: Any,
        *,
        patch: Optional[dict[str, Any]] = None,
        row: Optional[dict[str, Any]] = None,
        op: Optional[str] = None,
        origin: Optional[Origin] = None,
        trace_seq: Optional[int] = None,
    ) -> Optional[WriteRecord]:
        """写入一行并登记 undo 记录。

        * ``row`` 给定时为整行写入（upsert）；否则按 ``patch`` 做部分更新。
        * 值没有实际变化时返回 ``None``（调用方据此记录 ``WRITE_NOOP``，
          不产生新的触发变更，这是级联到达不动点的重要信号）。
        """
        txn = self._require_active_txn()
        tbl = self.db.tables[table]
        origin = origin or Origin(kind="user")
        key = (table, pk)
        before = self.read_row(table, pk)  # 连接可见的当前状态（含本事务此前写入）

        if row is not None:
            new_row = deepcopy(row)
            new_row[tbl.schema.pk] = pk
        else:
            if before is None:
                raise KeyError(f"更新失败：表 {table} 中不存在主键 {pk!r}（请使用 insert）")
            new_row = deepcopy(before)
            for col, value in (patch or {}).items():
                new_row[col] = value

        tbl.schema.validate(new_row)

        if op is None:
            op = "insert" if before is None else "update"
        if op == "delete":
            raise ValueError("请使用 Connection.delete 删除行")

        changed = tuple(c.name for c in tbl.schema.columns
                        if before is None or before.get(c.name) != new_row.get(c.name))
        if before is not None and not changed:
            return None  # 无变化写入：不登记、不触发

        record = WriteRecord(
            seq=txn.next_record_seq(),
            table=table,
            pk=pk,
            op=op,
            before=deepcopy(before) if before is not None else None,
            after=deepcopy(new_row),
            changed_columns=changed,
            origin=origin,
            trace_seq=trace_seq,
        )
        txn.records.append(record)
        txn.overlay[key] = deepcopy(new_row)
        self.db.txn_log.append(
            "WRITE", self.name,
            f"{origin.label()} 写入 {record.summary()}"
            + (f"；关联队列事件 #{trace_seq}" if trace_seq is not None else ""),
            txn_id=txn.id,
            data={"record": record.to_dict()},
        )
        return record

    def insert(self, table: str, row: dict[str, Any], *, origin: Optional[Origin] = None,
               trace_seq: Optional[int] = None) -> WriteRecord:
        pk_col = self.db.tables[table].schema.pk
        pk = row[pk_col]
        record = self.write(table, pk, row=row, op="insert", origin=origin, trace_seq=trace_seq)
        assert record is not None
        return record

    def update(self, table: str, pk: Any, **patch: Any) -> Optional[WriteRecord]:
        return self.write(table, pk, patch=patch, op="update", origin=Origin(kind="user"))

    def delete(self, table: str, pk: Any, *, origin: Optional[Origin] = None,
               trace_seq: Optional[int] = None) -> WriteRecord:
        txn = self._require_active_txn()
        tbl = self.db.tables[table]
        key = (table, pk)
        before = self.read_row(table, pk)
        if before is None:
            raise KeyError(f"删除失败：表 {table} 中不存在主键 {pk!r}")
        record = WriteRecord(
            seq=txn.next_record_seq(), table=table, pk=pk, op="delete",
            before=deepcopy(before), after=None,
            changed_columns=tuple(tbl.schema.column_names),
            origin=origin or Origin(kind="user"), trace_seq=trace_seq,
        )
        txn.records.append(record)
        txn.overlay[key] = _TOMBSTONE
        self.db.txn_log.append(
            "WRITE", self.name, f"{record.origin.label()} 删除 {record.position}",
            txn_id=txn.id, data={"record": record.to_dict()},
        )
        return record

    def _require_active_txn(self) -> Transaction:
        if self.tx is None or self.tx.status != "active":
            raise TransactionError(
                f"连接 {self.name} 没有活动事务：请先调用 begin()（未提交写入只存在于事务私有覆盖层中）"
            )
        return self.tx
