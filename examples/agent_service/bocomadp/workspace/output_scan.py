# -*- coding: utf-8 -*-
"""报告列表的快路径规划（共享 PVC 模式）。

共享 PVC 模式下，一个 ``(user, agent)`` 的所有会话共用同一个 PVC
（PVC 名 = ``hash(user::agent)``，见 :mod:`._shared_pvc`），会话各占一个子目录
``/workspace/sessions/{session_id}``。因此可以：

* 用 **一次** ``get_workspace`` 拿到一个看得见整棵会话目录树的 backend；
* 用 **一条** ``find`` 扫出该 ``(user, agent)`` 全部会话的交付物。

目录规则只在 :mod:`._shared_pvc` 定义（``session_workdir`` /
``session_outputs_dir``），本模块不复制路径字符串。

管理器类型不支持、或会话的工作区绑定不是按会话推导的（显式绑定到别的会话）时，
规划器返回 ``None``，调用方回退逐会话流程——快路径只影响速度，不改变结果集。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ._shared_pvc import (
    SESSIONS_ROOT_DIR,
    SharedPvcK8sWorkspaceManager,
    session_workdir,
)


@dataclass(frozen=True)
class SharedPvcScanPlan:
    """快路径计划。

    Attributes:
        backend: 沙箱后端（绑定了挂载该 PVC 的池 Pod）。
        root: 会话目录根（``/workspace/sessions``）。
        session_ids: 允许参与本次扫描的会话编号（其余会话的文件一律丢弃，
            保持与逐会话扫描一致的结果集）。
    """

    backend: Any
    root: str
    session_ids: frozenset[str]


def supports_batch_output_scan(manager: Any) -> bool:
    """该管理器是否支持"一次工作区交互 + 一条 find 扫多会话"。

    仅共享 PVC 模式成立：传统 ``PER_AGENT`` 模式所有会话共用同一个目录，
    走快路径没有收益（且归属语义不同）。
    """
    return isinstance(manager, SharedPvcK8sWorkspaceManager)


async def plan_shared_pvc_scan(
    manager: Any,
    user_id: str,
    agent_id: str,
    session_ids: list[str],
    *,
    anchor_session_id: str | None = None,
    anchor_workspace_id: str | None = None,
) -> SharedPvcScanPlan | None:
    """规划共享 PVC 模式的快路径扫描。

    Args:
        manager: 工作区管理器。
        user_id: 会话属主。
        agent_id: 智能体编号（决定 PVC）。
        session_ids: 本次要扫描的会话编号。
        anchor_session_id: 锚点会话（用它的工作区交互拿 backend）。
        anchor_workspace_id: 锚点会话持久化的 ``workspace_id``（命中缓存
            时免一次冷启动）。

    Returns:
        `SharedPvcScanPlan | None`: 不可用时返回 ``None``，调用方回退原流程。
    """
    if not supports_batch_output_scan(manager) or not session_ids:
        return None
    anchor = anchor_session_id or session_ids[0]
    try:
        workspace = await manager.get_workspace(
            user_id,
            agent_id,
            anchor,
            anchor_workspace_id,
        )
    except Exception:  # noqa: BLE001 —— 规划失败即回退原流程
        return None
    # 锚点会话的工作区若不是按会话推导出来的（显式绑定到别的会话 / 共享
    # 目录），快路径算出的目录归属会与现状不一致 → 回退。
    if getattr(workspace, "workdir", "") != session_workdir(anchor):
        return None
    return SharedPvcScanPlan(
        backend=workspace.get_backend(),
        root=SESSIONS_ROOT_DIR,
        session_ids=frozenset(session_ids),
    )


__all__ = [
    "SharedPvcScanPlan",
    "plan_shared_pvc_scan",
    "supports_batch_output_scan",
]
