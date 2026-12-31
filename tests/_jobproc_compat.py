"""wx_job / stocks_job 测试共用的跨平台辅助（迁移设计 v5 §6.1、§6.5；迁移实现 1 卡第 1.2 项）。

- 独立实现，不导入被测模块（CLAUDE.md 第 7 条）。
- Windows 走原有写法（msvcrt 字节锁、kernel32 等待进程句柄）；POSIX 走 fcntl.flock、/proc 与 os.kill。
- 用 POSIX 文件权限制造"恢复失败"时，测试进程不得以 root 运行（root 绕过权限位）；Linux 子集运行单已写明。
"""
import os
import signal
import stat
import time
from pathlib import Path

WINDOWS = os.name == "nt"

# 不设平台跳过：唯一依赖 Windows 作业对象语义的情形（包装进程被杀后由 KILL_ON_JOB_CLOSE 连带结束子进程）
# 在 POSIX 上由 cgroup_cleanup_after_wrapper_killed 代替 systemd 完成清理后照常验证事务恢复；
# 真实的 systemd KillMode=control-group 清理只在 systemd 集成验证中做（设计 §6.1，见 Linux 子集运行单）。

# Job.terminate 的退出码：Windows TerminateJobObject(h, 1) → 1；POSIX SIGKILL → -9（设计 §6.1）。
JOB_KILLED_RC = 1 if WINDOWS else -signal.SIGKILL


class OsLock:
    """测试自用的操作系统独占锁（与被测模块同类：Windows msvcrt 字节锁，POSIX flock）。"""
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.f = open(path, "a+b")
        self.f.seek(0)
        if WINDOWS:
            import msvcrt
            msvcrt.locking(self.f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def release(self):
        self.f.seek(0)
        if WINDOWS:
            import msvcrt
            msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        self.f.close()


# 另一个进程持有独占锁并打印 READY 后睡 60 秒（"上一轮写入者仍存活"的合成替身）。
HOLDER_SCRIPT = (
    "import os,sys,time\nf=open(sys.argv[1],'a+b');f.seek(0)\n"
    "if os.name=='nt':\n import msvcrt;msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)\n"
    "else:\n import fcntl;fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
    "print('READY',flush=True)\ntime.sleep(60)"
)


def _proc_state(path: str):
    """读 /proc/.../stat 的状态字符（文件不存在时抛 FileNotFoundError）。"""
    with open(path, "rb") as f:
        st = f.read()
    i = st.rindex(b")")
    return st[i + 2:i + 3].decode("ascii", "replace")


def _kill_probe(pid: int):
    """无可靠 proc 观测时，仅以 ESRCH 确认进程已结束。"""
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, None
    except OSError:
        pass
    return True, None


def _posix_probe(pid: int, proc: str = "/proc"):
    """返回 (是否仍存活, 证据)。仅 kill(0) 确认进程不存在，或可读的 task 清单只剩终态主线程（Z/X），才算结束。

    真实 /proc 与测试快照都以可读的 stat 和 task 条目提供线程证据。目录存在或缺失均不能单独证明进程已退出。
    主线程先成僵尸时，其余线程可能尚未关闭共享文件（flock 未释放），按存活处理并记录 [(tid, 状态), ...]。
    """
    try:
        state = _proc_state(f"{proc}/{pid}/stat")
    except (OSError, ValueError):
        return _kill_probe(pid)
    if state not in ("Z", "X"):
        return True, None
    try:
        tids = sorted(int(t) for t in os.listdir(f"{proc}/{pid}/task"))
    except (OSError, ValueError):
        return _kill_probe(pid)
    if tids == [pid]:
        return False, None                          # 只剩僵尸主线程：全部线程已退出、文件已关闭
    others = []
    for t in tids:
        if t == pid:
            continue
        try:
            others.append((t, _proc_state(f"{proc}/{pid}/task/{t}/stat")))
        except OSError:
            others.append((t, "gone"))
    return True, others                             # 僵尸主线程仍有其他线程（或列表异常为空）：存活


def _posix_alive(pid: int) -> bool:
    return _posix_probe(pid)[0]


def pid_gone(pid: int, timeout_s: float = 15.0) -> bool:
    """在 timeout_s 秒内该进程是否已结束；超时返回 False（调用方断言失败，不得当作通过）。
    POSIX：kill(0) 确认进程不存在，或只剩终态主线程才算结束（见 _posix_probe）。若观察到"主线程已成僵尸而仍有其他线程"
    （旧判据此刻已判为结束），结束时发出 RuntimeWarning 记录时刻与剩余线程，作为复现证据；不影响判定。Windows 不变。"""
    if WINDOWS:
        import ctypes
        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.OpenProcess.restype = ctypes.c_void_p
        h = k32.OpenProcess(0x00100000 | 0x1000, False, pid)   # SYNCHRONIZE | QUERY_LIMITED_INFORMATION
        if not h:
            return True
        try:
            return k32.WaitForSingleObject(ctypes.c_void_p(h), int(timeout_s * 1000)) == 0
        finally:
            k32.CloseHandle(ctypes.c_void_p(h))
    return _posix_wait(pid, timeout_s)


def _posix_wait(pid: int, timeout_s: float, proc: str = "/proc") -> bool:
    """pid_gone 的 POSIX 轮询。合成目录缺失或不可读的用例须注入 POSIX 信号 0 探测。"""
    t0 = time.monotonic()
    end = t0 + timeout_s
    first = None                                    # (相对时刻, 剩余线程) —— 旧判据判为结束的最早时刻
    last = None
    while True:
        alive, others = _posix_probe(pid, proc)
        now = time.monotonic()
        if others is not None:
            last = (now - t0, others)
            if first is None:
                first = last
        if not alive:
            if first is not None:
                _warn_zombie_leader(pid, first, last, now - t0, gone=True)
            return True
        if now >= end:
            if first is not None:
                _warn_zombie_leader(pid, first, last, now - t0, gone=False)
            return False
        time.sleep(0.005 if first is not None else 0.02)


def _warn_zombie_leader(pid, first, last, t_end, gone):
    import warnings
    warnings.warn(f"R2-F1 证据 pid_gone({pid}): 主线程于 +{first[0]:.4f}s 已为僵尸（旧判据此刻判为结束），"
                  f"仍有线程 {first[1]}；最后一次 +{last[0]:.4f}s 仍有 {last[1]}；"
                  + (f"+{t_end:.4f}s 才全部结束" if gone else f"至 +{t_end:.4f}s 超时仍未结束"),
                  RuntimeWarning, stacklevel=3)


def cgroup_cleanup_after_wrapper_killed(child_pid: int):
    """包装进程被杀后：Windows 由作业对象自动结束子进程（不做任何事）；POSIX 由测试代替 systemd
    KillMode=control-group 结束子进程所在的整个进程组（子进程由 Job 以 start_new_session 启动，pgid == pid）。"""
    if WINDOWS:
        return
    try:
        os.killpg(child_pid, signal.SIGKILL)
    except ProcessLookupError:
        pass


def unlock_readonly(path: Path):
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    if not WINDOWS:
        os.chmod(path.parent, 0o755)


def make_tree_writable(root: Path):
    """清理临时目录前恢复写权限（POSIX 上目录要保留执行位）。"""
    if not root.exists():
        return
    for f in [root, *root.rglob("*")]:
        try:
            if f.is_dir() and not WINDOWS:
                os.chmod(f, 0o755)
            else:
                os.chmod(f, stat.S_IWRITE | stat.S_IREAD)
        except OSError:
            pass


def in_windows_job(job_handle, pid: int) -> bool:
    """Windows：进程是否在给定作业对象内（IsProcessInJob）。只在 Windows 调用。"""
    import ctypes
    from ctypes import wintypes
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.OpenProcess.restype = wintypes.HANDLE
    k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    k32.IsProcessInJob.restype = wintypes.BOOL
    k32.IsProcessInJob.argtypes = [wintypes.HANDLE, wintypes.HANDLE, ctypes.POINTER(wintypes.BOOL)]
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    h = k32.OpenProcess(0x1000, False, pid)          # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        res = wintypes.BOOL()
        if not k32.IsProcessInJob(h, job_handle, ctypes.byref(res)):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(res.value)
    finally:
        k32.CloseHandle(h)
