"""MCP 子包：MCPClient 注册表 + custom/ 自动扫描。"""

from bocomadp.mcp.registry import McpRegistry

#: 内置记忆 MCP 的客户端名（工具名前缀 ``mcp__euvd-memory__``）。
#: 定义在这里作为单一真值来源：``custom/memory_mcp.py`` 用它注册，
#: 工具包装层与 workspace 白名单也引用同一份定义。
MEMORY_MCP_NAME = "euvd-memory"

#: 行内工具网关 MCP 的客户端名（工具名前缀
#: ``mcp__in-line-tool-gateway__``）。
IN_LINE_TOOL_GATEWAY_NAME = "in-line-tool-gateway"

#: zwbl-1 MCP 的客户端名（工具名前缀 ``mcp__zwbl-1__``）。
ZWBL_MCP_NAME = "zwbl-1"

#: MNITqueryCuslnfoOnline MCP 的客户端名（工具名前缀
#: ``mcp__MNITqueryCuslnfoOnline__``）。
MNIT_QUERY_CUSLNFO_ONLINE_NAME = "MNITqueryCuslnfoOnline"

#: 只在应用主进程内直连、不写入 workspace ``.mcp`` / 不经沙箱 MCP 网关的
#: MCP 名集合。这些客户端的请求头依赖当前 chat 请求（guwp-token）：
#: 注册到网关会在启动期无 token 的连通性校验里失败。它们改由
#: toolkit_whitelist 按 agent 白名单、每次 run 新建实例注入 Toolkit。
#:
#: 新增一个需要注入 guwp-token 的 MCP 只要两步：
#:   1) 在 ``custom/`` 下建 xxx.py，手写 ``build(guwp_token)`` 返回普通
#:      ``MCPClient``，并导出一个无 token 的描述实例供注册表扫描；
#:   2) 把名字加进本集合，并在 :func:`get_direct_mcp_builders` 里登记。
MAIN_PROCESS_DIRECT_MCP_NAMES: frozenset[str] = frozenset(
    {
        IN_LINE_TOOL_GATEWAY_NAME,
        ZWBL_MCP_NAME,
        MNIT_QUERY_CUSLNFO_ONLINE_NAME,
    },
)


def get_direct_mcp_builders() -> dict:
    """返回 ``name -> build(guwp_token) -> MCPClient`` 的工厂表。

    延迟导入：``custom/`` 模块会反向 import 本包的常量，必须等包初始化
    完成后再加载，避免循环导入。
    """
    from .custom.in_line_tool_gateway import build as build_in_line_gateway
    from .custom.mnit_query_cuslnfo_online import (
        build as build_mnit_query_cuslnfo_online,
    )
    from .custom.zwbl import build as build_zwbl

    return {
        IN_LINE_TOOL_GATEWAY_NAME: build_in_line_gateway,
        ZWBL_MCP_NAME: build_zwbl,
        MNIT_QUERY_CUSLNFO_ONLINE_NAME: build_mnit_query_cuslnfo_online,
    }


__all__ = [
    "McpRegistry",
    "MEMORY_MCP_NAME",
    "IN_LINE_TOOL_GATEWAY_NAME",
    "ZWBL_MCP_NAME",
    "MNIT_QUERY_CUSLNFO_ONLINE_NAME",
    "MAIN_PROCESS_DIRECT_MCP_NAMES",
    "get_direct_mcp_builders",
]
