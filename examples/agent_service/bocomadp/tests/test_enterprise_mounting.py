# -*- coding: utf-8 -*-
"""enterprise.py 挂载开关测试。"""
from __future__ import annotations

import asyncio

from bocomadp.deerflow.custom_params import (
    reset_custom_params,
    set_custom_params,
)
from bocomadp.middleware.factory import build_enterprise_middlewares
from bocomadp.tools._naming import tool_name
from bocomadp.tools.enterprise import build_enterprise_tools
from bocomadp.tools.enterprise import usable_tool_names

# 工具名默认中文，设置 BOCOMADP_TOOL_ASCII_NAMES=1 后为 ASCII；
# 断言用 tool_name(...) 计算期望值，避免与开关耦合。
_CROSS = tool_name("跨知识搜索", "cross_search")
_GENERAL_RAW = tool_name("通用外数查", "general_raw_request_tool")
_VECTOR = tool_name("行内搜索", "vector_search")
_ONLINE = tool_name("联网搜索", "online_search")
_PERSONAL = tool_name("个人知识库搜索", "personal_search")
_PK_REQUEST = tool_name("个人知识库全文检索", "personal_knowledge_request")
_READ = tool_name("读取工具结果", "read_tool_result")
#: 通用企业工具（始终构建，不受 usableTools 收缩）
_UNIVERSAL = {_CROSS, _GENERAL_RAW, _ONLINE, _READ}


def _mount(params: dict | None) -> set[str]:
    token = set_custom_params(params or {})
    try:
        tools = asyncio.run(
            build_enterprise_tools("u1", "a1", "s1")
        )
        return {t.name for t in tools}
    finally:
        reset_custom_params(token)


#: 企业工具全集名（当前运行时形态），usableTools 全量名单。
_ALL_ENTERPRISE_NAMES: list[str] = [
    tool_name("通讯录查询", "contact_search"),
    tool_name("物理系统负责人查询", "physical_contact_search"),
    "query_internal_doc",
    "submit_it_ticket",
    tool_name("外数查", "raw_request_tool"),
    tool_name("通用外数查", "general_raw_request_tool"),
    "read_tool_result",
    tool_name("汇率查询", "exchange_rate"),
    tool_name("利率查询", "interest_rate"),
    tool_name("跨知识搜索", "cross_search"),
    tool_name("行内搜索", "vector_search"),
    tool_name("个人知识库搜索", "personal_search"),
    tool_name("个人知识库全文检索", "personal_knowledge_request"),
    tool_name("联网搜索", "online_search"),
]


def _mount_usable(params: dict | None) -> set[str]:
    """开关行为测试用：默认附带 usableTools 全量名单（名单模式）。"""
    merged = dict(params or {})
    merged.setdefault("usableTools", _ALL_ENTERPRISE_NAMES)
    return _mount(merged)


def test_default_mounts_cross_and_vector():
    names = _mount_usable({})
    assert _CROSS in names          # 始终挂载
    assert _GENERAL_RAW in names    # 与 cross_search 一致，始终构建
    assert _ONLINE in names         # 与 cross_search 一致，始终构建
    assert _VECTOR in names         # 默认挂载
    assert _PERSONAL not in names   # 默认不挂
    assert _PK_REQUEST in names     # 无条件挂载（可用性由 usableTools 控制）


def test_vector_switch_false_removes_vector_only():
    names = _mount_usable({"vector_search_switch": False})
    assert _CROSS in names          # cross_search 不受开关控制
    assert _VECTOR not in names


def test_online_mounts_without_switch():
    # 与 cross_search 一致：始终构建，不再依赖 online_search_switch
    assert _ONLINE in _mount_usable({})
    assert _ONLINE in _mount_usable({"online_search_switch": False})


def test_online_search_is_configurable_like_cross_search():
    # 进入可配置企业工具目录，且不再属于 agent-specific（可通过添加接口启用）
    from bocomadp.routers.agent_tools import (
        _is_agent_specific_tool,
        _resolve_configurable_name,
    )
    from bocomadp.tools.enterprise import _AGENT_SPECIFIC_CANONICAL
    from bocomadp.tools.enterprise_catalog import enterprise_tool_names

    names = enterprise_tool_names()
    assert _CROSS in names
    assert _ONLINE in names
    assert "online_search" not in _AGENT_SPECIFIC_CANONICAL

    configurable = set(names)
    # 中英文名都能被添加接口解析，且不再被 agent-specific 拦截
    assert _resolve_configurable_name("联网搜索", configurable) == _ONLINE
    assert _resolve_configurable_name("online_search", configurable) == _ONLINE
    assert not _is_agent_specific_tool(_ONLINE)


def test_general_raw_request_is_configurable_like_cross_search():
    # 通用外数查进入可配置目录，且不再属于 agent-specific；
    # 原“外数查”仍保持智能体专用，二者挂载方式不同。
    from bocomadp.routers.agent_tools import (
        _is_agent_specific_tool,
        _resolve_configurable_name,
    )
    from bocomadp.tools.enterprise import _AGENT_SPECIFIC_CANONICAL
    from bocomadp.tools.enterprise_catalog import enterprise_tool_names

    names = enterprise_tool_names()
    assert _GENERAL_RAW in names
    assert "general_raw_request_tool" not in _AGENT_SPECIFIC_CANONICAL

    configurable = set(names)
    assert _resolve_configurable_name("通用外数查", configurable) == _GENERAL_RAW
    assert (
        _resolve_configurable_name("general_raw_request_tool", configurable)
        == _GENERAL_RAW
    )
    assert not _is_agent_specific_tool(_GENERAL_RAW)
    assert _is_agent_specific_tool(tool_name("外数查", "raw_request_tool"))


def test_personal_switch_true_without_space_params_not_mounted():
    names = _mount_usable({"personal_search_switch": True})
    assert _PERSONAL not in names   # 空间参数缺失 → 不挂


def test_personal_switch_true_with_space_params_mounted():
    names = _mount_usable(
        {
            "personal_search_switch": True,
            "tools_param": {
                "personalKnowledgeSearch": {
                    "psnlSpaceCodeId": "PER1",
                    "psnlCategoryIdList": ["C1"],
                }
            },
        }
    )
    assert _PERSONAL in names
    assert _PK_REQUEST in names  # 分类列表齐备 → 全文检索同步挂载


def test_personal_knowledge_request_mounts_unconditionally():
    # 无条件构建：custom_params 完全为空也挂载（可用性由 usableTools 控制，
    # 分类参数缺失时工具调用返回明确错误，不在此测）。
    names = _mount_usable({})
    assert _PK_REQUEST in names
    # personal_search 仍受 personal_search_switch + 空间参数控制
    assert _PERSONAL not in names


def test_pk_request_params_lookup_survives_missing_structure():
    # 无条件挂载的配套防御：custom_params 结构残缺时取值链不崩。
    from bocomadp.tools.personal_knowledge_request import _get_knowledge_params

    for params in (None, {}, {"tools_param": {}}):
        token = set_custom_params(params)
        try:
            user_code, category_id = _get_knowledge_params()
            assert user_code is None
            assert category_id is None
        finally:
            reset_custom_params(token)


def test_knowledge_tool_returns_error_when_required_params_missing():
    # 前置校验：custom_params 关键参数缺失时直接返回明确错误，不发请求
    # （无条件挂载后，参数完整性由调用时校验保证）。
    import asyncio

    from bocomadp.tools.personal_knowledge_request import (
        _personal_knowledge_request_tool_impl as run_tool,
    )

    # custom_params 为空：user_code 先拦，两个 intent 都不发请求。
    for intent in ("knowledge_query", "knowledge_file_link"):
        token = set_custom_params(None)
        try:
            result = asyncio.run(run_tool(intent, file_id="f1"))
            assert "用户编码缺失" in result
        finally:
            reset_custom_params(token)

    # user_code 有、分类缺：仅 knowledge_query 拦截。
    token = set_custom_params({"userCode": "u1"})
    try:
        result = asyncio.run(run_tool("knowledge_query"))
        assert "分类参数缺失" in result
    finally:
        reset_custom_params(token)


def test_personal_knowledge_request_mounts_without_personal_search_switch():
    # 与 personal_search_switch 解耦：分类列表齐备即挂载，即使开关未开
    # （personal_search 因开关未开 / psnlSpaceCodeId 缺失仍不挂）。
    names = _mount_usable(
        {
            "tools_param": {
                "personalKnowledgeSearch": {"psnlCategoryIdList": ["C1"]},
            },
        }
    )
    assert _PK_REQUEST in names
    assert _PERSONAL not in names


def test_basic_enterprise_tools_always_present():
    names = _mount_usable({})
    # 注：query_employee_info 占位已由 contact_search 真实实现替代
    # （见 bocomadp/tools/placeholder.py 模块说明），故不再断言。
    assert {"query_internal_doc", "submit_it_ticket"} <= names


def test_tool_result_middlewares_mounted():
    mws = asyncio.run(build_enterprise_middlewares("u", "a", "s"))
    names = [type(m).__name__ for m in mws]
    assert "ToolResultPersistenceMiddleware" in names
    assert "ToolResultBudgetMiddleware" in names


def test_read_tool_result_tool_mounted():
    names = _mount_usable({})
    assert _READ in names  # 读回工具随运行时命名形态切换


# ---------------------------------------------------------------------------
# usableTools 请求级名单（只作用于企业工具层，优先级高于 per-agent 白名单）。
# 通用工具（cross_search / online_search / read_tool_result）不受名单收缩。
# ---------------------------------------------------------------------------


def test_usable_tools_missing_mounts_universal_only():
    assert _mount({}) == _UNIVERSAL


def test_usable_tools_none_mounts_universal_only():
    assert _mount({"usableTools": None}) == _UNIVERSAL


def test_usable_tools_empty_list_mounts_universal_only():
    assert _mount({"usableTools": []}) == _UNIVERSAL


def test_usable_tools_keeps_only_listed():
    names = _mount({"usableTools": [_VECTOR, _CROSS]})
    assert names == _UNIVERSAL | {_VECTOR}


def test_usable_tools_matches_ascii_names():
    # 名单写英文名（与运行时形态无关）也能命中
    names = _mount({"usableTools": ["vector_search", "cross_search"]})
    assert names == _UNIVERSAL | {_VECTOR}


def test_usable_tools_ignores_unknown_and_non_enterprise_names():
    names = _mount({"usableTools": [_VECTOR, "Bash", "不存在的工具"]})
    assert names == _UNIVERSAL | {_VECTOR}


def test_usable_tools_does_not_override_switches():
    # 名单只收缩、不扩张：vector_search_switch=False 时，列入名单也不挂
    names = _mount(
        {
            "usableTools": [_VECTOR, _ONLINE],
            "vector_search_switch": False,
        }
    )
    assert _VECTOR not in names
    assert _ONLINE in names


# ---------------------------------------------------------------------------
# usable_tool_names —— 扩管到项目工具的名单归一（项目工具名原样 +
# 企业工具名中/英文归一；用于 build_agent_tools 对项目工具层过滤）
# ---------------------------------------------------------------------------


def test_usable_tool_names_empty_returns_empty():
    assert usable_tool_names(None) == set()
    assert usable_tool_names([]) == set()
    assert usable_tool_names("not a list") == set()
    assert usable_tool_names({"k": "v"}) == set()


def test_usable_tool_names_keeps_project_tool_names_verbatim():
    # 项目工具名原样保留（无中英文之分）
    names = usable_tool_names(["echo", "get_current_time", _VECTOR])
    assert "echo" in names
    assert "get_current_time" in names
    assert _VECTOR in names


def test_usable_tool_names_normalizes_enterprise_names():
    # 企业工具中/英文名归一为当前运行时形态
    names = usable_tool_names(["行内搜索", "vector_search"])
    assert names == {_VECTOR}


def test_usable_tool_names_keeps_builtin_and_unknown_verbatim():
    # builtins / 未知名原样保留（不归一、不报错）：按工具名原样匹配，
    # 项目工具里无同名工具则自然不命中，不影响企业工具归一结果。
    names = usable_tool_names(["Bash", "不存在的工具", _VECTOR])
    assert names == {"Bash", "不存在的工具", _VECTOR}


def test_usable_tool_names_strips_whitespace():
    names = usable_tool_names(["  echo  "])
    assert names == {"echo"}


def test_usable_tool_names_skips_blank_entries():
    names = usable_tool_names(["echo", "", "  "])
    assert names == {"echo"}
