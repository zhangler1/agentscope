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
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
import time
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
from .workspace_files import (
    _scan_workspace_files,
    _stat_size,
    resolve_workspace_path,
)

logger = logging.getLogger(__name__)

reports_router = APIRouter(prefix="/reports", tags=["reports"])

#: 文本类后缀（详情时给正文）。
_TEXT_SUFFIXES = frozenset(
    {".md", ".txt", ".json", ".csv", ".log", ".yaml", ".yml"},
)

#: 正文最大字节数（超过截断，完整内容走下载）。
_MAX_CONTENT_BYTES = 1024 * 1024

#: 扫描会话的并发上限（避免一次性打爆沙箱）。
_SCAN_CONCURRENCY = 6

#: 默认时间窗（月）。
_DEFAULT_MONTHS = 6

#: 每个月的天数（时间窗换算用）。
_DAYS_PER_MONTH = 30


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
    files: list[Any] = []
    await _scan_workspace_files(
        backend,
        outputs_dir,
        f"{DEFAULT_USER_DATA_DIR}/{DEFAULT_USER_OUTPUTS_DIR}",
        0,
        files,
        with_size=False,
    )
    return [(f.virtual_path, f.modified) for f in files]


async def _collect_sessions(
    user_id: str,
    agent_id: str | None,
    storage: StorageBase,
) -> tuple[list[tuple[str, str, str]], dict[str, str]]:
    """列出待扫描的会话与智能体名映射。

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
    stamps = await _lean_session_rows(user_id, agent_id, storage)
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
                sessions.append(
                    (
                        current_agent_id,
                        agent_names[current_agent_id],
                        getattr(session, "id", "") or "",
                        getattr(session, "updated_at", None),
                    ),
                )
    sessions.sort(
        key=lambda item: (
            item[3].timestamp() if hasattr(item[3], "timestamp") else 0.0
        ),
        reverse=True,
    )
    return [(a, n, s) for a, n, s, _ in sessions], agent_names


async def _lean_session_rows(
    user_id: str,
    agent_id: str | None,
    storage: StorageBase,
) -> list[tuple[str, str, Any]] | None:
    """轻量查询会话 ``(agent_id, session_id, updated_at)``，不取 payload。

    框架 ``list_sessions`` 按 ``SELECT 整行 ... ORDER BY`` 查询，会把
    ``sessions.payload``（整段会话内容的大 JSON 列）拖进数据库排序，
    MySQL sort buffer 装不下即报 1038（Out of sort memory）；报告扫描
    只需要会话编号与时间，因此按列直查且不在数据库侧排序，顺序由调用
    方用 Python 完成。非 SQL 主存储或查询失败返回 ``None``，由调用方
    回退 ``storage.list_sessions``。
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
            rows = (await sess.execute(stmt)).all()
    except Exception:  # noqa: BLE001 —— 轻量查询失败不阻断列表兜底
        logger.debug(
            "reports: lean session query failed; fallback to list_sessions",
            exc_info=True,
        )
        return None
    return [(row[0], row[1], row[2]) for row in rows]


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
    user_id: str = Depends(get_current_user_id),
    storage: StorageBase = Depends(get_storage),
    workspace_manager: WorkspaceManagerBase = Depends(get_workspace_manager),
) -> ReportListResponse:
    """列当前用户的报告（跨全部智能体的全部会话）。"""
    sessions, _ = await _collect_sessions(user_id, agent_id, storage)
    truncated = len(sessions) > max_sessions
    scanned_sessions = sessions[:max_sessions]

    semaphore = asyncio.Semaphore(_SCAN_CONCURRENCY)

    async def _scan(item: tuple[str, str, str]) -> list[tuple[str, str | None]]:
        async with semaphore:
            try:
                return await _scan_session_outputs(
                    user_id,
                    item[0],
                    item[2],
                    storage,
                    workspace_manager,
                )
            except Exception as exc:  # noqa: BLE001 —— 单会话失败不影响其它
                logger.debug(
                    "reports: scan session %s failed: %s",
                    item[2],
                    exc,
                )
                return []

    scan_results = await asyncio.gather(
        *[_scan(item) for item in scanned_sessions],
    )

    cutoff = time.time() - months * _DAYS_PER_MONTH * 86400
    needle = (keyword or "").strip().lower()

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
    return ReportListResponse(
        items=items[start : start + size],
        total=total,
        page=page,
        size=size,
        scanned_sessions=len(scanned_sessions),
        truncated=truncated,
        window_months=months,
    )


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
