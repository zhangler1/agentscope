# -*- coding: utf-8 -*-
"""历史报告接口单测：id 编解码、名称模糊、时间窗、分页、截断、归属校验。

storage / workspace_manager 用内存桩 override，不连真实库、不碰沙箱。
"""
from __future__ import annotations

import posixpath
import time
from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentscope.app.deps import (
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)

from bocomadp.routers.reports import (
    decode_report_id,
    encode_report_id,
    reports_router,
)

_DAY = 86400


# ---------------------------------------------------------------------------
# 内存桩
# ---------------------------------------------------------------------------
class _ShellResult:
    def __init__(self, size: int) -> None:
        self.stdout = f"{size}\n".encode("utf-8")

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
    def __init__(self, owner: str, agents, sessions) -> None:
        self.owner = owner
        self._agents = agents
        self._sessions = sessions

    async def list_agents(self, user_id: str) -> list[_FakeAgentRecord]:
        if user_id != self.owner:
            return []
        return [_FakeAgentRecord(a, n) for a, n in self._agents]

    async def list_sessions(self, user_id: str, agent_id: str):
        if user_id != self.owner:
            return []
        return list(self._sessions.get(agent_id, []))

    async def get_session(self, user_id: str, agent_id: str, session_id: str):
        if user_id != self.owner:
            return None
        for session in self._sessions.get(agent_id, []):
            if session.id == session_id:
                return session
        return None

    async def get_agent(self, user_id: str, agent_id: str):
        if user_id != self.owner:
            return None
        for aid, name in self._agents:
            if aid == agent_id:
                return _FakeAgentRecord(aid, name)
        return None


class _FakeWorkspace:
    def __init__(self, workdir: str, backend: _FakeBackend) -> None:
        self.workdir = workdir
        self._backend = backend

    def get_backend(self) -> _FakeBackend:
        return self._backend


class _FakeWorkspaceManager:
    def __init__(
        self,
        backends: dict[tuple[str, str], _FakeBackend],
        workdirs: dict[tuple[str, str], str] | None = None,
    ) -> None:
        self._backends = backends
        self._workdirs = workdirs or {}

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str,
    ) -> _FakeWorkspace:
        backend = self._backends[(agent_id, session_id)]
        workdir = self._workdirs.get(
            (agent_id, session_id),
            f"/ws/{session_id}",
        )
        return _FakeWorkspace(workdir=workdir, backend=backend)


def _client(
    *,
    owner: str = "u1",
    agents=(("a1", "交行深度研究"),),
    sessions=None,
    backends=None,
    workdirs=None,
    current_user: str = "u1",
) -> TestClient:
    app = FastAPI()
    storage = _FakeStorage(owner, list(agents), sessions or {})
    manager = _FakeWorkspaceManager(backends or {}, workdirs)
    app.dependency_overrides[get_current_user_id] = lambda: current_user
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_workspace_manager] = lambda: manager
    app.include_router(reports_router)
    return TestClient(app)


def _outputs_path(session_id: str, name: str) -> str:
    """工作区内的**磁盘绝对路径**（内存桩里的 key）。"""
    return f"/ws/{session_id}/user-data/outputs/{name}"


def _virtual_path(name: str) -> str:
    """接口契约里的**工作区虚拟路径**（report_id 里存这个）。"""
    return f"/workspace/user-data/outputs/{name}"


def _standard_setup():
    """两个会话、四个产物（其中一个超出 6 个月窗口）。"""
    now = time.time()
    sessions = {
        "a1": [
            _FakeSession("s1", datetime.now()),
            _FakeSession("s2", datetime.now() - timedelta(days=5)),
        ],
    }
    s1_docx = _outputs_path("s1", "行业深度研究.docx")
    s1_md = _outputs_path("s1", "行业深度研究.md")
    s2_pdf = _outputs_path("s2", "旧报告.pdf")
    s2_old = _outputs_path("s2", "过期报告.txt")
    backends = {
        ("a1", "s1"): _FakeBackend(
            {s1_docx: b"docx-bytes", s1_md: "# 标题\n正文内容".encode("utf-8")},
            {s1_docx: now, s1_md: now - 10},
        ),
        ("a1", "s2"): _FakeBackend(
            {s2_pdf: b"pdf-bytes", s2_old: b"old-bytes"},
            {s2_pdf: now - _DAY, s2_old: now - 400 * _DAY},
        ),
    }
    return sessions, backends


# ---------------------------------------------------------------------------
# 列表
# ---------------------------------------------------------------------------
def test_list_returns_outputs_newest_first():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)
    data = client.get("/reports").json()

    assert [item["name"] for item in data["items"]] == [
        "行业深度研究.docx",
        "行业深度研究.md",
        "旧报告.pdf",
    ]
    assert data["total"] == 3
    assert data["scanned_sessions"] == 2
    assert data["truncated"] is False
    assert data["window_months"] == 6
    # 列表阶段不算大小
    assert all(item["size"] == 0 for item in data["items"])
    assert data["items"][0]["format"] == "DOCX"
    assert data["items"][0]["agent_name"] == "交行深度研究"


def test_keyword_matches_name_only():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)

    hit = client.get("/reports", params={"keyword": "深度研究"}).json()
    assert hit["total"] == 2

    # 正文里的词（"正文内容"）不应命中：只按文件名匹配
    miss = client.get("/reports", params={"keyword": "正文内容"}).json()
    assert miss["total"] == 0


def test_months_window_filters_old_files():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)

    default = client.get("/reports").json()
    assert "过期报告.txt" not in [item["name"] for item in default["items"]]

    wide = client.get("/reports", params={"months": 120}).json()
    assert "过期报告.txt" in [item["name"] for item in wide["items"]]


def test_pagination():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)

    page2 = client.get("/reports", params={"page": 2, "size": 1}).json()
    assert page2["total"] == 3
    assert len(page2["items"]) == 1
    assert page2["items"][0]["name"] == "行业深度研究.md"


def test_truncated_flag_when_sessions_exceed_limit():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)

    data = client.get("/reports", params={"max_sessions": 1}).json()
    assert data["truncated"] is True
    assert data["scanned_sessions"] == 1


def test_agent_id_filter():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)

    data = client.get("/reports", params={"agent_id": "nope"}).json()
    assert data["total"] == 0
    assert data["scanned_sessions"] == 0


# ---------------------------------------------------------------------------
# report_id 与详情 / 下载
# ---------------------------------------------------------------------------
def test_shared_workspace_dedupes_same_file():
    """hash 路由下同一智能体的多个会话共享一个工作区，不能出现重复条目。"""
    now = time.time()
    shared = _FakeBackend(
        {"/ws/a1/user-data/outputs/共享报告.md": b"x"},
        {"/ws/a1/user-data/outputs/共享报告.md": now},
    )
    sessions = {
        "a1": [
            _FakeSession("s1", datetime.now()),
            _FakeSession("s2", datetime.now() - timedelta(days=1)),
        ],
    }
    client = _client(
        sessions=sessions,
        backends={("a1", "s1"): shared, ("a1", "s2"): shared},
        workdirs={("a1", "s1"): "/ws/a1", ("a1", "s2"): "/ws/a1"},
    )
    data = client.get("/reports").json()

    assert data["total"] == 1
    assert data["items"][0]["name"] == "共享报告.md"
    # 保留最新会话那条
    assert data["items"][0]["session_id"] == "s1"


def test_report_id_roundtrip():
    report_id = encode_report_id("a1", "s1", "/workspace/x.md")
    assert decode_report_id(report_id) == ("a1", "s1", "/workspace/x.md")
    assert "=" not in report_id


def test_invalid_report_id_returns_400():
    client = _client()
    assert client.get("/reports/zzz").status_code == 400


def test_detail_text_file_has_content():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)
    report_id = encode_report_id(
        "a1",
        "s1",
        _virtual_path("行业深度研究.md"),
    )
    data = client.get(f"/reports/{report_id}").json()

    assert data["is_text"] is True
    assert data["previewable"] is True
    assert data["content"] == "# 标题\n正文内容"
    assert data["size"] == len("# 标题\n正文内容".encode("utf-8"))
    assert data["truncated"] is False
    assert data["format"] == "MD"
    assert data["download_url"].endswith("/download")


def test_detail_binary_file_has_no_content():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)
    report_id = encode_report_id(
        "a1",
        "s1",
        _virtual_path("行业深度研究.docx"),
    )
    data = client.get(f"/reports/{report_id}").json()

    assert data["is_text"] is False
    assert data["previewable"] is False
    assert data["content"] is None
    assert data["size"] == len(b"docx-bytes")


def test_detail_missing_file_returns_404():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)
    report_id = encode_report_id(
        "a1",
        "s1",
        _virtual_path("不存在.md"),
    )
    assert client.get(f"/reports/{report_id}").status_code == 404


def test_download_returns_file_bytes():
    sessions, backends = _standard_setup()
    client = _client(sessions=sessions, backends=backends)
    report_id = encode_report_id(
        "a1",
        "s1",
        _virtual_path("行业深度研究.docx"),
    )
    resp = client.get(f"/reports/{report_id}/download")

    assert resp.status_code == 200
    assert resp.content == b"docx-bytes"
    assert "filename*=" in resp.headers["content-disposition"]


def test_other_user_cannot_read_report():
    sessions, backends = _standard_setup()
    client = _client(
        sessions=sessions,
        backends=backends,
        current_user="u2",
    )
    report_id = encode_report_id(
        "a1",
        "s1",
        _virtual_path("行业深度研究.md"),
    )
    assert client.get(f"/reports/{report_id}").status_code == 404
    assert client.get(f"/reports/{report_id}/download").status_code == 404


# ---------------------------------------------------------------------------
# SQL 存储的轻量会话查询（规避 MySQL 1038 sort buffer 溢出）
# ---------------------------------------------------------------------------
def test_collect_sessions_lean_sql_path(tmp_path):
    """SQL 存储走轻量列查询：只取 (agent_id, id, updated_at)，按时间倒序。"""
    pytest.importorskip("aiosqlite")
    import asyncio

    from agentscope.app.storage import AsyncSQLAlchemyStorage
    from agentscope.app.storage._sql._tables import SessionRow

    from bocomadp.routers.reports import _collect_sessions, _lean_session_rows

    async def _run():
        storage = AsyncSQLAlchemyStorage(
            f"sqlite+aiosqlite:///{tmp_path / 'reports.db'}",
            create_tables=True,
        )
        async with storage:
            async with storage._session() as sess:
                sess.add(
                    SessionRow(
                        id="s-old",
                        user_id="u1",
                        agent_id="a1",
                        source="user",
                        payload={},
                        created_at=datetime(2026, 1, 1, 10, 0, 0),
                        updated_at=datetime(2026, 1, 1, 12, 0, 0),
                    ),
                )
                sess.add(
                    SessionRow(
                        id="s-new",
                        user_id="u1",
                        agent_id="a1",
                        source="user",
                        payload={},
                        created_at=datetime(2026, 1, 2, 10, 0, 0),
                        updated_at=datetime(2026, 1, 2, 12, 0, 0),
                    ),
                )
                # 别的用户的会话不应出现在 u1 的列表里
                sess.add(
                    SessionRow(
                        id="s-alien",
                        user_id="u2",
                        agent_id="a1",
                        source="user",
                        payload={},
                        created_at=datetime(2026, 1, 3, 10, 0, 0),
                        updated_at=datetime(2026, 1, 3, 12, 0, 0),
                    ),
                )
                await sess.commit()

            stamps = await _lean_session_rows("u1", None, storage)
            assert stamps is not None
            assert {sid for _, sid, _ in stamps} == {"s-old", "s-new"}
            assert all(agent_id == "a1" for agent_id, _, _ in stamps)

            sessions, _ = await _collect_sessions("u1", None, storage)
            assert [sid for _, _, sid in sessions] == ["s-new", "s-old"]

            filtered, _ = await _collect_sessions("u1", "a1", storage)
            assert len(filtered) == 2

    asyncio.run(_run())
