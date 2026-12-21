# -*- coding: utf-8 -*-
"""MNITqueryCuslnfoOnline MCP 定义测试（不发真实网络）。"""
from __future__ import annotations

from bocomadp.mcp import (
    MAIN_PROCESS_DIRECT_MCP_NAMES,
    MNIT_QUERY_CUSLNFO_ONLINE_NAME,
    get_direct_mcp_builders,
)
from bocomadp.mcp.custom.mnit_query_cuslnfo_online import (
    AGENT_KEY,
    MCP_URL,
    build,
    mnit_query_cuslnfo_online,
)


def test_mnit_query_cuslnfo_online_registered_as_direct_mcp():
    assert MNIT_QUERY_CUSLNFO_ONLINE_NAME == "MNITqueryCuslnfoOnline"
    assert MNIT_QUERY_CUSLNFO_ONLINE_NAME in MAIN_PROCESS_DIRECT_MCP_NAMES
    assert MNIT_QUERY_CUSLNFO_ONLINE_NAME in get_direct_mcp_builders()
    assert "packageKey=2048928f5f6142bbaccdd0658127b0ea" in MCP_URL
    assert AGENT_KEY == "9505639f-9c9a-44d2-ba3c-b4e673a99099"


def test_build_injects_current_guwp_token():
    client = build("  tok-1  ")
    assert client.name == MNIT_QUERY_CUSLNFO_ONLINE_NAME
    assert client.mcp_config.url == MCP_URL
    assert client.mcp_config.headers["agent-key"] == AGENT_KEY
    assert client.mcp_config.headers["guwp-token"] == "tok-1"


def test_build_without_token_is_description_only():
    assert "guwp-token" not in (mnit_query_cuslnfo_online.mcp_config.headers or {})
    assert mnit_query_cuslnfo_online.mcp_config.headers["agent-key"] == AGENT_KEY
