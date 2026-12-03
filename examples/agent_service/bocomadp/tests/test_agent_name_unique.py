# -*- coding: utf-8 -*-
"""智能体名称唯一性：创建/复制/改名三个写入口的 409 校验。"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from agentscope.app import create_app
from agentscope.app._router._agent import agent_router as framework_router
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager
from bocomadp import market_review_store, market_store, team_store
from bocomadp.routers.agent import agent_router

HDR = {"X-User-ID": "u1"}
HDR2 = {"X-User-ID": "u2"}


@pytest.fixture
def client(tmp_path):
    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'name_unique.db'}",
        create_tables=True,
    )

    async def _provision():
        async with storage:
            await team_store.ensure_team_tables(storage)
            await market_store.ensure_market_tables(storage)
            await market_review_store.ensure_review_tables(storage)

    asyncio.run(_provision())
    app = create_app(
        storage=storage,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(str(tmp_path / "ws")),
        enable_index_worker=False,
    )
    fw = {r.path for r in framework_router.routes if r.path.startswith("/agent")}
    app.router.routes[:] = [
        r
        for r in app.router.routes
        if getattr(r, "path", "") not in fw
        and getattr(r, "original_router", None) is not framework_router
    ]
    app.include_router(agent_router)
    with TestClient(app) as c:
        yield c


def _post(c, name, headers=HDR, **extra):
    return c.post("/agent/", json={"name": name, **extra}, headers=headers)


def test_create_duplicate_name_returns_409(client):
    assert _post(client, "财务助手").status_code == 201
    r = _post(client, "财务助手")
    assert r.status_code == 409
    assert "already exists" in r.json()["detail"]


def test_same_name_different_users_rejected(client):
    assert _post(client, "同名助手").status_code == 201
    assert _post(client, "同名助手", headers=HDR2).status_code == 409


def test_copy_duplicate_name_returns_409(client):
    src = _post(client, "源").json()["agent_id"]
    assert _post(client, "占用", headers=HDR2).status_code == 201
    r = client.post(f"/agent/{src}/copy", json={"name": "占用"}, headers=HDR)
    assert r.status_code == 409


def test_patch_rename_duplicate_returns_409(client):
    a = _post(client, "A").json()["agent_id"]
    assert _post(client, "B", headers=HDR2).status_code == 201
    r = client.patch(f"/agent/{a}", json={"name": "B"}, headers=HDR)
    assert r.status_code == 409


def test_patch_keeping_own_name_succeeds(client):
    a = _post(client, "不变").json()["agent_id"]
    r = client.patch(f"/agent/{a}", json={"name": "不变"}, headers=HDR)
    assert r.status_code == 200


def test_name_reusable_after_delete(client):
    a = _post(client, "用完再建").json()["agent_id"]
    assert client.delete(f"/agent/{a}", headers=HDR).status_code in (200, 204)
    assert _post(client, "用完再建").status_code == 201
