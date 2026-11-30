# -*- coding: utf-8 -*-
"""身份请求头解析单测：只认 login_name/user_name 两个头。"""
from __future__ import annotations

from starlette.requests import Request

from bocomadp.operator_identity import read_operator_identity


def _request(headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/agent/",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        },
    )


def test_headers_read():
    identity = read_operator_identity(
        _request({"login_name": " zhangsan ", "user_name": " Zhang San "}),
    )
    assert identity.login_name == "zhangsan"
    assert identity.user_name == "Zhang San"
    assert identity.has_any is True


def test_percent_encoded_chinese_is_decoded():
    identity = read_operator_identity(
        _request({
            "login_name": "jinyul",
            "user_name": "%E5%8B%8B%E9%98%B5%E8%84%9A",
        }),
    )
    assert identity.login_name == "jinyul"
    assert identity.user_name == "勋阵脚"


def test_blank_and_missing_are_none():
    identity = read_operator_identity(
        _request({"login_name": "  ", "user_name": ""}),
    )
    assert identity.login_name is None and identity.user_name is None
    assert identity.has_any is False
    assert read_operator_identity(_request({})).has_any is False


def test_too_long_is_truncated():
    identity = read_operator_identity(
        _request({"login_name": "x" * 300, "user_name": "y" * 300}),
    )
    assert len(identity.login_name) == 255
    assert len(identity.user_name) == 255
