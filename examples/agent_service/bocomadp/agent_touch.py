# -*- coding: utf-8 -*-
"""智能体配置变更后刷新 ``agents.updated_at``。

``GET /api/agent/`` 列表的更新时间只认 ``agents.updated_at`` 一列；工具、
技能、知识空间、凭证等配置存在各自的表里，改完必须显式刷这一列，列表
才会显示"最后一次配置变更时间"。失败只告警，不阻断业务写入。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

logger = logging.getLogger(__name__)


async def touch_agent(source: Any, agent_id: str) -> None:
    """刷新 *agent_id* 对应 ``agents`` 行的 ``updated_at``。

    *source* 可传框架 ``StorageBase``（取 ``_engine``）或直接传
    SQLAlchemy ``AsyncEngine``。时间用 naive UTC，与框架 ``_utcnow()``
    同口径，避免列表里出现时区不一致的时间。
    """
    if not agent_id:
        return
    try:
        if isinstance(source, AsyncEngine):
            engine = source
        else:
            engine = getattr(source, "_engine", None)
        if engine is None:
            return
        async with engine.begin() as conn:
            await conn.execute(
                text("UPDATE agents SET updated_at = :ts WHERE id = :aid"),
                {
                    "ts": datetime.now(timezone.utc).replace(tzinfo=None),
                    "aid": agent_id,
                },
            )
    except Exception as exc:  # noqa: BLE001 — 刷新失败不影响配置已写入
        logger.warning(
            "touch_agent(%s) failed: %s: %s",
            agent_id, type(exc).__name__, exc,
        )


__all__ = ["touch_agent"]
