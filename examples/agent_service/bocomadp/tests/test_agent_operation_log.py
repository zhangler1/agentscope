# -*- coding: utf-8 -*-
"""阶段5 操作日志：四类操作埋点 + GET /agent/operation-logs 查询链路。

走真实 HTTP + SQLite 临时库；审批权限用 monkeypatch 替身（权限本身由
阶段3 测试覆盖），本文件只验证"操作发生时是否多落一条日志"。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert

from agentscope.app import create_app
from agentscope.app._router._agent import (
    agent_router as _framework_agent_router,
)
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.workspace_manager import LocalWorkspaceManager

from bocomadp import (
    agent_operation_log_store as log_store,
    agents_extend_store,
    chat_concurrency_config,
    market_review_store,
    market_store,
    role_store,
    team_store,
)
from bocomadp.routers.agent import agent_router
from bocomadp.routers.agent_chat_concurrency import agent_chat_concurrency_router
from bocomadp.routers.market import market_router

HDR = {"X-User-ID": "tester"}
REVIEWER = {"X-User-ID": "sunw_94"}
HEADS = {"login-name": "jinyul", "user-name": "%E5%BC%A0%E4%B8%89"}
_PUB = {
    "department": "网络金融部",
    "system_name": "智能体平台",
    "tag": "智能研发",
    "description": "操作日志联调说明",
    "user_name": "张三",
}


def _run(coro):
    return asyncio.run(coro)


def _remove_framework_agent_routes(app) -> None:
    fw_paths = {
        r.path for r in _framework_agent_router.routes
        if getattr(r, "path", "").startswith("/agent")
    }

    def _is_fw(r) -> bool:
        original = getattr(r, "original_router", None)
        if original is not None:
            return original is _framework_agent_router
        return getattr(r, "path", "") in fw_paths

    app.router.routes[:] = [r for r in app.router.routes if not _is_fw(r)]


@pytest.fixture
def client(tmp_path, monkeypatch):
    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'oplog.db'}",
        create_tables=True,
    )

    async def _provision() -> None:
        async with storage:
            await team_store.ensure_team_tables(storage)
            await market_store.ensure_market_tables(storage)
            await market_review_store.ensure_review_tables(storage)
            await agents_extend_store.ensure_agents_extend_tables(storage)
            await log_store.ensure_operation_log_tables(storage)

    _run(_provision())

    async def _has_role(user_id: str, role: str) -> bool:
        return user_id == REVIEWER["X-User-ID"]

    async def _is_reviewer(user_id: str) -> bool:
        return user_id == REVIEWER["X-User-ID"]

    monkeypatch.setattr(role_store, "has_role", _has_role)
    monkeypatch.setattr("bocomadp.routers.market.is_reviewer", _is_reviewer)

    # 并发上限的 PG/热层全部替换成内存桩（本文件只验证日志落库）
    conc: dict[str, int] = {}

    async def _cc_upsert(agent_id: str, max_running: int, agent_name="") -> None:
        conc[agent_id] = max_running

    async def _cc_names(ids: list[str]) -> dict[str, str]:
        return {i: "并发日志-智能体" for i in ids}

    async def _cc_set_runtime(agent_id: str, max_running: int) -> bool:
        return True

    async def _cc_get_effective(agent_id: str):
        if agent_id in conc:
            return conc[agent_id], "pg"
        return None, "default"

    async def _cc_clear(agent_id: str) -> None:
        conc.pop(agent_id, None)

    async def _cc_approved(agent_id: str) -> bool:
        return True

    for name, fn in [
        ("pg_upsert", _cc_upsert),
        ("pg_agent_names", _cc_names),
        ("set_runtime", _cc_set_runtime),
        ("get_effective", _cc_get_effective),
        ("clear_agent_config", _cc_clear),
        ("is_agent_approved", _cc_approved),
    ]:
        monkeypatch.setattr(chat_concurrency_config, name, fn)


    app = create_app(
        storage=storage,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(str(tmp_path / "ws")),
        enable_index_worker=False,
    )
    _remove_framework_agent_routes(app)
    app.include_router(agent_router)
    app.include_router(market_router)
    app.include_router(agent_chat_concurrency_router)
    with TestClient(app) as c:
        yield c


def _create(client, name: str) -> str:
    r = client.post(
        "/agent/", json={"name": name}, headers={**HDR, **HEADS},
    )
    assert r.status_code == 201, r.text
    return r.json()["agent_id"]


def _logs(client, **params) -> dict:
    r = client.get("/agent/operation-logs", headers=HDR, params=params)
    assert r.status_code == 200, r.text
    return r.json()


def test_create_writes_log_with_identity(client):
    aid = _create(client, "日志-新增")
    items = _logs(client, agent_id=aid)["items"]
    assert len(items) == 1
    row = items[0]
    assert row["operation_type"] == "create"
    assert row["operation_content"] == "新增智能体"
    assert row["agent_name"] == "日志-新增"
    assert (row["login_name"], row["user_name"]) == ("jinyul", "张三")
    assert row["operator_id"] == "tester"


def test_direct_delete_keeps_name_snapshot(client):
    aid = _create(client, "日志-快照")
    r = client.delete(f"/agent/{aid}", headers={**HDR, **HEADS})
    assert r.status_code == 204, r.text
    rows = _logs(client, agent_id=aid)["items"]
    delete_rows = [x for x in rows if x["operation_type"] == "delete"]
    assert len(delete_rows) == 1
    assert delete_rows[0]["operation_content"] == "直接删除智能体"
    assert delete_rows[0]["agent_name"] == "日志-快照"


def test_publish_and_reject_logs(client):
    aid = _create(client, "日志-发布驳回")
    r = client.post(
        f"/agent/market/{aid}/publish", json=_PUB, headers={**HDR, **HEADS},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/agent/market/reviews/{aid}/reject?review_type=publish",
        json={"reason": "说明不完整"}, headers={**REVIEWER, **HEADS},
    )
    assert r.status_code == 200, r.text
    rows = _logs(client, agent_id=aid)["items"]
    publish = [x for x in rows if x["operation_type"] == "publish"]
    review = [x for x in rows if x["operation_type"] == "review"]
    assert len(publish) == 1
    assert publish[0]["operation_content"] == "提交发布申请"
    assert len(review) == 1
    assert "驳回publish申请" in review[0]["operation_content"]
    assert (review[0]["login_name"], review[0]["user_name"]) == ("jinyul", "张三")


def test_delete_request_and_approve_logs(client):
    aid = _create(client, "日志-上架删除")
    r = client.post(
        f"/agent/market/{aid}/publish", json=_PUB, headers={**HDR, **HEADS},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/agent/market/reviews/{aid}/approve?review_type=publish",
        headers={**REVIEWER, **HEADS},
    )
    assert r.status_code == 200, r.text
    r = client.delete(f"/agent/{aid}", headers={**HDR, **HEADS})
    assert r.status_code == 204, r.text
    r = client.post(
        f"/agent/market/reviews/{aid}/approve?review_type=delete",
        headers={**REVIEWER, **HEADS},
    )
    assert r.status_code == 200, r.text
    rows = _logs(client, agent_id=aid)["items"]
    types = [x["operation_type"] for x in rows]
    contents = [x["operation_content"] for x in rows]
    assert (types.count("create"), types.count("publish")) == (1, 1)
    assert (types.count("review"), types.count("delete")) == (2, 2)
    assert "提交删除申请" in contents
    assert "审批通过后真删智能体" in contents
    assert all(x["agent_name"] == "日志-上架删除" for x in rows)


def test_query_filters_and_pagination(client):
    for name in ("A", "B", "C"):
        _create(client, name)
    assert _logs(client)["total"] == 3
    page = _logs(client, limit=2, offset=2)
    assert (page["total"], len(page["items"])) == (3, 1)
    assert _logs(client, operation_type="create")["total"] == 3
    assert _logs(client, operation_type="delete")["total"] == 0
    assert _logs(client, operation_type="all")["total"] == 3
    future = "2999-01-01T00:00:00"
    assert _logs(client, start=future)["total"] == 0
    assert _logs(client, end=future)["total"] == 3
    r = client.get(
        "/agent/operation-logs", headers=HDR, params={"start": "不是时间"},
    )
    assert r.status_code == 422, r.text


def test_invalid_operation_type_returns_422(client):
    r = client.get(
        "/agent/operation-logs", headers=HDR, params={"operation_type": "xxx"},
    )
    assert r.status_code == 422, r.text


def test_offset_time_is_converted_to_utc(client):
    """带时区偏移的入参按 UTC 换算后比较（写入端是 UTC naive）。

    接口对外返回的 created_at 是北京时间（带 +08:00），这里先换回 UTC
    瞬时值，再把"该瞬时值 +1h"伪装成 +08:00 的字面时刻传进去：
    按字面比会漏掉这一行（字面 > 行时间），按偏移换算后比则早于该行、
    应命中。
    """
    aid = _create(client, "时区换算")
    row = _logs(client, agent_id=aid)["items"][0]
    created_utc = datetime.fromisoformat(row["created_at"]).astimezone(
        timezone.utc,
    )
    start = (created_utc + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%S")
    r = client.get(
        "/agent/operation-logs", headers=HDR, params={"start": f"{start}+08:00"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 1


def test_created_at_is_returned_in_beijing_time(client):
    """对外返回的 created_at 是北京时间（带 +08:00），前端直接显示即可。"""
    _create(client, "北京时间")
    row = _logs(client)["items"][0]
    assert row["created_at"].endswith("+08:00")
    # 能被前端直接解析，且比 UTC 字面值大 8 小时
    parsed = datetime.fromisoformat(row["created_at"])
    assert parsed.utcoffset() == timedelta(hours=8)


def test_bare_timestamp_is_interpreted_as_beijing_time(client):
    """不带时区偏移的入参按北京时间解释（与报表同一口径）。

    造两条日志，库里存的都是 UTC naive：

    - A：UTC 01-01 00:00 = **北京 01-01 08:00** → 属于北京 1 月 1 日
    - B：UTC 01-01 20:00 = **北京 01-02 04:00** → 属于北京 1 月 2 日

    查"北京 1 月 1 日"只能命中 A，查"北京 1 月 2 日"只能命中 B。
    若按字面 UTC 解释，查 01-01 会把 B 也算进去、查 01-02 会一条都没有。
    """

    async def _seed() -> None:
        async with client.app.state.storage._engine.begin() as conn:
            for tag, when in (
                ("北京0101", datetime(2026, 1, 1, 0, 0, 0)),
                ("北京0102", datetime(2026, 1, 1, 20, 0, 0)),
            ):
                await conn.execute(
                    insert(log_store.AgentOperationLogRow.__table__).values(
                        operation_type="create",
                        operation_content=tag,
                        agent_id=f"bj-{tag}",
                        agent_name=tag,
                        login_name="",
                        user_name="",
                        operator_id="u1",
                        created_at=when,
                    ),
                )

    _run(_seed())

    r = client.get(
        "/agent/operation-logs",
        headers=HDR,
        params={"start": "2026-01-01", "end": "2026-01-01T23:59:59"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["operation_content"] == "北京0101"

    r = client.get(
        "/agent/operation-logs",
        headers=HDR,
        params={"start": "2026-01-02", "end": "2026-01-02"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["total"] == 1
    assert r.json()["items"][0]["operation_content"] == "北京0102"


def test_no_identity_headers_leave_blank_names(client):
    r = client.post("/agent/", json={"name": "匿名创建"}, headers=HDR)
    assert r.status_code == 201, r.text
    row = _logs(client, agent_id=r.json()["agent_id"])["items"][0]
    assert row["login_name"] == "" and row["user_name"] == ""


def test_repeated_publish_writes_only_one_log(client):
    aid = _create(client, "日志-连点发布")
    for _ in range(3):
        r = client.post(
            f"/agent/market/{aid}/publish", json=_PUB, headers={**HDR, **HEADS},
        )
        assert r.status_code == 200, r.text
    publish = [
        x for x in _logs(client, agent_id=aid)["items"]
        if x["operation_type"] == "publish"
    ]
    assert len(publish) == 1


def test_concurrency_put_delete_logs_are_queryable(client):
    """并发路数设置/取消各落一条 concurrency 日志，可按类型筛选查到。"""
    aid = _create(client, "并发日志")
    for size in (5, 8):
        r = client.put(
            "/agents/chat-concurrency",
            json={"agent_id": aid, "max_running": size},
            headers={**REVIEWER, **HEADS},
        )
        assert r.status_code == 200, r.text
    r = client.delete(
        "/agents/chat-concurrency",
        params={"agent_id": aid},
        headers={**REVIEWER, **HEADS},
    )
    assert r.status_code == 200, r.text

    rows = _logs(client, agent_id=aid, operation_type="concurrency")["items"]
    assert [x["operation_content"] for x in rows] == [
        "取消并发配置：8 路 → 默认 1 路",
        "设置并发路数：5 路 → 8 路",
        "设置并发路数：未配置（默认 1 路） → 5 路",
    ]
    assert all(x["operation_type"] == "concurrency" for x in rows)
    assert all(x["agent_name"] == "并发日志-智能体" for x in rows)
    assert all(x["operator_id"] == REVIEWER["X-User-ID"] for x in rows)
    assert all((x["login_name"], x["user_name"]) == ("jinyul", "张三") for x in rows)
    # 不过滤类型时同样混在全部日志里（create + 3 条并发）
    assert _logs(client, agent_id=aid)["total"] == 4


def test_republish_after_reject_writes_new_log(client):
    aid = _create(client, "日志-驳回后重发")
    r = client.post(
        f"/agent/market/{aid}/publish", json=_PUB, headers={**HDR, **HEADS},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/agent/market/reviews/{aid}/reject?review_type=publish",
        json={"reason": "材料不全"}, headers={**REVIEWER, **HEADS},
    )
    assert r.status_code == 200, r.text
    r = client.post(
        f"/agent/market/{aid}/publish", json=_PUB, headers={**HDR, **HEADS},
    )
    assert r.status_code == 200, r.text
    publish = [
        x for x in _logs(client, agent_id=aid)["items"]
        if x["operation_type"] == "publish"
    ]
    assert len(publish) == 2
