# -*- coding: utf-8 -*-
"""智能体报表数据层：总览（存量/区间）+ 按天四指标。

数据源全是框架已有的业务表（``agents`` / ``sessions`` / ``messages``）与
bocomadp 自有的市场名单表（``agent_market``），**不新增任何表**——报表是
对现成运行数据的存量统计。

两条硬口径（前端展示依赖，勿改）：

1. **时间基准**：写入端 ``created_at`` 是 UTC naive（框架
   ``_storage.py:73`` ``datetime.now(timezone.utc).replace(tzinfo=None)``）。
   报表统一按**北京时间自然日**切天：MySQL / OceanBase 用
   ``DATE(col + INTERVAL 8 HOUR)``，SQLite 用 ``date(col, '+8 hours')``。
   入参时间同样先换算成 UTC naive 再参与比较，与分组基准对齐——否则整体
   错位 8 小时且不报错，静默少查/多查。
2. **权限**：reviewer 看全量；普通用户只看自己创建的智能体
   （``agents.user_id`` 过滤）。
"""
from __future__ import annotations

import logging
from datetime import date as date_cls
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import case, distinct, exists, func, literal_column, select

from agentscope.app.storage._sql._tables import (
    AgentRow,
    MessageRow,
    SessionRow,
)

from bocomadp.market_store import AgentMarketRow

logger = logging.getLogger("bocomadp.agent_report_service")

#: 库内 UTC naive → 北京时间的固定偏移（报表切天用）。
BEIJING_OFFSET = timedelta(hours=8)

#: 不传时间范围时的默认跨度：含今天共 30 个自然日。
DEFAULT_RANGE_DAYS = 30


def _engine_of(storage: Any) -> Any:
    """取框架存储的 SQLAlchemy engine；非 SQL 存储没有报表能力。"""
    engine = getattr(storage, "_engine", None)
    if engine is None:
        raise RuntimeError("storage 没有 _engine，报表只支持 SQL 存储。")
    return engine


def _day_expr(column: Any, dialect_name: str) -> Any:
    """按北京时间自然日分组的 SQL 表达式（MySQL / SQLite 各一套语法）。"""
    if dialect_name == "sqlite":
        return func.date(column, "+8 hours")
    return func.date(column + literal_column("INTERVAL 8 HOUR"))


def _bj_iso(value_utc: datetime) -> str:
    """UTC naive → 带 ``+08:00`` 偏移的北京时间字符串（给前端直接展示）。"""
    return (
        value_utc.replace(tzinfo=timezone.utc)
        .astimezone(timezone(BEIJING_OFFSET))
        .isoformat()
    )


def _as_day_key(value: Any) -> str:
    """把分组结果归一成 ``YYYY-MM-DD`` 字符串。

    MySQL 的 ``DATE()`` 返回 ``datetime.date``，SQLite 返回字符串，两边都要
    归一，否则拼日期序列时会类型不匹配。
    """
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date_cls):
        return value.isoformat()
    return str(value)[:10]


def _parse_time(value: str, *, end_of_day: bool = False) -> datetime:
    """入参时间 → UTC naive。

    - 带时区偏移的按偏移换算（``2026-11-26T00:00:00+08:00``）；
    - 不带偏移的按**北京时间**解释（``2026-11-26`` = 北京 11-26 00:00）——
      报表是给人看的自然日口径，裸字符串按 UTC 解释会整整差 8 小时；
    - ``end_of_day=True`` 且只写了日期（没写 ``T`` / 空格）时，取当天
      **最后一刻 23:59:59.999999**——``end=2026-11-23`` 表示包含 11-23 整天。
    """
    text = (value or "").strip()
    if not text:
        raise ValueError("时间不能为空字符串。")
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        raise ValueError("时间必须是 ISO 字符串，如 2026-11-26T00:00:00。")
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone(BEIJING_OFFSET))
    if end_of_day and "T" not in text and " " not in text:
        parsed = parsed.replace(
            hour=23, minute=59, second=59, microsecond=999999,
        )
    return parsed.astimezone(timezone.utc).replace(tzinfo=None)


def to_utc_naive(value: str) -> datetime:
    """起始时间 → UTC naive（只写日期时取当天 00:00）。"""
    return _parse_time(value)


def to_utc_naive_end(value: str) -> datetime:
    """结束时间 → UTC naive（只写日期时取当天 23:59:59.999999，含整天）。"""
    return _parse_time(value, end_of_day=True)


def resolve_range(
    start: str | None,
    end: str | None,
) -> tuple[datetime, datetime]:
    """解析入参时间范围 → ``(start_utc, end_utc)``。

    都不传时默认最近 30 个自然日（含今天，按北京时间算）。
    ``end`` 只写日期时取当天最后一刻，因此 ``start=2026-11-20`` /
    ``end=2026-11-23`` 是 **20/21/22/23 四个整天**（双闭区间）。
    """
    if start and end:
        return to_utc_naive(start), to_utc_naive_end(end)
    now_bj = datetime.now(timezone(BEIJING_OFFSET))
    if end:
        end_utc = to_utc_naive_end(end)
    else:
        end_utc = now_bj.astimezone(timezone.utc).replace(tzinfo=None)
    if start:
        return to_utc_naive(start), end_utc
    start_bj = now_bj.replace(
        hour=0,
        minute=0,
        second=0,
        microsecond=0,
    ) - timedelta(days=DEFAULT_RANGE_DAYS - 1)
    return start_bj.astimezone(timezone.utc).replace(tzinfo=None), end_utc


def day_keys(start_utc: datetime, end_utc: datetime) -> list[str]:
    """范围内每个北京时间自然日（无数据的日子也要出现在结果里）。"""
    first = (start_utc + BEIJING_OFFSET).date()
    last = (end_utc + BEIJING_OFFSET - timedelta(microseconds=1)).date()
    keys: list[str] = []
    cur = first
    while cur <= last:
        keys.append(cur.isoformat())
        cur += timedelta(days=1)
    return keys


def _owned_agent_ids(agents_t: Any, user_id: str) -> Any:
    """普通用户可见的智能体 id 子查询（按创建者过滤）。"""
    return select(agents_t.c.id).where(agents_t.c.user_id == user_id)


def _scope_conditions(
    sessions_t: Any,
    agents_t: Any,
    user_id: str,
    is_reviewer: bool,
    agent_id: str | None,
) -> list[Any]:
    """会话侧的可见性条件。

    - 指定 ``agent_id``：只看这个智能体（不论归属）；
    - reviewer：全量；
    - 普通用户：只看自己创建的智能体。
    """
    if agent_id:
        return [sessions_t.c.agent_id == agent_id]
    if is_reviewer:
        return []
    return [sessions_t.c.agent_id.in_(_owned_agent_ids(agents_t, user_id))]


async def fetch_overview(
    storage: Any,
    user_id: str,
    is_reviewer: bool,
    start_utc: datetime | None = None,
    end_utc: datetime | None = None,
) -> dict[str, Any]:
    """总览：不传时间范围为截至当前的存量；传了则统计该区间内的发生量。

    - 已发布 = 市场名单表 ``agent_market`` 有行（且智能体仍存在）；
    - 活跃智能体 / 活跃用户 = 建了会话且该会话至少有一条消息；
    - 调用次数 = 该范围内创建的会话数（方案口径，与按天的会话数同源）。
    - 传 ``start_utc`` / ``end_utc`` 时各指标改按"区间内创建"统计：
      ``total_agents`` 取 agents.created_at，``published_agents`` 取
      **同一批智能体中当前已在市场的数量**（同样以 agents.created_at 为准），
      其余沿用 sessions.created_at。区间为**双闭区间** ``[start, end]``：
      ``end`` 只写日期时取当天最后一刻（含整天），与按天接口一致。
    - **发布口径**：只有 ``total_agents`` 统计全部智能体（已发布+未发布）；
      ``published_agents`` / ``unpublished_agents`` 是它的拆分，其余指标
      （活跃/调用/按天四项）一律只算市场名单有行的已发布智能体。
      拆分口径下 ``published_agents`` 恒为 ``total_agents`` 的子集，
      ``unpublished_agents = total_agents - published_agents`` **恒 ≥ 0**
      （早前用 market.created_at 统计上架数时，老智能体在区间内上架会
      算出负数，已改为与 total 同源的创建时间口径）。

    存量表天然限制：区间内创建后又被删除的智能体、上架后又被下架的，
    行已不存在，统计不到——这两项只在"截至当前"口径下才等于真实存量。
    """
    engine = _engine_of(storage)
    sessions_t = SessionRow.__table__
    agents_t = AgentRow.__table__
    messages_t = MessageRow.__table__
    market_t = AgentMarketRow.__table__

    owned = None if is_reviewer else _owned_agent_ids(agents_t, user_id)
    # 除 total_agents 外只统计已发布智能体（市场名单有行）。
    published_ids = select(market_t.c.agent_id)

    def _in_range(column: Any) -> list[Any]:
        conds: list[Any] = []
        if start_utc is not None:
            conds.append(column >= start_utc)
        if end_utc is not None:
            conds.append(column <= end_utc)
        return conds

    async with engine.connect() as conn:
        total_stmt = (
            select(func.count())
            .select_from(agents_t)
            .where(*_in_range(agents_t.c.created_at))
        )
        if owned is not None:
            total_stmt = total_stmt.where(agents_t.c.id.in_(owned))
        total_agents = int((await conn.execute(total_stmt)).scalar_one())

        published_stmt = (
            select(func.count())
            .select_from(agents_t)
            .where(
                agents_t.c.id.in_(published_ids),
                *_in_range(agents_t.c.created_at),
            )
        )
        if owned is not None:
            published_stmt = published_stmt.where(agents_t.c.id.in_(owned))
        published_agents = int((await conn.execute(published_stmt)).scalar_one())

        session_stmt = (
            select(func.count())
            .select_from(sessions_t)
            .where(
                sessions_t.c.agent_id.in_(published_ids),
                *_in_range(sessions_t.c.created_at),
            )
        )
        if owned is not None:
            session_stmt = session_stmt.where(sessions_t.c.agent_id.in_(owned))
        call_count = int((await conn.execute(session_stmt)).scalar_one())

        has_message = exists().where(messages_t.c.session_id == sessions_t.c.id)
        active_stmt = (
            select(
                func.count(distinct(sessions_t.c.agent_id)),
                func.count(distinct(sessions_t.c.user_id)),
            )
            .select_from(sessions_t)
            .where(
                has_message,
                sessions_t.c.agent_id.in_(published_ids),
                *_in_range(sessions_t.c.created_at),
            )
        )
        if owned is not None:
            active_stmt = active_stmt.where(sessions_t.c.agent_id.in_(owned))
        active_row = (await conn.execute(active_stmt)).one()

    return {
        "as_of": datetime.now(timezone(BEIJING_OFFSET)).isoformat(),
        "start": _bj_iso(start_utc) if start_utc is not None else None,
        "end": _bj_iso(end_utc) if end_utc is not None else None,
        "total_agents": total_agents,
        "published_agents": published_agents,
        "unpublished_agents": total_agents - published_agents,
        "active_agents": int(active_row[0]),
        "active_users": int(active_row[1]),
        "call_count": call_count,
        "scope": "all" if is_reviewer else "own",
    }


async def fetch_daily(
    storage: Any,
    user_id: str,
    is_reviewer: bool,
    agent_id: str | None,
    start_utc: datetime,
    end_utc: datetime,
) -> dict[str, Any]:
    """按天统计（范围为双闭区间 ``[start_utc, end_utc]``）。

    四个指标各自的取数时间基准不同，按口径定义：

    - ``session_count``：会话**创建**时间落在范围内（``sessions.created_at``）；
    - ``active_users``：当天**有消息**的会话，其使用者去重（``messages.created_at``）；
    - ``user_turns``：当天落库的 user 消息条数（``messages.created_at``）；
    - ``model_calls``：当天落库的助手消息里 ``metadata.context_usage.calls``
      之和（``messages.created_at``）。

    ``agent_id`` 为空时只看得到前两个指标——交互轮数与模型调用次数是单智能体
    维度，未指定智能体时返回 ``None``（前端不要展示这两列）。

    四项指标一律只统计已发布智能体（市场名单有行）；未发布智能体的会话与
    消息即使存在也不计入。
    """
    engine = _engine_of(storage)
    dialect = engine.dialect.name
    sessions_t = SessionRow.__table__
    agents_t = AgentRow.__table__
    messages_t = MessageRow.__table__
    market_t = AgentMarketRow.__table__

    scope = _scope_conditions(
        sessions_t,
        agents_t,
        user_id,
        is_reviewer,
        agent_id,
    )
    scope.append(sessions_t.c.agent_id.in_(select(market_t.c.agent_id)))
    day_sessions = _day_expr(sessions_t.c.created_at, dialect)
    day_messages = _day_expr(messages_t.c.created_at, dialect)

    session_stmt = (
        select(
            day_sessions.label("d"),
            func.count().label("session_count"),
        )
        .select_from(sessions_t)
        .where(
            sessions_t.c.created_at >= start_utc,
            sessions_t.c.created_at <= end_utc,
            *scope,
        )
        .group_by(day_sessions)
    )

    role_user = messages_t.c.payload["role"].as_string() == "user"
    role_assistant = messages_t.c.payload["role"].as_string() == "assistant"
    calls = messages_t.c.payload["metadata"]["context_usage"]["calls"].as_integer()
    message_stmt = (
        select(
            day_messages.label("d"),
            func.count(distinct(sessions_t.c.user_id)).label("active_users"),
            func.sum(case((role_user, 1), else_=0)).label("user_turns"),
            func.sum(
                case((role_assistant, func.coalesce(calls, 0)), else_=0),
            ).label("model_calls"),
        )
        .select_from(
            messages_t.join(sessions_t, messages_t.c.session_id == sessions_t.c.id),
        )
        .where(
            messages_t.c.created_at >= start_utc,
            messages_t.c.created_at <= end_utc,
            *scope,
        )
        .group_by(day_messages)
    )

    async with engine.connect() as conn:
        session_rows = (await conn.execute(session_stmt)).all()
        message_rows = (await conn.execute(message_stmt)).all()

    sessions_by_day: dict[str, int] = {}
    for row in session_rows:
        sessions_by_day[_as_day_key(row[0])] = int(row[1] or 0)
    metrics_by_day: dict[str, tuple[int, int, int]] = {}
    for row in message_rows:
        metrics_by_day[_as_day_key(row[0])] = (
            int(row[1] or 0),
            int(row[2] or 0),
            int(row[3] or 0),
        )

    days: list[dict[str, Any]] = []
    for key in day_keys(start_utc, end_utc):
        active_users, user_turns, model_calls = metrics_by_day.get(
            key,
            (0, 0, 0),
        )
        days.append(
            {
                "date": key,
                "active_users": active_users,
                "session_count": sessions_by_day.get(key, 0),
                "user_turns": user_turns if agent_id else None,
                "model_calls": model_calls if agent_id else None,
            },
        )

    return {
        "agent_id": agent_id,
        "start": _bj_iso(start_utc),
        "end": _bj_iso(end_utc),
        "timezone": "Asia/Shanghai",
        "scope": "all" if is_reviewer else "own",
        "days": days,
    }
