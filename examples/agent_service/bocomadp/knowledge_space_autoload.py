# -*- coding: utf-8 -*-
"""知识库配置 → 检索工具自动放行。

智能体在管理台配置了知识库（自己拥有的空间 / 引用登记的空间）即视为
需要检索能力：自动把检索工具（"混合搜索"）加入该智能体的可用工具集，
免去用户"配了知识库还要再去工具页勾一次"的漏配。

判定只认**智能体级**配置；``config.yaml`` 的全局默认空间不触发自动放行，
否则所有智能体都会被挂上检索工具。

自动放行的结果与 per-agent 白名单、请求级 ``usableTools`` **取并集**
（见 ``examples/agent_service/main.py``），三者互不覆盖。

任何查询异常一律按"未配置"处理并记日志，不影响智能体创建。
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)
#: 事件通道日志（与 events.log 同通道）；原 ``bocomadp.*`` logger 保留双写。
_events_logger = logging.getLogger("as")


def _config_has_retrieval_entry(config: Any) -> bool:
    """自配配置里是否至少有一个**真正会触发检索**的入口。

    只有场景空间码（``space_code_list``）会真正发起网关检索：检索分组要求
    空间码非空，没有空间码就不会发出任何请求。

    ``user_code`` 只是报文里的身份字段（网关必填），单独填不会发起检索；
    团队/个人空间栏目运行时已停用，不构成有效入口；自定义标签依附于
    空间码，单独存在同样不会发起检索。
    """
    return bool(getattr(config, "space_code_list", None))


async def _has_knowledge_space(agent_id: str) -> bool:
    """该智能体是否配置了知识库（自配空间或引用登记的空间）。

    自配配置按 ``agent_id`` 读（智能体级共享），与调用人是谁无关。

    Args:
        agent_id: 智能体 id。

    Returns:
        `bool`: 自配配置里有检索入口、或引用表有行 → True。
    """
    try:
        from .agent_cross_search_config import cross_search_config_get_by_agent
        from .agent_cross_search_ref import cross_search_ref_list

        config = await cross_search_config_get_by_agent(agent_id)
        if config is not None and _config_has_retrieval_entry(config):
            return True
        refs = await cross_search_ref_list(agent_id)
        return bool(refs)
    except Exception as exc:  # noqa: BLE001 —— 查询失败按"未配置"处理
        logger.warning(
            "knowledge space autodetect failed (agent=%s): %s",
            agent_id,
            exc,
            exc_info=True,
        )
        _events_logger.warning(
            "knowledge space autodetect failed (agent=%s): %s",
            agent_id,
            exc,
        )
        return False


async def knowledge_space_auto_tools(agent_id: str) -> set[str]:
    """返回该智能体因"配置了知识库"而自动放行的工具名（运行时形态）。

    工具名从工具对象上读，不写死中文——运行时名随
    ``BOCOMADP_TOOL_ASCII_NAMES`` 开关在"混合搜索"与 ``cross_search``
    之间切换。

    Returns:
        `set[str]`: 需要自动放行的工具名集合；未配置知识库或读取失败
        → 空集合（不放行，也不抛异常）。
    """
    if not await _has_knowledge_space(agent_id):
        # 未放行也打一条：排查「配了知识库但工具没出现」时能确认判定结果。
        _events_logger.info(
            "CROSS_SEARCH_AUTODETECT agent=%s tool='' enabled=no",
            agent_id,
        )
        return set()

    try:
        from .tools.cross_search import cross_search_tool

        name = getattr(cross_search_tool, "name", "") or ""
    except Exception as exc:  # noqa: BLE001 —— 工具模块不可用时降级
        logger.warning(
            "knowledge space autodetect: read tool name failed: %s",
            exc,
        )
        name = ""

    if not name:
        # 兜底：与检索工具同源的运行时名（跟随 BOCOMADP_TOOL_ASCII_NAMES），
        # 不写死中文，保证与工具列表里的 name 一致才能命中放行判定。
        try:
            from .tools._naming import tool_name

            name = tool_name("混合搜索", "cross_search")
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "knowledge space autodetect: fallback tool name failed: %s",
                exc,
            )
            return set()

    if not name:
        return set()

    logger.info(
        "knowledge space autodetect: auto-enable search tool %r (agent=%s)",
        name,
        agent_id,
    )
    _events_logger.info(
        "CROSS_SEARCH_AUTODETECT agent=%s tool=%s enabled=yes",
        agent_id,
        name,
    )
    return {name}


__all__ = ["knowledge_space_auto_tools"]
