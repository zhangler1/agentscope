# -*- coding: utf-8 -*-
"""5.7 列表缓存 + 5.4 时间窗下推的单测。

沙箱用内存 backend 模拟：桩的 ``exec_shell`` 返回非 ``find -printf`` 约定的
输出 → 触发"回退逐文件扫描"，扫出来的结果与生产一致；工作区管理器记录调用
次数，用来判断"这次请求有没有真的去扫沙箱"。

时间一律用 naive UTC（与框架 ``_utcnow`` 写库口径一致）。
"""
from __future__ import annotations

import posixpath
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentscope.app.deps import (
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)

from bocomadp.routers import reports as reports_module
from bocomadp.routers.reports import reports_router

_DAY = 86400


def _now() -> datetime:
    """当前时间（naive UTC，与写库口径一致）。"""
    return datetime.now(UTC).replace(tzinfo=None)


# ---------------------------------------------------------------------------
# 内存桩
# ---------------------------------------------------------------------------
class _ShellResult:
    """桩 exec 结果：输出不是 ``find -printf`` 约定格式 → 触发回退扫描。"""

    def __init__(self, size: int) -> None:
        self.stdout = f"{size}\n".encode("utf-8")
        self.stderr = b""
        self.exit_code = 0

    def ok(self) -> bool:
        return True


class _FakeBackend:
    """posix 语义的内存文件系统（只实现扫描 / 读取用到的方法）。"""

    _path_module = posixpath

    def __init__(
        self,
        files: dict[str, bytes],
        mtimes: dict[str, float] | None = None,
    ) -> None:
        self.files = dict(files)
        self.mtimes = dict(mtimes or {})
        self.dirs: set[str] = set()
        for path in self.files:
            parts = path.strip("/").split("/")
            for index in range(1, len(parts)):
                self.dirs.add("/" + "/".join(parts[:index]))

    def abspath(self, rel: str, cwd: str) -> str:
        return posixpath.normpath(posixpath.join(cwd, rel))

    def normpath(self, path: str) -> str:
        return posixpath.normpath(path)

    def join_path(self, *parts: str) -> str:
        return posixpath.join(*parts)

    async def list_dir(self, path: str) -> list[str]:
        prefix = path.rstrip("/") + "/"
        names: set[str] = set()
        for item in list(self.files) + list(self.dirs):
            if item.startswith(prefix):
                rest = item[len(prefix) :]
                if rest and "/" not in rest:
                    names.add(rest)
        return sorted(names)

    async def is_dir(self, path: str) -> bool:
        return path in self.dirs

    async def stat_mtime(self, path: str) -> float | None:
        return self.mtimes.get(path)

    async def file_exists(self, path: str) -> bool:
        return path in self.files

    async def read_file(self, path: str) -> bytes:
        return self.files[path]

    async def exec_shell(self, cmd: list[str]) -> _ShellResult:
        return _ShellResult(len(self.files.get(cmd[-1], b"")))


class _FakeConfig:
    def __init__(self, workspace_id: str = "ws-1") -> None:
        self.workspace_id = workspace_id


class _FakeSession:
    def __init__(self, session_id: str, updated_at: datetime) -> None:
        self.id = session_id
        self.updated_at = updated_at
        self.config = _FakeConfig()


class _FakeAgentData:
    def __init__(self, name: str) -> None:
        self.name = name


class _FakeAgentRecord:
    def __init__(self, agent_id: str, name: str) -> None:
        self.id = agent_id
        self.data = _FakeAgentData(name)


class _FakeStorage:
    """不区分用户的内存存储（缓存隔离由缓存键保证）。"""

    def __init__(self, agents, sessions) -> None:
        self._agents = list(agents)
        self._sessions = sessions

    async def list_agents(self, user_id: str) -> list[_FakeAgentRecord]:
        return [_FakeAgentRecord(a, n) for a, n in self._agents]

    async def list_sessions(self, user_id: str, agent_id: str):
        return list(self._sessions.get(agent_id, []))

    async def get_session(self, user_id: str, agent_id: str, session_id: str):
        for session in self._sessions.get(agent_id, []):
            if session.id == session_id:
                return session
        return None

    async def get_agent(self, user_id: str, agent_id: str):
        for aid, name in self._agents:
            if aid == agent_id:
                return _FakeAgentRecord(aid, name)
        return None


class _FakeWorkspace:
    def __init__(self, workdir: str, backend) -> None:
        self.workdir = workdir
        self._backend = backend

    def get_backend(self):
        return self._backend


class _FakeWorkspaceManager:
    """记录工作区交互次数（= 本次请求有没有真去扫沙箱）。"""

    def __init__(self, backends: dict[tuple[str, str], _FakeBackend]) -> None:
        self._backends = backends
        self.calls: list[str] = []

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str | None = None,
    ) -> _FakeWorkspace:
        self.calls.append(session_id)
        return _FakeWorkspace(
            workdir=f"/ws/{session_id}",
            backend=self._backends[(agent_id, session_id)],
        )


# ---------------------------------------------------------------------------
# 组装
# ---------------------------------------------------------------------------
@pytest.fixture(autouse=True)
def _clear_cache():
    """缓存是进程内的，用例前后都清干净，避免用例之间互相影响。"""
    reports_module._list_cache.clear()
    yield
    reports_module._list_cache.clear()


def _client(manager, storage, current_user: str = "u1") -> TestClient:
    app = FastAPI()
    app.dependency_overrides[get_current_user_id] = lambda: current_user
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_workspace_manager] = lambda: manager
    app.include_router(reports_router)
    return TestClient(app)


def _outputs_path(session_id: str, name: str) -> str:
    """工作区内的磁盘绝对路径（内存桩里的 key）。"""
    return f"/ws/{session_id}/user-data/outputs/{name}"


def _epoch(stamp: datetime) -> float:
    """naive UTC 时间 → epoch 秒。"""
    return stamp.replace(tzinfo=UTC).timestamp()


def _basic_setup():
    """一个会话、一个产物文件。"""
    now = _now()
    sessions = {"a1": [_FakeSession("s1", now)]}
    path = _outputs_path("s1", "深度研究报告.md")
    backends = {
        ("a1", "s1"): _FakeBackend(
            {path: "# 报告\n正文".encode("utf-8")},
            {path: _epoch(now - timedelta(days=1))},
        ),
    }
    return sessions, backends


# ---------------------------------------------------------------------------
# ① 同一请求第二次命中缓存
# ---------------------------------------------------------------------------
def test_second_request_hits_cache():
    sessions, backends = _basic_setup()
    manager = _FakeWorkspaceManager(backends)
    storage = _FakeStorage([("a1", "深度研究")], sessions)
    client = _client(manager, storage)

    first = client.get("/reports").json()
    assert manager.calls == ["s1"]

    second = client.get("/reports").json()

    # 第二次没有再去扫沙箱，且响应与第一次完全一致
    assert manager.calls == ["s1"]
    assert second == first


# ---------------------------------------------------------------------------
# ② 不同 user_id 不共享缓存
# ---------------------------------------------------------------------------
def test_cache_not_shared_across_users():
    sessions, backends = _basic_setup()
    manager = _FakeWorkspaceManager(backends)
    storage = _FakeStorage([("a1", "深度研究")], sessions)

    client_u1 = _client(manager, storage, current_user="u1")
    client_u2 = _client(manager, storage, current_user="u2")

    client_u1.get("/reports")
    client_u2.get("/reports")

    # 两个用户各扫一次：缓存键里含 user_id，不会互相命中
    assert manager.calls == ["s1", "s1"]


# ---------------------------------------------------------------------------
# ③ refresh=1 绕过缓存
# ---------------------------------------------------------------------------
def test_refresh_bypasses_cache():
    sessions, backends = _basic_setup()
    manager = _FakeWorkspaceManager(backends)
    storage = _FakeStorage([("a1", "深度研究")], sessions)
    client = _client(manager, storage)

    client.get("/reports")
    client.get("/reports", params={"refresh": 1})

    assert manager.calls == ["s1", "s1"]


# ---------------------------------------------------------------------------
# ④ TTL 过期后重新计算
# ---------------------------------------------------------------------------
def test_expired_cache_recomputes(monkeypatch):
    sessions, backends = _basic_setup()
    manager = _FakeWorkspaceManager(backends)
    storage = _FakeStorage([("a1", "深度研究")], sessions)
    client = _client(manager, storage)

    monkeypatch.setattr(reports_module, "_cache_ttl", lambda: 0.0)

    client.get("/reports")
    client.get("/reports")

    assert manager.calls == ["s1", "s1"]


# ---------------------------------------------------------------------------
# ⑤ 时间窗下推后「近 N 月产物」条数与改前一致
# ---------------------------------------------------------------------------
def test_time_window_pushdown_keeps_same_items(tmp_path):
    """窗外会话在源头就被过滤，窗口内产物条数与改前（扫完全部会话）一致。"""
    now = _now()
    sessions = {
        "a1": [
            _FakeSession("s-new", now),
            # 会话更新时间在 6 个月窗口外、但在 30 天缓冲内：产物仍要出现
            _FakeSession("s-edge", now - timedelta(days=200)),
            # 窗口外且远超缓冲：产物本来就该被 mtime 过滤掉
            _FakeSession("s-old", now - timedelta(days=400)),
        ],
    }
    backends = {
        ("a1", "s-new"): _FakeBackend(
            {_outputs_path("s-new", "近期报告.md"): b"a"},
            {_outputs_path("s-new", "近期报告.md"): _epoch(now - timedelta(days=1))},
        ),
        ("a1", "s-edge"): _FakeBackend(
            {_outputs_path("s-edge", "边界报告.md"): b"b"},
            {_outputs_path("s-edge", "边界报告.md"): _epoch(now - timedelta(hours=1))},
        ),
        ("a1", "s-old"): _FakeBackend(
            {_outputs_path("s-old", "过期报告.md"): b"c"},
            {_outputs_path("s-old", "过期报告.md"): _epoch(now - timedelta(days=400))},
        ),
    }
    manager = _FakeWorkspaceManager(backends)
    storage = _FakeStorage([("a1", "深度研究")], sessions)
    client = _client(manager, storage)

    data = client.get("/reports", params={"months": 6}).json()

    # 改前：3 个会话全扫，"过期报告.md" 被 mtime 过滤 → 也是这 2 条
    assert sorted(item["name"] for item in data["items"]) == [
        "边界报告.md",
        "近期报告.md",
    ]
    assert data["total"] == 2
    # 窗外会话不再进沙箱（源头过滤，不是扫完再丢）
    assert sorted(manager.calls) == ["s-edge", "s-new"]
    assert data["scanned_sessions"] == 2

    _assert_sql_window_pushdown(tmp_path, now)


def _assert_sql_window_pushdown(tmp_path, now: datetime) -> None:
    """SQL 路径：``WHERE updated_at >= cutoff`` 在查询层就滤掉窗外会话。"""
    pytest.importorskip("aiosqlite")
    import asyncio

    from agentscope.app.storage import AsyncSQLAlchemyStorage
    from agentscope.app.storage._sql._tables import SessionRow

    from bocomadp.routers.reports import _lean_session_rows, _window_cutoff

    async def _run() -> None:
        storage = AsyncSQLAlchemyStorage(
            f"sqlite+aiosqlite:///{tmp_path / 'window.db'}",
            create_tables=True,
        )
        async with storage:
            async with storage._session() as sess:
                for sid, days in (("s-new", 0), ("s-edge", 200), ("s-old", 400)):
                    sess.add(
                        SessionRow(
                            id=sid,
                            user_id="u1",
                            agent_id="a1",
                            source="user",
                            payload={},
                            created_at=now - timedelta(days=days),
                            updated_at=now - timedelta(days=days),
                        ),
                    )
                await sess.commit()

            stamps = await _lean_session_rows(
                "u1",
                None,
                storage,
                cutoff=_window_cutoff(6),
                max_sessions=200,
            )
            assert stamps is not None
            assert {sid for _, sid, _ in stamps} == {"s-new", "s-edge"}

    asyncio.run(_run())
