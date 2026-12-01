# -*- coding: utf-8 -*-
"""智能体操作日志表（``agent_operation_log``）+ 异步访问层。

只记五类操作（编辑不单独记）：

- ``create``  新增智能体；
- ``delete``  删除智能体（审批通过后真删时才记）；
- ``publish`` 发布申请（删除申请也记此类，用内容区分）；
- ``review``  审批（同意和驳回都算，用内容区分）；
- ``concurrency`` 并发路数配置（设置/取消，内容写成"旧值 → 新值"）。

``agent_name`` 是操作发生时的名称快照——智能体删掉之后日志里仍看得到
名字。``login_name`` / ``user_name`` 来自写接口的请求头，非 SQL 存储或
调用方没传时为空串。

与 ``agents_extend_store.py`` 同一套模式：bocomadp 自建 declarative base，
复用框架 storage 的 ``_engine`` / ``_session_factory``，启动时
``ensure_operation_log_tables`` 幂等建表，``src/`` 框架零改动。
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import DateTime, Integer, String, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

logger = logging.getLogger("bocomadp.agent_operation_log_store")

#: 库内 UTC naive → 北京时间的固定偏移（对外展示用）。
BEIJING_OFFSET = timedelta(hours=8)

#: 新增智能体
OP_CREATE = "create"
#: 删除智能体
OP_DELETE = "delete"
#: 发布申请（含删除申请）
OP_PUBLISH = "publish"
#: 审批（同意/驳回，内容区分）
OP_REVIEW = "review"
#: 并发路数配置（设置/调整/取消，内容含"旧值 → 新值"）
OP_CONCURRENCY = "concurrency"
_VALID_TYPES = (
    OP_CREATE,
    OP_DELETE,
    OP_PUBLISH,
    OP_REVIEW,
    OP_CONCURRENCY,
)


class _OperationLogBase(DeclarativeBase):
    """bocomadp 专用 declarative base：只服务 agent_operation_log 表。"""


class AgentOperationLogRow(_OperationLogBase):
    """一行 = 一次操作（追加写，不更新、不删除）。"""

    __tablename__ = "agent_operation_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    operation_type: Mapped[str] = mapped_column(
        String(16), nullable=False, index=True,
    )
    operation_content: Mapped[str] = mapped_column(
        String(500), nullable=False, default="",
    )
    agent_id: Mapped[str] = mapped_column(
        String(255), nullable=False, default="", index=True,
    )
    agent_name: Mapped[str] = mapped_column(
        String(255), nullable=False, default="",
    )
    login_name: Mapped[str] = mapped_column(
        String(255), nullable=False, default="",
    )
    user_name: Mapped[str] = mapped_column(
        String(255), nullable=False, default="",
    )
    operator_id: Mapped[str] = mapped_column(
        String(255), nullable=False, default="",
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(), nullable=False, index=True,
    )


def _now() -> datetime:
    """DateTime() 无时区列统一用 UTC naive 时间（与其他 store 一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _session_factory(storage: Any) -> Any:
    return getattr(storage, "_session_factory", None)


def _bj_iso(value: datetime) -> str:
    """UTC naive → 带 ``+08:00`` 偏移的北京时间字符串（前端直接展示）。"""
    return (
        value.replace(tzinfo=timezone.utc)
        .astimezone(timezone(BEIJING_OFFSET))
        .isoformat()
    )


def _row_to_entry(row: AgentOperationLogRow) -> dict[str, Any]:
    return {
        "id": row.id,
        "operation_type": row.operation_type,
        "operation_content": row.operation_content,
        "agent_id": row.agent_id,
        "agent_name": row.agent_name,
        "login_name": row.login_name,
        "user_name": row.user_name,
        "operator_id": row.operator_id,
        # 对外一律给北京时间（带 +08:00），前端直接显示，不用自己换算；
        # 库里仍是 UTC naive（与其它 store 一致）。
        "created_at": _bj_iso(row.created_at),
    }


async def ensure_operation_log_tables(storage: Any) -> None:
    """启动时建表（幂等，已存在则跳过）。"""
    engine = getattr(storage, "_engine", None)
    if engine is None:
        logger.warning(
            "storage has no _engine yet; skip agent_operation_log "
            "table provisioning",
        )
        return
    async with engine.begin() as conn:
        await conn.run_sync(_OperationLogBase.metadata.create_all)
    logger.info("ensured table agent_operation_log")


async def append_log(
    storage: Any,
    *,
    operation_type: str,
    operation_content: str = "",
    agent_id: str = "",
    agent_name: str = "",
    login_name: str | None = None,
    user_name: str | None = None,
    operator_id: str = "",
) -> int:
    """追加一条操作日志，返回自增 id；非 SQL 存储返回 0。

    ``login_name`` / ``user_name`` 缺省为 ``None``（前端没传请求头）
    时落空串；审批/删除等无法确定类型时由调用方传 ``operation_type``。
    """
    if operation_type not in _VALID_TYPES:
        raise ValueError(f"invalid operation type: {operation_type}")
    factory = _session_factory(storage)
    if factory is None:
        return 0
    row = AgentOperationLogRow(
        operation_type=operation_type,
        operation_content=operation_content or "",
        agent_id=agent_id or "",
        agent_name=agent_name or "",
        login_name=login_name or "",
        user_name=user_name or "",
        operator_id=operator_id or "",
        created_at=_now(),
    )
    async with factory() as session:
        session.add(row)
        await session.commit()
    return int(row.id)


async def append_log_safe(storage: Any, **kwargs: Any) -> int:
    """容错入口：日志写失败只告警，不阻断被记录的业务操作。"""
    try:
        return await append_log(storage, **kwargs)
    except Exception:  # noqa: BLE001 - 日志失败不能让业务接口 500
        logger.warning(
            "append_operation_log failed: type=%s agent=%s",
            kwargs.get("operation_type"),
            kwargs.get("agent_id"),
            exc_info=True,
        )
        return 0


async def list_logs(
    storage: Any,
    *,
    agent_id: str | None = None,
    operation_type: str | None = None,
    start: datetime | None = None,
    end: datetime | None = None,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """分页查询日志；``agent_id`` / ``operation_type`` / 时间区间可选。

    时间区间按 ``created_at`` 闭区间过滤（``start``/``end`` 都是 naive
    UTC，与写入端一致）。返回 ``{"total": n, "items": [...]}``。
    """
    factory = _session_factory(storage)
    if factory is None:
        return {"total": 0, "items": []}
    if operation_type == "all":
        operation_type = None
    if operation_type is not None and operation_type not in _VALID_TYPES:
        return {"total": 0, "items": []}

    def _conditions():
        conds = []
        if agent_id:
            conds.append(AgentOperationLogRow.agent_id == agent_id)
        if operation_type:
            conds.append(AgentOperationLogRow.operation_type == operation_type)
        if start is not None:
            conds.append(AgentOperationLogRow.created_at >= start)
        if end is not None:
            conds.append(AgentOperationLogRow.created_at <= end)
        return conds

    async with factory() as session:
        total = await session.scalar(
            select(func.count(AgentOperationLogRow.id)).where(*_conditions()),
        )
        rows = (
            await session.execute(
                select(AgentOperationLogRow)
                .where(*_conditions())
                .order_by(
                    AgentOperationLogRow.created_at.desc(),
                    # created_at 是 MySQL datetime（秒精度），同一秒的多条日志
                    # 排序不唯一——offset 翻页会拿到重复行。补 id 兜底排序，
                    # 保证分页结果稳定且不漏行。
                    AgentOperationLogRow.id.desc(),
                )
                .offset(offset)
                .limit(limit),
            )
        ).scalars().all()
    return {
        "total": int(total or 0),
        "items": [_row_to_entry(r) for r in rows],
    }


__all__ = [
    "OP_CONCURRENCY",
    "OP_CREATE",
    "OP_DELETE",
    "OP_PUBLISH",
    "OP_REVIEW",
    "AgentOperationLogRow",
    "append_log",
    "append_log_safe",
    "ensure_operation_log_tables",
    "list_logs",
]
