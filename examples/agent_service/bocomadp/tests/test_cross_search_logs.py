# -*- coding: utf-8 -*-
"""混合搜索 CROSS_SEARCH_* 日志测试（mock 网关，不发真实网络）。"""
from __future__ import annotations

import asyncio
import json
import logging

import pytest

try:
    from bocomadp.tools import cross_search as cs
    from bocomadp.tools.cross_search import (
        AgentCrossSearchConfig,
        CrossSearchConfig,
        _cross_search_tool_impl,
    )
except Exception as exc:  # 本机 3.11 缺 typing.override 时整文件跳过
    cs = None
    _IMPORT_ERROR = exc

pytestmark = pytest.mark.skipif(
    cs is None,
    reason=f"bocomadp.tools 不可导入: {_IMPORT_ERROR if cs is None else ''}",
)

from bocomadp import agent_cross_search_config as _cfg_mod  # noqa: E402
from bocomadp import agent_cross_search_ref as _ref_mod  # noqa: E402
from bocomadp import knowledge_space_autoload as _autoload  # noqa: E402


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload
        self.status_code = 200

    def raise_for_status(self):
        return None

    @property
    def text(self):
        return json.dumps(self._payload, ensure_ascii=False)

    def json(self):
        return self._payload


class _FakeClient:
    def __init__(self, *args, **kwargs):
        self.payload = {"RSP_HEAD": {"TRAN_SUCCESS": "1"}, "RSP_BODY": {"result": {}}}

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def post(self, url, **kwargs):
        return _FakeResponse(self.payload)


@pytest.fixture(autouse=True)
def _reset_context():
    agent_tok = cs._current_agent_id.set("ag-log")
    user_tok = cs._current_user_id.set("alice")
    yield
    cs._current_agent_id.reset(agent_tok)
    cs._current_user_id.reset(user_tok)


@pytest.fixture
def gw_config(monkeypatch):
    cfg = CrossSearchConfig(
        api_url="http://gw/search.do",
        caller="VD001",
        headers={"Api-Key": "secret", "jumpcloud-ENV": "BASE"},
    )
    monkeypatch.setattr(cs, "get_cross_search_config", lambda: cfg)
    return cfg


def _patch_stores(monkeypatch, config, refs):
    async def _get_by_agent(agent_id):
        return config

    async def _ref_list(agent_id):
        return refs

    monkeypatch.setattr(cs, "cross_search_config_get_by_agent", _get_by_agent)
    monkeypatch.setattr(cs, "cross_search_ref_list", _ref_list)


def _records(caplog, name):
    return [r.getMessage() for r in caplog.records if name in r.getMessage()]


def test_config_miss_invoke_final_and_gateway_config_missing(
    gw_config, monkeypatch, caplog
):
    gw_config.api_url = ""  # 触发「配置缺失」类 ValueError
    _patch_stores(monkeypatch, None, [])
    with caplog.at_level(logging.INFO, logger="as"):
        result = asyncio.run(_cross_search_tool_impl("怎么改交易密码"))

    config_lines = _records(caplog, "CROSS_SEARCH_CONFIG")
    assert config_lines and "config_read=miss" in config_lines[0]
    invoke_lines = _records(caplog, "CROSS_SEARCH_INVOKE")
    assert invoke_lines and "keyword_len=" in invoke_lines[0]
    gateway = _records(caplog, "CROSS_SEARCH_ERROR_GATEWAY")
    assert gateway and "category=config_missing" in gateway[0]
    final_lines = _records(caplog, "CROSS_SEARCH_FINAL")
    assert final_lines and "error=1" in final_lines[0]
    assert '"error"' in result


def test_no_group_when_no_spaces(gw_config, monkeypatch, caplog):
    _patch_stores(monkeypatch, None, [])
    with caplog.at_level(logging.INFO, logger="as"):
        result = asyncio.run(_cross_search_tool_impl("q"))

    no_group = _records(caplog, "CROSS_SEARCH_NO_GROUP")
    assert no_group and "caller=alice" in no_group[0]
    assert not _records(caplog, "CROSS_SEARCH_GATEWAY_CALL")
    assert json.loads(result) == []


def test_full_chain_gateway_call_result_empty_final(
    gw_config, monkeypatch, caplog
):
    config = AgentCrossSearchConfig(user_code="u1", space_code_list=["SP1"])
    _patch_stores(monkeypatch, config, [])
    client = _FakeClient()
    monkeypatch.setattr(cs.httpx, "AsyncClient", lambda *a, **k: client)
    with caplog.at_level(logging.INFO, logger="as"):
        result = asyncio.run(_cross_search_tool_impl("q"))

    call = _records(caplog, "CROSS_SEARCH_GATEWAY_CALL")
    assert call and "user_code=u1" in call[0] and "spaces=['SP1']" in call[0]
    # headers 只打键名不打值
    assert "header_keys=Api-Key,jumpcloud-ENV" in call[0]
    assert "secret" not in call[0]
    res = _records(caplog, "CROSS_SEARCH_GATEWAY_RESULT")
    assert res and "trans_success=1" in res[0] and "hits=0" in res[0]
    empty = _records(caplog, "CROSS_SEARCH_EMPTY_RESULT")
    assert empty and "hits=0" in empty[0]
    final_lines = _records(caplog, "CROSS_SEARCH_FINAL")
    assert final_lines and "total=1 info=1 error=0" in final_lines[0]
    # 空结果返回占位条
    assert "未找到相关内容" in result


def test_gateway_rejection_reads_head_error_message(
    gw_config, monkeypatch, caplog
):
    # 必须有空间码才会发网关请求，才能验到 RESULT / ERROR_GATEWAY
    _patch_stores(
        monkeypatch,
        AgentCrossSearchConfig(user_code="u1", space_code_list=["SP1"]),
        [],
    )
    client = _FakeClient()
    client.payload = {
        "RSP_HEAD": {
            "TRAN_SUCCESS": "0",
            "PROCESS_STATUS_CODE": "9999",
            "ERROR_MESSAGE": "权限不足",
        },
        "RSP_BODY": {},
    }
    monkeypatch.setattr(cs.httpx, "AsyncClient", lambda *a, **k: client)
    with caplog.at_level(logging.INFO, logger="as"):
        result = asyncio.run(_cross_search_tool_impl("q"))

    res = _records(caplog, "CROSS_SEARCH_GATEWAY_RESULT")
    assert res and "error_message=权限不足" in res[0]
    gateway = _records(caplog, "CROSS_SEARCH_ERROR_GATEWAY")
    assert gateway and "category=gateway_rejected" in gateway[0]
    assert "权限不足" in gateway[0]
    final_lines = _records(caplog, "CROSS_SEARCH_FINAL")
    assert final_lines and "error=1" in final_lines[0]
    assert "权限不足" in result


def test_identity_log_has_no_registry_params(monkeypatch, caplog):
    import bocomadp.knowledge_identity as ki
    import bocomadp.reviewer_access as ra
    import bocomadp.role_store as rs

    async def _no_owner(storage, agent_id):
        return ""

    async def _not_reviewer(user_id, role):
        return False

    monkeypatch.setattr(ra, "resolve_agent_owner_id", _no_owner)
    monkeypatch.setattr(rs, "has_role", _not_reviewer)
    with caplog.at_level(logging.INFO, logger="as"):
        asyncio.run(ki.resolve_knowledge_identity("alice", "ag-log"))

    lines = _records(caplog, "CROSS_SEARCH_IDENTITY")
    assert lines and "caller=alice" in lines[0] and "owner=alice" in lines[0]
    assert "registry" not in lines[0] and "params" not in lines[0]


def test_autodetect_logs_enabled_and_disabled(monkeypatch, caplog):
    async def _none(agent_id):
        return None

    async def _empty(agent_id):
        return []

    async def _hit(agent_id):
        return AgentCrossSearchConfig(user_code="u1", space_code_list=["SP1"])

    monkeypatch.setattr(_cfg_mod, "cross_search_config_get_by_agent", _none)
    monkeypatch.setattr(_ref_mod, "cross_search_ref_list", _empty)
    with caplog.at_level(logging.INFO, logger="as"):
        assert _run(_autoload.knowledge_space_auto_tools("ag-log")) == set()
    assert any("enabled=no" in m for m in _records(caplog, "CROSS_SEARCH_AUTODETECT"))

    monkeypatch.setattr(_cfg_mod, "cross_search_config_get_by_agent", _hit)
    with caplog.at_level(logging.INFO, logger="as"):
        assert _run(_autoload.knowledge_space_auto_tools("ag-log"))
    assert any("enabled=yes" in m for m in _records(caplog, "CROSS_SEARCH_AUTODETECT"))


def _run(coro):
    return asyncio.run(coro)
