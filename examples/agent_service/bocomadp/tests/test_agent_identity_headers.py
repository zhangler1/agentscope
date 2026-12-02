# -*- coding: utf-8 -*-
"""阶段2 HTTP 链路：身份头落库 + 列表三字段（SQLite 真库 + TestClient）。

覆盖创建→查询→编辑→查询→复制→查询全链路，以及老数据 / 不带头兜底。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from agentscope.app import create_app
from agentscope.app._router._agent import (
    agent_router as framework_agent_router,
)
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager

from bocomadp import (
    agent_template_store,
    agents_extend_store,
    market_review_store,
    market_store,
    role_store,
    team_store,
)
from bocomadp.routers.agent import agent_router

HDR = {"X-User-ID": "tester"}
# 前端 encodeURIComponent 把中文编成纯 ASCII 头值，后端 unquote 还原。
HEADS = {
    "login-name": "jinyul",
    "user-name": "%E5%BC%A0%E4%B8%89",
}
HEADS2 = {
    "login-name": "lisi",
    "user-name": "%E6%9D%8E%E5%9B%9B",
}


def _run(coro):
    return asyncio.run(coro)


def _remove_framework_agent_routes(app) -> None:
    fw_paths = {
        r.path for r in framework_agent_router.routes
        if getattr(r, "path", "").startswith("/agent")
    }

    def _is_fw(r) -> bool:
        original = getattr(r, "original_router", None)
        if original is not None:
            return original is framework_agent_router
        return getattr(r, "path", "") in fw_paths

    app.router.routes[:] = [r for r in app.router.routes if not _is_fw(r)]


@pytest.fixture
def client(tmp_path):
    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'identity.db'}",
        create_tables=True,
    )

    async def _provision() -> None:
        async with storage:
            await agent_template_store.ensure_agent_template_tables(storage)
            await team_store.ensure_team_tables(storage)
            await market_store.ensure_market_tables(storage)
            await market_review_store.ensure_review_tables(storage)
            await agents_extend_store.ensure_agents_extend_tables(storage)
            role_store.bind_storage(storage)
            await role_store.ensure_tables()

    _run(_provision())
    app = create_app(
        storage=storage,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(str(tmp_path / "ws")),
        enable_index_worker=False,
    )
    _remove_framework_agent_routes(app)
    app.include_router(agent_router)
    with TestClient(app) as test_client:
        yield test_client


def _items(client, path: str, agent_id: str) -> dict:
    resp = client.get(path, headers=HDR)
    assert resp.status_code == 200, resp.text
    return next(a for a in resp.json()["agents"] if a["id"] == agent_id)


def test_identity_headers_full_chain(client):
    r = client.post(
        "/agent/", headers={**HDR, **HEADS}, json={"name": "带头创建"},
    )
    assert r.status_code == 201, r.text
    aid = r.json()["agent_id"]
    assert _run(agents_extend_store.get_agent_identity(
        client.app.state.storage, aid,
    )) == {"login_name": "jinyul", "user_name": "张三"}

    item = _items(client, "/agent/", aid)
    assert (item["login_name"], item["user_name"]) == ("jinyul", "张三")
    assert item["update_time"] == item["updated_at"]

    # 编辑**不覆盖创建人**：管理员/他人改一下，创建人仍然是原来那个人。
    r = client.patch(
        f"/agent/{aid}", headers={**HDR, **HEADS2}, json={"description": "改过"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["user_name"] == "张三"
    assert r.json()["login_name"] == "jinyul"
    assert _items(client, "/agent/", aid)["login_name"] == "jinyul"
    assert _items(client, "/agent/", aid)["user_name"] == "张三"

    r = client.post(
        f"/agent/{aid}/copy", headers={**HDR, **HEADS}, json={"name": "副本"},
    )
    assert r.status_code == 201, r.text
    copied = _items(client, "/agent/", r.json()["agent_id"])
    assert (copied["login_name"], copied["user_name"]) == ("jinyul", "张三")


def test_backfill_creator_only_when_empty(client):
    """存量老智能体可以补录创建人，但只能补空、不能覆盖已有值。"""
    r = client.post("/agent/", headers=HDR, json={"name": "老智能体"})
    aid = r.json()["agent_id"]
    item = _items(client, "/agent/", aid)
    assert item["login_name"] == "" and item["user_name"] == ""

    # 管理员/owner 在编辑请求体里**显式**补真实创建人（不是靠请求头）
    r = client.patch(
        f"/agent/{aid}",
        headers={**HDR, **HEADS},
        json={"login_name": "realcreator", "user_name": "真实创建人"},
    )
    assert r.status_code == 200, r.text
    assert (r.json()["login_name"], r.json()["user_name"]) == (
        "realcreator", "真实创建人",
    )

    # 已有创建人再传别的值 → 一律忽略（不覆盖、不报错）
    r = client.patch(
        f"/agent/{aid}",
        headers={**HDR, **HEADS2},
        json={"login_name": "lisi", "user_name": "李四"},
    )
    assert r.status_code == 200, r.text
    item = _items(client, "/agent/", aid)
    assert (item["login_name"], item["user_name"]) == (
        "realcreator", "真实创建人",
    )


def test_legacy_and_no_header_fallback(client):
    r = client.post("/agent/", headers=HDR, json={"name": "不带头"})
    assert r.status_code == 201, r.text
    aid = r.json()["agent_id"]
    _run(agents_extend_store.delete_agent_extend(client.app.state.storage, aid))
    item = _items(client, "/agent/", aid)
    assert item["login_name"] == "" and item["user_name"] == ""
