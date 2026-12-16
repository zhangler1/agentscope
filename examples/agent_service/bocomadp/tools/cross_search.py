# -*- coding: utf-8 -*-
"""跨知识搜索工具。

跨场景 / 团队 / 个人知识库进行混合召回搜索，支持全文检索和向量检索。

【迁移说明】
本模块由 ``deerflow`` 的 ``cross_search_tool`` 迁移而来，做了适配：
    - 去掉 ``langchain.tools.tool`` 装饰器：AgentScope 的 ``FunctionTool``
      会自动从函数签名 / docstring 提取工具名、描述与参数 schema；
    - 配置收拢到 ``bocomadp/config/cross_search_config.py`` 模块
      （从 ``config.yaml`` 的 ``cross_search`` 节点提取，字符串值支持
      ``$VAR`` 环境变量引用展开），本模块仅负责使用配置，不再自解析环境变量；
    - 用 ``httpx`` 替代 ``requests``：``httpx`` 是本项目已有依赖，且支持
      multipart ``files`` 上传，接口基本对齐；
    - 安全敏感参数（空间码、用户编码等）为智能体级配置，通过
      ``PUT /agents/{id}/cross-search-config`` 接口设置，存储在 PG
      ``agent_cross_search_configs`` 表，运行时由工具从智能体配置读取，
      不暴露给 LLM。

接入真实环境时，只需配置 ``config.yaml`` 的 ``cross_search.api_url``、
``caller`` / ``user_code``（见 ``config.yaml.example`` 与 ``.env.example``），
或通过智能体配置接口按智能体覆盖。
"""
from __future__ import annotations

import contextvars
import json
import logging
from typing import Any

import httpx

try:
    from agentscope.tool import FunctionTool, ToolMiddlewareBase
except ImportError:
    FunctionTool = ToolMiddlewareBase = None

from ..agent_cross_search_config import (
    AgentCrossSearchConfig,
    cross_search_config_get_by_agent,
)
from ..agent_cross_search_ref import cross_search_ref_list
from ..config.cross_search_config import CrossSearchConfig, get_cross_search_config
from ..deerflow.custom_params import get_custom_params
from ._naming import tool_name

logger = logging.getLogger("bocomadp.cross_search")
#: 事件通道日志（与 events.log 同通道，便于按事件时间线核对检索行为）。
_events_logger = logging.getLogger("as")

#: 仅日志用途（enterprise.py 每轮注入 caller），不参与配置读取。
_current_user_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "cross_search_user_id",
    default="",
)

_current_agent_id: contextvars.ContextVar[str] = contextvars.ContextVar(
    "cross_search_agent_id",
    default="",
)


async def _get_agent_cross_search_config() -> tuple[
    AgentCrossSearchConfig | None,
    str | None,
]:
    """按 agent_id 读取当前智能体的跨知识搜索配置（智能体级共享）。

    优先级：智能体级配置（PG）> config.yaml 全局默认。
    智能体配置由管理接口 ``PUT /agents/{id}/cross-search-config`` 写入，
    与对话请求无关，属于智能体级别（所有会话共享）。

    Returns:
        ``(config, error)``：读成功但库里没配 → ``(None, None)``（miss）；
        读库异常 → ``(None, 错误描述)``（failed），供日志区分"没配"与"读失败"。
    """
    agent_id = _current_agent_id.get()
    if not agent_id:
        return None, None
    try:
        config = await cross_search_config_get_by_agent(agent_id)
    except Exception as exc:
        logger.warning(
            "CrossSearchParams: failed to read agent config for %s: %s",
            agent_id,
            exc,
        )
        return None, str(exc)
    return config, None


def _build_req_message(
    keyword: str,
    config: CrossSearchConfig,
    *,
    agent_config: AgentCrossSearchConfig | None = None,
    user_code: str | None = None,
    space_code_list: list[str] | None = None,
) -> str:
    if agent_config is not None:
        effective_user_code = agent_config.user_code or config.user_code
        effective_search_type = agent_config.search_type or config.search_type
        effective_space_code_list = (
            agent_config.space_code_list
            if agent_config.space_code_list
            else config.space_code_list
        )
        # effective_team_space_code_list = (
        #     agent_config.team_space_code_list
        #     if agent_config.team_space_code_list
        #     else config.team_space_code_list
        # )
        # effective_psnl_space_code_id = (
        #     agent_config.psnl_space_code_id or config.psnl_space_code_id
        # )
        effective_customized_tag_list = (
            agent_config.customized_tag_list
            if agent_config.customized_tag_list
            else config.customized_tag_list
        )
        # effective_psnl_category_id_list = (
        #     agent_config.psnl_category_id_list
        #     if agent_config.psnl_category_id_list
        #     else config.psnl_category_id_list
        # )
        effective_text_top_n = (
            agent_config.text_top_n
            if agent_config.text_top_n is not None
            else config.text_top_n
        )
        effective_vector_top_n = (
            agent_config.vector_top_n
            if agent_config.vector_top_n is not None
            else config.vector_top_n
        )
    else:
        effective_user_code = config.user_code
        effective_search_type = config.search_type
        effective_space_code_list = config.space_code_list
        # effective_team_space_code_list = config.team_space_code_list
        # effective_psnl_space_code_id = config.psnl_space_code_id
        effective_customized_tag_list = config.customized_tag_list
        # effective_psnl_category_id_list = config.psnl_category_id_list
        effective_text_top_n = config.text_top_n
        effective_vector_top_n = config.vector_top_n

    if user_code is not None:
        effective_user_code = user_code
    if space_code_list is not None:
        effective_space_code_list = space_code_list

    if not effective_user_code:
        raise ValueError(
            "userCode is required. 请通过智能体配置接口或在 config.yaml 的 cross_search.user_code 中配置。",
        )

    # has_space = bool(
    #     effective_space_code_list
    #     or effective_team_space_code_list
    #     or effective_psnl_space_code_id
    # )
    # if not has_space:
    #     raise ValueError(
    #         "至少需要提供 spaceCodeList、teamSpaceCodeList 或 "
    #         "psnlSpaceCodeId 中的一个。请通过智能体配置接口设置。",
    #     )

    param: dict[str, Any] = {
        "keyword": keyword,
        "userCode": effective_user_code,
        "userRole": config.user_role,
        "searchType": effective_search_type,
        "textTopN": effective_text_top_n,
        "vectorTopN": effective_vector_top_n,
        "attachFlag": config.attach_flag,
        "caller": config.caller,
        "rerankFlag": config.rerank_flag,
        "reWriteFlag": config.rewrite_flag,
        "rerankTopN": config.rerank_top_n,
        "rerankRuleCode": config.rerank_rule_code,
        "qaType": config.qa_type,
        "vectorMinScore": (
            config.vector_min_score
            if config.vector_min_score is not None
            else 0
        ),
    }

    if effective_space_code_list:
        param["spaceCodeList"] = effective_space_code_list
    # if effective_team_space_code_list:
    #     param["teamSpaceCodeList"] = effective_team_space_code_list
    # if effective_psnl_space_code_id:
    #     param["psnlSpaceCodeId"] = effective_psnl_space_code_id
    # if effective_psnl_category_id_list:
    #     param["psnlCategoryIdList"] = effective_psnl_category_id_list
    # if effective_customized_tag_list:
        param["customizedTagList"] = effective_customized_tag_list
    if config.source_org_id_list:
        param["sourceOrgIdList"] = config.source_org_id_list
    if config.source_system_list:
        param["sourceSystemList"] = config.source_system_list
    if config.text_min_score is not None:
        param["textMinScore"] = config.text_min_score
    if config.pub_time_start:
        param["pubTimeStart"] = config.pub_time_start
    if config.pub_time_end:
        param["pubTimeEnd"] = config.pub_time_end

    req_message = {
        "REQ_HEAD": {
            "TRANS_PROCESS": "searchKnowledgeStandard",
            "TRAN_ID": "",
        },
        "REQ_BODY": {
            "param": param,
        },
    }
    return json.dumps(req_message, ensure_ascii=False)


def _extract_entry_info(entry: dict[str, Any], source_type: str) -> dict[str, Any]:
    content = str(entry.get("content") or "")
    score_raw = entry.get("score")
    file_name = str(entry.get("fileName") or "")
    para_title = str(entry.get("paraTitle") or "")
    file_id = str(entry.get("fileId") or "")
    para_id = str(entry.get("paraId") or "")
    pub_time = str(entry.get("pubTime") or "")
    create_time = str(entry.get("createTime") or "")
    update_time = str(entry.get("updateTime") or "")
    kn_type = str(entry.get("knType") or "")
    customized_tags = entry.get("customizedTags") or []
    scene_codes = entry.get("sceneCodes") or []
    source_org_id = str(entry.get("sourceOrgId") or "")
    rerank_score_raw = entry.get("rerankScore")
    valid_time_start = str(entry.get("validTimeStart") or "")
    valid_time_end = str(entry.get("validTimeEnd") or "")
    task_id = str(entry.get("taskId") or "")
    main_task_id = entry.get("mainTaskId") or []
    from_attachment = entry.get("fromAttachment", False)
    domain_tags = entry.get("domainTags") or []
    sorted_val = entry.get("sorted")
    page = entry.get("page")

    try:
        score = float(score_raw) if score_raw not in (None, "") else None
    except (TypeError, ValueError):
        score = None

    result: dict[str, Any] = {
        "sourceType": source_type,
        "content": content,
        "score": score,
        "title": para_title or file_name or "无标题",
        "fileName": file_name,
        "fileId": file_id,
        "paraId": para_id,
        "pubTime": pub_time,
        "createTime": create_time,
        "updateTime": update_time,
        "knType": kn_type,
        "customizedTags": customized_tags,
        "sceneCodes": scene_codes,
        "sourceOrgId": source_org_id,
        "validTimeStart": valid_time_start,
        "validTimeEnd": valid_time_end,
        "taskId": task_id,
        "mainTaskId": main_task_id,
        "fromAttachment": from_attachment,
        "domainTags": domain_tags,
    }

    if sorted_val is not None:
        result["sorted"] = sorted_val
    if page is not None:
        result["page"] = page

    if rerank_score_raw is not None:
        try:
            result["rerankScore"] = float(rerank_score_raw)
        except (TypeError, ValueError):
            pass

    return result


def _extract_results(
    payload: dict[str, Any],
    keyword: str,
) -> list[dict[str, Any]]:
    rsp_body = payload.get("RSP_BODY", payload)
    result_data = rsp_body.get("result", rsp_body)

    all_results: list[dict[str, Any]] = []

    text_list = result_data.get("textGroupList", [])
    if isinstance(text_list, list):
        all_results.extend(_extract_entry_info(e, "text") for e in text_list)

    vector_list = result_data.get("vectorGroupList", [])
    if isinstance(vector_list, list):
        all_results.extend(
            _extract_entry_info(e, "vector") for e in vector_list
        )

    rerank_list = result_data.get("rerankGroupList", [])
    if isinstance(rerank_list, list):
        all_results.extend(_extract_entry_info(e, "rerank") for e in rerank_list)

    if not all_results:
        return [{"info": f"未找到相关内容。关键词: {keyword}"}]

    def _sort_key(r: dict) -> float:
        if "rerankScore" in r:
            return r["rerankScore"]
        return r.get("score") or 0.0

    all_results.sort(key=_sort_key, reverse=True)
    return all_results


def _effective_query_params(
    agent_config: AgentCrossSearchConfig | None,
    config: CrossSearchConfig,
) -> tuple[str, Any, Any]:
    """日志用的最终生效检索参数（与 _build_req_message 同口径）。"""
    if agent_config is not None:
        return (
            agent_config.search_type or config.search_type,
            (
                agent_config.text_top_n
                if agent_config.text_top_n is not None
                else config.text_top_n
            ),
            (
                agent_config.vector_top_n
                if agent_config.vector_top_n is not None
                else config.vector_top_n
            ),
        )
    return config.search_type, config.text_top_n, config.vector_top_n


def _count_real_hits(results: list[dict[str, Any]]) -> int:
    """命中条数：扣除「未找到相关内容」占位条后的真实结果数。"""
    return sum(1 for r in results if "info" not in r)


def _classify_value_error(message: str) -> str:
    """区分 ValueError 的来源：配置缺失 / 网关拒绝 / 其它。

    ValueError 有三类出处：api_url / caller 缺失（配置缺失）、
    userCode 缺失（配置缺失）、TRAN_SUCCESS != 1 或 JSON 解析失败
    （网关拒绝 / 报文不合法）。不分类会把「配置没填」误判成「网关拒绝」。
    """
    if "is required" in message:
        return "config_missing"
    if "cross search failed" in message or "invalid JSON" in message:
        return "gateway_rejected"
    return "unknown"


def _log_cross_search_final(agent_id: str, keyword: str, result: str) -> None:
    """工具实现收尾日志：模型最终拿到几条、有没有错误对象。

    必须打在工具实现层（错误对象在这里生成），打在网关合并函数末尾时
    error 条数恒为 0，失去判错价值。
    """
    try:
        items = json.loads(result)
    except (json.JSONDecodeError, TypeError):
        items = []
    if not isinstance(items, list):
        items = []
    info_count = sum(1 for r in items if isinstance(r, dict) and "info" in r)
    error_count = sum(1 for r in items if isinstance(r, dict) and "error" in r)
    _events_logger.info(
        "CROSS_SEARCH_FINAL agent=%s keyword_len=%d total=%d info=%d error=%d",
        agent_id,
        len(keyword),
        len(items),
        info_count,
        error_count,
    )


async def _post_gateway(
    config: CrossSearchConfig,
    req_message: str,
    keyword: str,
) -> list[dict[str, Any]]:
    """向网关发一次 searchKnowledgeStandard 报文，返回解析后的结果列表。"""
    headers = dict(config.headers)
    headers.pop("Content-Type", None)

    files = {"REQ_MESSAGE": (None, req_message)}

    async with httpx.AsyncClient(timeout=config.timeout) as client:
        response = await client.post(
            config.api_url,
            headers=headers,
            files=files,
        )
        response.raise_for_status()

    logger.debug("Cross search raw response body: %s", response.text)

    try:
        payload = response.json()
    except ValueError as exc:
        raise ValueError(f"cross search returned invalid JSON: {exc}") from exc

    rsp_head = payload.get("RSP_HEAD", {})
    results = _extract_results(payload, keyword)
    # 命中条数扣除「未找到相关内容」占位条（空结果时占位长度为 1，不是 0）
    hits = sum(1 for r in results if "info" not in r)
    _events_logger.info(
        "CROSS_SEARCH_GATEWAY_RESULT http_status=%s trans_success=%s "
        "process_status=%s error_message=%s hits=%d",
        getattr(response, "status_code", ""),
        rsp_head.get("TRAN_SUCCESS", ""),
        rsp_head.get("PROCESS_STATUS_CODE", ""),
        rsp_head.get("ERROR_MESSAGE", ""),
        hits,
    )
    if rsp_head.get("TRAN_SUCCESS") != "1":
        process_status = rsp_head.get("PROCESS_STATUS_CODE", "")
        # 网关可能把失败原因写在 RSP_BODY.error 或 RSP_HEAD.ERROR_MESSAGE，
        # 两处都读，避免把业务拒绝读成空串。
        detail = (
            payload.get("RSP_BODY", {}).get("error", "")
            or rsp_head.get("ERROR_MESSAGE", "")
        )
        raise ValueError(
            f"cross search failed (status={process_status}): {detail}",
        )

    return results


def _resolve_request_refs(
    request_refs: list[tuple[str, str]],
    scope_config: AgentCrossSearchConfig | None,
    refs: list[Any] | None,
) -> list[tuple[str, str]]:
    """按登记校验并纠正请求级 ``@kn`` 的 userCode，丢弃未登记的空间。

    "登记"= 当前知识库身份名下的两类授权：

    - 引用登记（``refs``）：``owner_user_code`` + ``space_code``；
    - 自配空间（``scope_config.space_code_list``）：归属人是
      ``scope_config.user_code``。

    处理规则：

    - 引用组且 userCode 一致 → 原样保留；
    - 引用组但 userCode 不一致 → 按登记纠正（info，带原值与新值）；
    - 自配组 → 纠正为 ``scope_config.user_code``；该值为空 → 无权威值，
      **不纠正**，沿用前端传的值（info）；
    - 未登记 → 整条丢弃（warning）：网关不校验调用者身份，未登记就等于
      绕过授权（方案 §六.0）。

    Returns:
        `list[tuple[str, str]]`: 纠正后的 ``(space_code, owner_user_code)``。
    """
    self_user_code = getattr(scope_config, "user_code", "") or ""
    self_spaces = set(getattr(scope_config, "space_code_list", None) or [])

    ref_exact: set[tuple[str, str]] = set()
    ref_owner_by_space: dict[str, str] = {}
    for item in refs or []:
        owner = getattr(item, "owner_user_code", "") or ""
        space = getattr(item, "space_code", "") or ""
        if not space:
            continue
        ref_exact.add((owner, space))
        ref_owner_by_space.setdefault(space, owner)

    resolved: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()

    def _keep(space_code: str, owner_user_code: str) -> None:
        key = (space_code, owner_user_code)
        if key in seen:
            return
        seen.add(key)
        resolved.append(key)

    for space_code, user_code in request_refs:
        if (user_code, space_code) in ref_exact:
            _keep(space_code, user_code)
            continue

        registered_owner = ref_owner_by_space.get(space_code)
        if registered_owner:
            logger.info(
                "cross search: @kn userCode corrected by ref registry "
                "(space=%s, original=%s, corrected=%s)",
                space_code,
                user_code,
                registered_owner,
            )
            _events_logger.info(
                "knowledge refs corrected (space=%s, original=%s, corrected=%s)",
                space_code,
                user_code,
                registered_owner,
            )
            _keep(space_code, registered_owner)
            continue

        if space_code in self_spaces:
            if not self_user_code:
                logger.info(
                    "cross search: @kn userCode kept, no authoritative value "
                    "(space=%s, user_code=%s)",
                    space_code,
                    user_code,
                )
                _events_logger.info(
                    "knowledge refs kept without correction (space=%s, user_code=%s)",
                    space_code,
                    user_code,
                )
                _keep(space_code, user_code)
                continue
            if user_code != self_user_code:
                logger.info(
                    "cross search: @kn userCode corrected by agent config "
                    "(space=%s, original=%s, corrected=%s)",
                    space_code,
                    user_code,
                    self_user_code,
                )
                _events_logger.info(
                    "knowledge refs corrected (space=%s, original=%s, corrected=%s)",
                    space_code,
                    user_code,
                    self_user_code,
                )
            _keep(space_code, self_user_code)
            continue

        logger.warning(
            "cross search: unregistered @kn space dropped (space=%s, user_code=%s)",
            space_code,
            user_code,
        )
        _events_logger.warning(
            "knowledge refs dropped, not registered (space=%s, user_code=%s)",
            space_code,
            user_code,
        )
    return resolved


async def search_cross_backend(
    keyword: str,
    *,
    agent_config: AgentCrossSearchConfig | None = None,
    scope_config: AgentCrossSearchConfig | None = None,
    refs: list[Any] | None = None,
    request_refs: list[tuple[str, str]] | None = None,
) -> str:
    """按 owner 分组多次调网关并合并结果。

    网关报文 ``userCode`` 是单值、``spaceCodeList`` 共用这一个 userCode，
    因此"自己的空间 + 多个被引用者的空间"无法在单次报文表达。这里把
    引用按 ``owner_user_code`` 归组，每组用各自的 userCode 调一次网关，
    结果直接 extend 合并（标签 / rerank 等其余参数各组共用）。

    ``request_refs`` 是**请求级**知识空间引用（消息里的 ``@kn:<space>#<user>``）。
    它非空时**只用这些空间**：智能体默认空间与引用登记表里的空间都不参与
    （方案 A：带引用即不叠加默认空间）。为空时行为与现状完全一致。

    Args:
        agent_config: 检索参数来源（智能体归属人的配置）。
        scope_config: 检索空间来源（无 ``@kn`` 时用谁的自配空间）；为
            None 时退回 ``agent_config``。当前配置读取已统一按 ``agent_id``，
            传入的 ``scope_config`` 恒等于 ``agent_config``，该回退保留是为
            兼容既有调用（含单测）。
    """
    config = get_cross_search_config()
    if not config.api_url:
        raise ValueError(
            "cross_search.api_url is required. 请在 config.yaml 中配置。",
        )
    if not config.caller:
        raise ValueError(
            "cross_search.caller is required. 请在 config.yaml 中配置。",
        )

    if scope_config is None:
        scope_config = agent_config

    # 1) 分组：请求级引用优先；否则自配空间 + 引用表的空间（按 owner 归组）
    groups: list[tuple[str, list[str]]] = []
    if request_refs:
        resolved_refs = _resolve_request_refs(
            request_refs,
            scope_config,
            refs,
        )
        by_request_owner: dict[str, list[str]] = {}
        for space_code, owner_user_code in resolved_refs:
            by_request_owner.setdefault(owner_user_code, []).append(space_code)
        groups.extend(by_request_owner.items())
    else:
        if scope_config is not None and scope_config.space_code_list:
            self_user_code = scope_config.user_code or config.user_code
            groups.append((self_user_code, list(scope_config.space_code_list)))
        by_owner: dict[str, list[str]] = {}
        for r in (refs or []):
            by_owner.setdefault(r.owner_user_code, []).append(r.space_code)
        groups.extend(by_owner.items())

    if not groups:
        # 一次网关请求都没发——最容易被误判成「工具坏了」的情况。
        _events_logger.warning(
            "CROSS_SEARCH_NO_GROUP agent=%s keyword_len=%d caller=%s "
            "config_hit=%s",
            _current_agent_id.get(),
            len(keyword),
            _current_user_id.get(),
            bool(scope_config is not None and scope_config.space_code_list),
        )
        return json.dumps([], ensure_ascii=False)

    # 2) 逐个 owner 调一次网关，合并结果
    all_results: list[dict[str, Any]] = []
    search_type, text_top_n, vector_top_n = _effective_query_params(
        agent_config,
        config,
    )
    for user_code, codes in groups:
        if not codes:
            continue
        req_message = _build_req_message(
            keyword,
            config,
            agent_config=agent_config,
            user_code=user_code,
            space_code_list=codes,
        )
        _events_logger.info(
            "CROSS_SEARCH_GATEWAY_CALL agent=%s user_code=%s spaces=%s "
            "search_type=%s text_top_n=%s vector_top_n=%s api_url=%s "
            "header_keys=%s",
            _current_agent_id.get(),
            user_code,
            codes,
            search_type,
            text_top_n,
            vector_top_n,
            config.api_url,
            ",".join(sorted(config.headers.keys())),
        )
        group_results = await _post_gateway(config, req_message, keyword)
        _events_logger.info(
            "CROSS_SEARCH_EMPTY_RESULT agent=%s keyword_len=%d user_code=%s "
            "spaces=%s hits=%d",
            _current_agent_id.get(),
            len(keyword),
            user_code,
            codes,
            _count_real_hits(group_results),
        )
        all_results.extend(group_results)

    return json.dumps(all_results, indent=2, ensure_ascii=False)


async def _safe_load_refs() -> list[Any]:
    """读取当前智能体的共享引用空间；读失败不影响主搜索（容错）。"""
    agent_id = _current_agent_id.get()
    if not agent_id:
        return []
    try:
        return await cross_search_ref_list(agent_id)
    except Exception as exc:
        logger.warning(
            "CrossSearchRefs: failed to read refs for agent=%s: %s",
            agent_id,
            exc,
        )
        return []


def _load_request_refs() -> list[tuple[str, str]]:
    """读取本次请求的 ``@kn:`` 知识空间引用（无则空列表）。

    延迟导入中间件模块，避免与 ``bocomadp.middleware`` 形成导入环。
    """
    try:
        from ..middleware.deep_research_context import get_requested_refs
    except Exception:  # pragma: no cover - 中间件不可用时降级
        return []
    try:
        return get_requested_refs()
    except Exception as exc:  # pragma: no cover - 读失败不影响主搜索
        logger.warning(
            "CrossSearchRefs: failed to read request refs: %s",
            exc,
        )
        return []


async def _cross_search_tool_impl(keyword: str) -> str:
    """跨知识搜索

    跨场景、团队、个人知识库进行混合召回搜索，支持全文检索和向量检索。

    当需要在多个知识空间中检索信息、或需要跨不同来源的知识进行综合查询时，
    使用本工具。本工具支持同时搜索场景知识库、团队知识库和个人知识库，
    结果涵盖向量匹配和全文匹配两个维度。

    构造搜索关键词时，应贴近用户原始措辞，提取核心主题词，不要自动添加
    泛化限定词，除非用户明确提及或确实需要消歧。

    空间码、用户编码、检索类型、返回条数等参数由系统自动注入，无需手动传入。

    Args:
        keyword: 用户的完整查询语句。禁止提取关键词或修改用户输入、
            必须严格使用用户提供的完整语句。
    """
    # 配置统一按 agent_id 读（智能体级共享），只读一次。
    agent_id = _current_agent_id.get()
    agent_config, config_error = await _get_agent_cross_search_config()
    refs = await _safe_load_refs()
    request_refs = _load_request_refs()

    if config_error:
        logger.warning(
            "CrossSearchParams: agent config read failed for agent=%s: %s",
            agent_id,
            config_error,
        )
    config_read = (
        "hit" if agent_config is not None
        else ("failed" if config_error else "miss")
    )
    _events_logger.info(
        "CROSS_SEARCH_CONFIG agent=%s config_read=%s user_code=%s "
        "space_codes=%s refs_count=%d request_refs_count=%d",
        agent_id,
        config_read,
        getattr(agent_config, "user_code", "") or "",
        getattr(agent_config, "space_code_list", None),
        len(refs),
        len(request_refs),
    )
    _events_logger.info(
        "CROSS_SEARCH_INVOKE agent=%s keyword_len=%d caller=%s "
        "request_refs=%d refs=%d",
        agent_id,
        len(keyword),
        _current_user_id.get(),
        len(request_refs),
        len(refs),
    )

    try:
        result = await search_cross_backend(
            keyword,
            agent_config=agent_config,
            refs=refs,
            request_refs=request_refs,
        )
    except httpx.TimeoutException as exc:
        logger.error("Cross search request timed out.", exc_info=True)
        _events_logger.error(
            "CROSS_SEARCH_ERROR_TIMEOUT agent=%s keyword_len=%d detail=%s",
            agent_id,
            len(keyword),
            str(exc)[:200],
        )
        result = json.dumps([{"error": "跨知识搜索请求超时。"}], ensure_ascii=False)
    except httpx.HTTPError as exc:
        logger.error("Cross search request failed: %s", exc, exc_info=True)
        _events_logger.error(
            "CROSS_SEARCH_ERROR_HTTP agent=%s keyword_len=%d detail=%s",
            agent_id,
            len(keyword),
            str(exc)[:200],
        )
        result = json.dumps(
            [{"error": f"跨知识搜索请求失败: {exc}"}],
            ensure_ascii=False,
        )
    except ValueError as exc:
        _events_logger.error(
            "CROSS_SEARCH_ERROR_GATEWAY agent=%s keyword_len=%d category=%s "
            "detail=%s",
            agent_id,
            len(keyword),
            _classify_value_error(str(exc)),
            str(exc)[:200],
        )
        result = json.dumps([{"error": f"{exc}"}], ensure_ascii=False)
    except Exception as exc:
        logger.error("Unexpected cross search error: %s", exc, exc_info=True)
        _events_logger.error(
            "CROSS_SEARCH_ERROR_UNEXPECTED agent=%s keyword_len=%d detail=%s",
            agent_id,
            len(keyword),
            str(exc)[:200],
        )
        result = json.dumps(
            [{"error": f"跨知识搜索失败: {exc}"}],
            ensure_ascii=False,
        )
    _log_cross_search_final(agent_id, keyword, result)
    return result


if FunctionTool is not None and ToolMiddlewareBase is not None:
    cross_search_tool = FunctionTool(
        _cross_search_tool_impl,
        # 工具名默认中文（行内网关）；行外 DeepSeek 等 API 强校验
        # ^[a-zA-Z0-9_-]+$，设置 BOCOMADP_TOOL_ASCII_NAMES=1 切 ASCII。
        name=tool_name("混合搜索", "cross_search"),
        is_read_only=True,
    )
else:
    cross_search_tool = _cross_search_tool_impl


__all__ = [
    "cross_search_tool",
    "search_cross_backend",
    "_current_user_id",
    "_current_agent_id",
]
