# -*- coding: utf-8 -*-
"""一次 exec 扫描 / 并发度可配 / 超时降级的单测。

用内存桩 backend 模拟沙箱：``find -printf`` 可用与不可用两种情况都覆盖。
"""
from __future__ import annotations

import asyncio
import posixpath
import time
from datetime import UTC, datetime, timedelta

from fastapi import FastAPI
from fastapi.testclient import TestClient

from agentscope.app.deps import (
    get_current_user_id,
    get_storage,
    get_workspace_manager,
)

from bocomadp.routers import reports as reports_module
from bocomadp.routers.reports import reports_router
from bocomadp.routers.workspace_files import (
    _scan_workspace_files,
    scan_outputs_once,
)

_OUT_REL = "user-data/outputs"


class _ShellResult:
    def __init__(
        self,
        exit_code: int = 0,
        stdout: bytes = b"",
        stderr: bytes = b"",
    ) -> None:
        self.exit_code = exit_code
        self.stdout = stdout
        self.stderr = stderr

    def ok(self) -> bool:
        return self.exit_code == 0


class _MemBackend:
    """内存文件系统 + ``find -printf`` 模拟。"""

    _path_module = posixpath

    def __init__(
        self,
        files: dict[str, bytes],
        mtimes: dict[str, float] | None = None,
        find_ok: bool = True,
    ) -> None:
        self.files = dict(files)
        self.mtimes = dict(mtimes or {})
        self.find_ok = find_ok
        self.find_calls = 0
        self.list_dir_calls = 0
        self.find_stdout: bytes | None = None
        self.stat_mtime_calls = 0
        self.is_dir_calls = 0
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
        self.list_dir_calls += 1
        prefix = path.rstrip("/") + "/"
        names: set[str] = set()
        for item in list(self.files) + list(self.dirs):
            if item.startswith(prefix):
                rest = item[len(prefix) :]
                if rest and "/" not in rest:
                    names.add(rest)
        return sorted(names)

    async def is_dir(self, path: str) -> bool:
        self.is_dir_calls += 1
        return path in self.dirs

    async def stat_mtime(self, path: str) -> float | None:
        self.stat_mtime_calls += 1
        return self.mtimes.get(path)

    async def file_exists(self, path: str) -> bool:
        return path in self.files

    async def read_file(self, path: str) -> bytes:
        return self.files[path]

    async def exec_shell(self, cmd: list[str]) -> _ShellResult:
        if cmd and cmd[0] == "find":
            self.find_calls += 1
            root = cmd[1]
            if self.find_stdout is not None:
                return _ShellResult(exit_code=0, stdout=self.find_stdout)
            if not self._dir_exists(root):
                return _ShellResult(
                    exit_code=1,
                    stderr=(
                        f"find: '{root}': No such file or directory"
                    ).encode("utf-8"),
                )
            if not self.find_ok:
                return _ShellResult(
                    exit_code=1,
                    stderr=b"find: unrecognized predicate: -printf",
                )
            return _ShellResult(exit_code=0, stdout=self._find_output(cmd))
        return _ShellResult(exit_code=0, stdout=b"0\n")

    def _dir_exists(self, root: str) -> bool:
        if root in self.dirs:
            return True
        prefix = root.rstrip("/") + "/"
        return any(path.startswith(prefix) for path in self.files)

    def _find_output(self, cmd: list[str]) -> bytes:
        root = cmd[1]
        maxdepth = int(cmd[cmd.index("-maxdepth") + 1])
        prefix = root.rstrip("/") + "/"
        out = bytearray()
        for full in sorted(list(self.files) + list(self.dirs)):
            if not full.startswith(prefix):
                continue
            rel = full[len(prefix) :]
            if len(rel.split("/")) > maxdepth:
                continue
            kind = "d" if full in self.dirs else "f"
            mtime = self.mtimes.get(full, 0.0)
            out += f"{rel}\t{kind}\t{mtime:.6f}\0".encode("utf-8")
        return bytes(out)


# ---------------------------------------------------------------------------
# storage / workspace 桩
# ---------------------------------------------------------------------------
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


class _FakeWorkspace:
    def __init__(self, workdir: str, backend: _MemBackend) -> None:
        self.workdir = workdir
        self._backend = backend

    def get_backend(self) -> _MemBackend:
        return self._backend


class _FakeWorkspaceManager:
    def __init__(self, backends, delays=None) -> None:
        self._backends = backends
        self._delays = delays or {}

    async def get_workspace(
        self,
        user_id: str,
        agent_id: str,
        session_id: str,
        workspace_id: str,
    ) -> _FakeWorkspace:
        delay = self._delays.get(session_id, 0)
        if delay:
            await asyncio.sleep(delay)
        return _FakeWorkspace(
            workdir=f"/ws/{session_id}",
            backend=self._backends[(agent_id, session_id)],
        )


def _client(*, sessions, backends, delays=None, owner: str = "u1") -> TestClient:
    app = FastAPI()
    storage = _FakeStorage(owner, [("a1", "深度研究")], sessions)
    manager = _FakeWorkspaceManager(backends, delays)
    app.dependency_overrides[get_current_user_id] = lambda: owner
    app.dependency_overrides[get_storage] = lambda: storage
    app.dependency_overrides[get_workspace_manager] = lambda: manager
    app.include_router(reports_router)
    return TestClient(app)


def _outputs(session_id: str, name: str) -> str:
    return f"/ws/{session_id}/user-data/outputs/{name}"


def _tree_backend(find_ok: bool = True) -> _MemBackend:
    """一棵带隐藏项 / 内部目录 / 多层子目录的目录树。"""
    now = time.time()
    files = {
        _outputs("s1", "a.md"): b"a",
        _outputs("s1", "sub/b.txt"): b"b",
        _outputs("s1", "sub/deep/c.json"): b"c",
        _outputs("s1", ".hidden.md"): b"h",
        _outputs("s1", ".hiddendir/d.md"): b"d",
        _outputs("s1", "data/e.md"): b"e",
        _outputs("s1", "sessions/f.md"): b"f",
    }
    return _MemBackend(files, {path: now for path in files}, find_ok=find_ok)


# ---------------------------------------------------------------------------
# 5.1 一次 exec 与旧扫描等价
# ---------------------------------------------------------------------------
def test_scan_once_matches_legacy_scan():
    backend = _tree_backend()
    outputs_dir = "/ws/s1/user-data/outputs"

    legacy_files = []
    asyncio.run(
        _scan_workspace_files(
            backend,
            outputs_dir,
            _OUT_REL,
            0,
            legacy_files,
            with_size=False,
        ),
    )
    legacy = {(f.virtual_path, f.modified) for f in legacy_files}

    new = set(asyncio.run(scan_outputs_once(backend, outputs_dir, _OUT_REL)))

    assert legacy
    assert new == legacy
    # 隐藏项与内部目录两边都要跳过
    assert all(".hidden" not in path for path, _ in new)
    assert not any("/data/" in path or "/sessions/" in path for path, _ in new)


def test_scan_once_uses_single_exec():
    backend = _tree_backend()
    asyncio.run(
        scan_outputs_once(
            backend,
            "/ws/s1/user-data/outputs",
            _OUT_REL,
        ),
    )
    assert backend.find_calls == 1


def _total_commands(backend: _MemBackend) -> int:
    """沙箱命令条数：列目录 / 判类型 / 取 mtime / find 各算一次 exec。"""
    return (
        backend.list_dir_calls
        + backend.is_dir_calls
        + backend.stat_mtime_calls
        + backend.find_calls
    )


def test_command_count_flat_dir_legacy_vs_one_shot():
    """A3：平铺目录 N 个文件，旧实现 1+2N 次命令，新实现 1 次。"""
    now = time.time()
    files = {_outputs("s1", f"f{i}.md"): b"x" for i in range(5)}
    mtimes = {path: now for path in files}
    outputs_dir = "/ws/s1/user-data/outputs"

    legacy_backend = _MemBackend(files, mtimes)
    legacy_files = []
    asyncio.run(
        _scan_workspace_files(
            legacy_backend,
            outputs_dir,
            _OUT_REL,
            0,
            legacy_files,
            with_size=False,
        ),
    )
    legacy_calls = _total_commands(legacy_backend)
    assert legacy_calls == 1 + 2 * len(files)

    new_backend = _MemBackend(files, mtimes)
    asyncio.run(scan_outputs_once(new_backend, outputs_dir, _OUT_REL))
    assert _total_commands(new_backend) == 1


def test_command_count_tree_dir_legacy_grows_new_stays_one():
    """A3：带子目录时旧实现命令数随目录数增长，新实现恒为 1。"""
    legacy_backend = _tree_backend()
    outputs_dir = "/ws/s1/user-data/outputs"
    legacy_files = []
    asyncio.run(
        _scan_workspace_files(
            legacy_backend,
            outputs_dir,
            _OUT_REL,
            0,
            legacy_files,
            with_size=False,
        ),
    )
    legacy_calls = _total_commands(legacy_backend)
    # 3 个目录（outputs/sub/deep）× list_dir + 5 个条目 × is_dir + 3 个文件 × stat
    assert legacy_calls == 3 + 5 + 3

    new_backend = _tree_backend()
    asyncio.run(scan_outputs_once(new_backend, outputs_dir, _OUT_REL))
    assert _total_commands(new_backend) == 1


def test_command_count_per_session_end_to_end():
    """A3（端到端）：3 个会话，旧实现 3×(1+2F) 次，新实现每会话 1 次。"""
    now = time.time()
    sessions = {}
    backends = {}
    for index in range(3):
        session_id = f"s{index}"
        paths = {
            _outputs(session_id, f"s{index}_f{i}.md"): b"x" for i in range(4)
        }
        sessions.setdefault("a1", []).append(
            _FakeSession(session_id, datetime.now()),
        )
        backends[("a1", session_id)] = _MemBackend(
            paths,
            {path: now for path in paths},
        )
    client = _client(sessions=sessions, backends=backends)
    data = client.get("/reports").json()

    assert data["total"] == 12
    assert data["scanned_sessions"] == 3
    commands = sum(_total_commands(backend) for backend in backends.values())
    assert commands == 3


def _deep_rel(levels: int) -> str:
    """outputs 下嵌套 ``levels`` 段的相对路径。"""
    return "/".join([f"d{i}" for i in range(levels - 1)] + ["leaf.md"])


def test_scan_once_matches_legacy_scan_at_depth_limit():
    """深度上限必须与旧实现一致：相对路径 11 段收录、12 段不收录。"""
    now = time.time()
    files = {}
    mtimes = {}
    for levels in (10, 11, 12):
        full = f"/ws/s1/user-data/outputs/{_deep_rel(levels)}"
        files[full] = b"x"
        mtimes[full] = now
    backend = _MemBackend(files, mtimes)
    outputs_dir = "/ws/s1/user-data/outputs"

    legacy_files = []
    asyncio.run(
        _scan_workspace_files(
            backend,
            outputs_dir,
            _OUT_REL,
            0,
            legacy_files,
            with_size=False,
        ),
    )
    legacy = {(f.virtual_path, f.modified) for f in legacy_files}
    new = set(asyncio.run(scan_outputs_once(backend, outputs_dir, _OUT_REL)))

    assert new == legacy
    rels = {path.split(_OUT_REL + "/")[1] for path, _ in new}
    assert _deep_rel(11) in rels
    assert _deep_rel(12) not in rels


def test_missing_outputs_dir_returns_empty_without_fallback():
    """目录不存在 = 空结果，不回退再扫一遍（省一次沙箱 exec）。"""
    backend = _MemBackend({}, {})
    sessions = {"a1": [_FakeSession("s1", datetime.now())]}
    client = _client(
        sessions=sessions,
        backends={("a1", "s1"): backend},
    )
    data = client.get("/reports").json()

    assert data["total"] == 0
    assert data["items"] == []
    assert data["truncated"] is False
    assert backend.find_calls == 1
    assert backend.list_dir_calls == 0


# ---------------------------------------------------------------------------
# 真实沙箱字节样本（GNU findutils 4.10.0，K8s 沙箱实测 od -c 输出）
# ---------------------------------------------------------------------------
#: 沙箱实测：'报告.md\tf\t1796286398.2053920220\0generate_report.py\tf\t...'
_REAL_FIND_STDOUT = (
    "行业深度研究.md\tf\t1796286398.2053920220\0"
    "generate_report.py\tf\t1796286398.1853924430\0"
).encode("utf-8")


def test_parse_real_sandbox_find_output():
    """真实字节样本：NUL 分隔 / TAB 分隔 / 中文名 / 带小数 mtime。"""
    backend = _MemBackend({}, {})
    backend.find_stdout = _REAL_FIND_STDOUT

    result = asyncio.run(
        scan_outputs_once(
            backend,
            "/ws/s1/user-data/outputs",
            _OUT_REL,
        ),
    )

    assert [path for path, _ in result] == [
        "/workspace/user-data/outputs/行业深度研究.md",
        "/workspace/user-data/outputs/generate_report.py",
    ]
    expected = datetime.fromtimestamp(1796286398, tz=UTC).strftime(
        "%Y-%m-%d %H:%M:%S",
    )
    assert result[0][1] == expected
    assert result[1][1] == expected


def test_zero_mtime_uses_find_value_without_extra_exec():
    """沙箱实测 mtime 可能真是 0：直接采用 find 的值，不多花一次 stat。"""
    backend = _MemBackend({}, {})
    backend.find_stdout = "报告.md\tf\t0.0000000000\0".encode("utf-8")
    backend.mtimes = {"/ws/s1/user-data/outputs/报告.md": 0.0}

    result = asyncio.run(
        scan_outputs_once(
            backend,
            "/ws/s1/user-data/outputs",
            _OUT_REL,
        ),
    )

    # 与旧实现（stat -c %Y 返回 0）逐字一致
    assert result[0][1] == "1970-01-01 00:00:00"
    assert backend.stat_mtime_calls == 0


def test_zero_mtime_file_is_filtered_by_months_window():
    """mtime=0 的产物在列表里看不到（months≥1，旧实现同样过滤掉）。"""
    backend = _MemBackend({}, {})
    backend.find_stdout = "报告.md\tf\t0.0000000000\0".encode("utf-8")
    sessions = {"a1": [_FakeSession("s1", datetime.now())]}
    client = _client(
        sessions=sessions,
        backends={("a1", "s1"): backend},
    )
    data = client.get("/reports").json()

    assert data["total"] == 0
    assert data["items"] == []


def test_find_failure_falls_back_to_legacy_scan():
    """find 不可用时回退逐文件扫描，结果不丢。"""
    backend = _tree_backend(find_ok=False)
    sessions = {"a1": [_FakeSession("s1", datetime.now())]}
    client = _client(
        sessions=sessions,
        backends={("a1", "s1"): backend},
    )
    data = client.get("/reports").json()

    assert backend.find_calls == 1
    assert sorted(item["name"] for item in data["items"]) == [
        "a.md",
        "b.txt",
        "c.json",
    ]
    assert data["truncated"] is False


# ---------------------------------------------------------------------------
# 5.6 超时降级
# ---------------------------------------------------------------------------
def test_timeout_returns_partial_results(monkeypatch):
    monkeypatch.setenv("REPORTS_SCAN_TIMEOUT_SECONDS", "0.2")
    now = time.time()
    fast = _MemBackend({_outputs("s1", "fast.md"): b"x"}, {"/ws/s1/user-data/outputs/fast.md": now})
    slow = _MemBackend({_outputs("s2", "slow.md"): b"y"}, {"/ws/s2/user-data/outputs/slow.md": now})
    sessions = {
        "a1": [
            _FakeSession("s1", datetime.now()),
            _FakeSession("s2", datetime.now() - timedelta(days=1)),
        ],
    }
    client = _client(
        sessions=sessions,
        backends={("a1", "s1"): fast, ("a1", "s2"): slow},
        delays={"s2": 1.0},
    )
    data = client.get("/reports").json()

    assert data["truncated"] is True
    assert [item["name"] for item in data["items"]] == ["fast.md"]
    assert data["scanned_sessions"] == 1


# ---------------------------------------------------------------------------
# 5.5 并发度可配
# ---------------------------------------------------------------------------
def test_scan_concurrency_env_override(monkeypatch):
    assert reports_module._SCAN_CONCURRENCY == 16
    assert reports_module._scan_concurrency() == 16

    monkeypatch.setenv("REPORTS_SCAN_CONCURRENCY", "3")
    assert reports_module._scan_concurrency() == 3

    monkeypatch.setenv("REPORTS_SCAN_CONCURRENCY", "abc")
    assert reports_module._scan_concurrency() == 16

    monkeypatch.setenv("REPORTS_SCAN_CONCURRENCY", "0")
    assert reports_module._scan_concurrency() == 16


def test_scan_timeout_env_override(monkeypatch):
    assert reports_module._scan_timeout() == 60.0

    monkeypatch.setenv("REPORTS_SCAN_TIMEOUT_SECONDS", "2.5")
    assert reports_module._scan_timeout() == 2.5

    monkeypatch.setenv("REPORTS_SCAN_TIMEOUT_SECONDS", "bad")
    assert reports_module._scan_timeout() == 60.0
