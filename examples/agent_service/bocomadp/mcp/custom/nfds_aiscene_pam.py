# -*- coding: utf-8 -*-
"""智能场景 PAM MCP —— 无状态 HTTP 接入。

与 ``nfds_aiscene.py`` 是同一个服务的不同入口（``/pam/mcp``），
使用独立的客户端名，避免被注册表按同名去重。
``McpRegistry.load_custom()`` 自动扫描本模块并注册导出的 ``MCPClient``
实例，无需修改 main.py，重启生效。注册后工具以
``mcp__nfds-aiscene-pam__<tool>`` 命名暴露给智能体。

``Content-Type`` / ``Accept`` 由 MCP SDK 的 streamable-http 传输自动带上，
无需在配置里重复声明。
"""
from agentscope.mcp import MCPClient, HttpMCPConfig

nfds_aiscene_pam = MCPClient(
    name="nfds-aiscene-pam",
    mcp_config=HttpMCPConfig(
        url="http://fds-chn-slb-7012.bocomm.com:4000/NFDS.NFDS-AISCENE.V-1.0/pam/mcp",
    ),
    is_stateful=False,
)
