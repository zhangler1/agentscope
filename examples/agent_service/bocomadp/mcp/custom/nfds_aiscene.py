# -*- coding: utf-8 -*-
"""智能场景 MCP —— 无状态 HTTP 接入。

McpRegistry.load_custom() 自动扫描本模块并注册导出的 MCPClient 实例，
工具以 mcp__nfds-aiscene__<tool> 命名暴露给智能体。
"""
from agentscope.mcp import MCPClient, HttpMCPConfig

nfds_aiscene = MCPClient(
    name="nfds-aiscene",
    mcp_config=HttpMCPConfig(
        url="http://fds-chn-slb-7012.bocomm.com:4000/NFDS.NFDS-AISCENE.V-1.0/mcp",
    ),
    is_stateful=False,
)
