# -*- coding: utf-8 -*-
"""知识库配置 → 检索工具自动放行 的单元测试。

覆盖：自配空间 / 引用登记空间 / 都没配 / 空空间列表 / 只填用户码、只填停用栏目、
只填标签（都不算配了）/ 查询异常降级，以及自动放行的工具名与运行时工具名一致。
"""
from __future__ import annotations

import asyncio
import types

from bocomadp.knowledge_space_autoload import knowledge_space_auto_tools


def _install(
    monkeypatch,
    config: object | None = None,
    refs: list | None = None,
    error: Exception | None = None,
) -> dict:
    """替换两个存储层读取函数，并记录调用次数（防止 patch 错目标假绿）。"""
    calls = {"get": 0, "list": 0}

    async def fake_get(agent_id: str):
        calls["get"] += 1
        if error is not None:
            raise error
        return config

    async def fake_list(agent_id: str):
        calls["list"] += 1
        if error is not None:
            raise error
        return refs or []

    monkeypatch.setattr(
        "bocomadp.agent_cross_search_config.cross_search_config_get_by_agent",
        fake_get,
    )
    monkeypatch.setattr(
        "bocomadp.agent_cross_search_ref.cross_search_ref_list",
        fake_list,
    )
    return calls


def test_not_configured_no_auto_tools(monkeypatch):
    """两张表都空 → 不自动放行任何工具。"""
    calls = _install(monkeypatch)
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()
    # mock 必须真的被走到（patch 错目标会假绿）
    assert calls == {"get": 1, "list": 1}


def test_own_space_enables_search_tool(monkeypatch):
    """自配空间表有空间码 → 自动放行 1 个工具。"""
    calls = _install(
        monkeypatch,
        config=types.SimpleNamespace(space_code_list=["SP0000123"]),
    )
    names = asyncio.run(knowledge_space_auto_tools("a1"))
    assert len(names) == 1
    assert calls["get"] == 1


def test_referenced_space_enables_search_tool(monkeypatch):
    """只配了引用登记的空间 → 同样自动放行。"""
    _install(monkeypatch, refs=[types.SimpleNamespace(space_code="SP0000456")])
    names = asyncio.run(knowledge_space_auto_tools("a1"))
    assert len(names) == 1


def test_empty_space_list_is_not_configured(monkeypatch):
    """空间码列表为空、也没有用户码 → 不算配了知识库。"""
    _install(
        monkeypatch,
        config=types.SimpleNamespace(user_code="", space_code_list=[]),
    )
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_user_code_only_is_not_configured(monkeypatch):
    """只填 user_code（没填空间码）**不算**配了知识库。

    user_code 只是报文里的身份字段（网关必填）；没有空间码时检索分组
    建不出来，不会发出任何请求，不该为此挂上检索工具。
    """
    _install(
        monkeypatch,
        config=types.SimpleNamespace(user_code="e2e", space_code_list=[]),
    )
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_disabled_team_space_column_is_not_configured(monkeypatch):
    """只填团队空间码（运行时已停用）→ 不算配了知识库。"""
    _install(
        monkeypatch,
        config=types.SimpleNamespace(
            user_code="",
            space_code_list=[],
            team_space_code_list=["TEAM001"],
        ),
    )
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_tag_only_is_not_configured(monkeypatch):
    """只填自定义标签（依附于空间码）→ 不算配了知识库。"""
    _install(
        monkeypatch,
        config=types.SimpleNamespace(
            user_code="",
            space_code_list=[],
            customized_tag_list=["tag1"],
        ),
    )
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_config_row_without_spaces_is_not_configured(monkeypatch):
    """配置行存在但所有检索入口都空 → 不算配了知识库。"""
    _install(
        monkeypatch,
        config=types.SimpleNamespace(
            user_code="",
            space_code_list=None,
            team_space_code_list=None,
            psnl_space_code_id=None,
            psnl_category_id_list=None,
        ),
    )
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_query_error_degrades_to_no_auto_tools(monkeypatch):
    """查询异常 → 按未配置处理，不抛异常（不影响智能体创建）。"""
    _install(monkeypatch, error=RuntimeError("db down"))
    assert asyncio.run(knowledge_space_auto_tools("a1")) == set()


def test_auto_tool_name_matches_runtime_tool_name(monkeypatch):
    """放行的工具名 = 检索工具的运行时名（跟随 ASCII 开关，不写死中文）。"""
    try:
        from bocomadp.tools.cross_search import cross_search_tool
    except Exception as exc:  # pragma: no cover - 工具模块不可导入时跳过
        import pytest

        pytest.skip(f"cross_search 工具模块不可导入: {exc}")

    _install(
        monkeypatch,
        config=types.SimpleNamespace(space_code_list=["SP0000123"]),
    )
    names = asyncio.run(knowledge_space_auto_tools("a1"))
    assert names == {getattr(cross_search_tool, "name", "")}
