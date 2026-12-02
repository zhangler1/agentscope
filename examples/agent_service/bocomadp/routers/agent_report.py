# -*- coding: utf-8 -*-
"""智能体报表接口：总览 + 按天（只读，不写任何表）。

两个接口都只读现成的业务表（``agents`` / ``sessions`` / ``messages``）与市场
名单表（``agent_market``），不新增表、不改运行态数据。

口径细节见 :mod:`bocomadp.agent_report_service` 顶部说明，两条要点：
时间按**北京时间自然日**切天（库内是 UTC naive）；reviewer 看全量、普通用户
只看自己创建的智能体。
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status

from agentscope.app.deps import get_current_user_id, get_storage
from agentscope.app.storage import StorageBase

from bocomadp import agent_report_service as report_service
from bocomadp.market_reviewers import is_reviewer

logger = logging.getLogger("bocomadp.routers.agent_report")

agent_report_router = APIRouter(prefix="/agent/report", tags=["agent-report"])


@agent_report_router.get(
    "/overview",
    summary="报表总览（智能体三数为截至当前整体；交互指标按区间）",
)
async def get_report_overview(
    start: str | None = Query(
        default=None,
        description="起始时间，ISO；不带时区偏移按北京时间解释。不传=截至当前的存量快照",
    ),
    end: str | None = Query(
        default=None,
        description=(
            "结束时间（含当天），ISO；只写日期=包含该日整天；不传=截至当前。"
        ),
    ),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> dict[str, Any]:
    """总览：智能体总数/已发布/未发布三数恒为截至当前整体，与区间无关；
    活跃智能体/用户数、调用次数按 ``start``/``end`` 区间统计。

    区间为双闭区间、北京时间切天；不传时交互指标截至当前。
    """
    start_utc = end_utc = None
    if start is not None or end is not None:
        try:
            start_utc, end_utc = report_service.resolve_range(start, end)
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=str(exc),
            ) from None
        if end_utc <= start_utc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="end 必须晚于 start。",
            )
    return await report_service.fetch_overview(
        storage,
        user_id,
        await is_reviewer(user_id),
        start_utc,
        end_utc,
    )


@agent_report_router.get(
    "/daily",
    summary="按天统计（活跃用户数 / 会话数 / 交互轮数 / 模型调用次数）",
)
async def get_report_daily(
    agent_id: str | None = Query(
        default=None,
        description="按智能体过滤；不传则统计全部（此时交互轮数与模型调用次数返回 null）",
    ),
    start: str | None = Query(
        default=None,
        description="起始时间，ISO 字符串；不带时区偏移按北京时间解释，默认最近 30 天",
    ),
    end: str | None = Query(
        default=None,
        description=(
            "结束时间（含当天），ISO 字符串；只写日期=包含该日整天，如 "
            "2026-11-23 表示 11-20~11-23 是四个整天。默认现在。"
        ),
    ),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
) -> dict[str, Any]:
    """按天统计，每天一行；范围内没有数据的天补 0。"""
    try:
        start_utc, end_utc = report_service.resolve_range(start, end)
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from None
    if end_utc <= start_utc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="end 必须晚于 start。",
        )
    return await report_service.fetch_daily(
        storage,
        user_id,
        await is_reviewer(user_id),
        agent_id,
        start_utc,
        end_utc,
    )
