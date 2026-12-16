# -*- coding: utf-8 -*-
"""Per-agent 跨知识搜索「引用别人的知识空间」存储：MySQL 表。

现有 ``agent_cross_search_configs`` 存"用户自己拥有的知识空间"（主键
user_id+agent_id，user_code 单值）。本模块的引用表按**智能体级共享**设计：
同一智能体可引用多个不同创建者（owner_user_code）的知识空间，所有使用者
（含普通会话、不带 @kn 的用户）都能检索到；运行时由 cross_search 工具按
owner 分组、多次调网关合并结果。

设计约束：引用表与配置表完全解耦，现有 cross-search-config 接口/表/模型
零改动（见 docs/agent-cross-search-ref-design.md）。

空间名称（space_name）：引用登记时后端调网关 queryPageKnSpace.do 按
owner 查其创建的企业知识空间（spaceCategory=2）列表，用 space_code 匹配
响应里的 spaceId 取 spaceName 落库。查不到或网关异常时本模块返回空映射，
由路由层用 space_code 兜底落库，不阻断登记。
"""
from __future__ import annotations

import json
import logging
from datetime import datetime
from typing import Any

import httpx
from pydantic import BaseModel

from bocomadp.config import get_app_config
from bocomadp.config.cross_search_space_config import (
    get_cross_search_space_config,
)

logger = logging.getLogger("bocomadp.agent_cross_search_ref")

# owner 对齐接口上限 64，space_code/space_name 统一收 128；agent_id 与
# agent_cross_search_configs 表对齐收 255。
# 引用是智能体级共享配置：唯一键三列 (255+64+128)*4=1788 字节，
# 低于 MySQL 3072 字节索引上限；不建 agent_id 单列索引（左前缀已覆盖）。
_CREATE_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS agent_cross_search_refs ("
    "id BIGINT AUTO_INCREMENT PRIMARY KEY, "
    "agent_id VARCHAR(255) NOT NULL, "
    "owner_user_code VARCHAR(64) NOT NULL, "
    "space_code VARCHAR(128) NOT NULL, "
    "space_name VARCHAR(128) NOT NULL DEFAULT '', "
    "created_at DATETIME NOT NULL, "
    "UNIQUE KEY uq_ref (agent_id, owner_user_code, space_code)"
    ")"
)

# 空间名称查询网关地址与超时取 config.yaml 的 cross_search_space 节点
# （与其它企业工具一致：一个网关一个配置节点，切换环境只改 yaml）。


class RefSpaceItem(BaseModel):
    """一条「引用别人的知识空间」记录（智能体级共享，不带使用者维度）。"""

    agent_id: str
    owner_user_code: str
    space_code: str
    space_name: str = ""
    created_at: datetime


_engine: Any = None
_initialized_for: Any = None


async def _get_engine() -> Any:
    global _engine
    if _engine is None:
        from sqlalchemy.ext.asyncio import create_async_engine

        _engine = create_async_engine(
            get_app_config().db.url,
            pool_pre_ping=True,
        )
    return _engine


async def _ensure_table() -> None:
    global _initialized_for
    engine = await _get_engine()
    if _initialized_for is engine:
        return
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(text(_CREATE_TABLE_SQL))
    await _migrate_legacy_user_id(engine)
    _initialized_for = engine


async def _migrate_legacy_user_id(engine: Any) -> None:
    """旧表升级：发现 user_id 列就自动去重并切成智能体级三列唯一键。

    仅 MySQL 方言执行（新库走 CREATE TABLE 已是目标结构，检测不到旧列
    就什么都不做）；去重保留 created_at 最新一行（并列取 id 大的），
    再用单条原子 ALTER 完成删索引/删列/建新唯一键。任何失败只告警，
    不阻断建表与读流程；写入端会在下次 PUT 时显式报错便于发现。
    """
    dialect = getattr(engine, "dialect", None)
    if dialect is None or getattr(dialect, "name", "") != "mysql":
        return
    from sqlalchemy import text

    try:
        async with engine.begin() as conn:
            has_col = (
                await conn.execute(
                    text(
                        "SELECT COUNT(*) FROM information_schema.columns "
                        "WHERE table_schema = DATABASE() "
                        "AND table_name = 'agent_cross_search_refs' "
                        "AND column_name = 'user_id'"
                    )
                )
            ).scalar()
        if not has_col:
            return
        # 1) 去重：同 (agent_id, owner_user_code, space_code) 保留最新行
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE r1 FROM agent_cross_search_refs r1 "
                    "JOIN agent_cross_search_refs r2 "
                    "ON r1.agent_id = r2.agent_id "
                    "AND r1.owner_user_code = r2.owner_user_code "
                    "AND r1.space_code = r2.space_code "
                    "AND (r1.created_at < r2.created_at "
                    "OR (r1.created_at = r2.created_at AND r1.id < r2.id))"
                )
            )
        # 2) 单条原子 ALTER：删旧索引 + 删列 + 建三列唯一键
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "ALTER TABLE agent_cross_search_refs "
                    "DROP INDEX uq_ref, DROP INDEX idx_user_agent, "
                    "DROP COLUMN user_id, "
                    "ADD UNIQUE KEY uq_ref "
                    "(agent_id, owner_user_code, space_code)"
                )
            )
        logger.info(
            "agent_cross_search_refs: legacy user_id column migrated"
        )
    except Exception:  # noqa: BLE001 —— 迁移失败不阻断主流程
        logger.warning(
            "agent_cross_search_refs: legacy user_id migration failed",
            exc_info=True,
        )


async def fetch_space_names(owner_user_code: str) -> dict[str, str]:
    """调网关查该 owner 创建的企业知识空间，返回 ``{spaceId: spaceName}``。

    网关没有"按单个 spaceId 查名"的接口，只能按 userCode + spaceCategory=2
    拉全量再自己匹配。任何异常（网络/超时/TRAN_SUCCESS!=1）都吞掉返回
    空映射；路由层拿到空值后用 space_code 兜底，不阻断引用登记。
    """
    req_message = {
        "REQ_HEAD": {"TRAN_PROCESS": "", "TRAN_ID": ""},
        "REQ_BODY": {
            "param": {
                "userCode": owner_user_code,
                "pageNum": 1,
                "pageSize": 1000,
                "offSet": 0,
                "spaceCategory": 2,
            }
        },
    }
    headers = {
        "Accept": "*/*",
        "userCode": owner_user_code,
        "Jumpcloud-Env": "BASE",
    }
    cfg = get_cross_search_space_config()
    if not cfg.api_url:
        raise ValueError(
            "cross_search_space.api_url is required. 请在 config.yaml 中配置。",
        )
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout) as client:
            resp = await client.post(
                cfg.api_url,
                headers=headers,
                files={
                    "REQ_MESSAGE": (
                        None,
                        json.dumps(req_message, ensure_ascii=False),
                    )
                },
            )
            resp.raise_for_status()
        payload = resp.json()
        if payload.get("RSP_HEAD", {}).get("TRAN_SUCCESS") != "1":
            logger.warning(
                "queryPageKnSpace TRAN_SUCCESS != 1 (owner=%s)",
                owner_user_code,
            )
            return {}
        data = payload.get("RSP_BODY", {}).get("result", {}).get("data") or []
        space_names: dict[str, str] = {}
        for item in data:
            info = item.get("spaceInfo") if isinstance(item, dict) else None
            if not isinstance(info, dict) or not info.get("spaceId"):
                continue
            space_names[str(info["spaceId"])] = info.get("spaceName") or ""
        return space_names
    except Exception:  # noqa: BLE001
        logger.warning(
            "queryPageKnSpace failed (owner=%s)", owner_user_code, exc_info=True
        )
        return {}


async def cross_search_ref_upsert(
    agent_id: str,
    owner_user_code: str,
    space_code: str,
    space_name: str = "",
) -> None:
    """新增/更新一条引用。靠 UNIQUE(agent_id,owner_user_code,space_code)
    防重，重复引用同一空间不会报错（刷新 created_at 和 space_name）。"""
    await _ensure_table()
    engine = await _get_engine()
    from sqlalchemy import text

    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO agent_cross_search_refs "
                "(agent_id, owner_user_code, space_code, space_name, "
                "created_at) "
                "VALUES (:agent_id, :owner_user_code, :space_code, "
                ":space_name, :ts) "
                "ON DUPLICATE KEY UPDATE created_at = VALUES(created_at), "
                "space_name = VALUES(space_name)"
            ),
            {
                "agent_id": agent_id,
                "owner_user_code": owner_user_code,
                "space_code": space_code,
                "space_name": space_name,
                "ts": datetime.now(),
            },
        )


async def cross_search_ref_list(
    agent_id: str,
) -> list[RefSpaceItem]:
    """列出该智能体引用的所有空间（智能体级共享，所有使用者可读）。"""
    await _ensure_table()
    engine = await _get_engine()
    from sqlalchemy import text

    async with engine.connect() as conn:
        rows = (
            await conn.execute(
                text(
                    "SELECT agent_id, owner_user_code, space_code, "
                    "space_name, created_at "
                    "FROM agent_cross_search_refs "
                    "WHERE agent_id = :agent_id "
                    "ORDER BY created_at ASC, id ASC"
                ),
                {"agent_id": agent_id},
            )
        ).mappings().all()
    return [
        RefSpaceItem(
            agent_id=r["agent_id"],
            owner_user_code=r["owner_user_code"],
            space_code=r["space_code"],
            space_name=r.get("space_name") or "",
            created_at=r["created_at"],
        )
        for r in rows
    ]


async def cross_search_ref_sync(
    agent_id: str,
    refs: list[tuple[str, str, str]],
) -> None:
    """全量同步该智能体的引用集合到 refs（入参即最终态）。

    refs 每项为 ``(owner_user_code, space_code, space_name)``：

    - 入参里有的 -> upsert（新增或刷新时间/名字）；
    - 库里该智能体存在、但不在入参里的 -> 删除；
    - refs 为空列表 -> 清空该智能体的全部引用。
    与 cross-search-config 的「PUT 整条覆盖」范式一致。
    """
    await _ensure_table()
    engine = await _get_engine()
    from sqlalchemy import text

    # 1) upsert 入参每条
    for owner_user_code, space_code, space_name in refs:
        await cross_search_ref_upsert(
            agent_id, owner_user_code, space_code, space_name
        )

    # 2) 删除库里不在入参中的（全量覆盖的「删」）
    if refs:
        placeholders = ", ".join(
            f"(:o{i}, :s{i})" for i in range(len(refs))
        )
        params: dict[str, Any] = {"agent_id": agent_id}
        for i, (o, s, _n) in enumerate(refs):
            params[f"o{i}"] = o
            params[f"s{i}"] = s
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM agent_cross_search_refs "
                    "WHERE agent_id = :agent_id "
                    f"AND (owner_user_code, space_code) NOT IN ({placeholders})"
                ),
                params,
            )
    else:
        async with engine.begin() as conn:
            await conn.execute(
                text(
                    "DELETE FROM agent_cross_search_refs "
                    "WHERE agent_id = :agent_id"
                ),
                {"agent_id": agent_id},
            )


__all__ = [
    "RefSpaceItem",
    "cross_search_ref_upsert",
    "cross_search_ref_list",
    "cross_search_ref_sync",
    "fetch_space_names",
]
