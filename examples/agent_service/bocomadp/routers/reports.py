# -*- coding: utf-8 -*-
"""历史报告（会话产物）查询路由。

接口清单：

- ``GET /reports``                     报告列表（跨会话、名称模糊、时间窗、分页）
- ``GET /reports/{report_id}``         报告详情（文本类带正文，其余给下载链接）
- ``GET /reports/{report_id}/download``  下载原始文件

产物位置：``<会话工作区>/user-data/outputs/``。工程里**没有产物登记表**，
因此"时间"取文件 mtime、"名称"取文件名；文件大小在详情/下载时才计算
（列表阶段每个文件一次沙箱 exec 太慢，列表里 ``size`` 恒为 0）。

``report_id`` 是可逆 base64url（agent_id + session_id + 虚拟路径），
详情/下载时解码并**校验会话归属当前用户**，防止他人转发链接下载。

列表结果带进程内短 TTL 缓存（``REPORTS_CACHE_TTL_SECONDS``，默认 15 秒，
键里含 user_id），``?refresh=1`` 绕过；会话层时间窗按 ``months`` 下推
（外加 30 天缓冲），源头就只查窗口内的会话。
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import os
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel

from agentscope.app.deps import (
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)
from agentscope.app.storage import StorageBase
from agentscope.app.workspace_manager import WorkspaceManagerBase

from ..workspace._shared_pvc import (
    DEFAULT_USER_DATA_DIR,
    DEFAULT_USER_OUTPUTS_DIR,
)
from ..workspace.output_scan import (
    SharedPvcScanPlan,
    plan_shared_pvc_scan,
    supports_batch_output_scan,
)
from .workspace_files import (
    FindUnavailable,
    OutputsDirMissing,
    _scan_workspace_files,
    _stat_size,
    resolve_workspace_path,
    scan_outputs_once,
    scan_outputs_multi,
)

logger = logging.getLogger(__name__)

reports_router = APIRouter(prefix="/reports", tags=["reports"])

#: 文本类后缀（详情时给正文）。
_TEXT_SUFFIXES = frozenset(
    {".md", ".txt", ".json", ".csv", ".log", ".yaml", ".yml"},
)

#: 正文最大字节数（超过截断，完整内容走下载）。
_MAX_CONTENT_BYTES = 1024 * 1024

#: 扫描会话的并发上限（避免一次性打爆沙箱）。沙箱 exec 是 IO 等待型，
#: 并发直接换吞吐；可用环境变量覆盖。
_SCAN_CONCURRENCY = 16

#: 扫描并发度的环境变量名。
_SCAN_CONCURRENCY_ENV = "REPORTS_SCAN_CONCURRENCY"

#: 列表扫描的服务端超时（秒）。超时后返回已扫到的部分并置 truncated，
#: 避免整个页面 504；可用环境变量覆盖。
_SCAN_TIMEOUT_SECONDS = 60.0

#: 扫描超时的环境变量名。
_SCAN_TIMEOUT_ENV = "REPORTS_SCAN_TIMEOUT_SECONDS"

#: 沙箱不支持 find -printf 时只提示一次（镜像属性，重复刷屏无意义）。
_find_unavailable_warned = False

#: 默认时间窗（月）。
_DEFAULT_MONTHS = 6

#: 每个月的天数（时间窗换算用）。
_DAYS_PER_MONTH = 30

#: 时间窗下推到会话 ``updated_at`` 时的缓冲天数。
#: 产物 mtime 与会话 updated_at 可能略有偏差（会话每轮对话都刷新
#: ``updated_at``），把查询下界再往前放宽这么多天，边界才不会漏文件。
_TIME_WINDOW_BUFFER_DAYS = 30

#: 列表结果缓存的 TTL（秒）：TTL 内同样的查询直接返回，不再扫沙箱。
_CACHE_TTL_SECONDS = 15.0

#: 缓存 TTL 的环境变量名。
_CACHE_TTL_ENV = "REPORTS_CACHE_TTL_SECONDS"

#: 进程内列表缓存：键 → (缓存时刻, 响应体)。
#: 键里含 user_id，不会跨用户命中；多副本各持一份、不共享。
_list_cache: dict[tuple[Any, ...], tuple[float, "ReportListResponse"]] = {}


def _scan_concurrency() -> int:
    """扫描并发度：环境变量优先，非法或非正值回落默认。"""
    raw = os.environ.get(_SCAN_CONCURRENCY_ENV)
    if raw:
        try:
            value = int(raw)
        except ValueError:
            return _SCAN_CONCURRENCY
        if value > 0:
            return value
    return _SCAN_CONCURRENCY


def _scan_timeout() -> float:
    """扫描超时秒数：环境变量优先，非法或非正值回落默认。"""
    raw = os.environ.get(_SCAN_TIMEOUT_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _SCAN_TIMEOUT_SECONDS
        if value > 0:
            return value
    return _SCAN_TIMEOUT_SECONDS


# ---------------------------------------------------------------------------
# 列表结果缓存
# ---------------------------------------------------------------------------
def _cache_ttl() -> float:
    """缓存 TTL 秒数：环境变量优先，非法或非正值回落默认。"""
    raw = os.environ.get(_CACHE_TTL_ENV)
    if raw:
        try:
            value = float(raw)
        except ValueError:
            return _CACHE_TTL_SECONDS
        if value > 0:
            return value
    return _CACHE_TTL_SECONDS


def _cache_key(
    user_id: str,
    agent_id: str | None,
    months: int,
    keyword: str | None,
    max_sessions: int,
    page: int,
    size: int,
) -> tuple[Any, ...]:
    """列表结果缓存键。

    必须含 ``user_id``（否则会跨用户串数据），其余是影响结果的查询参数。
    """
    return (
        user_id,
        agent_id or "",
        months,
        (keyword or "").strip().lower(),
        max_sessions,
        page,
        size,
    )


def _cache_get(key: tuple[Any, ...]) -> ReportListResponse | None:
    """取缓存中的响应体；过期即丢弃并返回 ``None``（调用方重新计算）。"""
    entry = _list_cache.get(key)
    if entry is None:
        return None
    stored_at, response = entry
    # 用 ``>=``：TTL 到点即失效（时钟精度不足时 ``>`` 可能判不出过期）。
    if time.monotonic() - stored_at >= _cache_ttl():
        _list_cache.pop(key, None)
        return None
    return response


def _cache_put(key: tuple[Any, ...], response: ReportListResponse) -> None:
    """写入缓存，顺手清掉过期条目（避免缓存无限增长）。"""
    now = time.monotonic()
    ttl = _cache_ttl()
    for stale in [k for k, (t, _) in _list_cache.items() if now - t > ttl]:
        _list_cache.pop(stale, None)
    _list_cache[key] = (now, response)


# ---------------------------------------------------------------------------
# 时间窗
# ---------------------------------------------------------------------------
def _to_epoch(stamp: datetime) -> float:
    """时间 → epoch 秒；naive 视为 UTC（与框架 ``_utcnow`` 口径一致）。"""
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=UTC).timestamp()
    return stamp.timestamp()


def _window_cutoff(months: int) -> datetime:
    """会话 ``updated_at`` 的查询下界（naive UTC）。

    产物时间窗是「最近 N 个月」（按文件 mtime），会话 ``updated_at`` 每轮
    对话刷新、不会早于它写的产物，因此下界按同一口径再往前放宽
    ``_TIME_WINDOW_BUFFER_DAYS`` 天，既能少查又不会漏边界文件。
    """
    epoch = (
        time.time()
        - months * _DAYS_PER_MONTH * 86400
        - _TIME_WINDOW_BUFFER_DAYS * 86400
    )
    return datetime.fromtimestamp(epoch, tz=UTC).replace(tzinfo=None)


def _within_window(stamp: Any, cutoff: datetime) -> bool:
    """会话更新时间是否落在时间窗内（取不到时间按"在窗内"处理）。"""
    if stamp is None or not hasattr(stamp, "timestamp"):
        return True
    try:
        return _to_epoch(stamp) >= _to_epoch(cutoff)
    except (OverflowError, OSError, ValueError):
        return True


def _session_sort_key(stamp: Any, session_id: str) -> tuple[float, str]:
    """会话排序键：更新时间倒序；同一时间按会话编号倒序（顺序稳定）。"""
    if stamp is None or not hasattr(stamp, "timestamp"):
        return (0.0, session_id)
    try:
        return (_to_epoch(stamp), session_id)
    except (OverflowError, OSError, ValueError):
        return (0.0, session_id)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------
class ReportItem(BaseModel):
    """报告列表项。"""

    report_id: str
    name: str
    format: str
    size: int
    created_at: str | None
    agent_id: str
    agent_name: str
    session_id: str
    virtual_path: str


class ReportListResponse(BaseModel):
    """报告列表响应。"""

    items: list[ReportItem]
    total: int
    page: int
    size: int
    scanned_sessions: int
    truncated: bool
    window_months: int


class ReportDetail(BaseModel):
    """报告详情响应。"""

    report_id: str
    name: str
    format: str
    size: int
    created_at: str | None
    agent_id: str
    agent_name: str
    session_id: str
    virtual_path: str
    content_type: str
    is_text: bool
    previewable: bool
    content: str | None
    truncated: bool
    download_url: str


# ---------------------------------------------------------------------------
# report_id 编解码
# ---------------------------------------------------------------------------
def encode_report_id(
    agent_id: str,
    session_id: str,
    virtual_path: str,
) -> str:
    """把三元组编码成不透明 id（base64url，无 padding）。"""
    payload = json.dumps(
        {"a": agent_id, "s": session_id, "p": virtual_path},
        ensure_ascii=False,
    )
    return (
        base64.urlsafe_b64encode(payload.encode("utf-8"))
        .decode("ascii")
        .rstrip("=")
    )


def decode_report_id(report_id: str) -> tuple[str, str, str]:
    """解码 ``report_id`` → ``(agent_id, session_id, virtual_path)``。

    Raises:
        `HTTPException`: id 非法时返回 400。
    """
    try:
        padded = report_id + "=" * (-len(report_id) % 4)
        raw = base64.urlsafe_b64decode(padded.encode("ascii"))
        payload = json.loads(raw.decode("utf-8"))
        agent_id = str(payload["a"])
        session_id = str(payload["s"])
        virtual_path = str(payload["p"])
    except Exception as exc:  # noqa: BLE001 —— 任何解析失败都按非法 id 处理
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"Invalid report_id: {exc}",
        ) from exc
    return agent_id, session_id, virtual_path


def _parse_mtime(modified: str | None) -> float | None:
    """把扫描器给的 UTC 时间串换算成 epoch 秒（解析失败返回 None）。"""
    if not modified:
        return None
    try:
        parsed = datetime.strptime(modified, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return None
    return parsed.replace(tzinfo=UTC).timestamp()


def _file_name(virtual_path: str) -> str:
    """取文件名（``/`` 与 ``\\`` 都能切）。"""
    return virtual_path.replace("\\", "/").rsplit("/", 1)[-1]


def _file_format(name: str) -> str:
    """取大写后缀（无后缀为 ``FILE``）。"""
    if "." not in name:
        return "FILE"
    suffix = name.rsplit(".", 1)[-1]
    return suffix.upper() if suffix else "FILE"


def _is_text_file(name: str) -> bool:
    """是否文本类（可在线展示）。"""
    lowered = name.lower()
    return any(lowered.endswith(suffix) for suffix in _TEXT_SUFFIXES)


# ---------------------------------------------------------------------------
# 扫描
# ---------------------------------------------------------------------------
async def _scan_session_outputs(
    user_id: str,
    agent_id: str,
    session_id: str,
    storage: StorageBase,
    workspace_manager: WorkspaceManagerBase,
) -> list[tuple[str, str | None]]:
    """扫描一个会话的 ``user-data/outputs/``。

    Returns:
        `list[tuple[str, str | None]]`: ``(virtual_path, modified)`` 列表；
        会话不存在 / 目录不存在时返回空列表。
    """
    session_record = await storage.get_session(user_id, agent_id, session_id)
    if session_record is None:
        return []
    workspace = await workspace_manager.get_workspace(
        user_id,
        agent_id,
        session_id,
        session_record.config.workspace_id,
    )
    backend = workspace.get_backend()
    outputs_dir = backend.join_path(
        workspace.workdir,
        DEFAULT_USER_DATA_DIR,
        DEFAULT_USER_OUTPUTS_DIR,
    )
    rel = f"{DEFAULT_USER_DATA_DIR}/{DEFAULT_USER_OUTPUTS_DIR}"
    try:
        # 首选一次 exec 拿齐路径 / 类型 / mtime（省掉逐文件的 2 次 exec）。
        return await scan_outputs_once(backend, outputs_dir, rel)
    except OutputsDirMissing:
        # 会话从未写过产物：目录不存在就是空结果，不必再回退扫一遍。
        return []
    except FindUnavailable as exc:
        global _find_unavailable_warned
        if not _find_unavailable_warned:
            _find_unavailable_warned = True
            logger.warning(
                "reports: sandbox find does not support -printf (%s); "
                "falling back to per-file scan, one-shot speedup inactive",
                exc,
            )
    except Exception as exc:  # noqa: BLE001 —— find 不可用时回退逐文件扫描
        logger.debug(
            "reports: one-shot scan failed, fallback to per-file scan: %s",
            exc,
        )
    files: list[Any] = []
    await _scan_workspace_files(
        backend,
        outputs_dir,
        rel,
        0,
        files,
        with_size=False,
    )
    return [(f.virtual_path, f.modified) for f in files]


async def _collect_sessions(
    user_id: str,
    agent_id: str | None,
    storage: StorageBase,
    cutoff: datetime | None = None,
    max_sessions: int | None = None,
) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    """列出待扫描的会话与智能体名映射。

    Args:
        cutoff: 只保留 ``updated_at`` 不早于该时刻的会话（时间窗下推）；
            ``None`` 表示不过滤。
        max_sessions: 最多保留的会话数；实际保留 ``max_sessions + 1`` 条，
            多出来的那条用来告诉调用方"还有更多"（截断标记）。

    Returns:
        `tuple`: ``(sessions, agent_names)``，``sessions`` 元素为
        ``(agent_id, agent_name, session_id)``，按会话更新时间倒序。
    """
    agent_names: dict[str, str] = {}
    agent_ids: list[str] = []
    for record in await storage.list_agents(user_id):
        current_agent_id = getattr(record, "id", "") or ""
        if not current_agent_id:
            continue
        data = getattr(record, "data", None)
        agent_names[current_agent_id] = getattr(data, "name", "") or ""
        agent_ids.append(current_agent_id)

    sessions: list[tuple[str, str, str, Any]] = []
    stamps = await _lean_session_rows(
        user_id,
        agent_id,
        storage,
        cutoff=cutoff,
        max_sessions=max_sessions,
    )
    if stamps is not None:
        for row_agent_id, row_session_id, row_updated_at in stamps:
            sessions.append(
                (
                    row_agent_id,
                    agent_names.get(row_agent_id, ""),
                    row_session_id,
                    row_updated_at,
                ),
            )
    else:
        for current_agent_id in agent_ids:
            if agent_id and current_agent_id != agent_id:
                continue
            for session in await storage.list_sessions(
                user_id,
                current_agent_id,
            ):
                stamp = getattr(session, "updated_at", None)
                if cutoff is not None and not _within_window(stamp, cutoff):
                    continue
                sessions.append(
                    (
                        current_agent_id,
                        agent_names[current_agent_id],
                        getattr(session, "id", "") or "",
                        stamp,
                    ),
                )
    sessions.sort(
        key=lambda item: _session_sort_key(item[3], item[2]),
        reverse=True,
    )
    if max_sessions is not None:
        # 多留一条：调用方据此判断"是否还有更多会话"。
        sessions = sessions[: max_sessions + 1]
    return [(a, n, s) for a, n, s, _ in sessions], agent_names


async def _lean_session_rows(
    user_id: str,
    agent_id: str | None,
    storage: StorageBase,
    cutoff: datetime | None = None,
    max_sessions: int | None = None,
) -> list[tuple[str, str, Any]] | None:
    """轻量查询会话 ``(agent_id, session_id, updated_at)``，不取 payload。

    框架 ``list_sessions`` 按 ``SELECT 整行 ... ORDER BY`` 查询，会把
    ``sessions.payload``（整段会话内容的大 JSON 列）拖进数据库排序，
    MySQL sort buffer 装不下即报 1038（Out of sort memory）；报告扫描
    只需要会话编号与时间，因此按列直查且不在数据库侧排序，顺序由调用
    方用 Python 完成。非 SQL 主存储或查询失败返回 ``None``，由调用方
    回退 ``storage.list_sessions``。

    Args:
        cutoff: 只取 ``updated_at`` 不早于该时刻的会话（时间窗下推，
            源头少查少扫）；``None`` 表示不过滤。
        max_sessions: 最多返回的会话数；实际取 ``max_sessions + 1`` 条，
            多出来的那条表示"还有更多"。
    """
    try:
        from sqlalchemy import select

        from agentscope.app.storage._sql._tables import SessionRow
    except ImportError:
        return None

    session_factory = getattr(storage, "_session", None)
    if session_factory is None:
        return None
    try:
        async with session_factory() as sess:
            stmt = select(
                SessionRow.agent_id,
                SessionRow.id,
                SessionRow.updated_at,
            ).where(SessionRow.user_id == user_id)
            if agent_id:
                stmt = stmt.where(SessionRow.agent_id == agent_id)
            if cutoff is not None:
                stmt = stmt.where(SessionRow.updated_at >= cutoff)
            stmt = stmt.order_by(
                SessionRow.updated_at.desc(),
                SessionRow.id.desc(),
            )
            if max_sessions is not None:
                stmt = stmt.limit(max_sessions + 1)
            rows = (await sess.execute(stmt)).all()
    except Exception:  # noqa: BLE001 —— 轻量查询失败不阻断列表兜底
        logger.debug(
            "reports: lean session query failed; fallback to list_sessions",
            exc_info=True,
        )
        return None
    return [(row[0], row[1], row[2]) for row in rows]


# ---------------------------------------------------------------------------
# 快路径规划（共享 PVC 模式）
# ---------------------------------------------------------------------------
async def _fetch_workspace_ids(
    storage: StorageBase,
    user_id: str,
    agent_id: str,
    session_ids: list[str],
) -> dict[str, str] | None:
    """取这批会话持久化的 ``workspace_id``。

    用途：判断是否多个会话共用同一个工作区（显式绑定 / 团队借用）——这类
    会话的工作区归属与现状不一致，不能走快路径。

    Returns:
        `dict[str, str] | None`: 会话编号 → workspace_id；查不到（表结构不
        支持 / 查询失败）时返回 ``None``，调用方回退逐会话流程。
    """
    try:
        from sqlalchemy import func, select

        from agentscope.app.storage._sql._tables import SessionRow
    except ImportError:
        return None

    session_factory = getattr(storage, "_session", None)
    if session_factory is None:
        return None
    try:
        async with session_factory() as sess:
            stmt = select(
                SessionRow.id,
                func.json_unquote(
                    func.json_extract(
                        SessionRow.payload,
                        "$.config.workspace_id",
                    ),
                ),
            ).where(SessionRow.user_id == user_id)
            if agent_id:
                stmt = stmt.where(SessionRow.agent_id == agent_id)
            if session_ids:
                stmt = stmt.where(SessionRow.id.in_(session_ids))
            rows = (await sess.execute(stmt)).all()
    except Exception:  # noqa: BLE001 —— 查不到绑定信息就不冒险走快路径
        logger.debug(
            "reports: workspace_id query failed; skip fast scan",
            exc_info=True,
        )
        return None
    return {row[0]: (row[1] or "") for row in rows}


@dataclass
class _GroupPlan:
    """某个智能体这组会话的扫描计划。"""

    #: 快路径计划（None = 整组走逐会话流程）。
    fast: SharedPvcScanPlan | None = None

    #: 需要走逐会话流程的会话（显式绑定、共用工作区的会话）。
    slow_items: list[tuple[str, str, str]] = field(default_factory=list)


async def _plan_group(
    user_id: str,
    agent_id: str,
    group_items: list[tuple[str, str, str]],
    storage: StorageBase,
    workspace_manager: WorkspaceManagerBase,
) -> _GroupPlan:
    """为同一智能体的一组会话规划扫描方式。

    共享 PVC 模式下该智能体的会话共用一个 PVC，可「一次工作区交互 + 一条
    find」扫完；不满足条件则整组走逐会话流程。
    """
    if not supports_batch_output_scan(workspace_manager):
        return _GroupPlan()
    session_ids = [item[2] for item in group_items]
    # 绑定信息查不到（不支持 JSON 取值的存储 / 查询失败）时不阻断快路径：
    # 目录由会话编号推导，与绑定无关；只有共用工作区的会话需要区别对待。
    workspace_ids = (
        await _fetch_workspace_ids(storage, user_id, agent_id, session_ids)
        or {}
    )
    counter = Counter(workspace_ids.values())
    shared = {
        session_id
        for session_id, ws_id in workspace_ids.items()
        if counter[ws_id] > 1
    }
    eligible = [item for item in group_items if item[2] not in shared]
    slow_items = [item for item in group_items if item[2] in shared]
    if not eligible:
        return _GroupPlan(slow_items=slow_items)
    anchor = eligible[0]
    plan = await plan_shared_pvc_scan(
        workspace_manager,
        user_id,
        agent_id,
        [item[2] for item in eligible],
        anchor_session_id=anchor[2],
        anchor_workspace_id=workspace_ids.get(anchor[2]),
    )
    if plan is None:
        return _GroupPlan(slow_items=group_items)
    return _GroupPlan(fast=plan, slow_items=slow_items)


# ---------------------------------------------------------------------------
# 接口
# ---------------------------------------------------------------------------
@reports_router.get("", response_model=ReportListResponse)
async def list_reports(
    keyword: str | None = Query(None, description="报告名称模糊匹配（不查内容）"),
    agent_id: str | None = Query(None, description="只看指定智能体"),
    months: int = Query(
        _DEFAULT_MONTHS,
        ge=1,
        le=120,
        description="只看最近 N 个月（按文件 mtime）",
    ),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=100),
    max_sessions: int = Query(200, ge=1, le=1000),
    refresh: int = Query(
        0,
        ge=0,
        le=1,
        description="1 = 绕过进程内缓存，强制重新扫描",
    ),
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> ReportListResponse:
    """列当前用户的报告（跨全部智能体的全部会话）。"""
    cache_key = _cache_key(
        user_id,
        agent_id,
        months,
        keyword,
        max_sessions,
        page,
        size,
    )
    if not refresh:
        cached = _cache_get(cache_key)
        if cached is not None:
            return cached

    # 会话层的时间窗下推：源头就只查窗口内的会话，旧会话不再白扫。
    session_cutoff = _window_cutoff(months)
    sessions, _ = await _collect_sessions(
        user_id,
        agent_id,
        storage,
        cutoff=session_cutoff,
        max_sessions=max_sessions,
    )
    truncated = len(sessions) > max_sessions
    scanned_sessions = sessions[:max_sessions]

    timeout = _scan_timeout()
    started = time.monotonic()

    # 同一智能体的会话归为一组：共享 PVC 模式下它们共用一个 PVC，可用
    # 「一次工作区交互 + 一条 find」扫完该组全部会话（规划阶段完成）。
    groups: dict[str, list[tuple[str, str, str]]] = {}
    for item in scanned_sessions:
        groups.setdefault(item[0], []).append(item)

    plans: dict[str, _GroupPlan] = {}
    for group_agent_id, group_items in groups.items():
        plans[group_agent_id] = await _plan_group(
            user_id,
            group_agent_id,
            group_items,
            storage,
            workspace_manager,
        )

    semaphore = asyncio.Semaphore(_scan_concurrency())

    #: 会话编号 → 该会话扫到的文件（只有扫完的会话才在表里）。
    results: dict[str, list[tuple[str, str | None]]] = {}

    async def _scan_one(item: tuple[str, str, str]) -> None:
        session_id = item[2]
        async with semaphore:
            try:
                results[session_id] = await _scan_session_outputs(
                    user_id,
                    item[0],
                    session_id,
                    storage,
                    workspace_manager,
                )
            except Exception as exc:  # noqa: BLE001 —— 单会话失败不影响其它
                logger.debug(
                    "reports: scan session %s failed: %s",
                    session_id,
                    exc,
                )
                results[session_id] = []

    async def _scan_items(items: list[tuple[str, str, str]]) -> None:
        await asyncio.gather(
            *[_scan_one(item) for item in items],
            return_exceptions=True,
        )

    async def _scan_fast(
        plan: SharedPvcScanPlan,
    ) -> dict[str, list[tuple[str, str | None]]] | None:
        """快路径：一条 find 扫多个会话。返回 ``None`` 表示失败、需回退。"""
        try:
            return await scan_outputs_multi(
                plan.backend,
                plan.root,
                plan.session_ids,
            )
        except OutputsDirMissing:
            # 该智能体还没有任何会话产物目录。
            return {}
        except FindUnavailable as exc:
            global _find_unavailable_warned
            if not _find_unavailable_warned:
                _find_unavailable_warned = True
                logger.warning(
                    "reports: sandbox find does not support -printf (%s); "
                    "falling back to per-file scan, one-shot speedup inactive",
                    exc,
                )
            return None
        except Exception as exc:  # noqa: BLE001 —— 快路径失败回退原流程
            logger.debug(
                "reports: fast multi-session scan failed: %s",
                exc,
            )
            return None

    async def _run_group(
        group_agent_id: str,
        group_items: list[tuple[str, str, str]],
    ) -> None:
        plan = plans.get(group_agent_id) or _GroupPlan()
        if plan.fast is not None:
            files = await _scan_fast(plan.fast)
            if files is not None:
                for session_id in plan.fast.session_ids:
                    results[session_id] = files.get(session_id, [])
                # 显式绑定、共用工作区的会话仍走原流程。
                if plan.slow_items:
                    await _scan_items(plan.slow_items)
                return
        await _scan_items(group_items)

    tasks = [
        asyncio.create_task(_run_group(group_agent_id, group_items))
        for group_agent_id, group_items in groups.items()
    ]
    # 规划阶段已消耗一部分预算，扫描阶段用剩余预算。
    remaining = max(0.5, timeout - (time.monotonic() - started))
    done: set[asyncio.Task] = set()
    pending: set[asyncio.Task] = set()
    if tasks:
        try:
            done, pending = await asyncio.wait(tasks, timeout=remaining)
        except asyncio.CancelledError:
            for task in tasks:
                task.cancel()
            raise
    timed_out = bool(pending)
    if pending:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        logger.warning(
            "reports: scan timeout after %.1fs, %d/%d sessions finished",
            timeout,
            len(results),
            len(scanned_sessions),
        )

    # 必须按会话原顺序收集：去重键是 (agent_id, virtual_path)，先遇到的
    # 会话胜出，顺序变了去重结果就会与现状不一致。
    scan_results: list[list[tuple[str, str | None]]] = [
        results.get(item[2], []) for item in scanned_sessions
    ]
    completed = len(results)

    cutoff = time.time() - months * _DAYS_PER_MONTH * 86400
    needle = (keyword or "").strip().lower()
    # 超时截断也是"截断"：让前端提示"结果可能不完整"。
    truncated = truncated or timed_out

    items: list[ReportItem] = []
    # 工作区可能是「按智能体共享」的（hash 路由下同一智能体的多个会话指向
    # 同一个目录），同一份产物会被每个会话各扫到一次——按 (agent, 路径) 去重，
    # 保留最新会话那条，避免列表里出现重复报告。
    seen: set[tuple[str, str]] = set()
    for item, files in zip(scanned_sessions, scan_results):
        cur_agent_id, agent_name, session_id = item
        for virtual_path, modified in files:
            name = _file_name(virtual_path)
            if needle and needle not in name.lower():
                continue
            mtime = _parse_mtime(modified)
            if mtime is not None and mtime < cutoff:
                continue
            dedupe_key = (cur_agent_id, virtual_path)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)
            items.append(
                ReportItem(
                    report_id=encode_report_id(
                        cur_agent_id,
                        session_id,
                        virtual_path,
                    ),
                    name=name,
                    format=_file_format(name),
                    size=0,
                    created_at=modified,
                    agent_id=cur_agent_id,
                    agent_name=agent_name,
                    session_id=session_id,
                    virtual_path=virtual_path,
                ),
            )

    items.sort(key=lambda entry: entry.created_at or "", reverse=True)
    total = len(items)
    start = (page - 1) * size
    response = ReportListResponse(
        items=items[start : start + size],
        total=total,
        page=page,
        size=size,
        scanned_sessions=completed,
        truncated=truncated,
        window_months=months,
    )
    _cache_put(cache_key, response)
    return response


async def _resolve_report_file(
    user_id: str,
    report_id: str,
    storage: StorageBase,
    workspace_manager: WorkspaceManagerBase,
) -> tuple[str, str, str, Any, Any]:
    """解码 report_id、校验归属并定位文件。

    Returns:
        `tuple`: ``(agent_id, session_id, virtual_path, backend, resolved)``。

    Raises:
        `HTTPException`: id 非法 → 400；会话不属于当前用户 / 文件不存在 → 404。
    """
    cur_agent_id, session_id, virtual_path = decode_report_id(report_id)
    session_record = await storage.get_session(user_id, cur_agent_id, session_id)
    if session_record is None:
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            "Report not found.",
        )
    workspace = await workspace_manager.get_workspace(
        user_id,
        cur_agent_id,
        session_id,
        session_record.config.workspace_id,
    )
    backend = workspace.get_backend()
    try:
        resolved = resolve_workspace_path(
            workspace.workdir,
            virtual_path,
            backend,
        )
    except ValueError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if not await backend.file_exists(resolved):
        raise HTTPException(
            status.HTTP_404_NOT_FOUND,
            f"File not found: {virtual_path}",
        )
    return cur_agent_id, session_id, virtual_path, backend, resolved


async def _agent_name(
    user_id: str,
    agent_id: str,
    storage: StorageBase,
) -> str:
    """取智能体展示名（取不到返回空串）。"""
    try:
        record = await storage.get_agent(user_id, agent_id)
    except Exception:  # noqa: BLE001 —— 取名失败不影响主流程
        return ""
    data = getattr(record, "data", None)
    return getattr(data, "name", "") or ""


@reports_router.get("/{report_id}", response_model=ReportDetail)
async def get_report(
    report_id: str,
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> ReportDetail:
    """报告详情：文本类给正文，其余类型只给下载链接。"""
    cur_agent_id, session_id, virtual_path, backend, resolved = (
        await _resolve_report_file(
            user_id,
            report_id,
            storage,
            workspace_manager,
        )
    )
    name = _file_name(virtual_path)
    is_text = _is_text_file(name)
    size = await _stat_size(backend, resolved) or 0
    mtime = await backend.stat_mtime(resolved)
    created_at = None
    if mtime is not None:
        created_at = datetime.fromtimestamp(mtime, tz=UTC).strftime(
            "%Y-%m-%d %H:%M:%S",
        )
    content: str | None = None
    truncated = False
    if is_text:
        raw = await backend.read_file(resolved)
        truncated = len(raw) > _MAX_CONTENT_BYTES
        content = raw[:_MAX_CONTENT_BYTES].decode("utf-8", errors="replace")
    content_type = (
        mimetypes.guess_type(name)[0]
        or ("text/plain" if is_text else "application/octet-stream")
    )
    return ReportDetail(
        report_id=report_id,
        name=name,
        format=_file_format(name),
        size=size,
        created_at=created_at,
        agent_id=cur_agent_id,
        agent_name=await _agent_name(user_id, cur_agent_id, storage),
        session_id=session_id,
        virtual_path=virtual_path,
        content_type=content_type,
        is_text=is_text,
        previewable=is_text,
        content=content,
        truncated=truncated,
        download_url=f"/api/reports/{report_id}/download",
    )


@reports_router.get("/{report_id}/download")
async def download_report(
    report_id: str,
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> Response:
    """下载报告原始文件。"""
    _, _, virtual_path, backend, resolved = await _resolve_report_file(
        user_id,
        report_id,
        storage,
        workspace_manager,
    )
    content = await backend.read_file(resolved)
    filename = _file_name(virtual_path)
    content_type = (
        mimetypes.guess_type(filename)[0] or "application/octet-stream"
    )
    # RFC 5987：中文文件名必须走 filename*，否则浏览器拿到的名字乱码。
    try:
        filename.encode("latin-1")
    except UnicodeEncodeError:
        fallback = filename.encode("ascii", errors="ignore").decode(
            "ascii",
        ).strip() or "download"
        content_disposition = (
            f'attachment; filename="{fallback}"; '
            f"filename*=UTF-8''{quote(filename, safe='')}"
        )
    else:
        content_disposition = f'attachment; filename="{filename}"'
    return Response(
        content=content,
        media_type=content_type,
        headers={"Content-Disposition": content_disposition},
    )


__all__ = [
    "ReportDetail",
    "ReportItem",
    "ReportListResponse",
    "decode_report_id",
    "encode_report_id",
    "reports_router",
]
