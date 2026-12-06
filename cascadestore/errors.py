"""小型事务级联存储 —— 错误类型。

所有与事务/保存点/级联环相关的错误都集中在这里，
便于触发队列与事务日志用统一的原因码解释“停止 / 继续 / 中止”。
"""

from __future__ import annotations

from typing import Any, Optional


class CascadeStoreError(Exception):
    """本存储的所有错误的基类。"""


class TransactionError(CascadeStoreError):
    """事务状态错误（无活动事务、保存点不存在等）。"""


class SavepointError(TransactionError):
    """保存点相关错误。"""


class CascadeCycleError(CascadeStoreError):
    """级联触发沿着引用关系回到了已经走过的边（引用环）。

    当环策略为 ``abort`` 时由引擎抛出；调用方应当回滚整个事务，
    事务日志会记录 ``TXN_ABORTED`` 以及环的闭合路径。
    """

    def __init__(
        self,
        message: str,
        *,
        loop: Optional[list[dict[str, Any]]] = None,
        repeated_edge: Optional[dict[str, Any]] = None,
        trace: Any = None,
    ) -> None:
        super().__init__(message)
        self.loop = loop or []
        self.repeated_edge = repeated_edge or {}
        self.trace = trace


class CascadeAborted(CascadeStoreError):
    """触发器动作自身失败，导致整个级联与事务中止。"""

    def __init__(self, message: str, *, rule_id: str | None = None, cause: BaseException | None = None) -> None:
        super().__init__(message)
        self.rule_id = rule_id
        self.cause = cause
