# -*- coding: utf-8 -*-
"""阶段6 报表：总览 + 按天四指标。

走真实 HTTP + SQLite 临时库；审批权限用 monkeypatch 替身（权限本身由
阶段3 测试覆盖），本文件只验证"数字算得对不对"。

造的数据刻意踩两个坑：

1. **跨午夜**：北京时间 11-25 07:30 / 00:30 的数据，库里存的是 UTC naive
   11-24 23:30 / 16:30 —— 若不按北京时间切天会被算到 11-24；
2. **空天补 0**：11-23 没有任何数据，结果里必须有一行全 0。
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import insert, update

from agentscope.app import create_app
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AsyncSQLAlchemyStorage
from agentscope.app.storage._sql._tables import (
    AgentRow,
    MessageRow,
    SessionRow,
)
from agentscope.app.workspace_manager import LocalWorkspaceManager

from bocomadp import market_store, role_store
from bocomadp.routers.agent_report import agent_report_router

BJ = timezone(timedelta(hours=8))
REVIEWER = "sunw_94"
HDR = {"X-User-ID": "u1"}


def _run(coro):
    return asyncio.run(coro)


def _bj_utc(text: str) -> datetime:
    """北京时间字符串 → 库里存的 UTC naive。"""
    return (
        datetime.fromisoformat(text)
        .replace(tzinfo=BJ)
        .astimezone(timezone.utc)
        .replace(tzinfo=None)
    )


def _payload(role: str, calls: int | None = None) -> dict:
    payload: dict = {"role": role, "content": [{"type": "text", "text": "x"}]}
    if calls is not None:
        payload["metadata"] = {
            "context_usage": {
                "input_tokens": 100,
                "output_tokens": 10,
                "calls": calls,
            },
        }
    return payload


@pytest.fixture
def client(tmp_path, monkeypatch):
    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'report.db'}",
        create_tables=True,
    )

    async def _provision() -> None:
        async with storage:
            await market_store.ensure_market_tables(storage)
            role_store.bind_storage(storage)

    _run(_provision())

    async def _has_role(user_id: str, role: str) -> bool:
        return user_id == REVIEWER

    monkeypatch.setattr(role_store, "has_role", _has_role)

    app = create_app(
        storage=storage,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(str(tmp_path / "ws")),
        enable_index_worker=False,
    )
    app.include_router(agent_report_router)
    with TestClient(app) as c:
        yield c, storage


#: 会话：id / 智能体 / 使用者 / 北京时间创建时刻（s5 故意没有任何消息）
_SESSIONS = [
    ("s1", "ag1", "u1", "2026-11-24T12:00:00"),
    ("s2", "ag1", "u2", "2026-11-25T07:30:00"),
    ("s3", "ag2", "u3", "2026-11-25T00:30:00"),
    ("s4", "ag1", "u1", "2026-11-26T10:00:00"),
    ("s5", "ag1", "u1", "2026-11-24T09:00:00"),
]

#: 消息：会话 / msg_id / 北京时间 / 角色 / 模型调用次数
_MESSAGES = [
    ("s1", "m1", "2026-11-24T12:00:00", "user", None),
    ("s1", "m2", "2026-11-24T12:05:00", "user", None),
    ("s1", "m3", "2026-11-24T12:06:00", "assistant", 1),
    ("s2", "m4", "2026-11-25T07:30:00", "user", None),
    ("s2", "m5", "2026-11-25T07:31:00", "assistant", 3),
    ("s3", "m6", "2026-11-25T00:30:00", "user", None),
    ("s3", "m7", "2026-11-25T00:31:00", "assistant", 2),
    ("s4", "m8", "2026-11-26T10:00:00", "user", None),
    ("s4", "m9", "2026-11-26T10:01:00", "assistant", 1),
]


def _seed(storage) -> None:
    """造 3 个智能体 / 5 个会话 / 9 条消息（含跨午夜与无消息会话）。"""

    async def _run_seed() -> None:
        async with storage._engine.begin() as conn:
            for idx, owner in enumerate(["u1", "u2", "u1"], start=1):
                await conn.execute(
                    insert(AgentRow.__table__).values(
                        id=f"ag{idx}",
                        user_id=owner,
                        source="custom",
                        created_at=_bj_utc("2026-11-01T00:00:00"),
                        updated_at=_bj_utc("2026-11-01T00:00:00"),
                        payload={"name": f"智能体{idx}"},
                    ),
                )
            await conn.execute(
                insert(market_store.AgentMarketRow.__table__).values(
                    agent_id="ag1",
                    tag="",
                    department="",
                    system_name="",
                    description="",
                    created_at=_bj_utc("2026-11-01T00:00:00"),
                    updated_at=_bj_utc("2026-11-01T00:00:00"),
                ),
            )
            for sid, agent_id, user_id, when in _SESSIONS:
                await conn.execute(
                    insert(SessionRow.__table__).values(
                        id=sid,
                        user_id=user_id,
                        agent_id=agent_id,
                        source="api",
                        source_schedule_id=None,
                        team_id=None,
                        created_at=_bj_utc(when),
                        updated_at=_bj_utc(when),
                        payload={"title": sid},
                    ),
                )
            for sid, mid, when, role, calls in _MESSAGES:
                await conn.execute(
                    insert(MessageRow.__table__).values(
                        session_id=sid,
                        msg_id=mid,
                        created_at=_bj_utc(when),
                        payload=_payload(role, calls),
                    ),
                )

    _run(_run_seed())


def _overview(client, user: str = HDR) -> dict:
    r = client.get("/agent/report/overview", headers={"X-User-ID": user})
    assert r.status_code == 200, r.text
    return r.json()


def _daily(client, user: str = HDR, **params) -> dict:
    r = client.get(
        "/agent/report/daily",
        headers={"X-User-ID": user},
        params=params,
    )
    assert r.status_code == 200, r.text
    return r.json()


def _by_date(payload: dict) -> dict[str, dict]:
    return {row["date"]: row for row in payload["days"]}


def test_overview_counts_all_for_reviewer(client):
    c, storage = client
    _seed(storage)
    data = _overview(c, REVIEWER)
    assert data["total_agents"] == 3
    assert data["published_agents"] == 1
    assert data["unpublished_agents"] == 2
    # 只有 total_agents 统计全部；活跃/调用只算已发布(ag1)：
    # s1/s2/s4→ag1 有消息，s3→ag2 未发布不计；s5 无消息不算活跃
    assert data["active_agents"] == 1
    assert data["active_users"] == 2
    # 调用次数 = 已发布智能体的会话数（s1/s2/s4/s5 共 4 条，s3 不计）
    assert data["call_count"] == 4
    assert data["scope"] == "all"


def test_overview_scoped_to_own_agents(client):
    c, storage = client
    _seed(storage)
    mine = _overview(c, "u1")
    assert mine["total_agents"] == 2
    assert mine["published_agents"] == 1
    assert mine["unpublished_agents"] == 1
    assert mine["active_agents"] == 1
    # 使用者去重：s1(u1) + s2(u2) + s4(u1)，全是 ag1(u1) 的会话
    assert mine["active_users"] == 2
    assert mine["call_count"] == 4
    assert mine["scope"] == "own"

    # u2 只拥有未发布的 ag2：total 算它，其余指标全 0
    other = _overview(c, "u2")
    assert other["total_agents"] == 1
    assert other["published_agents"] == 0
    assert other["active_agents"] == 0
    assert other["active_users"] == 0
    assert other["call_count"] == 0


def test_daily_groups_by_beijing_day(client):
    c, storage = client
    _seed(storage)
    data = _daily(
        c,
        REVIEWER,
        agent_id="ag1",
        start="2026-11-23T00:00:00+08:00",
        end="2026-11-27T00:00:00",
    )
    rows = _by_date(data)
    assert list(rows) == ["2026-11-23", "2026-11-24", "2026-11-25", "2026-11-26"]

    # 空天补 0
    assert rows["2026-11-23"] == {
        "date": "2026-11-23",
        "active_users": 0,
        "session_count": 0,
        "user_turns": 0,
        "model_calls": 0,
    }

    # 11-24：会话 s1 + s5，消息 2 user + 1 assistant(calls=1)
    assert rows["2026-11-24"]["session_count"] == 2
    assert rows["2026-11-24"]["active_users"] == 1
    assert rows["2026-11-24"]["user_turns"] == 2
    assert rows["2026-11-24"]["model_calls"] == 1

    # 11-25：会话 s2（库里是 11-24 23:30，跨午夜）+ s3（库里 11-24 16:30）
    assert rows["2026-11-25"]["session_count"] == 1
    assert rows["2026-11-25"]["active_users"] == 1
    assert rows["2026-11-25"]["user_turns"] == 1
    assert rows["2026-11-25"]["model_calls"] == 3

    assert rows["2026-11-26"]["session_count"] == 1
    assert rows["2026-11-26"]["user_turns"] == 1
    assert rows["2026-11-26"]["model_calls"] == 1


def test_daily_without_agent_id_nulls_turn_metrics(client):
    c, storage = client
    _seed(storage)
    data = _daily(
        c,
        REVIEWER,
        start="2026-11-23T00:00:00+08:00",
        end="2026-11-27T00:00:00",
    )
    rows = _by_date(data)
    assert rows["2026-11-24"]["session_count"] == 2
    assert rows["2026-11-24"]["active_users"] == 1
    # 未指定智能体时，交互轮数与模型调用次数没有单智能体口径
    assert rows["2026-11-24"]["user_turns"] is None
    assert rows["2026-11-24"]["model_calls"] is None
    assert data["agent_id"] is None


def test_daily_scoped_to_own_agents(client):
    c, storage = client
    _seed(storage)
    # ag2 未发布 → 按天四项全 0（即使库里有 s3 的会话/消息）
    rows = _by_date(
        _daily(
            c,
            "u2",
            agent_id="ag2",
            start="2026-11-23T00:00:00+08:00",
            end="2026-11-27T00:00:00",
        ),
    )
    assert rows["2026-11-25"]["session_count"] == 0
    assert rows["2026-11-25"]["active_users"] == 0
    assert rows["2026-11-25"]["user_turns"] == 0
    assert rows["2026-11-25"]["model_calls"] == 0

    # 已发布的 ag1：指定 agent_id 时不按 owner 过滤（_scope_conditions 原有语义），
    # u1/u2 都能看到 ag1 的数据；未发布过滤仍生效。
    mine = _by_date(
        _daily(
            c,
            "u1",
            agent_id="ag1",
            start="2026-11-23T00:00:00+08:00",
            end="2026-11-27T00:00:00",
        ),
    )
    assert mine["2026-11-24"]["session_count"] == 2
    assert mine["2026-11-24"]["user_turns"] == 2
    assert mine["2026-11-24"]["model_calls"] == 1
    other = _by_date(
        _daily(
            c,
            "u2",
            agent_id="ag1",
            start="2026-11-23T00:00:00+08:00",
            end="2026-11-27T00:00:00",
        ),
    )
    assert other["2026-11-24"]["session_count"] == 2


def test_naive_and_offset_params_agree(client):
    c, storage = client
    _seed(storage)
    with_offset = _daily(
        c,
        REVIEWER,
        agent_id="ag1",
        start="2026-11-23T00:00:00+08:00",
        end="2026-11-27T00:00:00+08:00",
    )
    naive = _daily(
        c,
        REVIEWER,
        agent_id="ag1",
        start="2026-11-23T00:00:00",
        end="2026-11-27T00:00:00",
    )
    assert with_offset["days"] == naive["days"]


def test_repeated_message_upsert_not_counted_twice(client):
    c, storage = client
    _seed(storage)

    async def _touch() -> None:
        async with storage._engine.begin() as conn:
            await conn.execute(
                update(MessageRow.__table__)
                .where(
                    MessageRow.__table__.c.session_id == "s1",
                    MessageRow.__table__.c.msg_id == "m1",
                )
                .values(payload=_payload("user")),
            )

    _run(_touch())
    rows = _by_date(
        _daily(
            c,
            REVIEWER,
            agent_id="ag1",
            start="2026-11-24T00:00:00+08:00",
            end="2026-11-25T00:00:00+08:00",
        ),
    )
    assert rows["2026-11-24"]["user_turns"] == 2
    assert rows["2026-11-24"]["session_count"] == 2


def test_invalid_range_returns_422(client):
    c, storage = client
    _seed(storage)
    r = c.get(
        "/agent/report/daily",
        headers=HDR,
        params={"start": "2026-11-27T00:00:00", "end": "2026-11-23T00:00:00"},
    )
    assert r.status_code == 422
    r = c.get(
        "/agent/report/daily",
        headers=HDR,
        params={"start": "not-a-time"},
    )
    assert r.status_code == 422


def _overview_range(client, user: str, **params) -> dict:
    r = client.get(
        "/agent/report/overview",
        headers={"X-User-ID": user},
        params=params,
    )
    assert r.status_code == 200, r.text
    return r.json()


def test_overview_no_range_keeps_stock_snapshot(client):
    c, storage = client
    _seed(storage)
    data = _overview(c, REVIEWER)
    assert data["start"] is None and data["end"] is None
    assert data["total_agents"] == 3
    assert data["published_agents"] == 1
    assert data["call_count"] == 4  # 仅 ag1（已发布）的 4 个会话；s3→ag2 未发布不计


def test_overview_with_range_counts_only_in_range(client):
    c, storage = client
    _seed(storage)
    # 11-24 整天：会话 s1(12:00)/s5(09:00) 两条，都是 ag1/u1；
    # 智能体与市场行创建于 11-01，不在区间内 → 两项为 0。
    data = _overview_range(
        c,
        REVIEWER,
        start="2026-11-24T00:00:00",
        end="2026-11-25T00:00:00",
    )
    assert data["total_agents"] == 0
    assert data["published_agents"] == 0
    assert data["unpublished_agents"] == 0
    assert data["call_count"] == 2
    assert data["active_agents"] == 1
    assert data["active_users"] == 1
    assert data["start"] is not None and data["end"] is not None
    assert data["start"].endswith("+08:00")


def test_date_only_end_includes_whole_day(client):
    """``start=2026-11-24`` / ``end=2026-11-26`` 是 24/25/26 三个整天。

    end 只写日期时取当天最后一刻，而不是 00:00 整点——11-26 10:00 的
    s4 必须被算进去，按天接口也必须返回 3 行（24/25/26）。
    """
    c, storage = client
    _seed(storage)

    data = _overview_range(
        c,
        REVIEWER,
        start="2026-11-24",
        end="2026-11-26",
    )
    # s1/s5(24) + s2(25) + s4(26) = 4；s3 属未发布的 ag2，不计
    assert data["call_count"] == 4, data
    assert data["active_agents"] == 1
    assert data["start"].endswith("+08:00")
    assert data["end"].endswith("+08:00")

    daily = _daily(c, REVIEWER, start="2026-11-24", end="2026-11-26")
    assert [d["date"] for d in daily["days"]] == [
        "2026-11-24", "2026-11-25", "2026-11-26",
    ]
    by_day = _by_date(daily)
    assert by_day["2026-11-24"]["session_count"] == 2
    assert by_day["2026-11-25"]["session_count"] == 1  # ag2 的 s3 不计
    assert by_day["2026-11-26"]["session_count"] == 1
    assert by_day["2026-11-26"]["user_turns"] is None  # 未传 agent_id


def test_overview_range_scoped_to_own_agents(client):
    c, storage = client
    _seed(storage)
    # u1 名下 ag1/ag3；11-24 的 s1/s5 都属 ag1(u1) → 与 reviewer 同区间一致。
    mine = _overview_range(
        c,
        "u1",
        start="2026-11-24T00:00:00",
        end="2026-11-25T00:00:00",
    )
    assert mine["scope"] == "own"
    assert mine["call_count"] == 2
    assert mine["active_agents"] == 1


def test_overview_range_accepts_offset_and_rejects_bad(client):
    c, storage = client
    _seed(storage)
    params = {
        "start": "2026-11-24T00:00:00+08:00",
        "end": "2026-11-25T00:00:00+08:00",
    }
    assert _overview_range(c, REVIEWER, **params)["call_count"] == 2
    r = c.get(
        "/agent/report/overview",
        headers=HDR,
        params={"start": "2026-11-27T00:00:00", "end": "2026-11-23T00:00:00"},
    )
    assert r.status_code == 422
    r = c.get(
        "/agent/report/overview",
        headers=HDR,
        params={"start": "not-a-time"},
    )
    assert r.status_code == 422


def test_overview_published_split_never_negative(client):
    """老智能体在区间内上架：published/unpublished 仍是 total 的拆分。

    早前 published 用 market.created_at（上架时间）统计、total 用
    agents.created_at（创建时间），两者时间基准不同 → 老智能体在区间内
    上架时 total=0 / published=1，算出 unpublished=-1。现改为与 total
    同源（创建时间 + 当前是否在市场），拆分恒成立且恒 ≥ 0。
    """
    c, storage = client

    async def _seed_old_publish() -> None:
        async with storage._engine.begin() as conn:
            await conn.execute(
                insert(AgentRow.__table__).values(
                    id="old",
                    user_id="u1",
                    source="custom",
                    created_at=_bj_utc("2026-01-01T00:00:00"),
                    updated_at=_bj_utc("2026-01-01T00:00:00"),
                    payload={"name": "老智能体"},
                ),
            )
            await conn.execute(
                insert(market_store.AgentMarketRow.__table__).values(
                    agent_id="old",
                    tag="",
                    department="",
                    system_name="",
                    description="",
                    created_at=_bj_utc("2026-11-24T09:00:00"),
                    updated_at=_bj_utc("2026-11-24T09:00:00"),
                ),
            )

    _run(_seed_old_publish())

    data = _overview_range(
        c,
        REVIEWER,
        start="2026-11-24T00:00:00",
        end="2026-11-25T00:00:00",
    )
    assert data["total_agents"] == 0
    assert data["published_agents"] == 0
    assert data["unpublished_agents"] == 0
    assert data["unpublished_agents"] >= 0
    # 存量口径（不传时间）下它是已发布智能体
    stock = _overview(c, REVIEWER)
    assert stock["total_agents"] == 1
    assert stock["published_agents"] == 1
    assert stock["unpublished_agents"] == 0
