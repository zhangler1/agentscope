# -*- coding: utf-8 -*-
"""检索工具改名后的历史名兼容。

检索工具的运行时名由"跨知识搜索"改为"混合搜索"（与 ``enterprise.py`` 的
企业工具名表一致）。存量白名单文件与前端缓存里仍是旧名，这里验证两处
兼容：加载时归一、增删时接受旧名。
"""
from __future__ import annotations

import json

from bocomadp.routers import agent_tools

#: 改名前的历史名。
_LEGACY = "跨知识搜索"
#: 改名后的中文运行时名。
_CURRENT_CN = "混合搜索"


def test_normalize_legacy_name_follows_ascii_switch(monkeypatch):
    """历史名归一后的结果与工具运行时名一致（跟随 ASCII 开关）。"""
    monkeypatch.delenv("BOCOMADP_TOOL_ASCII_NAMES", raising=False)
    assert agent_tools._normalize_legacy_tool_name(_LEGACY) == _CURRENT_CN

    monkeypatch.setenv("BOCOMADP_TOOL_ASCII_NAMES", "1")
    assert agent_tools._normalize_legacy_tool_name(_LEGACY) == "cross_search"


def test_load_whitelists_upgrades_legacy_name(tmp_path, monkeypatch):
    """存量白名单文件里的旧名，加载后换成新名（老配置继续生效）。"""
    path = tmp_path / "agent_tool_whitelists.json"
    path.write_text(
        json.dumps({"agent-x": [_LEGACY, "Bash"]}, ensure_ascii=False),
        encoding="utf-8",
    )
    monkeypatch.delenv("BOCOMADP_TOOL_ASCII_NAMES", raising=False)
    monkeypatch.setattr(agent_tools, "_whitelist_file", lambda: path)
    monkeypatch.setattr(agent_tools, "_tool_whitelists", {})

    agent_tools.load_tool_whitelists()

    names = agent_tools._tool_whitelists["agent-x"]
    assert _CURRENT_CN in names
    assert _LEGACY not in names


def test_resolve_configurable_name_accepts_legacy(monkeypatch):
    """增删工具接口接受历史名（前端缓存旧名也能操作）。"""
    monkeypatch.delenv("BOCOMADP_TOOL_ASCII_NAMES", raising=False)
    resolved = agent_tools._resolve_configurable_name(_LEGACY, {_CURRENT_CN})
    assert resolved == _CURRENT_CN
