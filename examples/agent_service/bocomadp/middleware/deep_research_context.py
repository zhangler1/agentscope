# -*- coding: utf-8 -*-
"""DeepResearchContextMiddleware —— 解析本次请求的研究配置与知识库引用。

请求体形如::

    {
      "agent_id": "...", "session_id": "...",
      "input": [{"role": "user", "content": [{"type": "text", "text": "..."}]}],
      "custom_params": {"research_profile": {...}}
    }

本中间件只做两件事（**对请求体只读**，解析完原样重放给下游）：

1. 解析用户消息里的 ``@kn:<space_id>#<usercode>`` 标记 → 本次请求限定的
   知识空间，写入 ContextVar 供检索工具读取；文本里没有标记时，回退读取
   ``content`` 文本块上的 ``metadata``（该智能体可用的知识空间清单）；
2. 解析请求体顶层 ``custom_params.research_profile`` → 归一后的研究配置，
   写入 ContextVar 供提示词中间件渲染。

``@kn`` 出现时，把检索工具的运行时名写进本次请求的 ``usableTools``，
使该工具**请求级自动放行**（用户不必先去管理台勾选）。

约定：
- 仅拦 ``/chat/`` 入口（``scope["path"]`` 带 ``/api`` 前缀，用 ``endswith`` 判断）；
- ``input`` 兼容**单条 Msg** 与 **Msg 数组**两种形态；
- ``@kn`` 缺 ``#usercode`` 的写法**直接丢弃并记 warning**，不查库兜底；
- ``@kn`` 标记**原样保留**在用户消息里（与 ``@skill:`` 一致）。
"""
from __future__ import annotations

import contextvars
import json
import logging
import re
from typing import Any

from ..research_profile import (
    ResearchProfile,
    normalize_research_profile,
)

logger = logging.getLogger(__name__)

#: 本次请求的研究配置（未携带时为 None）。
_research_profile: contextvars.ContextVar[ResearchProfile | None] = (
    contextvars.ContextVar("deep_research_profile", default=None)
)

#: 本次请求引用的知识空间（(space_code, user_code) 元组，按出现顺序去重）。
_kn_refs: contextvars.ContextVar[tuple[tuple[str, str], ...]] = (
    contextvars.ContextVar("deep_research_kn_refs", default=())
)

#: 知识库引用标记前缀（大小写不敏感）。
_KN_MARKER = "@kn:"

#: 标记匹配（用于快速判断是否需要扫描）。
_KN_MARKER_RE = re.compile(re.escape(_KN_MARKER), re.IGNORECASE)


def get_research_profile() -> ResearchProfile | None:
    """返回本次请求的研究配置（未携带则 None）。"""
    return _research_profile.get()


def get_requested_refs() -> list[tuple[str, str]]:
    """返回本次请求引用的知识空间 ``[(space_code, user_code), ...]``。"""
    return list(_kn_refs.get() or ())


def set_requested_refs(refs: list[tuple[str, str]]) -> None:
    """写入本次请求引用的知识空间（供中间件与测试使用）。"""
    _kn_refs.set(tuple(refs))


def set_research_profile(profile: ResearchProfile | None) -> None:
    """写入本次请求的研究配置（供中间件与测试使用）。"""
    _research_profile.set(profile)


def parse_kn_refs(text: str) -> list[tuple[str, str]]:
    """扫描文本中所有 ``@kn:<space>#<usercode>`` 标记。

    规则：
        - ``@kn:`` 大小写不敏感；
        - 空间码到 ``#``（或空白 / ``@``）为止；
        - 用户编码到空白或 ``@`` 为止；
        - 缺 ``#usercode`` 的写法**整条丢弃**并记 warning。

    Returns:
        `list[tuple[str, str]]`: ``(space_code, user_code)`` 列表，
        按出现顺序、已去重。
    """
    if not text or _KN_MARKER not in text.lower():
        return []

    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for match in _KN_MARKER_RE.finditer(text):
        start = match.end()
        index = start
        while (
            index < len(text)
            and not text[index].isspace()
            and text[index] not in "#@"
        ):
            index += 1
        space_code = text[start:index]
        if index >= len(text) or text[index] != "#":
            logger.warning(
                "DeepResearch: 丢弃 @kn 标记（缺少 #usercode）: %s",
                space_code or text[start:index],
            )
            continue
        cursor = index + 1
        while (
            cursor < len(text)
            and not text[cursor].isspace()
            and text[cursor] != "@"
        ):
            cursor += 1
        user_code = text[index + 1 : cursor]
        if not space_code or not user_code:
            logger.warning(
                "DeepResearch: 丢弃 @kn 标记（空间码或用户编码为空）: %s",
                text[start:cursor],
            )
            continue
        key = (space_code, user_code)
        if key not in seen:
            seen.add(key)
            refs.append(key)
    return refs


def _collect_texts(content: Any) -> list[str]:
    """从消息 ``content`` 里收集文本（兼容 block 数组与纯字符串）。"""
    if isinstance(content, str):
        return [content] if content else []
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if isinstance(block, str):
            if block:
                texts.append(block)
            continue
        if not isinstance(block, dict):
            continue
        if block.get("type") != "text":
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            texts.append(text)
    return texts


def _collect_metadata_texts(content: Any) -> list[str]:
    """从消息 ``content`` 的文本块里收集 ``metadata`` 字段。

    前端在 ``content`` 的 text 块上带 ``metadata``，内容是该智能体**可用的
    知识空间清单**（``@kn:<space>#<usercode>`` 空格分隔），用于用户没有手动
    选择知识空间时的兜底。兼容字符串与字符串数组两种写法。
    """
    if not isinstance(content, list):
        return []
    texts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        meta = block.get("metadata")
        if isinstance(meta, str):
            if meta:
                texts.append(meta)
        elif isinstance(meta, list):
            for item in meta:
                if isinstance(item, str) and item:
                    texts.append(item)
    return texts


def extract_input_metadata_texts(data: Any) -> list[str]:
    """从请求体里收集所有文本块的 ``metadata`` 内容。

    ``input`` 兼容单条 Msg（dict）与 Msg 数组两种形态，与
    :func:`extract_input_texts` 对齐。
    """
    if not isinstance(data, dict):
        return []
    payload = data.get("input")
    if isinstance(payload, dict):
        messages = [payload]
    elif isinstance(payload, list):
        messages = [m for m in payload if isinstance(m, dict)]
    else:
        return []

    texts: list[str] = []
    for message in messages:
        texts.extend(_collect_metadata_texts(message.get("content")))
    return texts


def extract_input_texts(data: Any) -> list[str]:
    """从请求体里收集所有用户文本。

    ``input`` 兼容三种形态：单条 Msg（dict）、Msg 数组、以及 None。
    """
    if not isinstance(data, dict):
        return []
    payload = data.get("input")
    if isinstance(payload, dict):
        messages = [payload]
    elif isinstance(payload, list):
        messages = [m for m in payload if isinstance(m, dict)]
    else:
        return []

    texts: list[str] = []
    for message in messages:
        texts.extend(_collect_texts(message.get("content")))
    return texts


def _search_tool_runtime_name() -> str:
    """取检索工具的**运行时名**（不硬编码）。

    工具名可能是中文（"混合搜索"）或英文（``cross_search``），取决于
    ``BOCOMADP_TOOL_ASCII_NAMES`` 开关；这里直接读工具对象上的 name。
    """
    try:
        from ..tools.cross_search import cross_search_tool
    except Exception:  # pragma: no cover - 工具模块不可用时降级
        return "cross_search"
    return getattr(cross_search_tool, "name", "") or "cross_search"


def _merge_usable_tool(tool_name: str) -> None:
    """把工具名并入本次请求的 ``custom_params.usableTools``。

    企业工具默认不挂载给模型（需管理台勾选或请求级名单），``@kn`` 出现时
    请求级自动放行检索工具，用户不必先去管理台勾。
    """
    from ..deerflow.custom_params import get_custom_params, set_custom_params

    params = dict(get_custom_params() or {})
    raw = params.get("usableTools")
    usable = [str(item) for item in raw] if isinstance(raw, list) else []
    if tool_name not in usable:
        usable.append(tool_name)
    params["usableTools"] = usable
    set_custom_params(params)


class DeepResearchContextMiddleware:
    """ASGI 中间件：解析研究配置与 ``@kn:`` 引用并存入 ContextVar（只读）。"""

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        path = scope.get("path", "")
        if not (path.endswith("/chat/") or path.endswith("/chat")):
            await self.app(scope, receive, send)
            return

        # 1. 读取 body（只读不改）
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] == "http.request":
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break

        raw = b"".join(chunks)
        self._apply_context(raw)

        # 2. 原样重放 body 给下游
        async def new_receive():
            yield {"type": "http.request", "body": raw, "more_body": False}

        recv_iter = new_receive()

        async def receive_wrapper() -> dict:
            try:
                return await recv_iter.__anext__()
            except StopAsyncIteration:
                # 重放完 body 后继续转发原始 receive 的后续消息，避免 SSE
                # 流式响应被误判为客户端断开。
                return await receive()

        await self.app(scope, receive_wrapper, send)

    @staticmethod
    def _apply_context(raw: bytes) -> None:
        """解析请求体并写入 ContextVar（body 非法时静默跳过）。"""
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception:  # noqa: BLE001 —— 非 JSON / 编码异常
            return
        if not isinstance(data, dict):
            return

        # 1) 研究配置：请求体顶层 custom_params.research_profile
        custom_params = data.get("custom_params")
        if isinstance(custom_params, dict):
            raw_profile = custom_params.get("research_profile")
            if raw_profile is not None:
                profile = normalize_research_profile(raw_profile)
                set_research_profile(profile)
                logger.info(
                    "DeepResearch: research_profile applied "
                    "(depth=%s length=%s time=%s format=%s citation=%s)",
                    profile.depth,
                    profile.length_limit,
                    profile.time_range,
                    profile.output_format,
                    profile.citation,
                )

        # 2) 知识库引用：@kn:<space>#<usercode>
        #    优先取消息文本里的标记（用户手动选择的空间）；文本里一个都没有时，
        #    退回 content 块的 metadata（该智能体可用的知识空间清单）。
        refs: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()
        source = ""
        for text in extract_input_texts(data):
            for ref in parse_kn_refs(text):
                if ref not in seen:
                    seen.add(ref)
                    refs.append(ref)
        if refs:
            source = "text"
        else:
            for text in extract_input_metadata_texts(data):
                for ref in parse_kn_refs(text):
                    if ref not in seen:
                        seen.add(ref)
                        refs.append(ref)
            if refs:
                source = "metadata"
        if not refs:
            return
        set_requested_refs(refs)
        logger.info(
            "DeepResearch: knowledge refs applied (source=%s): %s",
            source,
            ", ".join(f"{space}@{user}" for space, user in refs),
        )
        # 3) 请求级放行检索工具
        _merge_usable_tool(_search_tool_runtime_name())


__all__ = [
    "DeepResearchContextMiddleware",
    "extract_input_metadata_texts",
    "extract_input_texts",
    "get_requested_refs",
    "get_research_profile",
    "parse_kn_refs",
    "set_requested_refs",
    "set_research_profile",
]
