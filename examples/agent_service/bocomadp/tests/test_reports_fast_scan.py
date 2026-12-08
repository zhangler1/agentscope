# -*- coding: utf-8 -*-
"""5.2 快路径（共享 PVC：一次工作区交互 + 一条 find 扫多会话）的单测。

沙箱形态用内存 backend 模拟：目录树 = ``/workspace/sessions/<sid>/
user-data/outputs/...``（共享 PVC 布局），``find`` 按命令里的 ``-path`` /
``-prune`` 规则求值，行为与 GNU find 一致。
"""
from __future__ import annotations

import fnmatch
import posixpath
import time
from datetime import datetime

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentscope.app.deps import (
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)

from bocomadp.routers import reports as reports_module
from bocomadp.routers.reports import reports_router
from bocomadp.routers.workspace_files import scan_outputs_multi
from bocomadp.workspace._shared_pvc import (
    SESSIONS_ROOT_DIR,
    SharedPvcK8sWorkspaceManager,
    session_workdir,
)
from bocomadp.workspace.output_scan import (
    plan_shared_pvc_scan,
    supports_batch_output_scan,
)


class _ShellResult:
    def __init__(self, exit_code=0, stdout=b"", stderr=b"") -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def ok(self) -> bool:
        return self.exit_code == 0


class _TreeBackend:
    """模拟共享 PVC 目录树的内存 backend。"""

    _path_module = posixpath

    def __init__(self, files: dict[str, bytes], mtimes=None) -> None:
        self.files = dict(files)
        self.mtimes = dict(mtimes or {})
        self.commands: list[list[str]] = []
        self.find_calls = 0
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
        self.commands.append(list(cmd))
        if cmd and cmd[0] == "find":
            self.find_calls += 1
            return self._run_find(cmd)
        return _ShellResult(stdout=b"0\n")

    def _run_find(self, cmd: list[str]) -> _ShellResult:
        root = cmd[1]
        prune_end = cmd.index("-prune")
        prune_patterns = [
            cmd[i + 1]
            for i, arg in enumerate(cmd)
            if arg == "-path" and i < prune_end
        ]
        tail = cmd[prune_end:]
        select = None
        for index, arg in enumerate(tail):
            if arg == "-path":
                select = tail[index + 1]
        maxdepth = int(cmd[cmd.index("-maxdepth") + 1])
        prefix = root.rstrip("/") + "/"
        out = bytearray()
        for full in sorted(list(self.files) + list(self.dirs)):
            if not full.startswith(prefix):
                continue
            rel = full[len(prefix) :]
            if len(rel.split("/")) > maxdepth:
                continue
            if any(fnmatch.fnmatch(full, pat) for pat in prune_patterns):
                continue
            if select and not fnmatch.fnmatch(full, select):
                continue
            kind = "d" if full in self.dirs else "f"
            mtime = self.mtimes.get(full, 0.0)
            out += f"{rel}\t{kind}\t{mtime:.6f}\0".encode("utf-8")
        return _ShellResult(stdout=bytes(out))


class _FakeWorkspace:
    def __init__(self, workdir: str, backend) -> None:
        self.workdir = workdir
        self._backend = backend

    def get_backend(self):
        return self._backend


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

    async def list_agents(self, user_id: str):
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


class _PlainManager:
    """普通（非共享 PVC）管理器：走逐会话流程。"""

    def __init__(self, backend) -> None:
        self._backend = backend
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
            workdir=session_workdir(session_id),
            backend=self._backend,
        )


def _shared_manager(backend, workdir_of=None):
    """构造一个"共享 PVC"管理器实例（不跑 K8s，只桩 get_workspace）。"""
    manager = SharedPvcK8sWorkspaceManager.__new__(SharedPvcK8sWorkspaceManager)
    calls: list[tuple[str, str | None]] = []

    async def _get_workspace(user_id, agent_id, session_id, workspace_id=None):
        calls.append((session_id, workspace_id))
        workdir = (
            workdir_of(session_id)
            if workdir_of
            else session_workdir(session_id)
        )
        return _FakeWorkspace(workdir=workdir, backend=backend)

    manager.get_workspace = _get_workspace
    return manager, calls


def _outputs(session_id: str, name: str) -> str:
    return f"{SESSIONS_ROOT_DIR}/{session_id}/user-data/outputs/{name}"


def _tree() -> _TreeBackend:
    now = time.time()
    files = {
        _outputs("s1", "a.md"): b"a",
        _outputs("s1", "sub/b.txt"): b"b",
        _outputs("s2", "c.md"): b"c",
        _outputs("s2", "data/d.md"): b"d",
        _outputs("s2", "sessions/e.md"): b"e",
        _outputs("s3", "f.md"): b"f",
    }
    return _TreeBackend(files, {path: now for path in files})


def _client(manager, sessions, owner: str = "u1") -> TestClient:
    app = FastAPI()
    storage = _FakeStorage(owner, [("a1", "深度研究")], sessions)
    app.dependency_overrides[get_current_user_id] = lambda: owner
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_workspace_manager] = lambda: manager
    app.include_router(reports_router)
    return TestClient(app)


def _sessions(ids: list[str]) -> dict:
    now = datetime.now()
    return {
        "a1": [_FakeSession(sid, now) for sid in ids],
    }


# ---------------------------------------------------------------------------
# ① 形态判定
# ---------------------------------------------------------------------------
def test_plan_requires_shared_pvc_manager():
    backend = _tree()
    plain = _PlainManager(backend)

    assert supports_batch_output_scan(plain) is False
    assert supports_batch_output_scan(_shared_manager(backend)[0]) is True


def test_plan_uses_shared_pvc_directory_rule():
    backend = _tree()
    manager, calls = _shared_manager(backend)

    plan = _run_plan(manager, ["s1", "s2", "s3"])

    assert plan is not None
    assert plan.root == SESSIONS_ROOT_DIR == "/workspace/sessions"
    assert plan.session_ids == frozenset({"s1", "s2", "s3"})
    # 一次工作区交互（锚点会话），且锚点目录按共享 PVC 规则推导
    assert calls == [("s1", None)]
    assert session_workdir("s1") == "/workspace/sessions/s1"


def test_plan_rejects_foreign_workspace_binding():
    """锚点会话的工作区指向别的会话时不能走快路径。"""
    backend = _tree()
    manager, _calls = _shared_manager(
        backend,
        workdir_of=lambda sid: session_workdir("other"),
    )

    assert _run_plan(manager, ["s1"]) is None


# ---------------------------------------------------------------------------
# ② find 输出解析回 session_id
# ---------------------------------------------------------------------------
def test_scan_multi_parses_session_id_and_filters():
    backend = _tree()

    result = _run_scan_multi(backend, {"s1", "s2"})

    assert set(result) == {"s1", "s2"}
    assert result["s1"] == [
        ("/workspace/user-data/outputs/a.md", _mtime_of(backend, _outputs("s1", "a.md"))),
        ("/workspace/user-data/outputs/sub/b.txt", _mtime_of(backend, _outputs("s1", "sub/b.txt"))),
    ]
    assert [path for path, _ in result["s2"]] == [
        "/workspace/user-data/outputs/c.md",
    ]
    # 内部目录（data / sessions）不出现
    assert all(
        not ({"data", "sessions"} & set(path.split("/")))
        for files in result.values()
        for path, _ in files
    )


def test_scan_multi_uses_single_find_with_prune():
    backend = _tree()

    _run_scan_multi(backend, {"s1", "s2", "s3"})

    assert backend.find_calls == 1
    command = backend.commands[-1]
    assert command[0] == "find"
    assert command[1] == SESSIONS_ROOT_DIR
    assert "-prune" in command
    assert "-printf" in command


# ---------------------------------------------------------------------------
# ③④ 端到端：快路径 vs 回退路径
# ---------------------------------------------------------------------------
def test_reports_fast_path_uses_one_workspace_and_one_find():
    backend = _tree()
    manager, calls = _shared_manager(backend)
    client = _client(manager, _sessions(["s1", "s2", "s3"]))

    data = client.get("/reports").json()

    assert len(calls) == 1
    assert backend.find_calls == 1
    assert data["scanned_sessions"] == 3
    assert sorted(item["name"] for item in data["items"]) == [
        "a.md",
        "b.txt",
        "c.md",
        "f.md",
    ]


def test_reports_fast_path_matches_legacy_results():
    backend = _tree()
    shared, _calls = _shared_manager(backend)
    fast = _client(shared, _sessions(["s1", "s2", "s3"])).get("/reports").json()

    backend2 = _tree()
    plain = _PlainManager(backend2)
    slow = _client(plain, _sessions(["s1", "s2", "s3"])).get("/reports").json()

    def _key(payload):
        return sorted(
            (
                item["name"],
                item["virtual_path"],
                item["created_at"],
                item["session_id"],
            )
            for item in payload["items"]
        )

    assert _key(fast) == _key(slow)
    assert fast["total"] == slow["total"]


def test_reports_falls_back_when_manager_not_shared():
    backend = _tree()
    plain = _PlainManager(backend)
    client = _client(plain, _sessions(["s1", "s2", "s3"]))

    data = client.get("/reports").json()

    # 逐会话流程：每个会话一次工作区交互
    assert sorted(plain.calls) == ["s1", "s2", "s3"]
    assert data["scanned_sessions"] == 3


# ---------------------------------------------------------------------------
# ⑤ 形态 C：共用工作区的会话走原流程
# ---------------------------------------------------------------------------
def test_form_c_sessions_use_legacy_path(monkeypatch):
    backend = _tree()
    manager, calls = _shared_manager(backend)

    async def _fake_ids(storage, user_id, agent_id, session_ids):
        # s1 / s2 共用同一个工作区（显式绑定或团队借用）
        return {"s1": "ws-shared", "s2": "ws-shared", "s3": "ws-own"}

    monkeypatch.setattr(reports_module, "_fetch_workspace_ids", _fake_ids)
    client = _client(manager, _sessions(["s1", "s2", "s3"]))

    data = client.get("/reports").json()

    # s1 / s2 走原流程（两次工作区交互），s3 走快路径
    assert sorted(sid for sid, _ws in calls) == ["s1", "s2", "s3"]
    assert data["scanned_sessions"] == 3
    assert sorted(item["name"] for item in data["items"]) == [
        "a.md",
        "b.txt",
        "c.md",
        "f.md",
    ]


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _run_plan(manager, session_ids):
    import asyncio

    return asyncio.run(
        plan_shared_pvc_scan(
            manager,
            "u1",
            "a1",
            session_ids,
            anchor_session_id=session_ids[0],
        ),
    )


def _run_scan_multi(backend, session_ids):
    import asyncio

    return asyncio.run(
        scan_outputs_multi(backend, SESSIONS_ROOT_DIR, frozenset(session_ids)),
    )


def _mtime_of(backend, path):
    from datetime import UTC, datetime

    stamp = backend.mtimes.get(path)
    if stamp is None:
        return None
    return datetime.fromtimestamp(stamp, tz=UTC).strftime("%Y-%m-%d %H:%M:%S")
