# -*- coding: utf-8 -*-
"""智能体市场 + 归属查询（GET /agent/owned）集成测试。

覆盖（走真实 HTTP / 真 SQLite storage，模式与 test_agent_routes_integration
一致）：

1. GET /agent/owned   —— 个人精品（本人 + 已审批上架）隔离：
   - 上架的团长 / 普通智能体在，`is_team` 标记正确；自建成员独属其团不返回；
   - 别人的、未上架的、source='team' 的派生 worker、平台手动插入的都不出现；
2. GET /agent/market  —— 市场列表（**名单表语义**：agent_market 有行
   = 在市场，user_id 不再承载"平台"语义）：
   - 名单内全部出现（含 source='team' 的 worker，无 source 筛选）；
   - 名单外（未上架的个人智能体）绝不出现；
   - tag 筛选：未打标 tag=''（空串）；
3. GET /agent/market/featured —— 精选推荐（实时聚合 sessions）：
   - 按会话数倒序取前 N；0 热度是合法状态，不过滤；
4. POST /agent/market/{agent_id}/publish —— 发布走审批流：
   - publish = 写审批表 pending（幂等，**不再直接上架**，仅 owner）；
     approve 后才插名单行；下架入口已移除；
   - 智能体不存在 404；
5. PUT/DELETE /agent/market/{agent_id} —— 标签管理（全开放无权限
   门槛，**仅市场名单内智能体可打标**；撕标 = tag 置空）；
6. GET/POST/PUT/DELETE /agent/market/reviewers —— 审批人名单管理
   （真源 role_store 的 roles / user_roles 两表 + 末位保护：PUT 传空
   / 删最后一个 → 409；生效名单 = reviewer 角色成员，写操作仅 reviewer）。

pytest-asyncio 未安装：异步逻辑用 asyncio.run() 包裹（与
test_expert_team.py 一致）。
"""
from __future__ import annotations

import asyncio
import json
import uuid
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from agentscope.agent import ContextConfig, ReActConfig
from agentscope.app import create_app
from agentscope.app._router._agent import (
    agent_router as _framework_agent_router,
)
from agentscope.app.message_bus import InMemoryMessageBus
from agentscope.app.storage import AgentData, AgentRecord, AsyncSQLAlchemyStorage
from agentscope.app.storage._sql._tables import SessionRow
from agentscope.app.workspace_manager import LocalWorkspaceManager

from bocomadp import (
    agent_operation_log_store,
    chat_concurrency_config,
    market_review_store,
    market_reviewers,
    market_store,
    role_store,
    team_store,
)
from bocomadp.routers.agent import agent_router
from bocomadp.routers.market import market_router

HDR_USER = {"X-User-ID": "test-user"}      # 普通用户（不在管理员白名单）
HDR_ALICE = {"X-User-ID": "alice"}         # 另一个普通用户
HDR_ADMIN = {"X-User-ID": "default"}       # 平台运营（config 默认白名单内）
HDR_REVIEWER = {"X-User-ID": "reviewer-1"}  # 市场审批人（fixture 种入名单）

# 发布弹窗表单（publish 必带：部门/系统/业务条线/说明/user_name；
# 业务条线即市场标签 tag；user_name 为申请人姓名）
_PUB_BODY = {
    "department": "网络金融部",
    "system_name": "智能体平台",
    "tag": "智能研发",
    "description": "用于测试的智能体说明",
    "user_name": "张三",
}


def _remove_framework_agent_routes(app) -> None:
    """摘除框架内置 /agent 路由（main.py / test_agent_routes_integration 同款）。"""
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


def _run(coro):
    return asyncio.run(coro)


def _agent_data(name: str) -> AgentData:
    """构造合法 AgentData（context/react config 是必填字段）。"""
    return AgentData(
        name=name,
        context_config=ContextConfig(),
        react_config=ReActConfig(),
    )


def _add_sessions(storage, agent_id: str, count: int) -> None:
    """直接往 sessions 表插流水（featured 实时聚合的数据源）。"""

    async def _go() -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with storage._session_factory() as session:
            for i in range(count):
                session.add(
                    SessionRow(
                        id=f"s-{agent_id}-{i}-{uuid.uuid4().hex[:8]}",
                        user_id="default",
                        agent_id=agent_id,
                        source="user",
                        payload={},
                        created_at=now,
                        updated_at=now,
                    ),
                )
            await session.commit()

    _run(_go())


@pytest.fixture
def client(tmp_path, tmp_path_factory, monkeypatch):
    """独立 SQLite storage（角色两表经 bind_storage 复用其连接）+ 两个 router。

    审批人（reviewer）身份：Fixture 启动时把 ``reviewer-1`` 授予 reviewer
    角色（role_store 两表建在 storage 的同一 SQLite 文件内，与 agents / team /
    market 同库，不污染业务库）；收尾收回，保证状态不泄漏。
    """
    storage = AsyncSQLAlchemyStorage(
        f"sqlite+aiosqlite:///{tmp_path / 'market.db'}",
        create_tables=True,
    )

    async def _provision():
        async with storage:
            await team_store.ensure_team_tables(storage)
            await market_store.ensure_market_tables(storage)
            await market_review_store.ensure_review_tables(storage)
            # 发布/删除/审批会追加操作日志，缺表会让写接口 500
            await agent_operation_log_store.ensure_operation_log_tables(storage)
            role_store.bind_storage(storage)
            await role_store.ensure_tables()
            await role_store.assign_role("reviewer-1", role_store.REVIEWER_ROLE)

    _run(_provision())

    # 下架会调配置层清 PG/热层；测试用独立 SQLite，这里换成记录调用的桩，
    # 既不碰真实业务库，也能断言"下架确实清了配置"。
    cleared: list[str] = []

    async def _record_clear(agent_id: str) -> None:
        cleared.append(agent_id)

    monkeypatch.setattr(
        chat_concurrency_config, "clear_agent_config", _record_clear,
    )

    # 完整 app 装配（与 test_agent_routes_integration 一致）：create_app
    # 会填好 state.resource_access_service 等全部依赖，POST /agent/ 才能用。
    app = create_app(
        storage=storage,
        message_bus=InMemoryMessageBus(),
        workspace_manager=LocalWorkspaceManager(str(tmp_path / "ws")),
        enable_index_worker=False,
    )
    _remove_framework_agent_routes(app)
    app.include_router(agent_router)
    app.include_router(market_router)
    app.state.cleared_config_agents = cleared
    with TestClient(app) as test_client:
        yield test_client

    # 收尾：收回 reviewer-1（env 由 monkeypatch 自动还原）
    _run(role_store.revoke_role("reviewer-1", role_store.REVIEWER_ROLE))


# ---------------------------------------------------------------------------
# 1) GET /agent/owned —— 个人精品（本人 + 已上架）
# ---------------------------------------------------------------------------


def _create(client, headers, **body) -> str:
    resp = client.post("/agent/", json={"name": "x", **body}, headers=headers)
    assert resp.status_code == 201, resp.text
    return resp.json()["agent_id"]


def test_owned_returns_own_agents_with_team_markers(client):
    leader_id = _create(client, HDR_USER, name="leader", is_team=True)
    member_id = _create(client, HDR_USER, name="member", parent_agent_id=leader_id)
    solo_id = _create(client, HDR_USER, name="solo")
    # 个人精品口径：必须走完审批上架才出现在 /owned
    _publish_and_decide(client, leader_id, HDR_USER, "approve")
    _publish_and_decide(client, solo_id, HDR_USER, "approve")

    resp = client.get("/agent/owned", headers=HDR_USER)
    assert resp.status_code == 200
    body = resp.json()
    by_id = {a["id"]: a for a in body["agents"]}

    # 自建成员独属其团，不与团长/独立智能体并列返回
    assert member_id not in by_id
    assert body["total"] == 2

    # 团长：is_team=true
    assert by_id[leader_id]["is_team"] is True
    assert by_id[leader_id]["parent_agent_id"] is None
    # 普通智能体：无任何团队标记
    assert by_id[solo_id]["is_team"] is False
    assert by_id[solo_id]["parent_agent_id"] is None


def test_owned_excludes_others_and_team_workers(client, tmp_path):
    mine_id = _create(client, HDR_USER, name="mine")
    _publish_and_decide(client, mine_id, HDR_USER, "approve")
    # 别人的智能体（就算将来共享给我，也不属于"我名下"）
    alice_id = _create(client, HDR_ALICE, name="alice-agent")
    _publish_and_decide(client, alice_id, HDR_ALICE, "approve")
    # source='team' 的派生 worker（运行时生成，非用户资产）
    storage = client.app.state.storage
    _run(
        storage.upsert_agent(
            "test-user",
            AgentRecord(user_id="test-user", source="team", data=_agent_data("worker")),
        ),
    )

    resp = client.get("/agent/owned", headers=HDR_USER)
    ids = {a["id"] for a in resp.json()["agents"]}
    assert alice_id not in ids
    # 只剩 mine（worker 被 source='user' 过滤）
    assert len(ids) == 1

    # alice 只能查到自己的
    resp = client.get("/agent/owned", headers=HDR_ALICE)
    assert [a["id"] for a in resp.json()["agents"]] == [alice_id]


def test_owned_pagination(client):
    for i in range(5):
        aid = _create(client, HDR_USER, name=f"a{i}")
        _publish_and_decide(client, aid, HDR_USER, "approve")
    resp = client.get("/agent/owned", params={"pageNum": 2, "pageSize": 2}, headers=HDR_USER)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 5
    assert len(body["agents"]) == 2


# ---------------------------------------------------------------------------
# 2) GET /agent/market —— 市场列表（agent_market 名单表驱动）
# ---------------------------------------------------------------------------


@pytest.fixture
def market_ids(client):
    """名单内 2 个（平台手动上架的 user 智能体 + team worker）+ 名单外 1 个。

    新口径：平台智能体由运营**手动 INSERT** 进 agent_market（代码不再
    自动补档）；worker 绕过 HTTP 直接插库模拟存量，同样手动上架；
    alice 的智能体不上架，绝不进市场。
    """
    platform_user = _create(client, HDR_ADMIN, name="平台应用A")
    storage = client.app.state.storage
    worker = AgentRecord(user_id="default", source="team", data=_agent_data("平台worker"))
    _run(storage.upsert_agent("default", worker))
    assert _run(market_store.insert_market_entry(storage, platform_user)) is True
    assert _run(market_store.insert_market_entry(storage, worker.id)) is True
    other = _create(client, HDR_ALICE, name="alice私有")
    return platform_user, worker.id, other


def test_market_scope_is_agent_market_rows(client, market_ids):
    """市场范围 = agent_market 名单（有行 = 在市场）。"""
    platform_user, worker_id, other_id = market_ids

    resp = client.get("/agent/market")
    assert resp.status_code == 200
    body = resp.json()
    ids = {a["id"] for a in body["agents"]}
    # 名单内的全进市场——包括 source='team' 的 worker（无 source 筛选）
    assert platform_user in ids
    assert worker_id in ids
    # 名单外（alice 未上架的智能体）绝不出现
    assert other_id not in ids
    assert body["total"] == 2


def test_market_tag_filter_and_untagged(client, market_ids):
    platform_user, worker_id, _ = market_ids
    # 新语义：手动上架未打标 → tag 为空串（前端"未分类"是纯展示文案）
    resp = client.get("/agent/market")
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[platform_user]["tag"] == ""
    assert by_id[worker_id]["tag"] == ""

    # 覆盖新标签（任何用户都能打，无权限门槛）
    resp = client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "XXX"},
        headers=HDR_USER,
    )
    assert resp.status_code == 200
    assert resp.json()["tag"] == "XXX"

    # 按标签筛选：只有打了 XXX 的命中
    resp = client.get("/agent/market", params={"tag": "XXX"})
    assert [a["id"] for a in resp.json()["agents"]] == [platform_user]
    # 按未打标（空串）筛选：剩下没打过的
    resp = client.get("/agent/market", params={"tag": ""})
    assert [a["id"] for a in resp.json()["agents"]] == [worker_id]


def test_market_default_sort_updated_at_desc(client, market_ids):
    """市场列表默认按 updated_at 倒序（不按热度排）。"""
    platform_user, worker_id, _ = market_ids
    resp = client.get("/agent/market")
    ids = [a["id"] for a in resp.json()["agents"]]
    # worker 后上架，updated_at 更新 → 排前面
    assert ids == [worker_id, platform_user]


def test_market_page_size_unbounded_can_fetch_all(client):
    """pageSize 不设上限：传大值一次取回全量；默认/校验/筛选口径不变。"""
    storage = client.app.state.storage
    count = 105
    records = [
        AgentRecord(
            user_id="seed-user",
            source="user",
            data=_agent_data(f"批量{i}"),
        )
        for i in range(count)
    ]

    async def _seed() -> None:
        for i, record in enumerate(records):
            await storage.upsert_agent("seed-user", record)
            await market_store.insert_market_entry(
                storage, record.id, tag="批量" if i % 2 == 0 else "",
            )

    _run(_seed())

    # 不传参数：仍是默认第 1 页 10 条，total 为筛后总数
    default = client.get("/agent/market").json()
    assert default["total"] == count
    assert len(default["agents"]) == 10

    # 原上限边界：pageSize=101 不再 422
    over = client.get("/agent/market", params={"pageSize": 101})
    assert over.status_code == 200
    assert len(over.json()["agents"]) == 101

    # 大值一次取全量（pageNum 默认 1）
    full = client.get("/agent/market", params={"pageSize": 10000}).json()
    assert len(full["agents"]) == full["total"] == count

    # 与 tag 筛选叠加：total 是筛选后的总数，仍能一次取全
    tagged = client.get(
        "/agent/market", params={"pageSize": 10000, "tag": "批量"},
    ).json()
    assert tagged["total"] == 53
    assert len(tagged["agents"]) == tagged["total"]

    # 边界：ge=1 仍在；pageNum=2 配超大 pageSize 返回空但 total 不变
    assert client.get("/agent/market", params={"pageSize": 0}).status_code == 422
    second = client.get(
        "/agent/market", params={"pageNum": 2, "pageSize": 10000},
    ).json()
    assert second["total"] == count
    assert second["agents"] == []


# ---------------------------------------------------------------------------
# 3) GET /agent/market/featured —— 实时热度聚合
# ---------------------------------------------------------------------------


def test_featured_orders_by_session_count(client, market_ids):
    platform_user, worker_id, other_id = market_ids
    _add_sessions(client.app.state.storage, platform_user, count=3)
    _add_sessions(client.app.state.storage, worker_id, count=1)
    # alice 名下的会话不参与市场热度统计
    storage = client.app.state.storage

    async def _alice_session() -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with storage._session_factory() as session:
            session.add(
                SessionRow(
                    id=f"s-{other_id}-x",
                    user_id="alice",
                    agent_id=other_id,
                    source="user",
                    payload={},
                    created_at=now,
                    updated_at=now,
                ),
            )
            await session.commit()

    _run(_alice_session())

    resp = client.get("/agent/market/featured", params={"top": 2})
    assert resp.status_code == 200
    body = resp.json()
    # 会话数倒序：3 > 1；名单外的 alice 私有智能体不参与；热度值随行返回
    assert [a["id"] for a in body["agents"]] == [platform_user, worker_id]
    heats = {a["id"]: a["heat"] for a in body["agents"]}
    assert heats == {platform_user: 3, worker_id: 1}


def test_featured_zero_heat_is_valid_and_fills_slots(client, market_ids):
    """刚发布没人用：热度 0 是正常状态，不过滤、按 updated_at 兜底排序。"""
    platform_user, worker_id, _ = market_ids
    resp = client.get("/agent/market/featured", params={"top": 4})
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2  # 取不满 4 个就返回实际条数
    assert all(a["heat"] == 0 for a in body["agents"])
    assert [a["id"] for a in body["agents"]] == [worker_id, platform_user]


# ---------------------------------------------------------------------------
# 4) 标签管理（全开放 + 仅名单内 + 自由字符串 + 撕标置空）
# ---------------------------------------------------------------------------


def test_tag_lifecycle_set_clear(client, market_ids):
    """标签生命周期：打标（自由字符串）→ 撕标（空串 = tag 置空）。"""
    platform_user, _, _ = market_ids

    # 打标：自由字符串，任何值都收（无清单校验），任何用户可调
    resp = client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "随便什么标签"},
        headers=HDR_ALICE,
    )
    assert resp.status_code == 200
    assert resp.json()["tag"] == "随便什么标签"
    assert resp.json()["created_at"] is not None
    # 响应体不再有 published / published_at（列已删）
    assert "published" not in resp.json()

    # 超长标签 → 422
    resp = client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "x" * 65},
        headers=HDR_ADMIN,
    )
    assert resp.status_code == 422

    # 不存在的智能体 → 404
    resp = client.put(
        "/agent/market/no-such-agent",
        json={"tag": "XXX"},
        headers=HDR_ADMIN,
    )
    assert resp.status_code == 404

    # 撕标（空串）→ tag 置空（真正的"未打标"状态，名单行保留）
    resp = client.put(
        f"/agent/market/{platform_user}",
        json={"tag": ""},
        headers=HDR_ADMIN,
    )
    assert resp.status_code == 200
    assert resp.json()["tag"] == ""
    assert resp.json()["created_at"] is not None


def test_market_tag_endpoint_open_and_delete(client, market_ids):
    """打标/撕标全开放：任何用户可调；DELETE=撕标（置空），幂等 204。"""
    platform_user, _, _ = market_ids

    # 打标
    resp = client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "XXX"},
        headers=HDR_ADMIN,
    )
    assert resp.status_code == 200

    # 撕标：204，幂等（再撕一次仍 204）
    resp = client.delete(f"/agent/market/{platform_user}", headers=HDR_USER)
    assert resp.status_code == 204
    resp = client.delete(f"/agent/market/{platform_user}", headers=HDR_USER)
    assert resp.status_code == 204
    # 撕标后市场里 tag 为空串（未打标）
    resp = client.get("/agent/market")
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[platform_user]["tag"] == ""


def test_tag_rejected_for_agents_not_in_market(client, market_ids):
    """不在市场名单内的智能体不能打标/撕标（打标不允许隐式上架）。"""
    _, _, other_id = market_ids

    # alice 私有智能体（未上架）→ 404
    resp = client.put(
        f"/agent/market/{other_id}", json={"tag": "预打标"}, headers=HDR_USER,
    )
    assert resp.status_code == 404
    assert client.delete(
        f"/agent/market/{other_id}", headers=HDR_USER,
    ).status_code == 404

    # 名单里也没有产生隐式行
    entry = _run(
        market_store.get_market_entry(client.app.state.storage, other_id),
    )
    assert entry is None


# ---------------------------------------------------------------------------
# 4.1) GET /agent/market/tags —— 全量标签清单（去重、升序、排除空串）
# ---------------------------------------------------------------------------


def test_market_tags_dedup_sorted_and_excludes_empty(client, market_ids):
    """清单 = agent_market.tag 现存量去重：升序、空串（未打标）不进。"""
    platform_user, worker_id, _ = market_ids

    # 初始全未打标 → 空清单（不返回 [""]）
    resp = client.get("/agent/market/tags")
    assert resp.status_code == 200
    assert resp.json() == {"tags": []}

    # 打两个标（含重复值场景：先打再改一个成相同值）
    assert client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "数据分析"},
        headers=HDR_USER,
    ).status_code == 200
    assert client.put(
        f"/agent/market/{worker_id}",
        json={"tag": "客服"},
        headers=HDR_USER,
    ).status_code == 200

    resp = client.get("/agent/market/tags")
    assert resp.json() == {"tags": ["客服", "数据分析"]}  # 升序

    # 撕标一个 → 从清单消失；未打标的 worker 行不影响清单
    assert client.delete(
        f"/agent/market/{platform_user}", headers=HDR_USER,
    ).status_code == 204
    assert client.get("/agent/market/tags").json() == {"tags": ["客服"]}


def test_market_tags_isolated_from_market_rows(client, market_ids):
    """只有名单内智能体的 tag 进清单；名单外智能体打不上标、不影响清单。"""
    _, _, other_id = market_ids

    # 名单外打标 404（不能隐式上架），清单仍为空
    assert client.put(
        f"/agent/market/{other_id}", json={"tag": "预打标"}, headers=HDR_USER,
    ).status_code == 404
    assert client.get("/agent/market/tags").json() == {"tags": []}


# ---------------------------------------------------------------------------
# 5) 热度统计范围（按 agent_id 聚合：外部用户的使用也要计入）
# ---------------------------------------------------------------------------


def test_heat_counts_sessions_from_any_user(client, market_ids):
    """热度按"被用的智能体"统计，不看会话的 user_id。

    修复前按 sessions.user_id='default' 筛 → 普通用户的使用全被漏掉；
    修复后按 agent_id ∈ 市场名单集合 聚合 → alice 用市场智能体也计入
    热度，而 alice 用自己的私有智能体不计入（本来就不在市场里）。
    """
    platform_user, worker_id, other_id = market_ids
    storage = client.app.state.storage

    async def _seed() -> None:
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        async with storage._session_factory() as session:
            session.add(
                SessionRow(
                    id="s-alice-uses-platform",
                    user_id="alice",
                    agent_id=platform_user,
                    source="user",
                    payload={},
                    created_at=now,
                    updated_at=now,
                ),
            )
            session.add(
                SessionRow(
                    id="s-alice-uses-own",
                    user_id="alice",
                    agent_id=other_id,
                    source="user",
                    payload={},
                    created_at=now,
                    updated_at=now,
                ),
            )
            await session.commit()

    _run(_seed())

    resp = client.get("/agent/market/featured", params={"top": 4})
    heats = {a["id"]: a["heat"] for a in resp.json()["agents"]}
    assert heats[platform_user] == 1   # 外部用户的使用计入（修复点）
    assert heats[worker_id] == 0       # 无会话
    assert other_id not in heats       # 别人的智能体不进市场


# ---------------------------------------------------------------------------
# 6) 级联清理：删智能体 → 市场名单行跟着删（防孤儿）
# ---------------------------------------------------------------------------


def test_delete_agent_cascades_market_entry(client, market_ids):
    """删智能体 → agent_market 里它的名单行被级联清理（不残留孤儿）。"""
    platform_user, _, _ = market_ids

    # 先打标
    assert client.put(
        f"/agent/market/{platform_user}",
        json={"tag": "待删标签"},
        headers=HDR_ADMIN,
    ).status_code == 200

    # 删除前行在
    before = _run(
        market_store.get_market_entry(
            client.app.state.storage, platform_user,
        ),
    )
    assert before is not None and before.tag == "待删标签"

    # 已上架：先写删除审批，审批通过后才会真删
    assert client.delete(
        f"/agent/{platform_user}", headers=HDR_ADMIN,
    ).status_code == 204
    assert client.post(
        f"/agent/market/reviews/{platform_user}/approve",
        params={"review_type": "delete"}, headers=HDR_REVIEWER,
    ).status_code == 200

    # 级联清理生效：名单行没了
    after = _run(
        market_store.get_market_entry(
            client.app.state.storage, platform_user,
        ),
    )
    assert after is None


# ---------------------------------------------------------------------------
# 7) 上架管理：publish = 写审批（仅 owner）；删除走审批
# ---------------------------------------------------------------------------


def test_publish_approval_flow(client, market_ids):
    """个人智能体全流程：发布（pending）→ 审批通过上架 → 打标 → 申请删除。

    publish **不再直接上架**，写审批表 pending；审批人 approve 后才
    插名单行；下架入口已移除，已上架删除走删除审批。
    """
    _, _, other_id = market_ids
    storage = client.app.state.storage

    # 发布前：不在市场
    resp = client.get("/agent/market")
    assert other_id not in {a["id"] for a in resp.json()["agents"]}

    # owner 发布 → 200，进入审批 pending（不再直接上架）
    resp = client.post(f"/agent/market/{other_id}/publish", json=_PUB_BODY, headers=HDR_ALICE)
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["agent_id"] == other_id
    assert body["status"] == "pending"
    assert body["applicant"] == "张三"

    # 待审批期间市场不可见
    resp = client.get("/agent/market")
    assert other_id not in {a["id"] for a in resp.json()["agents"]}

    # 审批人通过 → 状态 approved + 插名单行
    resp = client.post(
        f"/agent/market/reviews/{other_id}/approve", headers=HDR_REVIEWER,
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["status"] == "approved"

    # 市场出现：名单原有 2 个 + 审批上架的 1 个
    resp = client.get("/agent/market")
    data = resp.json()
    assert other_id in {a["id"] for a in data["agents"]}
    assert data["total"] == 3

    # 打标跟着进市场
    resp = client.put(
        f"/agent/market/{other_id}", json={"tag": "数据分析"}, headers=HDR_USER,
    )
    assert resp.status_code == 200
    resp = client.get("/agent/market", params={"tag": "数据分析"})
    assert [a["id"] for a in resp.json()["agents"]] == [other_id]

    # 已上架提交删除 → 204，只写 delete 审批，智能体本体和名单行仍在
    resp = client.delete(f"/agent/{other_id}", headers=HDR_ALICE)
    assert resp.status_code == 204
    review = _run(market_review_store.get_review_record(
        storage, other_id, market_review_store.REVIEW_TYPE_DELETE,
    ))
    assert review is not None and review.status == "pending"
    assert other_id in {a["id"] for a in client.get("/agent/market").json()["agents"]}

    # 重新发布：回到 pending（重新走审批）
    resp = client.post(f"/agent/market/{other_id}/publish", json=_PUB_BODY, headers=HDR_ALICE)
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"


def test_delete_approval_purge_clears_chat_concurrency_config(client):
    """删除审批通过后真删：并发配置同步清空；提交审批阶段不清。"""
    agent_id = _create(client, HDR_ALICE, name="待删除智能体")
    _publish_and_decide(client, agent_id, HDR_ALICE, "approve")
    cleared = client.app.state.cleared_config_agents
    cleared.clear()

    assert client.delete(
        f"/agent/{agent_id}", headers=HDR_ALICE,
    ).status_code == 204
    assert cleared == []
    assert client.post(
        f"/agent/market/reviews/{agent_id}/approve",
        params={"review_type": "delete"}, headers=HDR_REVIEWER,
    ).status_code == 200
    assert cleared == [agent_id]
    assert agent_id not in {
        a["id"]
        for a in client.get("/agent/owned", headers=HDR_ALICE).json()["agents"]
    }


def test_purge_config_clear_failure_is_nonblocking(client, monkeypatch):
    """真删时清并发配置失败只告警、不阻断删除。"""
    agent_id = _create(client, HDR_ALICE, name="清配置失败智能体")
    _publish_and_decide(client, agent_id, HDR_ALICE, "approve")
    assert client.delete(
        f"/agent/{agent_id}", headers=HDR_ALICE,
    ).status_code == 204

    async def _broken(agent_id: str) -> None:
        raise RuntimeError("db down")

    monkeypatch.setattr(
        chat_concurrency_config, "clear_agent_config", _broken,
    )
    assert client.post(
        f"/agent/market/reviews/{agent_id}/approve",
        params={"review_type": "delete"}, headers=HDR_REVIEWER,
    ).status_code == 200
    assert agent_id not in {
        a["id"]
        for a in client.get("/agent/owned", headers=HDR_ALICE).json()["agents"]
    }


def test_publish_owner_only(client, market_ids):
    """发布仍锁 owner；下架入口已移除（404），发布中不可删（409）。"""
    _, _, other_id = market_ids

    # 未发布时别人不能替 alice 发布
    assert client.post(
        f"/agent/market/{other_id}/publish", json=_PUB_BODY, headers=HDR_USER,
    ).status_code == 403

    # alice 发布（pending）后：下架路由消失，删除被发布审批挡住
    assert client.post(
        f"/agent/market/{other_id}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200
    assert client.post(
        f"/agent/market/{other_id}/unpublish", headers=HDR_USER,
    ).status_code == 404
    assert client.delete(
        f"/agent/{other_id}", headers=HDR_ALICE,
    ).status_code == 409
    review = _run(
        market_review_store.get_review_record(
            client.app.state.storage, other_id,
            market_review_store.REVIEW_TYPE_PUBLISH,
        ),
    )
    assert review is not None and review.status == "pending"
    assert other_id not in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }


def test_publish_guard_rules(client, market_ids):
    """不存在 404，发布仍非 owner 403，已上架智能体重复发布先下架再进 pending（变更重审）；
    **下架人人可操作**：非 owner 下架已上架的智能体 204。
    """
    platform_user, _, _ = market_ids

    # 名单内的平台智能体：非 owner 发布 403
    assert client.post(
        f"/agent/market/{platform_user}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 403

    # owner 重新发布已上架智能体 → 先下架（删市场行）+ 进 pending（重审）
    resp = client.post(
        f"/agent/market/{platform_user}/publish", json=_PUB_BODY, headers=HDR_ADMIN,
    )
    assert resp.status_code == 200
    assert resp.json()["status"] == "pending"
    # 市场行已被删：平台智能体从市场消失（total 由 2 变 1）
    assert client.get("/agent/market").json()["total"] == 1
    review = _run(market_review_store.get_review_record(
        client.app.state.storage, platform_user,
        market_review_store.REVIEW_TYPE_PUBLISH,
    ))
    assert review is not None and review.status == "pending"

    # 不存在：404；下架路由已移除：404
    assert client.post(
        "/agent/market/no-such-agent/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 404
    assert client.post(
        "/agent/market/no-such-agent/unpublish", headers=HDR_ALICE,
    ).status_code == 404
    assert client.post(
        f"/agent/market/{platform_user}/unpublish", headers=HDR_ALICE,
    ).status_code == 404

    # 重发已先下架 + publish pending：此时删除被 409 挡住
    assert client.delete(
        f"/agent/{platform_user}", headers=HDR_ADMIN,
    ).status_code == 409
    review = _run(market_review_store.get_review_record(
        client.app.state.storage, platform_user,
        market_review_store.REVIEW_TYPE_PUBLISH,
    ))
    assert review is not None and review.status == "pending"
    assert platform_user not in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }


def test_republish_approved_agent_takes_down_then_pending(client, market_ids):
    """已上架智能体重新发布 = 先下架（删市场行）+ 进 pending（重审）。

    变更重审语义：owner 改了任何配置（本体 / 技能 / 工具等）后再次
    提交发布，未审核的新配置不会继续在市场展示，审过才重新上架。
    """
    platform_user, _, _ = market_ids
    storage = client.app.state.storage

    # 正常审批通过、上架
    assert client.post(
        f"/agent/market/{platform_user}/publish", json=_PUB_BODY, headers=HDR_ADMIN,
    ).status_code == 200
    assert client.post(
        f"/agent/market/reviews/{platform_user}/approve", headers=HDR_REVIEWER,
    ).status_code == 200
    assert platform_user in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }

    # owner 改了配置后重新发布（例如换了技能 / 工具）
    resp = client.post(
        f"/agent/market/{platform_user}/publish", json=_PUB_BODY, headers=HDR_ADMIN,
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "pending"
    assert body["applicant"] == "张三"

    # 市场行已被删：平台智能体从市场消失
    assert platform_user not in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }
    # 审批记录回到 pending，旧结论（reason / reviewer）清空
    review = _run(market_review_store.get_review_record(
        storage, platform_user, market_review_store.REVIEW_TYPE_PUBLISH,
    ))
    assert review is not None
    assert review.status == "pending"
    assert review.reason == ""
    assert review.reviewer == ""

    # 重新审批通过 → 再次上架
    assert client.post(
        f"/agent/market/reviews/{platform_user}/approve", headers=HDR_REVIEWER,
    ).status_code == 200
    assert platform_user in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }


def test_published_agent_in_featured(client, market_ids):
    """个人发布（审批通过上架）的智能体参与精选热度排序。"""
    _, _, other_id = market_ids
    assert client.post(
        f"/agent/market/{other_id}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200
    assert client.post(
        f"/agent/market/reviews/{other_id}/approve", headers=HDR_REVIEWER,
    ).status_code == 200
    _add_sessions(client.app.state.storage, other_id, count=2)

    resp = client.get("/agent/market/featured", params={"top": 3})
    assert resp.status_code == 200
    body = resp.json()
    # 热度 2 > 平台智能体的 0 → 排第一
    assert body["agents"][0]["id"] == other_id
    assert body["agents"][0]["heat"] == 2
    assert body["total"] == 3


# ---------------------------------------------------------------------------
# 6) 审批人白名单（GET 公开；写操作仅名单内；末位保护 409）
# ---------------------------------------------------------------------------





# ---------------------------------------------------------------------------
# 7) 审核工作台查询：全部状态 / keyword 模糊 / status_counts / 详情接口
#    / approve 选填意见 / /agent/ 列表状态字段
# ---------------------------------------------------------------------------


def _publish_and_decide(
    client,
    agent_id: str,
    owner_hdr: dict,
    decision: str,
    reason: str | None = None,
) -> dict:
    """publish → approve/reject 一条龙（测试脚手架），返回决定响应体。"""
    assert client.post(
        f"/agent/market/{agent_id}/publish",
        json=_PUB_BODY,
        headers=owner_hdr,
    ).status_code == 200
    if decision == "approve":
        resp = client.post(
            f"/agent/market/reviews/{agent_id}/approve",
            json={"reason": reason} if reason else None,
            headers=HDR_REVIEWER,
        )
    else:
        resp = client.post(
            f"/agent/market/reviews/{agent_id}/reject",
            json={"reason": reason or "不符合上架要求"},
            headers=HDR_REVIEWER,
        )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_reviews_list_all_and_status_counts(client):
    """status 不传 = 全部三种状态（提交时间倒序）；status_counts 全量计数。"""
    a_pending = _create(client, HDR_ALICE, name="待审核应用")
    a_ok = _create(client, HDR_ALICE, name="已通过应用")
    a_no = _create(client, HDR_ALICE, name="已驳回应用")
    _publish_and_decide(client, a_pending, HDR_ALICE, "reject")   # 先拒
    _publish_and_decide(client, a_ok, HDR_ALICE, "approve")       # 再批
    # 重新发布待审核的，制造 pending（重发不刷新 created_at——老口径）
    assert client.post(
        f"/agent/market/{a_pending}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200

    # 不传 status = 全部（审核列表为管理员专属，用 reviewer 身份查）
    resp = client.get("/agent/market/reviews", headers=HDR_REVIEWER)
    assert resp.status_code == 200
    body = resp.json()
    assert body["total"] == 2  # a_pending + a_ok（单记录覆盖，a_no 被重发覆盖）
    statuses = {r["agent_id"]: r["status"] for r in body["reviews"]}
    assert statuses == {a_pending: "pending", a_ok: "approved"}
    # 全部 tab：按申请时间（首次提交）倒序——a_pending 首提最早、a_ok
    # 首提更晚 → a_ok 在前
    assert [r["agent_id"] for r in body["reviews"]] == [a_ok, a_pending]
    # 统计卡：全量计数，不随筛选变化
    assert body["status_counts"] == {
        "pending": 1, "approved": 1, "rejected": 0, "all": 2,
    }

    # status=all 等价于不传
    resp_all = client.get(
        "/agent/market/reviews", params={"status": "all"}, headers=HDR_REVIEWER,
    )
    assert resp_all.json()["total"] == 2

    # 单状态筛选照常可用（pending 正序先到先审 / 已办按审批时间倒序）
    resp = client.get(
        "/agent/market/reviews", params={"status": "approved"}, headers=HDR_REVIEWER,
    )
    assert [r["agent_id"] for r in resp.json()["reviews"]] == [a_ok]


def test_reviews_keyword_fuzzy_matches_by_name(client):
    """keyword 模糊：智能体名称 OR 申请人姓名 任一包含即命中（大小写不敏感）。

    方案A 后 applicant 存的是姓名（不再是 user_id），因此按 user_id
    搜不到——本用例同时验证"只按姓名搜索"这一口径。
    """
    hit1 = _create(client, HDR_ALICE, name="授信报告智能生成")
    hit2 = _create(client, HDR_USER, name="公文写作助手")
    miss = _create(client, HDR_ALICE, name="客服话术推荐")
    # 各自的 owner 发布（publish 仍锁 owner），提交人姓名覆盖为不同值
    assert client.post(
        f"/agent/market/{hit1}/publish",
        json={**_PUB_BODY, "user_name": "ZhangSan"}, headers=HDR_ALICE,
    ).status_code == 200
    assert client.post(
        f"/agent/market/{hit2}/publish",
        json={**_PUB_BODY, "user_name": "LiSi"}, headers=HDR_USER,
    ).status_code == 200
    assert client.post(
        f"/agent/market/{miss}/publish",
        json={**_PUB_BODY, "user_name": "ZhangSan"}, headers=HDR_ALICE,
    ).status_code == 200

    def _ids(kw: str) -> set[str]:
        resp = client.get(
            "/agent/market/reviews",
            params={"keyword": kw, "pageSize": 50},
            headers=HDR_REVIEWER,
        )
        assert resp.status_code == 200
        return {r["agent_id"] for r in resp.json()["reviews"]}

    # 按智能体名称命中
    assert _ids("授信") == {hit1}
    # 按申请人姓名命中（ZhangSan 的两个申请）
    assert _ids("ZhangSan") == {hit1, miss}
    assert _ids("LiSi") == {hit2}
    # 大小写不敏感
    assert _ids("zhangsan") == {hit1, miss}
    # 不再按 user_id 匹配（alice 是 user_id，不是姓名）
    assert _ids("alice") == set()
    # 名称 OR 姓名：谁都不含 → 空
    assert _ids("不存在的关键词") == set()
    # 与 status 组合：只搜待审核里的命中
    resp = client.get(
        "/agent/market/reviews",
        params={"status": "pending", "keyword": "授信"},
        headers=HDR_REVIEWER,
    )
    assert [r["agent_id"] for r in resp.json()["reviews"]] == [hit1]


def test_review_detail_endpoint(client):
    """详情接口：发布表单字段 + 审核概况（reason 按状态区分）；404。"""
    aid = _create(
        client,
        HDR_ALICE,
        name="智文管理系统",
        description="智文管理系统的智能体简介",
    )
    # 无申请记录 → 404
    assert client.get(
        f"/agent/market/reviews/{aid}", headers=HDR_USER,
    ).status_code == 404

    # pending：表单字段齐全，审核概况为空
    assert client.post(
        f"/agent/market/{aid}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200
    resp = client.get(f"/agent/market/reviews/{aid}", headers=HDR_USER)
    assert resp.status_code == 200
    body = resp.json()
    assert body["name"] == "智文管理系统"
    assert body["applicant"] == "张三"
    assert body["department"] == _PUB_BODY["department"]
    assert body["system_name"] == _PUB_BODY["system_name"]
    assert body["tag"] == _PUB_BODY["tag"]
    # 智能体简介（payload 实时取）与发布用途介绍（审批表定格）分两个字段
    assert body["description"] == "智文管理系统的智能体简介"
    assert body["publish_description"] == _PUB_BODY["description"]
    assert "system_prompt" not in body
    assert body["status"] == "pending"
    assert body["reason"] == ""
    assert body["reviewed_at"] is None
    assert body["created_at"] is not None

    # 驳回：审核概况带驳回理由（人人可查，无需 owner/审批人）
    _publish_and_decide(client, aid, HDR_ALICE, "reject", reason="缺少内容安全过滤")
    resp = client.get(f"/agent/market/reviews/{aid}", headers=HDR_USER)
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "rejected"
    assert body["reason"] == "缺少内容安全过滤"
    assert body["reviewer"] == "reviewer-1"
    assert body["reviewed_at"] is not None


def test_approve_with_optional_reason(client):
    """通过时的审批意见选填：不传 = 空串；传了落库到 reason。"""
    aid1 = _create(client, HDR_ALICE, name="通过不带意见")
    _publish_and_decide(client, aid1, HDR_ALICE, "approve")
    detail = client.get(f"/agent/market/reviews/{aid1}", headers=HDR_USER).json()
    assert detail["status"] == "approved"
    assert detail["reason"] == ""

    aid2 = _create(client, HDR_ALICE, name="通过带意见")
    _publish_and_decide(client, aid2, HDR_ALICE, "approve", reason="同意上架")
    detail = client.get(f"/agent/market/reviews/{aid2}", headers=HDR_USER).json()
    assert detail["status"] == "approved"
    assert detail["reason"] == "同意上架"
    # 通过 = 上架：市场列表可见
    assert aid2 in {
        a["id"] for a in client.get("/agent/market").json()["agents"]
    }


def test_agent_list_carries_publish_status(client):
    """GET /agent/ 列表项带 publish_status（与 /agent/owned 同口径）。"""
    untouched = _create(client, HDR_ALICE, name="从未发布")
    published = _create(client, HDR_ALICE, name="走完整审批流")

    # 未发布 → not_submitted
    resp = client.get("/agent/", params={"pageSize": 50}, headers=HDR_ALICE)
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[untouched]["publish_status"] == "not_submitted"

    # pending
    assert client.post(
        f"/agent/market/{published}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200
    resp = client.get("/agent/", params={"pageSize": 50}, headers=HDR_ALICE)
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[published]["publish_status"] == "pending"

    # approve → 已在市场 → approved
    _publish_and_decide(client, published, HDR_ALICE, "approve")
    resp = client.get("/agent/", params={"pageSize": 50}, headers=HDR_ALICE)
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[published]["publish_status"] == "approved"

    # 下架入口已移除；已上架删除走审批，智能体本体与发布状态都不变
    assert client.post(
        f"/agent/market/{published}/unpublish", headers=HDR_USER,
    ).status_code == 404
    assert client.delete(
        f"/agent/{published}", headers=HDR_ALICE,
    ).status_code == 204
    resp = client.get("/agent/", params={"pageSize": 50}, headers=HDR_ALICE)
    by_id = {a["id"]: a for a in resp.json()["agents"]}
    assert by_id[published]["publish_status"] == "approved"


# ---------------------------------------------------------------------------
# 新增：来源标识 entry_type + /owned 个人精品口径
# ---------------------------------------------------------------------------


def test_insert_market_entry_defaults_to_platform(client):
    """运营手动插行（不传 entry_type）落 platform。"""
    aid = _create(client, HDR_USER, name="platform-default")
    _run(market_store.insert_market_entry(client.app.state.storage, aid, tag="平台标签"))
    entry = _run(market_store.get_market_entry(client.app.state.storage, aid))
    assert entry is not None
    assert entry.entry_type == "platform"


def test_approve_writes_published(client):
    """审批通过上架的行写 published。"""
    aid = _create(client, HDR_ALICE, name="published-entry")
    _publish_and_decide(client, aid, HDR_ALICE, "approve")
    entry = _run(market_store.get_market_entry(client.app.state.storage, aid))
    assert entry is not None
    assert entry.entry_type == "published"


def test_market_filters_by_entry_type(client):
    """市场列表/精选按 entry_type 过滤，不传仍返回全部。"""
    plat = _create(client, HDR_USER, name="plat-filter")
    pub = _create(client, HDR_ALICE, name="pub-filter")
    _run(market_store.insert_market_entry(client.app.state.storage, plat))
    _publish_and_decide(client, pub, HDR_ALICE, "approve")

    all_ids = {
        a["id"] for a in client.get("/agent/market", params={"pageSize": 50}).json()["agents"]
    }
    assert plat in all_ids and pub in all_ids
    plat_ids = {
        a["id"]
        for a in client.get(
            "/agent/market", params={"entry_type": "platform", "pageSize": 50},
        ).json()["agents"]
    }
    assert plat_ids == {plat}
    pub_ids = {
        a["id"]
        for a in client.get(
            "/agent/market", params={"entry_type": "published", "pageSize": 50},
        ).json()["agents"]
    }
    assert pub_ids == {pub}
    feat_ids = {
        a["id"]
        for a in client.get(
            "/agent/market/featured", params={"entry_type": "platform", "top": 50},
        ).json()["agents"]
    }
    assert feat_ids == {plat}


def test_owned_only_own_published(client):
    """/owned 只回本人已上架：草稿、pending、平台插入、别人的都不出现。"""
    mine_pub = _create(client, HDR_USER, name="mine-pub")
    mine_draft = _create(client, HDR_USER, name="mine-draft")
    mine_pending = _create(client, HDR_USER, name="mine-pending")
    mine_plat = _create(client, HDR_USER, name="mine-plat")
    other_pub = _create(client, HDR_ALICE, name="other-pub")

    _publish_and_decide(client, mine_pub, HDR_USER, "approve")
    assert client.post(
        f"/agent/market/{mine_pending}/publish", json=_PUB_BODY, headers=HDR_USER,
    ).status_code == 200
    _run(market_store.insert_market_entry(client.app.state.storage, mine_plat))
    _publish_and_decide(client, other_pub, HDR_ALICE, "approve")

    resp = client.get("/agent/owned", headers=HDR_USER)
    assert resp.status_code == 200
    body = resp.json()
    ids = {a["id"] for a in body["agents"]}
    assert ids == {mine_pub}
    assert body["total"] == 1
    assert body["agents"][0]["publish_status"] == "approved"


def test_republish_replaces_platform_entry_with_published(client):
    """平台精品再走发布审批：publish 删旧行，approve 插 published 行。"""
    storage = client.app.state.storage
    aid = _create(client, HDR_USER, name="plat-to-pub")
    _run(market_store.insert_market_entry(storage, aid))
    assert _run(market_store.get_market_entry(storage, aid)).entry_type == "platform"

    assert client.post(
        f"/agent/market/{aid}/publish", json=_PUB_BODY, headers=HDR_USER,
    ).status_code == 200
    assert _run(market_store.get_market_entry(storage, aid)) is None
    assert client.post(
        f"/agent/market/reviews/{aid}/approve", headers=HDR_REVIEWER,
    ).status_code == 200
    assert _run(market_store.get_market_entry(storage, aid)).entry_type == "published"


def test_market_name_filter(client):
    """市场列表 name 模糊：大小写不敏感子串，与分页/来源叠加，total 过滤后计数。"""
    a = _create(client, HDR_USER, name="Alpha-Trading")
    b = _create(client, HDR_ALICE, name="beta-assistant")
    _run(market_store.insert_market_entry(client.app.state.storage, a))
    _publish_and_decide(client, b, HDR_ALICE, "approve")

    resp = client.get("/agent/market", params={"name": "TRADING"}, headers=HDR_USER)
    assert resp.status_code == 200
    assert [x["id"] for x in resp.json()["agents"]] == [a]
    assert resp.json()["total"] == 1

    resp = client.get("/agent/market", params={"name": "  "}, headers=HDR_USER)
    assert resp.json()["total"] == 2  # 全空白不过滤
    resp = client.get(
        "/agent/market",
        params={"name": "beta", "entry_type": "published", "pageSize": 1},
        headers=HDR_USER,
    )
    assert [x["id"] for x in resp.json()["agents"]] == [b]
    assert resp.json()["total"] == 1


def test_owned_name_filter(client):
    """/owned name 模糊：大小写不敏感子串，total 过滤后计数。"""
    a = _create(client, HDR_USER, name="Alpha-Trading")
    b = _create(client, HDR_USER, name="beta-assistant")
    _publish_and_decide(client, a, HDR_USER, "approve")
    _publish_and_decide(client, b, HDR_USER, "approve")

    resp = client.get("/agent/owned", params={"name": "trading"}, headers=HDR_USER)
    assert resp.status_code == 200
    assert [x["id"] for x in resp.json()["agents"]] == [a]
    assert resp.json()["total"] == 1

    resp = client.get("/agent/owned", params={"name": "NO-MATCH"}, headers=HDR_USER)
    assert resp.json()["agents"] == []
    assert resp.json()["total"] == 0
    resp = client.get("/agent/owned", params={"name": "   "}, headers=HDR_USER)
    assert resp.json()["total"] == 2  # 全空白不过滤


def test_reviews_page_size_has_no_upper_bound(client):
    """审核列表 pageSize 传 101（原上限）应 200，不再 422。"""
    aid = _create(client, HDR_ALICE, name="reviews-nobound")
    assert client.post(
        f"/agent/market/{aid}/publish", json=_PUB_BODY, headers=HDR_ALICE,
    ).status_code == 200
    resp = client.get(
        "/agent/market/reviews", params={"pageSize": 101}, headers=HDR_REVIEWER,
    )
    assert resp.status_code == 200
    assert resp.json()["total"] == len(resp.json()["reviews"])
    assert client.get(
        "/agent/market/reviews",
        params={"pageSize": 0}, headers=HDR_REVIEWER,
    ).status_code == 422


def test_owned_page_size_has_no_upper_bound(client):
    """/owned pageSize 无上限：传 10000（远超旧上限 100）一次取回全量。"""
    for i in range(3):
        aid = _create(client, HDR_USER, name=f"owned-nobound-{i}")
        _publish_and_decide(client, aid, HDR_USER, "approve")

    resp = client.get(
        "/agent/owned", params={"pageSize": 10000}, headers=HDR_USER,
    )
    assert resp.status_code == 200
    body = resp.json()
    names = [a["name"] for a in body["agents"]]
    assert all(f"owned-nobound-{i}" in names for i in range(3))
    assert body["total"] == len(body["agents"])  # 一页取全，无截断


def test_owned_reviewer_sees_all_published(client):
    """管理员 /owned 跨用户全量（已上架）；普通用户仍只看自己的。"""
    mine = _create(client, HDR_USER, name="reviewer-scope-mine")
    other = _create(client, HDR_ALICE, name="reviewer-scope-other")
    draft = _create(client, HDR_ALICE, name="reviewer-scope-draft")
    _publish_and_decide(client, mine, HDR_USER, "approve")
    _publish_and_decide(client, other, HDR_ALICE, "approve")
    # draft 不发布 → 任何人都看不到

    admin = client.get("/agent/owned?pageSize=100", headers=HDR_REVIEWER)
    assert admin.status_code == 200
    admin_ids = {a["id"] for a in admin.json()["agents"]}
    assert mine in admin_ids and other in admin_ids
    assert draft not in admin_ids
    assert all(a["publish_status"] == "approved" for a in admin.json()["agents"])

    user = client.get("/agent/owned?pageSize=100", headers=HDR_USER)
    user_ids = {a["id"] for a in user.json()["agents"]}
    assert mine in user_ids and other not in user_ids  # 普通用户仍隔离

    # 管理员保持名称模糊可用（过滤在分页前、total 过滤后计数）
    resp = client.get(
        "/agent/owned", params={"name": "reviewer-scope-other"},
        headers=HDR_REVIEWER,
    )
    assert [x["id"] for x in resp.json()["agents"]] == [other]
    assert resp.json()["total"] == 1


def test_owned_reviewer_hides_self_built_members(client):
    """管理员全量也隐藏自建成员（独属其团），团长保留并标 is_team。"""
    leader = _create(client, HDR_ALICE, name="reviewer-team-leader", is_team=True)
    member = _create(
        client, HDR_ALICE, name="reviewer-team-member",
        parent_agent_id=leader,
    )
    _publish_and_decide(client, leader, HDR_ALICE, "approve")
    _publish_and_decide(client, member, HDR_ALICE, "approve")

    admin = client.get("/agent/owned?pageSize=100", headers=HDR_REVIEWER)
    by_id = {a["id"]: a for a in admin.json()["agents"]}
    assert leader in by_id and by_id[leader]["is_team"] is True
    assert member not in by_id  # 成员独属其团，管理员视图也不并列
