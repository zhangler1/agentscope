# -*- coding: utf-8 -*-
"""自配知识空间按 ``agent_id`` 共享读 的单元测试。

覆盖：

1. upsert 在同一事务里清理同 ``agent_id`` 的其它 ``user_id`` 行；
2. ``get_by_agent`` / ``delete_by_agent`` 的 SQL 口径；
3. 运行时工具只按 ``agent_id`` 读一次配置（读失败可识别）；
4. 身份传递链退休：ContextVar 与 enterprise 桥接删除。

``bocomadp.tools`` 在 Python 3.11（缺 ``typing.override``）不可导入
→ 相关用例跳过，进容器（3.12）跑。
"""
from __future__ import annotations

import asyncio
import types

import pytest

import bocomadp.agent_cross_search_config as store_mod
from bocomadp.agent_cross_search_config import AgentCrossSearchConfig


def _require_cross_search():
    try:
        import bocomadp.tools.cross_search as mod
    except Exception as exc:  # pragma: no cover - 3.11 缺 typing.override
        pytest.skip(f"bocomadp.tools 不可导入: {exc}")
    return mod


class _Result:
    def __init__(self, row=None, rowcount=0):
        self._row = row
        self.rowcount = rowcount

    def mappings(self):
        return self

    def first(self):
        return self._row


class _Conn:
    def __init__(self, capture):
        self._capture = capture

    async def execute(self, stmt, params=None):
        self._capture.append((str(stmt), params))
        return _Result()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class _Engine:
    """记录全部 SQL 的假引擎（begin / connect 共用一份记录）。"""

    def __init__(self, capture):
        self._capture = capture

    def begin(self):
        return _Conn(self._capture)

    def connect(self):
        return _Conn(self._capture)


def _use_engine(monkeypatch, capture):
    engine = _Engine(capture)
    monkeypatch.setattr(store_mod, "_engine", engine)
    monkeypatch.setattr(store_mod, "_initialized_for", engine)


def test_upsert_cleans_stale_rows_in_same_transaction(monkeypatch):
    """写入后同事务清理同 agent_id 其它 user_id 的行（防幽灵配置）。"""
    capture: list = []
    _use_engine(monkeypatch, capture)
    asyncio.run(
        store_mod.cross_search_config_upsert(
            "owner1", "a1", AgentCrossSearchConfig(user_code="owner1"),
        )
    )
    stmts = [s for s, _ in capture]
    insert_idx = next(i for i, s in enumerate(stmts) if "INSERT INTO" in s)
    delete_idx = next(i for i, s in enumerate(stmts) if "DELETE FROM" in s)
    assert insert_idx < delete_idx
    assert "user_id != :user_id" in stmts[delete_idx]
    assert capture[delete_idx][1] == {"agent_id": "a1", "user_id": "owner1"}


def test_get_by_agent_reads_latest_row(monkeypatch):
    """按 agent_id 读，历史多行取 updated_at 最近一行。"""
    capture: list = []
    _use_engine(monkeypatch, capture)
    result = asyncio.run(store_mod.cross_search_config_get_by_agent("a1"))
    assert result is None  # 假引擎返回空行 → miss
    stmt = next(s for s, _ in capture if "ORDER BY updated_at DESC" in s)
    assert "WHERE agent_id = :agent_id" in stmt


def test_delete_by_agent_removes_all_rows(monkeypatch):
    """按 agent_id 删全部行（不留残留行给运行时读到）。"""
    capture: list = []
    _use_engine(monkeypatch, capture)
    removed = asyncio.run(store_mod.cross_search_config_delete_by_agent("a1"))
    assert removed is False  # 假引擎 rowcount=0
    stmt = next(s for s, _ in capture if "DELETE FROM" in s)
    assert "WHERE agent_id = :agent_id" in stmt


def test_tool_impl_reads_config_once_by_agent(monkeypatch):
    """运行时工具按 agent_id 只读一次配置（mock 必须真被调用）。"""
    mod = _require_cross_search()
    calls = {"n": 0, "agent_id": ""}

    async def fake_get(agent_id):
        calls["n"] += 1
        calls["agent_id"] = agent_id
        return None

    async def fake_refs(agent_id):
        return []

    monkeypatch.setattr(mod, "cross_search_config_get_by_agent", fake_get)
    monkeypatch.setattr(mod, "cross_search_ref_list", fake_refs)
    monkeypatch.setattr(
        mod,
        "get_cross_search_config",
        lambda: types.SimpleNamespace(api_url="http://gw", caller="c"),
    )
    mod._current_agent_id.set("a1")
    result = asyncio.run(mod._cross_search_tool_impl("kw"))
    assert calls == {"n": 1, "agent_id": "a1"}
    assert "error" not in result  # 空分组不发网关，正常返回空列表


def test_config_read_distinguishes_miss_and_failed(monkeypatch):
    """读配置三态：命中 / 没配（miss）/ 读库失败（failed）。"""
    mod = _require_cross_search()

    async def hit(agent_id):
        return AgentCrossSearchConfig(user_code="u", space_code_list=["S1"])

    async def boom(agent_id):
        raise RuntimeError("db down")

    mod._current_agent_id.set("a1")
    monkeypatch.setattr(mod, "cross_search_config_get_by_agent", hit)
    cfg, err = asyncio.run(mod._get_agent_cross_search_config())
    assert err is None and cfg is not None and cfg.user_code == "u"

    monkeypatch.setattr(mod, "cross_search_config_get_by_agent", boom)
    cfg, err = asyncio.run(mod._get_agent_cross_search_config())
    assert cfg is None and err is not None and "db down" in err

    mod._current_agent_id.set("")
    cfg, err = asyncio.run(mod._get_agent_cross_search_config())
    assert cfg is None and err is None  # 无 agent_id → miss，不打库


def test_identity_transfer_chain_retired():
    """身份 ContextVar 与 set/get 已删除（避免误以为身份参与配置读取）。"""
    from bocomadp import knowledge_identity

    assert not hasattr(knowledge_identity, "set_current_identity")
    assert not hasattr(knowledge_identity, "get_current_identity")
    assert not hasattr(knowledge_identity, "_current_identity")


def test_enterprise_no_identity_bridge():
    """enterprise.py 不再桥接知识库身份，只注入 caller / agent_id。"""
    try:
        from bocomadp.tools import enterprise
    except Exception as exc:  # pragma: no cover - 3.11 缺 typing.override
        pytest.skip(f"bocomadp.tools 不可导入: {exc}")
    assert not hasattr(enterprise, "_cross_search_kb_identity")
    assert not hasattr(enterprise, "get_current_identity")
