# -*- coding: utf-8 -*-
"""智能体市场发布审批表（``agent_market_review``）+ 异步访问层。

与 ``market_store.py`` 同一套模式：独立 declarative base，复用框架
存储的 ``_engine`` / ``_session_factory``，``ensure_review_tables``
幂等建表，``src/`` 框架零改动。

表语义（**一智能体每审核类型一记录**，按 ``(agent_id, review_type)``
upsert 覆盖，不留历史流水）：

- ``agent_id``    主键之一 = ``agents.id``（1:1，删智能体级联删行）；
- ``review_type`` 主键之一 = ``publish``（发布审批）/ ``delete``（删除审批）；
                  两类审批互不覆盖，同一智能体可同时各有一条；
- ``applicant``   申请人（owner user_id）；
- ``status``      pending / approved / rejected；
- ``reason``      拒绝理由（其他状态空串）；
- ``reviewer`` / ``reviewed_at``  最近一次审批人/时间（重新 publish 清空）；
- ``created_at`` / ``updated_at`` 申请/最近变更时间。

状态机::

    未提交 ─ publish → pending ─ approve → approved（同时插 agent_market 名单行）
                        └─ reject ─→ rejected ─ 重新 publish（清旧结论）→ pending

同一主键覆盖方案下 ``reviewer`` 的语义是"**最近一次审批人**"——同一
智能体同一审核类型被拒过又批过（重新发布），表里只剩最终一轮的结论；
上一轮的痕迹只存在于 ``[AGENT_MARKET_AUDIT]`` 控制台日志。审批表里**不存**
智能体名称/提示词快照：列表展示时从 ``agents`` 表现查（审的永远是
当前最新内容）。
"""
from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Any

from pydantic import BaseModel
from sqlalchemy import DateTime, Index, String, func, select
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

logger = logging.getLogger("bocomadp.market_review_store")

#: 待审批（发布申请已提交，等审批人处理）
STATUS_PENDING = "pending"
#: 已通过（同时已在 agent_market 名单内）
STATUS_APPROVED = "approved"
#: 已拒绝（reason 带理由，可修改后重新 publish）
STATUS_REJECTED = "rejected"

_VALID_STATUSES = (STATUS_PENDING, STATUS_APPROVED, STATUS_REJECTED)

#: 发布审批；调用方必须显式传 review_type
REVIEW_TYPE_PUBLISH = "publish"
#: 删除审批；已上架智能体删除时先落此类 pending，通过才真删
REVIEW_TYPE_DELETE = "delete"
_VALID_REVIEW_TYPES = (REVIEW_TYPE_PUBLISH, REVIEW_TYPE_DELETE)


def _check_review_type(review_type: str) -> str:
    """审批类型必填且只能是已知值；非法直接抛错，不做默认兜底。"""
    if review_type not in _VALID_REVIEW_TYPES:
        raise ValueError(f"invalid review_type: {review_type!r}")
    return review_type

#: "从未提交过发布"的合成状态（表里无记录时返回，
#: 不落库）
STATUS_NOT_SUBMITTED = "not_submitted"

#: 拒绝理由长度限制（与接口 422 校验一致）
REASON_MAX_LEN = 200


class _ReviewBase(DeclarativeBase):
    """bocomadp 专用 declarative base：只服务 agent_market_review 表。"""


class AgentMarketReviewRow(_ReviewBase):
    __tablename__ = "agent_market_review"

    agent_id: Mapped[str] = mapped_column(String(255), primary_key=True)
    review_type: Mapped[str] = mapped_column(String(16), primary_key=True)
    applicant: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default=STATUS_PENDING,
    )
    reason: Mapped[str] = mapped_column(String(200), nullable=False, default="")
    reviewer: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    # 发布档案：publish 弹窗填写的部门/系统/业务条线/说明，
    # 审批人据此判断批不批；approve 上架时复制进 agent_market 行。
    # 业务条线即 tag（与 agent_market.tag / 打标接口同一字段）；
    # 列名统一 system_name（存的是"系统名"，比 system 更达意），
    # 与接口字段同名免转换。
    department: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    system_name: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    tag: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    description: Mapped[str] = mapped_column(String(500), nullable=False, default="")
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(), nullable=False)

    __table_args__ = (Index("ix_agent_market_review_status", "status"),)


class AgentMarketReview(BaseModel):
    """一条发布审批记录（对应表里的一行）。"""

    agent_id: str
    review_type: str = REVIEW_TYPE_PUBLISH
    applicant: str = ""
    status: str = STATUS_PENDING
    reason: str = ""
    reviewer: str = ""
    department: str = ""
    system_name: str = ""
    tag: str = ""
    description: str = ""
    reviewed_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


def _now() -> datetime:
    """DateTime() 无时区列统一用 UTC naive 时间（与 market_store 一致）。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _session_factory(storage: Any) -> Any:
    return getattr(storage, "_session_factory", None)


def _row_to_entry(row: AgentMarketReviewRow) -> AgentMarketReview:
    return AgentMarketReview(
        agent_id=row.agent_id,
        review_type=row.review_type,
        applicant=row.applicant,
        status=row.status,
        reason=row.reason,
        reviewer=row.reviewer,
        department=row.department,
        system_name=row.system_name,
        tag=row.tag,
        description=row.description,
        reviewed_at=row.reviewed_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


#: SQLite 不支持 ALTER 换主键，重建表时按此列表搬列；老表缺列用默认值补
_REVIEW_BUSINESS_COLUMNS = (
    "applicant", "status", "reason", "reviewer",
    "department", "system_name", "tag", "description",
    "reviewed_at", "created_at", "updated_at",
)
_REVIEW_COLUMN_DEFAULTS = {
    "applicant": "''", "status": "'pending'", "reason": "''",
    "reviewer": "''", "department": "''", "system_name": "''",
    "tag": "''", "description": "''", "reviewed_at": "NULL",
    "created_at": "CURRENT_TIMESTAMP", "updated_at": "CURRENT_TIMESTAMP",
}


async def _rebuild_review_table_sqlite(conn: Any, old_cols: set[str]) -> None:
    """SQLite 专用：建新表（复合主键）→ 搬数据 → 换名。"""
    await conn.exec_driver_sql("DROP TABLE IF EXISTS agent_market_review__new")
    await conn.exec_driver_sql(
        "CREATE TABLE agent_market_review__new (\n"
        "    agent_id VARCHAR(255) NOT NULL,\n"
        "    review_type VARCHAR(16) NOT NULL DEFAULT 'publish',\n"
        "    applicant VARCHAR(255) NOT NULL DEFAULT '',\n"
        "    status VARCHAR(16) NOT NULL DEFAULT 'pending',\n"
        "    reason VARCHAR(200) NOT NULL DEFAULT '',\n"
        "    reviewer VARCHAR(255) NOT NULL DEFAULT '',\n"
        "    department VARCHAR(64) NOT NULL DEFAULT '',\n"
        "    system_name VARCHAR(64) NOT NULL DEFAULT '',\n"
        "    tag VARCHAR(64) NOT NULL DEFAULT '',\n"
        "    description VARCHAR(500) NOT NULL DEFAULT '',\n"
        "    reviewed_at DATETIME,\n"
        "    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
        "    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,\n"
        "    PRIMARY KEY (agent_id, review_type)\n"
        ")",
    )
    review_expr = (
        "COALESCE(NULLIF(review_type, ''), 'publish')"
        if "review_type" in old_cols else "'publish'"
    )
    target = ["agent_id", "review_type", *_REVIEW_BUSINESS_COLUMNS]
    select = [
        "agent_id", review_expr,
        *[
            c if c in old_cols else _REVIEW_COLUMN_DEFAULTS[c]
            for c in _REVIEW_BUSINESS_COLUMNS
        ],
    ]
    await conn.exec_driver_sql(
        f"INSERT INTO agent_market_review__new ({', '.join(target)}) "
        f"SELECT {', '.join(select)} FROM agent_market_review",
    )
    await conn.exec_driver_sql("DROP TABLE agent_market_review")
    await conn.exec_driver_sql(
        "ALTER TABLE agent_market_review__new RENAME TO agent_market_review",
    )
    await conn.exec_driver_sql(
        "CREATE INDEX ix_agent_market_review_status "
        "ON agent_market_review (status)",
    )


async def _migrate_review_type(engine: Any) -> None:
    """老库补 review_type 列、回填历史行、换复合主键（幂等）。"""
    from sqlalchemy import inspect

    async with engine.begin() as conn:
        def _snapshot(sync_conn: Any) -> tuple[set[str], list[str]]:
            insp = inspect(sync_conn)
            cols = {
                c["name"] for c in insp.get_columns("agent_market_review")
            }
            pk = list(
                insp.get_pk_constraint("agent_market_review").get(
                    "constrained_columns",
                ) or [],
            )
            return cols, pk

        cols, pk = await conn.run_sync(_snapshot)
        if "review_type" in cols and pk == ["agent_id", "review_type"]:
            return

        if "review_type" not in cols:
            await conn.exec_driver_sql(
                "ALTER TABLE agent_market_review ADD COLUMN review_type "
                "VARCHAR(16) NOT NULL DEFAULT 'publish'",
            )
        if getattr(engine.dialect, "name", "") == "sqlite":
            await _rebuild_review_table_sqlite(conn, cols)
            logger.info("agent_market_review: rebuilt with composite key")
            return

        await conn.exec_driver_sql(
            "UPDATE agent_market_review SET review_type='publish' "
            "WHERE review_type IS NULL OR review_type=''",
        )
        try:
            await conn.exec_driver_sql(
                "ALTER TABLE agent_market_review DROP PRIMARY KEY, "
                "ADD PRIMARY KEY (agent_id, review_type)",
            )
            logger.info("agent_market_review: composite primary key installed")
        except Exception as e:  # noqa: BLE001 - 多副本并发时另一个已完成
            logger.warning(
                "agent_market_review primary key migration skipped: %s", e,
            )


async def _backfill_market_entry_types(engine: Any) -> int:
    """把存量已审批上架的市场行回填为 ``published``（幂等）。

    新列默认 ``platform``，老库里审批通过的智能体需要按审批表结论反查：
    ``review_type='publish' AND status='approved'`` 的 agent_id 在名单表里的
    行改为 ``published``；其余（运营手动 INSERT）保持默认。
    必须在两张表都建好后调用——main.py 先 ensure_market_tables 再本函数。
    """
    async with engine.begin() as conn:
        result = await conn.exec_driver_sql(
            "UPDATE agent_market SET entry_type = 'published' "
            "WHERE agent_id IN ("
            "SELECT agent_id FROM agent_market_review "
            "WHERE review_type = 'publish' AND status = 'approved'"
            ")",
        )
        return int(getattr(result, "rowcount", 0) or 0)


async def ensure_review_tables(storage: Any) -> None:
    """启动时建表（幂等）+ 列级迁移 + 老库主键迁移 + 孤儿行清理 + 来源回填。"""
    engine = getattr(storage, "_engine", None)
    if engine is None:
        logger.warning(
            "storage has no _engine yet; skip agent_market_review "
            "table provisioning",
        )
        return
    async with engine.begin() as conn:
        await conn.run_sync(_ReviewBase.metadata.create_all)
    # 老库补列（create_all 只按表名跳过，不会给已存在的表加新列）
    from bocomadp.market_store import ensure_columns

    await ensure_columns(
        engine,
        {
            "agent_market_review": {
                "department": "VARCHAR(64) NOT NULL DEFAULT ''",
                "system_name": "VARCHAR(64) NOT NULL DEFAULT ''",
                "tag": "VARCHAR(64) NOT NULL DEFAULT ''",
                "description": "VARCHAR(500) NOT NULL DEFAULT ''",
            },
        },
    )
    await _migrate_review_type(engine)
    logger.info("ensured table agent_market_review")

    pruned = await prune_orphan_reviews(storage)
    if pruned:
        logger.info("pruned %d orphan agent_market_review rows", pruned)
    backfilled = await _backfill_market_entry_types(engine)
    if backfilled:
        logger.info(
            "backfilled entry_type='published' on %d agent_market rows",
            backfilled,
        )


async def get_review_record(
    storage: Any,
    agent_id: str,
    review_type: str,
) -> AgentMarketReview | None:
    """按 (agent_id, review_type) 取审批记录；无记录返回 None。

    ``review_type`` 必填，调用方显式指定要取哪类审批。
    """
    review_type = _check_review_type(review_type)
    factory = _session_factory(storage)
    if factory is None:
        return None
    async with factory() as session:
        row = await session.get(
            AgentMarketReviewRow, (agent_id, review_type),
        )
        return None if row is None else _row_to_entry(row)


async def upsert_pending_review(
    storage: Any,
    agent_id: str,
    applicant: str,
    meta: dict[str, str] | None = None,
    *,
    review_type: str,
) -> AgentMarketReview:
    """提交/重新提交申请：记录置为 pending（upsert）。

    - 无记录 → 插入（created_at = now）；
    - 已 pending → 原样返回（幂等，不刷新 created_at——先到先审的
      排序依据不能被重复点击搅乱）；但**发布档案（meta）照常覆盖**
      ——用户改完弹窗表单再点发布，存的信息必须是最新的；
    - rejected / approved → 重置回 pending 并**清空旧结论**
      （reason / reviewer / reviewed_at 作废，updated_at = now）。

    ``meta`` = 发布档案 ``{"department", "system_name", "tag",
    "description"}``（tag 即业务条线），缺键兜底空串。``review_type``
    必填，发布审批传 publish、删除审批传 delete；两类记录互不覆盖。
    """
    review_type = _check_review_type(review_type)
    factory = _session_factory(storage)
    if factory is None:  # pragma: no cover - 无存储时业务层早就 503 了
        raise RuntimeError("storage has no session factory")
    now = _now()
    meta = meta or {}
    async with factory() as session:
        row = await session.get(
            AgentMarketReviewRow, (agent_id, review_type),
        )
        if row is None:
            row = AgentMarketReviewRow(
                agent_id=agent_id,
                review_type=review_type,
                applicant=applicant,
                status=STATUS_PENDING,
                reason="",
                reviewer="",
                department=meta.get("department", ""),
                system_name=meta.get("system_name", ""),
                tag=meta.get("tag", ""),
                description=meta.get("description", ""),
                reviewed_at=None,
                created_at=now,
                updated_at=now,
            )
            session.add(row)
        elif row.status != STATUS_PENDING:
            row.status = STATUS_PENDING
            row.applicant = applicant
            row.reason = ""
            row.reviewer = ""
            row.department = meta.get("department", "")
            row.system_name = meta.get("system_name", "")
            row.tag = meta.get("tag", "")
            row.description = meta.get("description", "")
            row.reviewed_at = None
            row.updated_at = now
        else:
            # 已 pending：结论字段不动，仅覆盖表单档案
            row.department = meta.get("department", "")
            row.system_name = meta.get("system_name", "")
            row.tag = meta.get("tag", "")
            row.description = meta.get("description", "")
            row.updated_at = now
        await session.commit()
        return _row_to_entry(row)


async def decide_review(
    storage: Any,
    agent_id: str,
    *,
    status: str,
    reviewer: str,
    reason: str = "",
    review_type: str,
) -> AgentMarketReview | None:
    """审批落锤：pending → approved / rejected（写入审批人/理由/时间）。

    仅允许从 pending 出发——对已办结（approved/rejected）的记录重复
    审批返回 None（路由层映射 409）。``status`` 必须是终态之一；
    ``review_type`` 必填，不允许省略。
    """
    review_type = _check_review_type(review_type)
    if status not in (STATUS_APPROVED, STATUS_REJECTED):
        raise ValueError(f"decision status must be approved/rejected: {status}")
    factory = _session_factory(storage)
    if factory is None:
        return None
    async with factory() as session:
        row = await session.get(
            AgentMarketReviewRow, (agent_id, review_type),
        )
        if row is None or row.status != STATUS_PENDING:
            return None
        row.status = status
        row.reviewer = reviewer
        row.reason = reason
        row.reviewed_at = _now()
        row.updated_at = row.reviewed_at
        await session.commit()
        return _row_to_entry(row)


async def delete_review_record(
    storage: Any,
    agent_id: str,
    review_type: str,
) -> bool:
    """删一条审批记录（撤申请 / 删智能体级联共用）；删到 True。

    ``review_type`` 必填；只删指定类型的那一条，另一类型保留。
    """
    review_type = _check_review_type(review_type)
    factory = _session_factory(storage)
    if factory is None:
        return False
    async with factory() as session:
        row = await session.get(
            AgentMarketReviewRow, (agent_id, review_type),
        )
        if row is None:
            return False
        await session.delete(row)
        await session.commit()
        return True


async def list_reviews(
    storage: Any,
    status: str | None = None,
) -> list[AgentMarketReview]:
    """按状态取审批记录；``status=None``（或 "all"）= 全部三种状态。

    审核工作台条件查询的数据源（排序/模糊过滤/分页在路由层做）。
    """
    if status == "all":
        status = None
    if status is not None and status not in _VALID_STATUSES:
        return []
    factory = _session_factory(storage)
    if factory is None:
        return []
    async with factory() as session:
        stmt = select(AgentMarketReviewRow)
        if status is not None:
            stmt = stmt.where(AgentMarketReviewRow.status == status)
        rows = (await session.execute(stmt)).scalars().all()
        return [_row_to_entry(r) for r in rows]


async def count_reviews_by_status(storage: Any) -> dict[str, int]:
    """按状态 GROUP BY 计数（审核页顶部四张统计卡的数据源）。

    返回 ``{"pending": n, "approved": n, "rejected": n}``（全部 =
    三者相加，路由层算，不查两次）。无记录的状态计 0。
    """
    factory = _session_factory(storage)
    counts = {s: 0 for s in _VALID_STATUSES}
    if factory is None:
        return counts
    async with factory() as session:
        rows = (
            await session.execute(
                select(
                    AgentMarketReviewRow.status,
                    func.count(AgentMarketReviewRow.agent_id),
                ).group_by(AgentMarketReviewRow.status),
            )
        ).all()
    for row_status, count in rows:
        if row_status in counts:
            counts[row_status] = int(count)
    return counts


async def review_status_map(
    storage: Any,
    agent_ids: list[str],
    *,
    review_type: str = REVIEW_TYPE_PUBLISH,
) -> dict[str, AgentMarketReview]:
    """批量取审批记录（列表接口附带发布/删除状态用）。

    两步小查询风格：一次 ``id IN`` 拿全部记录，避免逐条查询。
    ``review_type`` 指定取哪一类审批：``publish``（默认，发布状态）或
    ``delete``（删除申请）——两类记录按 ``(agent_id, review_type)``
    分开存、互不覆盖，删除审批不影响发布状态的取值。
    返回 ``{agent_id: AgentMarketReview}``，不在内的 id 缺席。
    """
    review_type = _check_review_type(review_type)
    if not agent_ids:
        return {}
    factory = _session_factory(storage)
    if factory is None:
        return {}
    async with factory() as session:
        rows = (
            await session.execute(
                select(AgentMarketReviewRow).where(
                    AgentMarketReviewRow.agent_id.in_(set(agent_ids)),
                    AgentMarketReviewRow.review_type == review_type,
                ),
            )
        ).scalars().all()
        return {r.agent_id: _row_to_entry(r) for r in rows}


async def prune_orphan_reviews(storage: Any) -> int:
    """清理孤儿审批行（agents 表里已不存在的智能体）。

    删除智能体时路由层会级联删审批行，但团队成员级联删除等绕过
    路径可能漏掉，启动时兜底扫一遍（与 ``market_store`` 同款）。
    """
    factory = _session_factory(storage)
    if factory is None:
        return 0
    try:
        from agentscope.app.storage._sql._tables import AgentRow
    except Exception:  # noqa: BLE001 - 非 SQL 存储（Redis）没有该表
        return 0
    async with factory() as session:
        alive = {
            agent_id
            for (agent_id,) in (
                await session.execute(select(AgentRow.id))
            ).all()
        }
        rows = (
            await session.execute(select(AgentMarketReviewRow))
        ).scalars().all()
        orphans = [r for r in rows if r.agent_id not in alive]
        for row in orphans:
            await session.delete(row)
        if orphans:
            await session.commit()
        return len(orphans)


__all__ = [
    "AgentMarketReview",
    "AgentMarketReviewRow",
    "REASON_MAX_LEN",
    "REVIEW_TYPE_DELETE",
    "REVIEW_TYPE_PUBLISH",
    "STATUS_APPROVED",
    "STATUS_NOT_SUBMITTED",
    "STATUS_PENDING",
    "STATUS_REJECTED",
    "decide_review",
    "delete_review_record",
    "ensure_review_tables",
    "get_review_record",
    "list_reviews",
    "prune_orphan_reviews",
    "review_status_map",
    "count_reviews_by_status",
    "upsert_pending_review",
]
