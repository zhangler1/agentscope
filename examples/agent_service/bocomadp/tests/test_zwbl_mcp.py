# -*- coding: utf-8 -*-
"""zwbl MCP 定义测试（不发真实网络）。"""
from __future__ import annotations

from bocomadp.mcp import (
    MAIN_PROCESS_DIRECT_MCP_NAMES,
    ZWBL_MCP_NAME,
    get_direct_mcp_builders,
)
from bocomadp.mcp.custom.zwbl import AGENT_KEY, MCP_URL, build, zwbl


def test_zwbl_registered_as_main_process_direct_mcp():
    assert ZWBL_MCP_NAME == "zwbl-1"
    assert ZWBL_MCP_NAME in MAIN_PROCESS_DIRECT_MCP_NAMES
    assert ZWBL_MCP_NAME in get_direct_mcp_builders()
    assert "packageKey=6ac33cb959714eb18e14cd095e034cbf" in MCP_URL
    assert AGENT_KEY == "9505639f-9c9a-44d2-ba3c-b4e673a99099"


def test_build_injects_current_guwp_token():
    client = build("  tok-1  ")
    assert client.name == ZWBL_MCP_NAME
    assert client.mcp_config.url == MCP_URL
    assert client.mcp_config.headers["agent-key"] == AGENT_KEY
    assert client.mcp_config.headers["guwp-token"] == "tok-1"


def test_build_without_token_is_description_only():
    assert "guwp-token" not in (zwbl.mcp_config.headers or {})
    assert zwbl.mcp_config.headers["agent-key"] == AGENT_KEY
