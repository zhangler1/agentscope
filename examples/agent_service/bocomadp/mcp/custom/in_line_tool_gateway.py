# -*- coding: utf-8 -*-
"""行内工具网关 MCP 定义（主进程直连，按请求注入 ``guwp-token``）。

每个需要 token 的 MCP 就在 ``custom/`` 下各写一个文件，手写自己的
``MCPClient(...)`` 构造——url、静态头各不相同，只有 ``guwp-token`` 由
chat 请求统一注入。新增同类 MCP 时照抄本文件的形状即可。

本模块导出两样东西：

- :func:`build` —— 工厂，接收当次 ``guwp-token``，返回一个**全新的普通
  ``MCPClient``**。每次 chat run 调一次，绝不缓存复用，否则不同用户的
  token 会串号。
- :data:`in_line_tool_gateway` —— 无 token 的描述实例，供
  ``McpRegistry.load_custom()`` 扫描（``GET /api/mcps``、
  ``PUT /agents/{id}/tools`` 展示与校验用）。**它绝不注入 Toolkit**，
  真正被注入的是 ``build(token)`` 的结果。

这些 MCP 登记在 ``MAIN_PROCESS_DIRECT_MCP_NAMES`` 中，**不进入 workspace
``.mcp``、不经沙箱 MCP 网关**，无论本地还是 K8s 模式都由应用主进程直连，
由 ``toolkit_whitelist`` 按 agent 手动白名单注入 Toolkit。
"""
from __future__ import annotations

from agentscope.mcp import HttpMCPConfig, MCPClient

from bocomadp.mcp import IN_LINE_TOOL_GATEWAY_NAME

#: 行内工具网关地址与静态凭证（按约定硬编码；本地 mock 与 uat 同路径）。
MCP_URL = (
    "http://127.0.0.1:8080/EAGP.EAGP-AGENT.V-1.0/mcp"
    "?packageKey=de3bd395546109607edf83e8366ff8a1"
)
AGENT_KEY = "b905e9a2-848c-4143-8585-af71ac31c6ac"
#: 网关对 initialize 之外的请求硬校验该头，取值必须为受支持版本。
TIMEOUT_SECONDS = 30.0


def build(guwp_token: str) -> MCPClient:
    """手写构造一个带当次 ``guwp-token`` 的普通 MCPClient。

    之后就是一个正常 MCP 对象：工具发现与调用都由框架原生的
    ``_create_http_client`` 完成，本模块不覆盖任何框架私有方法。

    Args:
        guwp_token: 当前 chat 请求的 token；为空时不带该请求头
            （描述实例用），避免把占位符或空值发给网关。
    """
    headers = {
        "agent-key": AGENT_KEY,
    }
    token = (guwp_token or "").strip()
    if token:
        headers["guwp-token"] = token

    return MCPClient(
        name=IN_LINE_TOOL_GATEWAY_NAME,
        mcp_config=HttpMCPConfig(
            url=MCP_URL,
            headers=headers,
            timeout=TIMEOUT_SECONDS,
        ),
        is_stateful=False,
        execution_timeout=TIMEOUT_SECONDS,
    )


#: 供注册表扫描的描述实例（无 token，只用于工具目录 / 白名单 API）。
in_line_tool_gateway = build("")


__all__ = [
    "MCP_URL",
    "AGENT_KEY",
    "build",
    "in_line_tool_gateway",
]
