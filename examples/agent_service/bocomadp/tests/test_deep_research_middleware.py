# -*- coding: utf-8 -*-
"""深度研究中间件单测：``@kn`` 解析边界、body 重放、提示词注入。

pytest-asyncio 未安装：异步逻辑用 ``asyncio.run()`` 包裹（与既有测试一致）。
"""
from __future__ import annotations

import asyncio
import json

import pytest

from bocomadp.middleware.deep_research_context import (
    DeepResearchContextMiddleware,
    extract_input_metadata_texts,
    extract_input_texts,
    get_requested_refs,
    get_research_profile,
    parse_kn_refs,
)
from bocomadp.middleware.deep_research_prompt import (
    DeepResearchPromptMiddleware,
    build_kn_note,
)


# ---------------------------------------------------------------------------
# @kn 解析
# ---------------------------------------------------------------------------
def test_parse_single_ref():
    assert parse_kn_refs("@kn:SP0000123#U001 帮我查一下") == [
        ("SP0000123", "U001"),
    ]


def test_parse_multiple_and_dedupe():
    text = "@kn:SP1#U1 @kn:SP2#U2 @kn:SP1#U1 问题"
    assert parse_kn_refs(text) == [("SP1", "U1"), ("SP2", "U2")]


def test_parse_is_case_insensitive():
    assert parse_kn_refs("@KN:SP1#U1 go") == [("SP1", "U1")]


def test_parse_missing_usercode_is_discarded():
    assert parse_kn_refs("@kn:SP1 帮我查一下") == []
    assert parse_kn_refs("@kn:SP1# 帮我查一下") == []


def test_parse_stops_usercode_at_at_sign():
    assert parse_kn_refs("@kn:SP1#U1@kn:SP2#U2") == [
        ("SP1", "U1"),
        ("SP2", "U2"),
    ]


def test_parse_without_marker():
    assert parse_kn_refs("普通问题") == []
    assert parse_kn_refs("") == []


# ---------------------------------------------------------------------------
# input 形态
# ---------------------------------------------------------------------------
def test_extract_single_msg_dict():
    data = {
        "input": {
            "role": "user",
            "content": [{"type": "text", "text": "@kn:SP1#U1 问题"}],
        },
    }
    assert extract_input_texts(data) == ["@kn:SP1#U1 问题"]


def test_extract_msg_list_and_string_content():
    data = {
        "input": [
            {"role": "user", "content": "@kn:SP1#U1 第一句"},
            {"role": "user", "content": [{"type": "text", "text": "第二句"}]},
            {"role": "user", "content": [{"type": "image", "url": "x"}]},
        ],
    }
    assert extract_input_texts(data) == ["@kn:SP1#U1 第一句", "第二句"]


def test_extract_none_input():
    assert extract_input_texts({"input": None}) == []
    assert extract_input_texts({}) == []


# ---------------------------------------------------------------------------
# metadata 兜底：content 文本块上的 metadata
# ---------------------------------------------------------------------------
def test_extract_input_metadata_texts_string():
    data = {
        "input": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "问题",
                        "metadata": "@kn:SP1#U1 @kn:SP2#U2",
                    },
                ],
            },
        ],
    }
    assert extract_input_metadata_texts(data) == ["@kn:SP1#U1 @kn:SP2#U2"]


def test_extract_input_metadata_texts_list_form():
    data = {
        "input": {
            "role": "user",
            "content": [
                {
                    "type": "text",
                    "text": "问题",
                    "metadata": ["@kn:SP1#U1", "@kn:SP2#U2"],
                },
            ],
        },
    }
    assert extract_input_metadata_texts(data) == ["@kn:SP1#U1", "@kn:SP2#U2"]


def test_extract_input_metadata_texts_empty():
    assert extract_input_metadata_texts({"input": None}) == []
    assert extract_input_metadata_texts({}) == []
    assert (
        extract_input_metadata_texts(
            {"input": [{"role": "user", "content": [{"type": "text", "text": "x"}]}]},
        )
        == []
    )


# ---------------------------------------------------------------------------
# ASGI 中间件
# ---------------------------------------------------------------------------
class _CaptureApp:
    """记录下游收到的 body。"""

    def __init__(self) -> None:
        self.body: bytes | None = None

    async def __call__(self, scope, receive, send):
        chunks: list[bytes] = []
        while True:
            message = await receive()
            if message["type"] != "http.request":
                break
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        self.body = b"".join(chunks)


def _make_receive(raw: bytes):
    state = {"sent": False}

    async def receive() -> dict:
        if state["sent"]:
            return {"type": "http.disconnect"}
        state["sent"] = True
        return {"type": "http.request", "body": raw, "more_body": False}

    return receive


async def _noop_send(message) -> None:  # noqa: ANN001
    return None


def _payload(**overrides) -> dict:
    data = {
        "agent_id": "a1",
        "session_id": "s1",
        "input": [
            {
                "role": "user",
                "content": [{"type": "text", "text": "@kn:SP9#U9 出份研报"}],
            },
        ],
        "custom_params": {
            "research_profile": {
                "depth": "快速",
                "length_limit": "3千",
                "time_range": "近1年",
                "output_format": "md",
                "citation": "关",
            },
        },
    }
    data.update(overrides)
    return data


async def _run_middleware(mw, path: str, raw: bytes) -> None:
    await mw(
        {"type": "http", "path": path},
        _make_receive(raw),
        _noop_send,
    )


def test_middleware_applies_context_and_replays_body():
    async def _scenario() -> None:
        app = _CaptureApp()
        raw = json.dumps(_payload(), ensure_ascii=False).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(app),
            "/api/chat/",
            raw,
        )
        assert get_requested_refs() == [("SP9", "U9")]
        profile = get_research_profile()
        assert profile is not None
        assert profile.depth == "quick"
        assert profile.length_limit == 3000
        assert profile.citation is False
        # body 原样重放（@kn 标记保留）
        assert app.body == raw

        note = build_kn_note(get_requested_refs())
        assert "SP9" in note and "U9" in note
        # 防编造兜底句已独立成公共块，不再依附 @kn 段。
        assert "不要编造资料" not in note

        prompt = await DeepResearchPromptMiddleware().on_system_prompt(
            None,
            "BASE PROMPT",
        )
        assert prompt.startswith("BASE PROMPT")
        assert "# 深度研究配置" in prompt
        assert "# 本次指定的知识空间" in prompt
        assert "研究深度：快速" in prompt
        assert "不要编造资料" in prompt

    asyncio.run(_scenario())


def test_middleware_ignores_other_paths():
    async def _scenario() -> None:
        raw = json.dumps(_payload(), ensure_ascii=False).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/agent/list",
            raw,
        )
        assert get_requested_refs() == []
        assert get_research_profile() is None

    asyncio.run(_scenario())


def test_middleware_without_profile_adds_fallback_hint_only():
    """没有研究配置也没有 @kn：只追加防编造兜底句，不加其它段。"""
    async def _scenario() -> None:
        raw = json.dumps(
            {"agent_id": "a", "session_id": "s", "input": None},
            ensure_ascii=False,
        ).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/chat/",
            raw,
        )
        assert get_research_profile() is None
        assert get_requested_refs() == []
        prompt = await DeepResearchPromptMiddleware().on_system_prompt(
            None,
            "BASE",
        )
        assert prompt.startswith("BASE")
        assert "# 深度研究配置" not in prompt
        assert "# 本次指定的知识空间" not in prompt
        # 防编造兜底句任何场景都带。
        assert "不要编造资料" in prompt

    asyncio.run(_scenario())


def test_middleware_sets_usable_tools():
    async def _scenario() -> None:
        from bocomadp.deerflow.custom_params import get_custom_params

        raw = json.dumps(_payload(), ensure_ascii=False).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/chat/",
            raw,
        )
        usable = get_custom_params().get("usableTools") or []
        assert usable, "usableTools 应被写入"
        assert usable[0] in {"混合搜索", "cross_search"}

    asyncio.run(_scenario())


def test_build_kn_note_empty():
    assert build_kn_note([]) == ""


# ---------------------------------------------------------------------------
# metadata 兜底（中间件级）
# ---------------------------------------------------------------------------
def _payload_with_metadata(text: str, metadata: str) -> dict:
    return {
        "agent_id": "a1",
        "session_id": "s1",
        "input": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text, "metadata": metadata},
                ],
            },
        ],
    }


def test_metadata_used_when_text_has_no_kn():
    """文本里没有 @kn 时，回退读 content 块的 metadata。"""

    async def _scenario() -> None:
        raw = json.dumps(
            _payload_with_metadata(
                "帮我出一份行业深度研究",
                "@kn:SP1#U1 @kn:SP2#U2",
            ),
            ensure_ascii=False,
        ).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/chat/",
            raw,
        )
        assert get_requested_refs() == [("SP1", "U1"), ("SP2", "U2")]

    asyncio.run(_scenario())


def test_text_kn_wins_over_metadata():
    """文本里有 @kn 时以文本为准（用户手动选择优先于默认全量）。"""

    async def _scenario() -> None:
        raw = json.dumps(
            _payload_with_metadata("@kn:SP9#U9 出份研报", "@kn:SP1#U1 @kn:SP2#U2"),
            ensure_ascii=False,
        ).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/chat/",
            raw,
        )
        assert get_requested_refs() == [("SP9", "U9")]

    asyncio.run(_scenario())


def test_metadata_without_kn_marker_is_ignored():
    """metadata 里没有 @kn 标记时不产生引用。"""

    async def _scenario() -> None:
        raw = json.dumps(
            _payload_with_metadata("普通问题", "SP1 SP2"),
            ensure_ascii=False,
        ).encode("utf-8")
        await _run_middleware(
            DeepResearchContextMiddleware(_CaptureApp()),
            "/api/chat/",
            raw,
        )
        assert get_requested_refs() == []

    asyncio.run(_scenario())


# ---------------------------------------------------------------------------
# 检索工具：请求级引用优先
# ---------------------------------------------------------------------------
def _stub_search(monkeypatch):
    """把网关替换成记录参数的内存桩，返回调用记录列表。"""
    from types import SimpleNamespace

    # ``bocomadp.tools`` 包里有模块用 ``typing.override``（3.12+）；Python 3.11
    # 且未加载 agentscope 兼容层时导入会失败，这类环境跳过该用例。
    try:
        from bocomadp.config.cross_search_config import CrossSearchConfig
        from bocomadp.tools import cross_search as cs
    except ImportError as exc:  # pragma: no cover - 仅本地 3.11 环境
        pytest.skip(f"bocomadp.tools 在当前解释器不可导入: {exc}")

    cfg = CrossSearchConfig(
        api_url="http://gw",
        caller="caller",
        user_code="self-user",
    )
    monkeypatch.setattr(cs, "get_cross_search_config", lambda: cfg)

    calls: list[tuple[str, list[str]]] = []

    async def _fake_post(config, req_message, keyword):
        param = json.loads(req_message)["REQ_BODY"]["param"]
        calls.append((param["userCode"], param.get("spaceCodeList") or []))
        return []

    monkeypatch.setattr(cs, "_post_gateway", _fake_post)

    agent_config = SimpleNamespace(
        user_code="self-user",
        search_type="0",
        space_code_list=["DEFAULT-SPACE"],
        customized_tag_list=[],
        text_top_n=10,
        vector_top_n=10,
    )
    return cs, agent_config, calls


def test_request_refs_override_default_spaces(monkeypatch):
    """带 @kn 时只用引用空间，且不叠加智能体默认空间 / 引用表空间。

    ``@kn`` 里的空间必须是**已登记**的（引用登记或智能体自配空间），
    未登记的整条丢弃、userCode 按登记纠正——登记即授权。
    """
    from types import SimpleNamespace

    cs, agent_config, calls = _stub_search(monkeypatch)
    refs = [
        SimpleNamespace(owner_user_code="U1", space_code="SP1"),
        SimpleNamespace(owner_user_code="U1", space_code="SP2"),
        SimpleNamespace(owner_user_code="U2", space_code="SP3"),
    ]

    asyncio.run(
        cs.search_cross_backend(
            "q",
            agent_config=agent_config,
            refs=refs,
            request_refs=[("SP1", "U1"), ("SP2", "U1"), ("SP3", "U2")],
        ),
    )

    assert calls == [("U1", ["SP1", "SP2"]), ("U2", ["SP3"])]


def test_without_request_refs_keeps_default_and_table_refs(monkeypatch):
    from types import SimpleNamespace

    cs, agent_config, calls = _stub_search(monkeypatch)
    refs = [SimpleNamespace(owner_user_code="ownerA", space_code="SP-A")]

    asyncio.run(
        cs.search_cross_backend(
            "q",
            agent_config=agent_config,
            refs=refs,
            request_refs=[],
        ),
    )

    assert ("self-user", ["DEFAULT-SPACE"]) in calls
    assert ("ownerA", ["SP-A"]) in calls
