# -*- coding: utf-8 -*-
"""列表 delete_status 字段：仅"删除审批在途"时有值。

口径（与 routers/_schema/agent.py 的字段说明一致）：
- 未申请删除 / 审批已驳回 / 无记录 → 空串；
- 已上架智能体点了删除、删除申请在途 → ``pending``；
- 该字段不影响 ``publish_status``：在途时仍是 ``approved``（还在市场）。

覆盖 GET /agent/（TeamAgentView）与 GET /agent/owned（OwnedAgentView）
两个出口，以及状态机前后两态（空串 / pending / 回空串）。
"""
from __future__ import annotations

import asyncio

import pytest
from fastapi.testclient import TestClient

from agentscope.app import create_app
from agentscope.app._router._agent import (
    agent_router as _framework_agent_router,
)
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager

from bocomadp import (
    agent_operation_log_store,
    agents_extend_store,
    market_review_store,
    market_store,
    team_store,
)
from bocomadp import market_reviewers
from bocomadp.routers.agent import agent_router

HDR_OWNER = {"X-User-ID": "owner-user"}


def _run(coro):
    return asyncio.run(coro)


def _remove_framework_agent_routes(app) -> None:
    fw_paths = {
        r.path
        for r in _framework_agent_router.routes
        if getattr(r, "path", "").startswith("/agent")
    }

    def _is_fw(r) -> bool:
        original = getattr(r, "original_router", None)
        if original is not None:
            return original is _framework_agent_router
        return getattr(r, "path", "") in fw_paths

    app.router.routes[:] = [r for r in app.router.routes if not _is_fw(r)]


@pytest.fixture
def env(tmp_path, monkeypatch):
    """sqlite 存储 + 自建表 + agent_router；返回 (client, storage)。"""
    monkeypatch.setenv(
        "BOCOMADP_MARKET_REVIEWERS_FILE",
        str(tmp_path / "reviewers.json"),
    )
    market_reviewers.load_whitelist()

    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'delete_status.db'}",
        create_tables=True,
    )

    async def _provision():
        async with storage:
            await team_store.ensure_team_tables(storage)
            await market_store.ensure_market_tables(storage)
            await market_review_store.ensure_review_tables(storage)
            await agent_operation_log_store.ensure_operation_log_tables(
                storage,
            )
            await agents_extend_store.ensure_agents_extend_tables(storage)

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
        yield test_client, storage


def _create(client, name: str) -> str:
    resp = client.post("/agent/", json={"name": name}, headers=HDR_OWNER)
    assert resp.status_code == 201, resp.text
    return resp.json()["agent_id"]


def _list_item(client, agent_id: str, path: str = "/agent/") -> dict:
    resp = client.get(path, headers=HDR_OWNER)
    assert resp.status_code == 200, resp.text
    return next(a for a in resp.json()["agents"] if a["id"] == agent_id)


def _put_in_market(storage, agent_id: str) -> None:
    """造"已上架"前置条件（reviewer 审批接口有角色门禁，测试直写市场表）。"""
    _run(market_store.insert_market_entry(storage, agent_id, tag="智能研发"))


def _set_delete_review_status(storage, agent_id: str, status: str) -> None:
    """把删除审批行改成指定状态（模拟审批人受理后的落库结果）。"""
    from sqlalchemy import update

    from bocomadp.market_review_store import AgentMarketReviewRow

    async def _go():
        async with storage._session_factory() as session:
            await session.execute(
                update(AgentMarketReviewRow)
                .where(
                    AgentMarketReviewRow.agent_id == agent_id,
                    AgentMarketReviewRow.review_type == "delete",
                )
                .values(status=status, reason="驳回理由", reviewer="sunw_94"),
            )
            await session.commit()

    _run(_go())


def test_delete_status_empty_when_no_request(env):
    """没申请过删除：两个列表出口都是空串，发布态仍 approved。"""
    client, storage = env
    agent_id = _create(client, "no-delete-agent")
    _put_in_market(storage, agent_id)

    item = _list_item(client, agent_id)
    assert item["publish_status"] == "approved"
    assert item["delete_status"] == ""
    assert _list_item(client, agent_id, "/agent/owned")["delete_status"] == ""


def test_delete_status_pending_after_delete_request(env):
    """已上架点删除：delete_status=pending，publish_status 仍是 approved。"""
    client, storage = env
    agent_id = _create(client, "deleting-agent")
    _put_in_market(storage, agent_id)

    resp = client.delete(f"/agent/{agent_id}", headers=HDR_OWNER)
    assert resp.status_code == 204, resp.text

    item = _list_item(client, agent_id)
    assert item["delete_status"] == "pending"
    assert item["publish_status"] == "approved"
    assert _list_item(client, agent_id, "/agent/owned")["delete_status"] == "pending"


def test_delete_status_empty_after_reject(env):
    """删除申请被驳回：字段回落空串（口径=只有在途才有值）。"""
    client, storage = env
    agent_id = _create(client, "rejected-delete-agent")
    _put_in_market(storage, agent_id)

    assert (
        client.delete(f"/agent/{agent_id}", headers=HDR_OWNER).status_code
        == 204
    )
    _set_delete_review_status(storage, agent_id, "rejected")

    assert _list_item(client, agent_id)["delete_status"] == ""
    assert _list_item(client, agent_id, "/agent/owned")["delete_status"] == ""
