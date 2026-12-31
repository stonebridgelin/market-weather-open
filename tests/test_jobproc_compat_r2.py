"""迁移实现 1 修复 R2 F1（PM 裁定 2026-11-17）：测试辅助 pid_gone 的 POSIX 判据只许改严。

用合成的 /proc 目录（任何平台可跑，不依赖本机进程）核对：
- /proc/<pid> 不可读时，以注入的 POSIX 信号 0 探测结果确认进程是否仍在；
- 主线程为僵尸且 task/ 只剩主线程 → 已结束；
- 主线程为僵尸但 task/ 仍有其他线程（旧判据在此刻已判为结束）→ 仍存活；超时返回 False，并发出证据警告；
- 主线程未成僵尸 → 存活。
"""
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import _jobproc_compat as C  # noqa: E402

PID = 4242


def _stat(path: Path, tid: int, state: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(f"{tid} (py thon) {state} 1 {tid} {tid} 0 -1 4194560 0 0".encode("ascii"))


def _proc(tmp: Path, leader: str, threads: dict) -> Path:
    root = tmp / "proc"
    _stat(root / str(PID) / "stat", PID, leader)
    _stat(root / str(PID) / "task" / str(PID) / "stat", PID, leader)
    for tid, st in threads.items():
        _stat(root / str(PID) / "task" / str(tid) / "stat", tid, st)
    return root


def test_r2_f1_probe_absent_is_gone(tmp_path, monkeypatch):
    (tmp_path / "proc").mkdir()

    def kill(pid, sig):
        assert (pid, sig) == (PID, 0)
        raise ProcessLookupError

    monkeypatch.setattr(C.os, "kill", kill)
    assert C._posix_probe(PID, str(tmp_path / "proc")) == (False, None)


def test_r2_f1_probe_zombie_leader_alone_is_gone(tmp_path):
    assert C._posix_probe(PID, str(_proc(tmp_path, "Z", {}))) == (False, None)


def test_r2_f1_probe_running_is_alive(tmp_path):
    assert C._posix_probe(PID, str(_proc(tmp_path, "S", {4243: "S"})))[0] is True


@pytest.mark.parametrize("leader", ["Z", "X"])
def test_r2_f1_probe_zombie_leader_with_threads_is_alive(tmp_path, leader):
    alive, ev = C._posix_probe(PID, str(_proc(tmp_path, leader, {4243: "R", 4244: "D"})))
    assert alive is True and ev == [(4243, "R"), (4244, "D")]


def test_r2_f1_wait_times_out_while_threads_remain(tmp_path):
    root = _proc(tmp_path, "Z", {4243: "R"})
    t0 = time.monotonic()
    with pytest.warns(RuntimeWarning, match="R2-F1 证据.*超时仍未结束"):
        assert C._posix_wait(PID, 0.3, str(root)) is False
    assert time.monotonic() - t0 >= 0.3


def test_r2_f1_wait_returns_after_last_thread_exits(tmp_path):
    root = _proc(tmp_path, "Z", {4243: "R"})
    task = root / str(PID) / "task" / "4243"

    def finish():
        time.sleep(0.3)
        for _ in range(200):                     # Windows：读方恰好打开文件时删除会报 PermissionError，重试
            try:
                (task / "stat").unlink(missing_ok=True)
                task.rmdir()
                return
            except PermissionError:
                time.sleep(0.01)
    th = threading.Thread(target=finish)
    th.start()
    t0 = time.monotonic()
    try:
        with pytest.warns(RuntimeWarning, match=r"R2-F1 证据.*\(4243, 'R'\).*才全部结束"):
            assert C._posix_wait(PID, 10.0, str(root)) is True
    finally:
        th.join()
    assert time.monotonic() - t0 >= 0.25


@pytest.mark.parametrize("root_exists", [False, True], ids=["missing-root", "empty-root"])
@pytest.mark.parametrize(
    "error, alive",
    [(None, True), (ProcessLookupError, False), (PermissionError, True), (OSError, True)],
)
def test_r3_missing_proc_falls_back_to_kill(tmp_path, monkeypatch, error, alive, root_exists):
    root = tmp_path / "proc"
    if root_exists:
        root.mkdir()
    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))
        if error is not None:
            raise error

    monkeypatch.setattr(C.os, "kill", kill)
    assert C._posix_probe(PID, str(root)) == (alive, None)
    assert calls == [(PID, 0)]


def test_r3_b01_empty_proc_does_not_report_live_child_gone(tmp_path, monkeypatch):
    root = tmp_path / "proc"
    root.mkdir()
    # 子进程在读到 EOF 前存活。Windows 上 os.kill(pid, 0) 不能模拟 POSIX 的无信号探测。
    with subprocess.Popen(
        [sys.executable, "-c", "import sys; sys.stdin.buffer.read()"],
        stdin=subprocess.PIPE,
    ) as child:
        calls = []

        def kill(pid, sig):
            calls.append((pid, sig))
            assert (pid, sig) == (child.pid, 0)
            if child.poll() is not None:
                raise ProcessLookupError

        assert child.poll() is None
        with monkeypatch.context() as patch:
            patch.setattr(C.os, "kill", kill)
            gone = C._posix_wait(child.pid, 0, str(root))
        assert child.poll() is None
        assert gone is False
        assert calls == [(child.pid, 0)]


@pytest.mark.parametrize(
    "observation",
    ["stat-denied", "stat-io-error", "stat-empty", "task-missing", "task-denied"],
)
def test_r3_b01_unusable_proc_observation_falls_back(tmp_path, monkeypatch, observation):
    root = _proc(tmp_path, "Z", {})
    target = root / str(PID)
    if observation == "stat-empty":
        (target / "stat").write_bytes(b"")
    elif observation.startswith("stat-"):
        def unreadable_stat(path):
            assert Path(path) == target / "stat"
            if observation == "stat-denied":
                raise PermissionError
            raise OSError

        monkeypatch.setattr(C, "_proc_state", unreadable_stat)
    else:
        def unreadable_task(path):
            assert Path(path) == target / "task"
            if observation == "task-missing":
                raise FileNotFoundError
            raise PermissionError

        monkeypatch.setattr(C.os, "listdir", unreadable_task)

    calls = []

    def kill(pid, sig):
        calls.append((pid, sig))
        raise PermissionError

    monkeypatch.setattr(C.os, "kill", kill)
    assert C._posix_probe(PID, str(root)) == (True, None)
    assert calls == [(PID, 0)]
