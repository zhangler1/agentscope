# -*- coding: utf-8 -*-
"""zwbl MCP —— EAGP Agent 工具网关（主进程直连，按请求注入 guwp-token）。

与 ``in_line_tool_gateway.py`` 同属 EAGP Agent 网关：URL 固定、静态头为
``agent-key``，每次 chat run 从 ``/chat`` 请求头捕获的 token 动态注入
``guwp-token``。本模块导出：

- :func:`build` —— 接收当次 ``guwp-token``，返回一个全新的普通
  ``MCPClient``；绝不缓存复用，避免不同用户 token 串号。
- :data:`zwbl` —— 无 token 的描述实例，仅供 ``McpRegistry.load_custom()``
  扫描（工具目录 / 白名单 API 展示），不会注入 Toolkit。

该 MCP 已登记在 ``MAIN_PROCESS_DIRECT_MCP_NAMES``，不写 workspace ``.mcp``，
不经沙箱 MCP 网关；由 ``toolkit_whitelist`` 按 agent 白名单在每次 run 注入。
"""
from __future__ import annotations

from agentscope.mcp import HttpMCPConfig, MCPClient

from bocomadp.mcp import ZWBL_MCP_NAME
from .in_line_tool_gateway import AGENT_KEY, TIMEOUT_SECONDS

#: 生产/联调地址与 packageKey。
MCP_URL = (
    "http://12.244.131.228/EAGP.EAGP-AGENT.V-1.0/mcp"
    "?packageKey=6ac33cb959714eb18e14cd095e034cbf"
)


def build(guwp_token: str) -> MCPClient:
    """构造带当次 ``guwp-token`` 的 MCPClient。"""
    headers = {"agent-key": AGENT_KEY}
    token = (guwp_token or "").strip()
    if token:
        headers["guwp-token"] = token

    return MCPClient(
        name=ZWBL_MCP_NAME,
        mcp_config=HttpMCPConfig(
            url=MCP_URL,
            headers=headers,
            timeout=TIMEOUT_SECONDS,
        ),
        is_stateful=False,
        execution_timeout=TIMEOUT_SECONDS,
    )


#: 供注册表扫描的描述实例（无 token，仅用于目录展示）。
zwbl = build("")


__all__ = ["MCP_URL", "build", "zwbl"]
