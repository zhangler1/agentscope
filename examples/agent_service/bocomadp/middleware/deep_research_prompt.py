# -*- coding: utf-8 -*-
"""DeepResearchPromptMiddleware —— 把研究配置与知识空间注入 system prompt。

落点是 AgentScope 的 ``on_system_prompt`` transformer 钩子（与
``custom_prompt.py`` 同一范式）：把两段文字追加到 system prompt 末尾，
不改前端 ``custom_prompt``、不改框架的 skills / workspace 段。

追加内容：

1. 研究配置段：来自请求体顶层 ``custom_params.research_profile``
   （由 ``deep_research_context.py`` 归一后写入 ContextVar）。
2. 知识空间段：来自用户消息里的 ``@kn:`` 标记，告知模型只检索这些空间。
3. 防编造兜底句：**任何场景都追加**，检索不可用或没有结果时要求模型如实
   说明，不得编造资料。

幂等：transformer 模式每次模型调用都基于同一份 system prompt 重算，不会
逐轮叠加；只影响提示词，不改工具集、不改模型参数。
"""
from __future__ import annotations

import logging
from typing import Any

try:
    from bocomadp.middleware.agent_middleware import MiddlewareBase
except Exception:  # pragma: no cover - agentscope 不可用时降级
    class MiddlewareBase:  # type: ignore
        """最小兜底基类：仅在 AgentScope 不可用时使用，保证可导入。"""

        async def on_system_prompt(self, agent: Any, current_prompt: str) -> str:
            return current_prompt

from ..research_profile import render_research_profile_prompt

logger = logging.getLogger(__name__)

#: 无结果 / 无权限时的统一兜底句（避免模型编造资料）。
#: **任何场景都追加**：检索不可用或查不到时，模型要如实说明，而不是凭空
#: 编造资料或把"没查到"说成"没有这回事"。
#: 不引导模型"催用户配库"——未配置知识库的普通对话里那句话会误导用户。
_FALLBACK_HINT = "若检索不可用或没有结果，请如实说明查不到，不要编造资料。"


def build_kn_note(refs: list[tuple[str, str]]) -> str:
    """构造「本次指定的知识空间」提示段（无引用返回空串）。"""
    if not refs:
        return ""
    lines = [
        "\n\n# 本次指定的知识空间",
        "本次检索范围已限定为以下知识空间（由系统按此范围检索）：",
    ]
    for space_code, user_code in refs:
        lines.append(f"- 空间 {space_code}（归属用户编码 {user_code}）")
    lines.append(
        "若检索无结果，如实说明本次范围内没有查到，不要据此断言资料不存在；"
        "可建议用户放宽或更换知识空间。"
    )
    lines.append("回答中不要原样复述 @kn:... 这类标记。")
    return "\n".join(lines)


class DeepResearchPromptMiddleware(MiddlewareBase):
    """把研究配置与知识空间追加到 system prompt 末尾。"""

    async def on_system_prompt(self, agent: Any, current_prompt: str) -> str:
        """transformer 钩子：追加研究配置段 + 知识空间段。"""
        from .deep_research_context import (
            get_requested_refs,
            get_research_profile,
        )

        blocks: list[str] = []
        profile = get_research_profile()
        if profile is not None:
            blocks.append(render_research_profile_prompt(profile))
        kn_note = build_kn_note(get_requested_refs())
        if kn_note:
            blocks.append(kn_note)
        # 防编造兜底：独立成块，任何场景都追加（不依附研究配置或 @kn）。
        blocks.append(_FALLBACK_HINT)

        return current_prompt + "\n\n" + "\n\n".join(blocks)


__all__ = [
    "DeepResearchPromptMiddleware",
    "build_kn_note",
]
