# -*- coding: utf-8 -*-
"""深度研究配置（``research_profile``）的归一与提示词渲染。

本模块是**纯函数层**：不依赖 FastAPI / 存储 / 沙箱，只做两件事：

1. 把前端传来的配置（可能带中文别名、可能缺字段、可能写错）归一成
   :class:`ResearchProfile`；认不出的值**不报错**，按缺省值处理并打日志
   （前端传参还在演进，接口先收得下）。
2. 把归一后的配置渲染成一段 system prompt 追加文本。

配置**不入库**：随请求携带（请求体顶层 ``custom_params.research_profile``），
前端每轮带全量，因此"会话中随时改、下一轮立即生效"由请求级语义天然满足。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

# ── 缺省值 ───────────────────────────────────────────────────────────────
DEFAULT_DEPTH = "standard"
DEFAULT_LENGTH_LIMIT = 8000
DEFAULT_TIME_RANGE = "近3年"
DEFAULT_OUTPUT_FORMAT = "report_docx"
DEFAULT_CITATION = True

#: 研究深度别名 → 规范值。
_DEPTH_ALIASES: dict[str, str] = {
    "quick": "quick",
    "fast": "quick",
    "快速": "quick",
    "standard": "standard",
    "normal": "standard",
    "标准": "standard",
    "常规": "standard",
    "deep": "deep",
    "thorough": "deep",
    "深度": "deep",
}

#: 时间范围别名 → 规范值。
_TIME_RANGE_ALIASES: dict[str, str] = {
    "近1年": "近1年",
    "1年": "近1年",
    "1y": "近1年",
    "近3年": "近3年",
    "3年": "近3年",
    "3y": "近3年",
    "近5年": "近5年",
    "5年": "近5年",
    "5y": "近5年",
    "不限": "不限",
    "不限时间": "不限",
    "all": "不限",
}

#: 输出体例别名 → 规范值。
_OUTPUT_FORMAT_ALIASES: dict[str, str] = {
    "report_docx": "report_docx",
    "docx": "report_docx",
    "word": "report_docx",
    "研究报告": "report_docx",
    "report_pptx": "report_pptx",
    "pptx": "report_pptx",
    "powerpoint": "report_pptx",
    "report_md": "report_md",
    "md": "report_md",
    "markdown": "report_md",
    "report_slides": "report_slides",
    "slides": "report_slides",
    "幻灯片": "report_slides",
    "报告加幻灯片": "report_slides",
}

#: 布尔真值集合（字符串统一小写）。
_BOOL_TRUE = {"true", "1", "yes", "y", "on", "开", "是", "启用"}
_BOOL_FALSE = {"false", "0", "no", "n", "off", "关", "否", "禁用"}

#: 篇幅上限允许的最大值（超过按缺省值处理，防御前端传错）。
_MAX_LENGTH_LIMIT = 1_000_000

#: 匹配"3千"/"8千"/"1万"这类中文数量。
_NUM_UNIT_RE = re.compile(r"^(\d+(?:\.\d+)?)\s*(千|万)?\s*(字|词|字符)?$")


@dataclass(frozen=True)
class ResearchProfile:
    """归一后的深度研究配置。"""

    depth: str = DEFAULT_DEPTH
    length_limit: int = DEFAULT_LENGTH_LIMIT
    time_range: str = DEFAULT_TIME_RANGE
    output_format: str = DEFAULT_OUTPUT_FORMAT
    citation: bool = DEFAULT_CITATION


def _unknown(field: str, raw: Any, default: Any) -> Any:
    """认不出的取值：打 info 日志并返回缺省值（不报错）。"""
    logger.info(
        "ResearchProfile: unknown value for %s=%r, fallback to %r",
        field,
        raw,
        default,
    )
    return default


def _normalize_depth(raw: Any) -> str:
    """归一研究深度。"""
    if raw is None:
        return DEFAULT_DEPTH
    key = str(raw).strip().lower()
    if not key:
        return DEFAULT_DEPTH
    return _DEPTH_ALIASES.get(key) or _unknown("depth", raw, DEFAULT_DEPTH)


def _normalize_length_limit(raw: Any) -> int:
    """归一篇幅上限（0 = 不限）。"""
    if raw is None:
        return DEFAULT_LENGTH_LIMIT
    if isinstance(raw, bool):
        return _unknown("length_limit", raw, DEFAULT_LENGTH_LIMIT)
    if isinstance(raw, (int, float)):
        value = int(raw)
        if value == 0:
            return 0
        if 0 < value <= _MAX_LENGTH_LIMIT:
            return value
        return _unknown("length_limit", raw, DEFAULT_LENGTH_LIMIT)
    text = str(raw).strip()
    if not text:
        return DEFAULT_LENGTH_LIMIT
    if text in {"不限", "无限制", "unlimited", "none"}:
        return 0
    match = _NUM_UNIT_RE.match(text)
    if match:
        number = float(match.group(1))
        unit = match.group(2)
        if unit == "千":
            number *= 1000
        elif unit == "万":
            number *= 10000
        value = int(number)
        if value == 0:
            return 0
        if 0 < value <= _MAX_LENGTH_LIMIT:
            return value
    return _unknown("length_limit", raw, DEFAULT_LENGTH_LIMIT)


def _normalize_time_range(raw: Any) -> str:
    """归一时间范围。"""
    if raw is None:
        return DEFAULT_TIME_RANGE
    key = str(raw).strip().lower()
    if not key:
        return DEFAULT_TIME_RANGE
    return _TIME_RANGE_ALIASES.get(key) or _unknown(
        "time_range",
        raw,
        DEFAULT_TIME_RANGE,
    )


def _normalize_output_format(raw: Any) -> str:
    """归一输出体例。"""
    if raw is None:
        return DEFAULT_OUTPUT_FORMAT
    key = str(raw).strip().lower()
    if not key:
        return DEFAULT_OUTPUT_FORMAT
    return _OUTPUT_FORMAT_ALIASES.get(key) or _unknown(
        "output_format",
        raw,
        DEFAULT_OUTPUT_FORMAT,
    )


def _normalize_citation(raw: Any) -> bool:
    """归一逐句溯源开关。"""
    if raw is None:
        return DEFAULT_CITATION
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, (int, float)):
        if raw in (0, 1):
            return bool(raw)
        return _unknown("citation", raw, DEFAULT_CITATION)
    key = str(raw).strip().lower()
    if key in _BOOL_TRUE:
        return True
    if key in _BOOL_FALSE:
        return False
    return _unknown("citation", raw, DEFAULT_CITATION)


def normalize_research_profile(raw: Any) -> ResearchProfile:
    """把前端传入的原始配置归一成 :class:`ResearchProfile`。

    Args:
        raw: 原始值（通常是 ``custom_params.research_profile`` 字典）；
            非字典 / None 时按缺省值返回。

    Returns:
        `ResearchProfile`: 归一后的配置，字段均合法。
    """
    if not isinstance(raw, dict):
        if raw is not None:
            logger.info(
                "ResearchProfile: research_profile is not a dict (%r), "
                "fallback to defaults",
                type(raw).__name__,
            )
        return ResearchProfile()
    return ResearchProfile(
        depth=_normalize_depth(raw.get("depth")),
        length_limit=_normalize_length_limit(raw.get("length_limit")),
        time_range=_normalize_time_range(raw.get("time_range")),
        output_format=_normalize_output_format(raw.get("output_format")),
        citation=_normalize_citation(raw.get("citation")),
    )


#: 深度 → （展示名，执行要求）。
_DEPTH_TEXT: dict[str, tuple[str, str]] = {
    "quick": (
        "快速",
        "以快速深度为目标：先给核心结论，不展开分支细节。",
    ),
    "standard": (
        "标准",
        "以标准深度为目标：覆盖核心结论、主要依据与必要的对比分析。",
    ),
    "deep": (
        "深度",
        "以深度为目标：在保证结论完整的前提下尽量深入；"
        "可参考背景 / 现状 / 关键要素 / 风险 / 建议等维度，"
        "但须按用户实际问题裁剪，不相关维度可省略。",
    ),
}

#: 输出体例 → （展示名，结构要求）。
_OUTPUT_FORMAT_TEXT: dict[str, tuple[str, str]] = {
    "report_docx": (
        "研究报告（DOCX）",
        "输出正式研究报告结构：摘要、正文分章、结论与建议、参考来源。",
    ),
    "report_pptx": (
        "演示文稿（PPTX）",
        "按页组织，每页一个要点，页标题即该页结论。",
    ),
    "report_md": (
        "研究报告（Markdown）",
        "输出 Markdown 文本研究报告，标题层级清晰。",
    ),
    "report_slides": (
        "报告 + 幻灯片",
        "先输出完整研究报告，再从中提炼一份幻灯片大纲。",
    ),
}

#: 引用开关关闭时的说明。
_CITATION_OFF_TEXT = (
    "关闭。正文无需标注来源编号，但仍不得编造资料；"
    "无法核实的内容必须显式说明。"
)


def render_research_profile_prompt(profile: ResearchProfile) -> str:
    """把研究配置渲染成 system prompt 追加段。

    Args:
        profile (`ResearchProfile`): 归一后的配置。

    Returns:
        `str`: 多行文本（以 ``# 深度研究配置`` 开头）。
    """
    depth_name, depth_text = _DEPTH_TEXT.get(
        profile.depth,
        _DEPTH_TEXT[DEFAULT_DEPTH],
    )
    format_name, format_text = _OUTPUT_FORMAT_TEXT.get(
        profile.output_format,
        _OUTPUT_FORMAT_TEXT[DEFAULT_OUTPUT_FORMAT],
    )
    if profile.length_limit > 0:
        length_text = f"{profile.length_limit} 字以内。"
    else:
        length_text = "不限。"
    if profile.citation:
        citation_text = (
            "开启。正文中每个关键结论后用 [n] 标注来源编号，"
            "并在文末「引用来源」中按编号列出标题与时间；"
            "无来源支撑的推断必须显式说明。"
        )
    else:
        citation_text = _CITATION_OFF_TEXT

    lines = [
        "# 深度研究配置（本次请求生效）",
        "请按以下配置执行本次研究任务：",
        f"- 研究深度：{depth_name}。{depth_text}",
        f"- 篇幅上限：{length_text}",
        f"- 时间范围：{profile.time_range}。",
        f"- 输出体例：{format_name}。{format_text}",
        f"- 逐句溯源与引用：{citation_text}",
        "- 检索要求：涉及资料、事实、数据类问题时，先检索知识库再作答。",
        "- 以上为执行参考：若与用户当前请求不一致，以用户请求为准；"
        "用户未要求研究报告格式时，按其实际诉求作答。",
    ]
    return "\n".join(lines)


__all__ = [
    "DEFAULT_CITATION",
    "DEFAULT_DEPTH",
    "DEFAULT_LENGTH_LIMIT",
    "DEFAULT_OUTPUT_FORMAT",
    "DEFAULT_TIME_RANGE",
    "ResearchProfile",
    "normalize_research_profile",
    "render_research_profile_prompt",
]
