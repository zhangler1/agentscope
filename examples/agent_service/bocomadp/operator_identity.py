# -*- coding: utf-8 -*-
"""写接口的操作人身份头（``login-name`` / ``user-name``）。

与 ``X-User-ID``（用户 id，必填）并列的两个**可选**请求头，携带操作人的
登录名与姓名。不传不报错；传了由写接口落到智能体扩展表
``agents_extend.payload`` 顶层键，供列表接口回显创建人。

阶段 1 只建了表与读写函数（``agents_extend_store.set_agent_identity``），
本模块负责把 HTTP 头翻译成那两个函数的入参。
"""
from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import unquote

from fastapi import Request

#: 请求头名（定死，不做别名兼容）。
LOGIN_NAME_HEADER = "login-name"
USER_NAME_HEADER = "user-name"
#: 与 agent_operation_log 列宽一致；超长截断，不因姓名过长让写接口失败。
_MAX_LEN = 255


@dataclass(frozen=True)
class OperatorIdentity:
    """从请求头解析出的操作人姓名；两个字段都可为 ``None``（未传）。"""

    login_name: str | None = None
    user_name: str | None = None

    @property
    def has_any(self) -> bool:
        """两个头至少传了一个。"""
        return self.login_name is not None or self.user_name is not None


def _pick(request: Request, name: str) -> str | None:
    """取头值，还原百分号编码 + strip + 截断；没传或全空白返回 ``None``。

    前端用 ``encodeURIComponent`` 把中文编成纯 ASCII 头值（如
    ``%E5%BC%A0%E4%B8%89``），这里用 ``unquote`` 还原。必须先还原再截断：
    编码串会把 3 个中文字膨胀成 18 个字符，先截断会把字切坏。
    """
    value = request.headers.get(name)
    if value and value.strip():
        return unquote(value).strip()[:_MAX_LEN]
    return None


def read_operator_identity(request: Request) -> OperatorIdentity:
    """同步读取（写接口已有 ``request: Request`` 时直接调用）。"""
    return OperatorIdentity(
        login_name=_pick(request, LOGIN_NAME_HEADER),
        user_name=_pick(request, USER_NAME_HEADER),
    )


__all__ = [
    "LOGIN_NAME_HEADER",
    "USER_NAME_HEADER",
    "OperatorIdentity",
    "read_operator_identity",
]
