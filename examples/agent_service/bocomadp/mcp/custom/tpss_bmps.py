# -*- coding: utf-8 -*-
"""信托产品档案 MCP —— 无状态 HTTP 接入。

``McpRegistry.load_custom()`` 自动扫描本模块并注册导出的 ``MCPClient``
实例，无需修改 main.py，重启生效。注册后工具以
``mcp__tpss-bmps__getTrustProductProfileMcp`` 命名暴露给智能体。

服务地址形如 ``/TPSS.TPSS-BMPS.V-1.0/mcp``，按内网网关约定需带
``Jumpcloud-Env: BASE`` 头；``Content-Type`` / ``Accept`` 由 MCP SDK 的
streamable-http 传输自动带上，无需重复配置。
"""
from agentscope.mcp import MCPClient, HttpMCPConfig

tpss_bmps = MCPClient(
    name="tpss-bmps",
    mcp_config=HttpMCPConfig(
        url="http://tpbs-chn-slb-7083.bocomm.com:8096/TPSS.TPSS-BMPS.V-1.0/mcp",
        headers={
            "Jumpcloud-Env": "BASE",
        },
    ),
    is_stateful=False,
)
