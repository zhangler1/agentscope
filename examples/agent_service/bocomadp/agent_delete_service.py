# -*- coding: utf-8 -*-
"""智能体真删的级联清理：删除接口与删除审批通过共用同一套流程。

只负责"已经确定要真删"之后的收尾，不含权限校验和审批状态判定：

1. ``SessionService.delete_agent`` 删本体 + 级联会话/消息/沙箱状态；
2. 删市场名单行（``agent_market``）；
3. 删两类审批行（publish / delete），不留幽灵待办；
4. 删扩展表行（``agents_extend``）；
5. 清并发配置（配置表 + 运行时热层 + 审批状态便签）。

第 4~5 步失败只告警，不影响真删结果。
"""
from __future__ import annotations

import logging
from typing import Any

from bocomadp import chat_concurrency_config
from bocomadp.agents_extend_store import delete_agent_extend

logger = logging.getLogger("bocomadp.agent_delete_service")


async def purge_agent_completely(
    storage: Any,
    session_service: Any,
    agent_id: str,
    owner_id: str,
) -> bool:
    """真删一个智能体并清理全部旁路痕迹；智能体不存在返回 False。

    ``owner_id`` 用智能体的真实拥有者（``agents.user_id``），不是操作人：
    审批人同意删除时操作人是 reviewer，框架删会话必须按 owner 找。
    """
    deleted = await session_service.delete_agent(owner_id, agent_id)
    if not deleted:
        return False

    from bocomadp.market_review_store import (
        REVIEW_TYPE_DELETE,
        REVIEW_TYPE_PUBLISH,
        delete_review_record,
    )
    from bocomadp.market_store import delete_market_entry

    if await delete_market_entry(storage, agent_id):
        logger.info("purged market entry for %s", agent_id)
    for review_type in (REVIEW_TYPE_PUBLISH, REVIEW_TYPE_DELETE):
        if await delete_review_record(storage, agent_id, review_type):
            logger.info(
                "purged %s review for %s", review_type, agent_id,
            )
    try:
        await delete_agent_extend(storage, agent_id)
    except Exception:  # noqa: BLE001 - 扩展表清理失败不影响真删结果
        logger.warning(
            "purge_agent: failed to drop agents_extend row for %s",
            agent_id,
            exc_info=True,
        )
    try:
        await chat_concurrency_config.clear_agent_config(agent_id)
    except Exception:  # noqa: BLE001 - 清并发配置失败不阻断真删
        logger.warning(
            "purge_agent: failed to clear chat concurrency config for %s",
            agent_id,
            exc_info=True,
        )
    return True


__all__ = ["purge_agent_completely"]
