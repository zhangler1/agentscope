# -*- coding: utf-8 -*-
"""深度研究「共用预配置智能体」P0 的单元测试。

覆盖三块：

1. 只读解析 helper（``reviewer_access.resolve_agent_owner_id``）：按
   agent_id 反查归属人，专家团 worker 不放开；
2. 知识库身份（``knowledge_identity.resolve_knowledge_identity``）：
   管理员 / 带 ``@kn`` / 不带 ``@kn`` 三种场景下"登记按谁读、参数取谁的
   配置"；
3. ``@kn`` 的登记校验：userCode 纠正 + 未登记丢弃；
4. 三个只读 GET 对非创建者放开、专家团仍 404。
"""
from __future__ import annotations

import asyncio
import types

import pytest

from bocomadp.reviewer_access import resolve_agent_owner_id


# --------------------------------------------------------------------------
# 假 storage：只需提供 `_engine.connect()` → `execute()` → `.first()`
# --------------------------------------------------------------------------
class _FakeResult:
    def __init__(self, row):
        self._row = row

    def first(self):
        return self._row


class _FakeConn:
    def __init__(self, row):
        self._row = row

    async def execute(self, stmt, params=None):
        return _FakeResult(self._row)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _FakeEngine:
    def __init__(self, row):
        self._row = row

    def connect(self):
        return _FakeConn(self._row)


class _FakeStorage:
    """只提供 owner 反查所需的 `_engine`。"""

    def __init__(self, row):
        self._engine = _FakeEngine(row)


def _fake_request(storage, tool_registry=None):
    return types.SimpleNamespace(
        app=types.SimpleNamespace(
            state=types.SimpleNamespace(
                storage=storage,
                tool_registry=tool_registry
                or types.SimpleNamespace(list_tools=lambda: []),
                mcp_registry=None,
            ),
        ),
    )


# --------------------------------------------------------------------------
# 1) 只读解析 helper
# --------------------------------------------------------------------------
def test_owner_id_resolved_for_user_agent():
    """普通智能体 → 返回真实归属人。"""
    storage = _FakeStorage(("owner1", "user"))
    assert asyncio.run(resolve_agent_owner_id(storage, "a1")) == "owner1"


def test_owner_id_none_for_team_worker():
    """专家团 worker（source='team'）→ 不放开（None）。"""
    storage = _FakeStorage(("owner1", "team"))
    assert asyncio.run(resolve_agent_owner_id(storage, "a1")) is None


def test_owner_id_none_when_agent_missing():
    """智能体不存在 → None（调用方按 404 处理）。"""
    storage = _FakeStorage(None)
    assert asyncio.run(resolve_agent_owner_id(storage, "a1")) is None


def test_owner_id_none_without_engine():
    """非 SQL 存储（无 `_engine`）→ None。"""
    assert asyncio.run(resolve_agent_owner_id(object(), "a1")) is None


def test_owner_id_none_for_empty_agent_id():
    """空 agent_id → None。"""
    storage = _FakeStorage(("owner1", "user"))
    assert asyncio.run(resolve_agent_owner_id(storage, "")) is None


# --------------------------------------------------------------------------
# 2) 知识库身份
# --------------------------------------------------------------------------
def _install_identity(monkeypatch, owner_id="owner1", reviewer=False):
    """替换归属人反查与管理员判定。"""
    from bocomadp import role_store

    async def fake_owner(storage, agent_id):
        return owner_id

    async def fake_has_role(user_id, role_key):
        return reviewer

    monkeypatch.setattr(
        "bocomadp.reviewer_access.resolve_agent_owner_id",
        fake_owner,
    )
    monkeypatch.setattr(role_store, "has_role", fake_has_role)


def test_identity_reviewer_reads_owner_registrations(monkeypatch):
    """管理员：登记与参数都按归属人。"""
    from bocomadp.knowledge_identity import resolve_knowledge_identity

    _install_identity(monkeypatch, owner_id="owner1", reviewer=True)
    ident = asyncio.run(
        resolve_knowledge_identity("caller1", "a1", has_request_refs=False),
    )
    assert ident.owner_id == "owner1"
    assert ident.registry_user_id == "owner1"
    assert ident.params_user_id == "owner1"


def test_identity_with_kn_reads_owner_registrations(monkeypatch):
    """普通用户带 @kn：登记与参数都按归属人。"""
    from bocomadp.knowledge_identity import resolve_knowledge_identity

    _install_identity(monkeypatch, owner_id="owner1", reviewer=False)
    ident = asyncio.run(
        resolve_knowledge_identity("caller1", "a1", has_request_refs=True),
    )
    assert ident.registry_user_id == "owner1"
    assert ident.params_user_id == "owner1"


def test_identity_without_kn_reads_caller_registrations(monkeypatch):
    """普通用户不带 @kn：登记按调用人自己，参数仍取归属人配置。"""
    from bocomadp.knowledge_identity import resolve_knowledge_identity

    _install_identity(monkeypatch, owner_id="owner1", reviewer=False)
    ident = asyncio.run(
        resolve_knowledge_identity("caller1", "a1", has_request_refs=False),
    )
    assert ident.registry_user_id == "caller1"
    assert ident.params_user_id == "owner1"


def test_identity_falls_back_to_caller_when_agent_unknown(monkeypatch):
    """智能体查不到归属人 → 全部退回调用人（存量行为）。"""
    from bocomadp.knowledge_identity import resolve_knowledge_identity

    _install_identity(monkeypatch, owner_id=None, reviewer=False)
    ident = asyncio.run(
        resolve_knowledge_identity("caller1", "a1", has_request_refs=True),
    )
    assert ident.owner_id == "caller1"
    assert ident.registry_user_id == "caller1"
    assert ident.params_user_id == "caller1"


# --------------------------------------------------------------------------
# 3) @kn 的登记校验（纠正 userCode / 丢弃未登记）
# --------------------------------------------------------------------------
try:
    from bocomadp.tools.cross_search import _resolve_request_refs
except Exception as exc:  # pragma: no cover - 工具模块不可导入时跳过
    _resolve_request_refs = None
    _CROSS_SEARCH_IMPORT_ERROR = exc


def _scope_config(user_code="", spaces=()):
    return types.SimpleNamespace(
        user_code=user_code,
        space_code_list=list(spaces),
    )


def _ref(owner_user_code, space_code):
    return types.SimpleNamespace(
        owner_user_code=owner_user_code,
        space_code=space_code,
    )


def _require_cross_search():
    if _resolve_request_refs is None:
        pytest.skip(
            f"cross_search 模块不可导入: {_CROSS_SEARCH_IMPORT_ERROR}",
        )
    return _resolve_request_refs


def test_kn_ref_group_kept_as_is():
    """引用组且 userCode 与登记一致 → 原样保留。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP1", "ownerX")],
        _scope_config(),
        [_ref("ownerX", "SP1")],
    )
    assert resolved == [("SP1", "ownerX")]


def test_kn_ref_group_user_code_corrected():
    """引用组但 userCode 填错 → 按登记纠正。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP1", "wrongUser")],
        _scope_config(),
        [_ref("ownerX", "SP1")],
    )
    assert resolved == [("SP1", "ownerX")]


def test_kn_self_group_user_code_corrected():
    """自配组 → 纠正为智能体配置的 user_code。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP1", "wrongUser")],
        _scope_config(user_code="ownerCode", spaces=["SP1"]),
        [],
    )
    assert resolved == [("SP1", "ownerCode")]


def test_kn_self_group_without_owner_user_code_kept():
    """自配组且配置里没有 user_code → 无权威值，不纠正（沿用前端值）。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP1", "caller1")],
        _scope_config(user_code="", spaces=["SP1"]),
        [],
    )
    assert resolved == [("SP1", "caller1")]


def test_kn_unregistered_space_dropped():
    """未登记的空间 → 整条丢弃（安全项）。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP_OTHER", "ownerX")],
        _scope_config(user_code="ownerCode", spaces=["SP1"]),
        [_ref("ownerX", "SP1")],
    )
    assert resolved == []


def test_kn_mixed_groups_only_registered_survive():
    """混合：登记内的保留并纠正，未登记的丢弃。"""
    fn = _require_cross_search()
    resolved = fn(
        [("SP1", "wrongUser"), ("SP_OTHER", "ownerX")],
        _scope_config(user_code="ownerCode", spaces=["SP1"]),
        [_ref("ownerX", "SP2")],
    )
    assert resolved == [("SP1", "ownerCode")]


# --------------------------------------------------------------------------
# 4) 三个只读 GET 对非创建者放开
# --------------------------------------------------------------------------
def test_get_cross_search_config_open_to_non_owner(monkeypatch):
    """普通用户读别人智能体的跨知识搜索配置 → 200，且按归属人取值。"""
    from bocomadp.agent_cross_search_config import AgentCrossSearchConfig
    from bocomadp.routers import agent_cross_search_config as mod

    seen: dict = {}

    async def fake_get(user_id, agent_id):
        seen["user_id"] = user_id
        return AgentCrossSearchConfig(user_code="ownerCode")

    monkeypatch.setattr(mod, "cross_search_config_get", fake_get)
    request = _fake_request(_FakeStorage(("owner1", "user")))
    result = asyncio.run(
        mod.get_agent_cross_search_config("a1", request, "caller1"),
    )
    assert seen["user_id"] == "owner1"
    assert result["configured"] is True
    assert result["config"]["user_code"] == "ownerCode"


def test_get_cross_search_refs_open_to_non_owner(monkeypatch):
    """普通用户读别人智能体的引用登记 → 200，且按归属人取值。"""
    from datetime import datetime

    from bocomadp.agent_cross_search_ref import RefSpaceItem
    from bocomadp.routers import agent_cross_search_refs as mod

    seen: dict = {}

    async def fake_list(user_id, agent_id):
        seen["user_id"] = user_id
        return [
            RefSpaceItem(
                user_id=user_id,
                agent_id=agent_id,
                owner_user_code="ownerX",
                space_code="SP1",
                space_name="空间1",
                created_at=datetime(2026, 12, 7, 10, 0, 0),
            ),
        ]

    monkeypatch.setattr(mod, "cross_search_ref_list", fake_list)
    request = _fake_request(_FakeStorage(("owner1", "user")))
    items = asyncio.run(mod.list_cross_search_refs("a1", request, "caller1"))
    assert seen["user_id"] == "owner1"
    assert items[0]["space_code"] == "SP1"
    assert items[0]["owner_user_code"] == "ownerX"


def test_get_agent_tools_open_to_non_owner():
    """普通用户读别人智能体的工具清单 → 200。"""
    from bocomadp.routers import agent_tools as mod

    request = _fake_request(_FakeStorage(("owner1", "user")))
    result = asyncio.run(mod.list_agent_tools("a1", request, "caller1"))
    assert result["agent_id"] == "a1"
    assert isinstance(result["tools"], list)


def test_readonly_gets_404_for_team_worker(monkeypatch):
    """专家团 worker 的 agent_id → 三个 GET 全部 404。"""
    from fastapi import HTTPException

    from bocomadp.routers import (
        agent_cross_search_config as config_mod,
        agent_cross_search_refs as refs_mod,
        agent_tools as tools_mod,
    )

    request = _fake_request(_FakeStorage(("owner1", "team")))
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            config_mod.get_agent_cross_search_config("a1", request, "caller1"),
        )
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        asyncio.run(refs_mod.list_cross_search_refs("a1", request, "caller1"))
    assert exc.value.status_code == 404

    with pytest.raises(HTTPException) as exc:
        asyncio.run(tools_mod.list_agent_tools("a1", request, "caller1"))
    assert exc.value.status_code == 404
