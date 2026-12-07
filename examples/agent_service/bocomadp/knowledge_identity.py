# -*- coding: utf-8 -*-
"""知识库身份：深度研究「共用预配置智能体」下，知识空间登记按谁读。

背景：智能体由管理员配置、所有人共用同一个 ``agent_id`` 时，知识空间的
"登记"（自配配置 ``agent_cross_search_configs`` + 引用登记
``agent_cross_search_refs``）是按**智能体归属人**存的，运行时却按**当前
对话人**读 → 共用智能体的普通用户读不到管理员配的知识库，普通对话里
检索范围为空。

本模块给出本轮对话的"知识库身份"：

- ``owner_id``：智能体的真实归属人（专家团 worker 除外）——检索参数的来源；
- ``registry_user_id``：读"登记"（决定本轮能检索哪些空间）的用户 id；
- ``params_user_id``：读"检索参数"（search_type / top_n 等）的用户 id。

规则（方案 §三.1）：

======================  ===================  ==================
场景                    registry_user_id    params_user_id
======================  ===================  ==================
管理员（reviewer）      归属人              归属人
普通用户 + 带 ``@kn``   归属人              归属人
普通用户 + 不带 ``@kn`` 调用人自己          归属人
======================  ===================  ==================

一句话：**管理员永远按归属人；普通用户只在带 ``@kn`` 时按归属人读登记**
（``@kn`` 是管理员显式授权给使用者的检索范围）；不带 ``@kn`` 时普通用户
仍按自己的登记读（存量行为，读不到归属人的知识库），但检索参数统一取
归属人的智能体级配置，避免"能搜但结果不一样"。
"""
from __future__ import annotations

import contextvars
import logging
from dataclasses import dataclass
from typing import Any, Optional

logger = logging.getLogger("bocomadp.knowledge_identity")


@dataclass(frozen=True)
class KnowledgeIdentity:
    """本轮对话的知识库身份。"""

    #: 当前调用人（登录用户）
    caller_id: str
    #: 智能体真实归属人（解析不到时退回调用人）
    owner_id: str
    #: 读"登记"（自配空间 + 引用登记）的用户 id
    registry_user_id: str
    #: 读"检索参数"的用户 id
    params_user_id: str
    #: 本次请求是否带了 ``@kn`` 知识空间引用
    has_request_refs: bool
    #: 调用人是否是管理员（reviewer）
    is_reviewer: bool


#: 框架 storage（用于按 agent_id 反查归属人），由 main.py lifespan 绑定。
_storage: Any = None

#: 本轮对话的知识库身份（每轮建 agent 时写入，随 run 的上下文传递）。
_current_identity: contextvars.ContextVar[Optional[KnowledgeIdentity]] = (
    contextvars.ContextVar("bocomadp_knowledge_identity", default=None)
)


def bind_storage(storage: Any) -> None:
    """绑定框架 storage（启动期调用一次）。"""
    global _storage
    _storage = storage


def get_storage() -> Any:
    """返回已绑定的框架 storage（未绑定时为 None）。"""
    return _storage


def set_current_identity(identity: Optional[KnowledgeIdentity]) -> None:
    """写入本轮对话的知识库身份。"""
    _current_identity.set(identity)


def get_current_identity() -> Optional[KnowledgeIdentity]:
    """读取本轮对话的知识库身份（未写入时为 None）。"""
    return _current_identity.get()


def _request_has_refs() -> bool:
    """本次请求是否带了 ``@kn`` 知识空间引用（读 ContextVar，失败按无引用）。"""
    try:
        from .middleware.deep_research_context import get_requested_refs

        return bool(get_requested_refs())
    except Exception:  # noqa: BLE001 —— 中间件不可用时按"无引用"处理
        return False


async def _is_reviewer(user_id: str) -> bool:
    """调用人是否管理员（查询失败按"不是管理员"处理，不阻断对话）。"""
    if not user_id:
        return False
    try:
        from . import role_store

        return await role_store.has_role(user_id, role_store.REVIEWER_ROLE)
    except Exception:  # noqa: BLE001 —— 角色表不可用时降级
        logger.warning(
            "knowledge identity: reviewer check failed for %s",
            user_id,
            exc_info=True,
        )
        return False


async def resolve_knowledge_identity(
    caller_id: str,
    agent_id: str,
    has_request_refs: Optional[bool] = None,
) -> KnowledgeIdentity:
    """解析本轮对话的知识库身份。

    Args:
        caller_id: 当前调用人（登录用户）。
        agent_id: 本轮对话的智能体 id。
        has_request_refs: 本次请求是否带 ``@kn``；为 None 时自动从
            请求上下文读取。

    Returns:
        `KnowledgeIdentity`: 归属人 / 登记读取人 / 参数读取人。
    """
    from .reviewer_access import resolve_agent_owner_id

    owner_id = await resolve_agent_owner_id(_storage, agent_id)
    if not owner_id:
        # 智能体不存在、专家团 worker 或无 SQL 存储 → 退回调用人，
        # 行为与改造前一致（读不到别人的登记）。
        owner_id = caller_id

    if has_request_refs is None:
        has_request_refs = _request_has_refs()

    is_reviewer = await _is_reviewer(caller_id)
    registry_user_id = (
        owner_id if (is_reviewer or has_request_refs) else caller_id
    )

    identity = KnowledgeIdentity(
        caller_id=caller_id,
        owner_id=owner_id,
        registry_user_id=registry_user_id,
        params_user_id=owner_id,
        has_request_refs=has_request_refs,
        is_reviewer=is_reviewer,
    )
    logger.info(
        "knowledge identity resolved (agent=%s, caller=%s, owner=%s, "
        "registry=%s, params=%s, refs=%s, reviewer=%s)",
        agent_id,
        caller_id,
        identity.owner_id,
        identity.registry_user_id,
        identity.params_user_id,
        identity.has_request_refs,
        identity.is_reviewer,
    )
    return identity


__all__ = [
    "KnowledgeIdentity",
    "bind_storage",
    "get_current_identity",
    "get_storage",
    "resolve_knowledge_identity",
    "set_current_identity",
]
