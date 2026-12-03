# -*- coding: utf-8 -*-
"""``touch_agent`` 的回归测试。"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from sqlalchemy import Column, DateTime, MetaData, String, Table, text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import StaticPool

from bocomadp.agent_touch import touch_agent

_META = MetaData()
_AGENTS = Table(
    "agents",
    _META,
    Column("id", String(64), primary_key=True),
    Column("updated_at", DateTime, nullable=True),
)


def _engine():
    return create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        poolclass=StaticPool,
        connect_args={"check_same_thread": False},
    )


async def _seed(engine, agent_id: str, ts: datetime) -> None:
    async with engine.begin() as conn:
        await conn.run_sync(_META.create_all)
        await conn.execute(
            _AGENTS.insert().values(id=agent_id, updated_at=ts),
        )


async def _read(engine, agent_id: str):
    async with engine.connect() as conn:
        row = (
            await conn.execute(
                text("SELECT updated_at FROM agents WHERE id = :aid"),
                {"aid": agent_id},
            )
        ).mappings().first()
    raw = row["updated_at"] if row else None
    if isinstance(raw, str):
        return datetime.fromisoformat(raw)
    return raw


async def _check_refreshes():
    engine = _engine()
    old = datetime(2020, 1, 1)
    await _seed(engine, "a-1", old)
    await touch_agent(engine, "a-1")
    new = await _read(engine, "a-1")
    assert new is not None and new > old
    delta = abs((datetime.now(timezone.utc).replace(tzinfo=None) - new).total_seconds())
    assert delta < 5
    await engine.dispose()


def test_touch_agent_refreshes_updated_at():
    asyncio.run(_check_refreshes())


async def _check_storage_like():
    engine = _engine()
    await _seed(engine, "a-2", datetime(2020, 1, 1))
    await touch_agent(SimpleNamespace(_engine=engine), "a-2")
    assert await _read(engine, "a-2") > datetime(2020, 1, 1)
    await engine.dispose()


def test_touch_agent_accepts_storage_like_object():
    asyncio.run(_check_storage_like())


async def _check_missing_row():
    engine = _engine()
    async with engine.begin() as conn:
        await conn.run_sync(_META.create_all)
    await touch_agent(engine, "not-exist")
    assert await _read(engine, "not-exist") is None
    await engine.dispose()


def test_touch_agent_missing_row_is_noop():
    asyncio.run(_check_missing_row())


def test_touch_agent_without_source_is_noop():
    asyncio.run(touch_agent(None, "a-3"))
    asyncio.run(touch_agent(SimpleNamespace(), "a-3"))


async def _check_failure():
    engine = _engine()
    await _seed(engine, "a-4", datetime(2020, 1, 1))

    class _Broken:
        @property
        def _engine(self):
            raise RuntimeError("engine down")

    await touch_agent(_Broken(), "a-4")
    assert await _read(engine, "a-4") == datetime(2020, 1, 1)
    await engine.dispose()


def test_touch_agent_failure_does_not_raise():
    asyncio.run(_check_failure())
