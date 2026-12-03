# -*- coding: utf-8 -*-
"""``research_profile`` 归一与提示词渲染单测（纯函数，无 IO）。"""
from __future__ import annotations

from bocomadp.research_profile import (
    DEFAULT_DEPTH,
    DEFAULT_LENGTH_LIMIT,
    DEFAULT_TIME_RANGE,
    normalize_research_profile,
    render_research_profile_prompt,
)


def test_missing_fields_use_defaults():
    profile = normalize_research_profile({})
    assert profile.depth == DEFAULT_DEPTH
    assert profile.length_limit == DEFAULT_LENGTH_LIMIT
    assert profile.time_range == DEFAULT_TIME_RANGE
    assert profile.citation is True


def test_non_dict_input_falls_back_to_defaults():
    assert normalize_research_profile("x") == normalize_research_profile({})
    assert normalize_research_profile(None) == normalize_research_profile({})


def test_depth_aliases():
    assert normalize_research_profile({"depth": "快速"}).depth == "quick"
    assert normalize_research_profile({"depth": "标准"}).depth == "standard"
    assert normalize_research_profile({"depth": "深度"}).depth == "deep"
    assert normalize_research_profile({"depth": "deep"}).depth == "deep"


def test_unknown_depth_falls_back():
    assert normalize_research_profile({"depth": "很深"}).depth == DEFAULT_DEPTH


def test_length_limit_numbers():
    assert normalize_research_profile({"length_limit": 3000}).length_limit == 3000
    assert normalize_research_profile({"length_limit": 0}).length_limit == 0
    assert normalize_research_profile({"length_limit": 12345}).length_limit == 12345


def test_length_limit_chinese_units():
    assert normalize_research_profile({"length_limit": "3千"}).length_limit == 3000
    assert normalize_research_profile({"length_limit": "8千字"}).length_limit == 8000
    assert normalize_research_profile({"length_limit": "1万"}).length_limit == 10000
    assert normalize_research_profile({"length_limit": "不限"}).length_limit == 0


def test_unknown_length_limit_falls_back():
    assert (
        normalize_research_profile({"length_limit": "很多"}).length_limit
        == DEFAULT_LENGTH_LIMIT
    )


def test_time_range_aliases():
    assert normalize_research_profile({"time_range": "近1年"}).time_range == "近1年"
    assert normalize_research_profile({"time_range": "3y"}).time_range == "近3年"
    assert normalize_research_profile({"time_range": "all"}).time_range == "不限"


def test_output_format_aliases():
    assert (
        normalize_research_profile({"output_format": "docx"}).output_format
        == "report_docx"
    )
    assert (
        normalize_research_profile({"output_format": "pptx"}).output_format
        == "report_pptx"
    )
    assert (
        normalize_research_profile(
            {"output_format": "报告加幻灯片"},
        ).output_format
        == "report_slides"
    )


def test_citation_forms():
    assert normalize_research_profile({"citation": False}).citation is False
    assert normalize_research_profile({"citation": "关"}).citation is False
    assert normalize_research_profile({"citation": "开"}).citation is True
    assert normalize_research_profile({"citation": 0}).citation is False
    assert normalize_research_profile({"citation": "乱写"}).citation is True


def test_render_contains_all_items():
    text = render_research_profile_prompt(normalize_research_profile({}))
    assert "# 深度研究配置" in text
    assert "研究深度：标准" in text
    assert "篇幅上限：8000 字以内" in text
    assert "时间范围：近3年" in text
    assert "输出体例：研究报告（DOCX）" in text
    assert "逐句溯源与引用：开启" in text
    assert "先检索知识库再作答" in text


def test_render_switches_by_value():
    deep = render_research_profile_prompt(
        normalize_research_profile(
            {
                "depth": "深度",
                "length_limit": 0,
                "output_format": "report_slides",
                "citation": False,
            },
        ),
    )
    assert "研究深度：深度" in deep
    assert "篇幅上限：不限" in deep
    assert "输出体例：报告 + 幻灯片" in deep
    assert "逐句溯源与引用：关闭" in deep
