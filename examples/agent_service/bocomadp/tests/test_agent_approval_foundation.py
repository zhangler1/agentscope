# -*- coding: utf-8 -*-
"""审批增强阶段 1 地基单测（SQLite 真库，无 HTTP）。

覆盖四件事：

1. 操作日志表单表 CRUD；
2. ``agents_extend.payload`` 的创建人姓名读写（不冲掉 ``skills``）；
3. 审批表复合主键：同 agent 的 publish / delete 两条互不覆盖；
4. 启动内联迁移在 SQLite 临时库跑通：历史行回填 publish 不丢、
   主键换成功、复跑幂等。
"""
from __future__ import annotations

import asyncio

import pytest
from agentscope.app.storage import AsyncSQLAlchemyStorage
from sqlalchemy import inspect
from sqlalchemy.ext.asyncio import create_async_engine

from bocomadp import (
    agent_operation_log_store,
    agents_extend_store,
    market_review_store,
)

TABLE = "agent_market_review"
P = market_review_store.REVIEW_TYPE_PUBLISH
D = market_review_store.REVIEW_TYPE_DELETE


def _run(coro):
    return asyncio.run(coro)


@pytest.fixture
def storage(tmp_path):
    st = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'foundation.db'}",
        create_tables=True,
    )
    _run(st.__aenter__())

    async def _provision() -> None:
        await agent_operation_log_store.ensure_operation_log_tables(st)
        await agents_extend_store.ensure_agents_extend_tables(st)
        await market_review_store.ensure_review_tables(st)

    _run(_provision())
    yield st
    _run(st.__aexit__(None, None, None))


def test_operation_log_crud(storage):
    async def _go() -> None:
        ids = []
        for op, content in (
            (agent_operation_log_store.OP_CREATE, "新增智能体 a1"),
            (agent_operation_log_store.OP_PUBLISH, "提交发布申请"),
            (agent_operation_log_store.OP_REVIEW, "审批通过"),
            (agent_operation_log_store.OP_DELETE, "删除智能体 a2"),
        ):
            ids.append(await agent_operation_log_store.append_log(
                storage,
                operation_type=op,
                operation_content=content,
                agent_id="a1" if op != agent_operation_log_store.OP_DELETE else "a2",
                agent_name="智能体甲",
                login_name="zhangsan",
                user_name="张三",
                operator_id="u-1",
            ))
        assert len(set(ids)) == 4 and min(ids) >= 1

        all_logs = await agent_operation_log_store.list_logs(storage)
        assert all_logs["total"] == 4 and len(all_logs["items"]) == 4
        reviews = await agent_operation_log_store.list_logs(
            storage, operation_type=agent_operation_log_store.OP_REVIEW,
        )
        assert reviews["total"] == 1
        assert reviews["items"][0]["operation_content"] == "审批通过"
        assert reviews["items"][0]["agent_name"] == "智能体甲"
        assert reviews["items"][0]["user_name"] == "张三"

        only_a1 = await agent_operation_log_store.list_logs(storage, agent_id="a1")
        assert only_a1["total"] == 3
        page = await agent_operation_log_store.list_logs(storage, limit=2, offset=2)
        assert page["total"] == 4 and len(page["items"]) == 2

    _run(_go())


def test_agent_identity_roundtrip(storage):
    async def _go() -> None:
        empty = await agents_extend_store.get_agent_identity(storage, "a1")
        assert empty == {"login_name": "", "user_name": ""}

        assert await agents_extend_store.set_agent_identity(
            storage, "a1", login_name="zhangsan", user_name="张三",
        ) is True
        assert await agents_extend_store.get_agent_identity(storage, "a1") == {
            "login_name": "zhangsan", "user_name": "张三",
        }

        # 技能写入不能冲掉姓名；姓名改写也不能冲掉技能
        await agents_extend_store.set_agent_skills(
            storage, "a1", [{"type": "uploaded", "name": "我的技能"}],
        )
        assert await agents_extend_store.get_agent_identity(storage, "a1") == {
            "login_name": "zhangsan", "user_name": "张三",
        }
        assert await agents_extend_store.list_agent_skills(storage, "a1") == [
            {"type": "uploaded", "name": "我的技能"},
        ]

        assert await agents_extend_store.set_agent_identity(
            storage, "a1", login_name="lisi",
        ) is True
        assert await agents_extend_store.get_agent_identity(storage, "a1") == {
            "login_name": "lisi", "user_name": "张三",
        }
        assert len(await agents_extend_store.list_agent_skills(storage, "a1")) == 1

        # 两个都是 None → 不写库；空串 → 明确清空
        assert await agents_extend_store.set_agent_identity(storage, "a1") is False
        await agents_extend_store.set_agent_identity(storage, "a1", user_name="")
        assert (await agents_extend_store.get_agent_identity(storage, "a1"))[
            "user_name"
        ] == ""

        # 老数据 payload 没这两个键 → 读侧仍返回空串
        async with storage._session_factory() as session:
            row = await session.get(agents_extend_store.AgentsExtendRow, "legacy")
            if row is None:
                from datetime import datetime, timezone

                now = datetime.now(timezone.utc).replace(tzinfo=None)
                session.add(agents_extend_store.AgentsExtendRow(
                    agent_id="legacy",
                    payload={"skills": []},
                    created_at=now,
                    updated_at=now,
                ))
                await session.commit()
        assert await agents_extend_store.get_agent_identity(storage, "legacy") == {
            "login_name": "", "user_name": "",
        }

    _run(_go())


def test_review_composite_key_isolation(storage):
    async def _go() -> None:
        pub = await market_review_store.upsert_pending_review(
            storage, "a1", "u1", {"department": "网络金融部"},
            review_type=P,
        )
        dele = await market_review_store.upsert_pending_review(
            storage, "a1", "u1", review_type=D,
        )
        assert pub.review_type == P and dele.review_type == D

        got_pub = await market_review_store.get_review_record(storage, "a1", P)
        got_del = await market_review_store.get_review_record(storage, "a1", D)
        assert got_pub.department == "网络金融部"
        assert got_del is not None and got_del.department == ""

        decided = await market_review_store.decide_review(
            storage, "a1", status=market_review_store.STATUS_APPROVED,
            reviewer="sunw_94", review_type=P,
        )
        assert decided is not None and decided.status == "approved"
        assert (await market_review_store.get_review_record(
            storage, "a1", D,
        )).status == "pending"

        assert await market_review_store.delete_review_record(
            storage, "a1", D,
        ) is True
        assert await market_review_store.get_review_record(
            storage, "a1", P,
        ) is not None
        status_map = await market_review_store.review_status_map(storage, ["a1"])
        assert status_map["a1"].review_type == P

        # 必填校验：不传 / 传未知类型都要抛错，不做 publish 兜底
        with pytest.raises(TypeError):
            await market_review_store.get_review_record(storage, "a1")
        with pytest.raises(ValueError):
            await market_review_store.get_review_record(storage, "a1", "unknown")

    _run(_go())


def test_migration_sqlite_legacy_rows_kept(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'legacy.db'}"

    async def _seed() -> None:
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            await conn.exec_driver_sql(
                f"CREATE TABLE {TABLE} (\n"
                "                agent_id VARCHAR(255) NOT NULL PRIMARY KEY,\n"
                "                applicant VARCHAR(255) NOT NULL DEFAULT '',\n"
                "                status VARCHAR(16) NOT NULL DEFAULT 'pending',\n"
                "                reason VARCHAR(200) NOT NULL DEFAULT '',\n"
                "                reviewer VARCHAR(255) NOT NULL DEFAULT '',\n"
                "                created_at DATETIME NOT NULL,\n"
                "                updated_at DATETIME NOT NULL\n"
                "            )",
            )
            for agent_id, applicant, status in (
                ("a1", "u1", "approved"),
                ("a2", "u2", "pending"),
            ):
                await conn.exec_driver_sql(
                    f"INSERT INTO {TABLE} "
                    "(agent_id, applicant, status, created_at, updated_at) "
                    f"VALUES ('{agent_id}', '{applicant}', '{status}', "
                    "'2026-01-01 00:00:00', '2026-01-01 00:00:00')",
                )
        await engine.dispose()

    async def _inspect() -> tuple[set[str], list[str], list[tuple]]:
        engine = create_async_engine(url)
        async with engine.begin() as conn:
            cols = await conn.run_sync(
                lambda sync: inspect(sync).get_columns(TABLE),
            )
            pk = await conn.run_sync(
                lambda sync: inspect(sync).get_pk_constraint(TABLE),
            )
            rows = (
                await conn.exec_driver_sql(
                    f"SELECT agent_id, review_type, applicant, status "
                    f"FROM {TABLE} ORDER BY agent_id",
                )
            ).fetchall()
        await engine.dispose()
        return (
            {c["name"] for c in cols},
            list(pk.get("constrained_columns") or []),
            rows,
        )

    def _ensure() -> None:
        st = AsyncSQLAlchemyStorage(url, create_tables=True)
        _run(st.__aenter__())

        async def _seed_agents() -> None:
            from datetime import datetime, timezone

            from agentscope.app.storage._sql._tables import AgentRow

            now = datetime.now(timezone.utc).replace(tzinfo=None)
            async with st._session_factory() as session:
                for aid in ("a1", "a2"):
                    if await session.get(AgentRow, aid) is None:
                        session.add(AgentRow(
                            id=aid, user_id="u1", source="user",
                            payload={}, created_at=now, updated_at=now,
                        ))
                await session.commit()

        try:
            _run(_seed_agents())
            _run(market_review_store.ensure_review_tables(st))
        finally:
            _run(st.__aexit__(None, None, None))

    _run(_seed())
    _ensure()

    cols, pk, rows = _run(_inspect())
    assert "review_type" in cols
    assert pk == ["agent_id", "review_type"]
    assert [r[0] for r in rows] == ["a1", "a2"]
    assert all(r[1] == "publish" for r in rows)
    assert [r[2] for r in rows] == ["u1", "u2"]
    assert [r[3] for r in rows] == ["approved", "pending"]

    _ensure()
    _, _, rows_again = _run(_inspect())
    assert rows_again == rows
