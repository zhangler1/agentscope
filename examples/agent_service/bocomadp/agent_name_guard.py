# -*- coding: utf-8 -*-
"""智能体名称唯一性校验。

名称存在 ``agents.payload.data.name``（JSON 列），没有数据库唯一约束，
因此在写入口统一做应用层查重：库里所有用户的智能体都参与比对。
存量撞名不纠正，只拦新建 / 复制 / 改名这些写入。
"""
from fastapi import HTTPException, status
from sqlalchemy import select

from agentscope.app.storage import StorageBase
from agentscope.app.storage._sql._tables import AgentRow


async def ensure_agent_name_available(
    storage: StorageBase,
    name: str,
    *,
    exclude_agent_id: str | None = None,
) -> None:
    """名字被库里任何其它智能体占用时抛 409。

    直接查 ``AgentRow`` 全表，不限 ``user_id`` / ``source``；改名时用
    ``exclude_agent_id`` 排除自己。非 SQL 存储没有跨用户索引，放行。
    """
    factory = getattr(storage, "_session_factory", None)
    if factory is None:
        return
    target = (name or "").strip()
    async with factory() as session:
        rows = (
            await session.execute(select(AgentRow.id, AgentRow.payload))
        ).all()
    for agent_id, payload in rows:
        if exclude_agent_id and agent_id == exclude_agent_id:
            continue
        data = payload.get("data", {}) if isinstance(payload, dict) else {}
        if str(data.get("name", "") or "").strip() == target:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"Agent name '{target}' already exists.",
            )
