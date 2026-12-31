"""行业与个股包装作业共用的标准库工具。业务编排留在各作业入口。"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from time import monotonic as _job_clock, sleep as _job_sleep

_REPO_ROOT = Path(__file__).resolve().parents[1]
for name, filename in (("wx", "__init__.py"), ("wx.fs_primitives", "fs_primitives.py")):
    if name in sys.modules:
        source = getattr(sys.modules[name], "__file__", None)
        if not source or Path(source).resolve() != _REPO_ROOT / "wx" / filename:
            raise ImportError(f"{name} 来源与当前项目不符")
if str(_REPO_ROOT) not in sys.path[:1]:
    sys.path.insert(0, str(_REPO_ROOT))
from wx.fs_primitives import DirSyncFailed, FileLock, atomic_write_bytes, atomic_write_text, fsync_parent  # noqa: E402


# 第 5 步推理子进程只继承的系统运行变量（其余一律不继承；WX_* 只显式设置四个）
# TZ：迁移设计 v5 §5.3 / 跨平台静态清单 PM 处置第 2 条——Linux 上本地时间取自 TZ（Windows 取自系统设置），
# 不传则推理子进程按主机默认时区写 generated_at / logged_at；只加这一项，其余隔离不变。
SYSTEM_ENV = ("SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "PATH", "TEMP", "TMP",
              "NUMBER_OF_PROCESSORS", "PROCESSOR_ARCHITECTURE", "OS", "TZ")
REACQUIRE_RETRY_S = 2.0  # 子进程结束后重取 store_writer.lock 的短暂重试（等待系统释放句柄）


# Q17：这些变量的值不得出现在 wx_job 写出的任何记录、日志与报警中（按变量名识别；见实现说明 Q17）
# 名字规则 + 前缀（修复 3 R1：按发起人 2026-10-31 核对的真实变量名清单补 MYSQL_、FRED_、TIINGO_）
SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSW|AUTH|CREDENTIAL|COOKIE|SESSION|PRIVATE"
                         r"|^MASSIVE_|^POLYGON_|^MYSQL_|^FRED_|^TIINGO_", re.I)
# 值规则（修复 3 R2，与名字无关）：值中含 URL "用户:密码@" → 整个值视为密钥
SECRET_VALUE = re.compile(r"://[^/@\s]+:[^/@\s]+@")


def is_secret_env(name: str, value) -> bool:
    """Q17 识别规则：名字命中 SECRET_NAME，或值命中 SECRET_VALUE。"""
    return bool(SECRET_NAME.search(name)) or (isinstance(value, str) and bool(SECRET_VALUE.search(value)))


class RestoreError(Exception):
    pass


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def file_state(p: Path):
    """(是否存在, SHA-256 或 None)。"""
    if p.is_file():
        return True, sha256_bytes(p.read_bytes())
    if p.exists():
        raise RestoreError(f"{p} 存在但不是普通文件")
    return False, None


def write_json_atomic(path: Path, obj):
    atomic_write_bytes(path, json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8"))


def create_exclusive(path: Path, data: bytes):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def unique_path(path: Path) -> Path:
    if not path.exists():
        return path
    i = 1
    while True:
        cand = path.with_name(f"{path.name}_{i}")
        if not cand.exists():
            return cand
        i += 1


def wx_alarm(msg: str):
    line = f"【wx_job 报警】{msg}"
    try:
        print(line, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "backslashreplace").decode("ascii"), file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 作业：Windows 作业对象（R5-B01）／POSIX 进程组（迁移设计 v5 §6.1）
class JobKillError(OSError):
    """POSIX：强杀后在时限内未能确认进程组清空（按失败处理）。"""


class Job:
    """wx_job 持有的作业对象：KILL_ON_JOB_CLOSE；句柄不可继承。包装进程以任何方式结束时系统关闭句柄，
    作业内全部进程随之终止。子进程以挂起方式创建，加入作业后才恢复运行。

    POSIX 分支（迁移设计 v5 §6.1，按 os.name 分派，Windows 分支原样）：
    - spawn：Popen(start_new_session=True)，子进程在 exec 前 setsid，自成进程组，pgid == pid，后代默认同组；
    - terminate：与 TerminateJobObject 一样立即强杀、无宽限期——os.killpg(pgid, SIGKILL)，忽略 ProcessLookupError，
      再 wait() 回收；整组清空不以 wait() 为准，而以 os.killpg(pgid, 0) 报 ProcessLookupError 判定，短时轮询，
      超时抛 JobKillError（按失败处理）；
    - close：对尚未确认清空的进程组同样强杀（对应 KILL_ON_JOB_CLOSE：正常结束的子进程留下的孙进程也被结束）；
    - 包装进程自身被杀时不能自清，由 systemd KillMode=control-group 清理整个 cgroup。
    已登记的剩余风险：后代若自行 setsid 会离开进程组（由 cgroup 兜底）；进程组清空后其编号理论上可被新会话复用，
    因此确认清空的组立即从清单移除，不再对其发信号。"""
    CREATE_SUSPENDED = 0x00000004
    KILL_ON_JOB_CLOSE = 0x00002000
    GROUP_EMPTY_TIMEOUT_S = 5.0     # POSIX：强杀后确认进程组清空（及回收子进程）的时限
    GROUP_POLL_S = 0.02

    def __init__(self):
        if os.name != "nt":
            self.posix = True
            self.h = None
            self.groups: list = []          # [(Popen, pgid)]，尚未确认清空的进程组
            return
        self.posix = False
        import ctypes
        from ctypes import wintypes
        self.ct = ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        H = wintypes.HANDLE
        k.CreateJobObjectW.restype = H
        k.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        k.SetInformationJobObject.restype = wintypes.BOOL
        k.SetInformationJobObject.argtypes = [H, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        k.AssignProcessToJobObject.restype = wintypes.BOOL
        k.AssignProcessToJobObject.argtypes = [H, H]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [H, wintypes.UINT]
        k.OpenProcess.restype = H
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenThread.restype = H
        k.OpenThread.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.ResumeThread.restype = wintypes.DWORD
        k.ResumeThread.argtypes = [H]
        k.CloseHandle.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [H]
        k.CreateToolhelp32Snapshot.restype = H
        k.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        self.k = k

        class BASIC(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_int64), ("PerJobUserTimeLimit", ctypes.c_int64),
                        ("LimitFlags", wintypes.DWORD), ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t), ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t), ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IOC(ctypes.Structure):
            _fields_ = [(n, ctypes.c_uint64) for n in ("R", "W", "O", "RB", "WB", "OB")]

        class EXT(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BASIC), ("IoInfo", IOC), ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t), ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        class TE32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD), ("th32ThreadID", wintypes.DWORD),
                        ("th32OwnerProcessID", wintypes.DWORD), ("tpBasePri", wintypes.LONG),
                        ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD)]
        self.TE32 = TE32
        k.Thread32First.restype = wintypes.BOOL
        k.Thread32First.argtypes = [H, ctypes.POINTER(TE32)]
        k.Thread32Next.restype = wintypes.BOOL
        k.Thread32Next.argtypes = [H, ctypes.POINTER(TE32)]

        h = k.CreateJobObjectW(None, None)     # 安全属性为空：句柄不可继承
        if not h:
            raise ctypes.WinError(ctypes.get_last_error())
        info = EXT()
        info.BasicLimitInformation.LimitFlags = self.KILL_ON_JOB_CLOSE
        if not k.SetInformationJobObject(h, 9, ctypes.byref(info), ctypes.sizeof(info)):
            err = ctypes.get_last_error()
            k.CloseHandle(h)
            raise ctypes.WinError(err)
        self.h = h

    def _resume(self, pid: int):
        ct, k = self.ct, self.k
        snap = k.CreateToolhelp32Snapshot(0x00000004, 0)        # TH32CS_SNAPTHREAD
        if not snap or snap == ct.c_void_p(-1).value:
            raise ct.WinError(ct.get_last_error())
        resumed = 0
        try:
            te = self.TE32()
            te.dwSize = ct.sizeof(te)
            ok = k.Thread32First(snap, ct.byref(te))
            while ok:
                if te.th32OwnerProcessID == pid:
                    th = k.OpenThread(0x0002, False, te.th32ThreadID)   # THREAD_SUSPEND_RESUME
                    if not th:
                        raise ct.WinError(ct.get_last_error())
                    try:
                        if k.ResumeThread(th) == 0xFFFFFFFF:
                            raise ct.WinError(ct.get_last_error())
                        resumed += 1
                    finally:
                        k.CloseHandle(th)
                ok = k.Thread32Next(snap, ct.byref(te))
        finally:
            k.CloseHandle(snap)
        if resumed == 0:
            raise OSError(f"未找到进程 {pid} 的线程，无法恢复运行")

    def spawn(self, args, **kw) -> subprocess.Popen:
        if self.posix:
            p = subprocess.Popen(args, start_new_session=True, **kw)
            self.groups.append((p, p.pid))          # setsid 后 pgid == pid
            return p
        ct, k = self.ct, self.k
        p = subprocess.Popen(args, creationflags=self.CREATE_SUSPENDED, **kw)
        try:
            hp = k.OpenProcess(0x0100 | 0x0001, False, p.pid)     # PROCESS_SET_QUOTA | PROCESS_TERMINATE
            if not hp:
                raise ct.WinError(ct.get_last_error())
            try:
                if not k.AssignProcessToJobObject(self.h, hp):
                    raise ct.WinError(ct.get_last_error())
            finally:
                k.CloseHandle(hp)
            self._resume(p.pid)
        except BaseException:
            p.kill()
            p.wait()
            raise
        return p

    def terminate(self):
        if self.posix:
            alive = self._kill_groups()
            if alive:
                raise JobKillError(f"进程组 {alive} 在强杀后 {self.GROUP_EMPTY_TIMEOUT_S:g} 秒内未清空")
            return
        if self.h:
            self.k.TerminateJobObject(self.h, 1)

    def _kill_groups(self) -> list:
        """POSIX：强杀全部未确认清空的进程组，回收子进程，轮询确认清空。返回仍未清空的 pgid 清单。"""
        import signal
        for _, g in self.groups:
            try:
                os.killpg(g, signal.SIGKILL)
            except ProcessLookupError:
                pass
        end = _job_clock() + self.GROUP_EMPTY_TIMEOUT_S
        for p, _ in self.groups:
            try:
                p.wait(timeout=max(0.0, end - _job_clock()))
            except subprocess.TimeoutExpired:
                pass                                # 未回收的子进程使其组仍"存在"，下面按未清空处理
        pending = list(self.groups)
        while True:
            pending = [(p, g) for p, g in pending if self._group_exists(g)]
            if not pending or _job_clock() >= end:
                break
            _job_sleep(self.GROUP_POLL_S)
        self.groups = pending
        return [g for _, g in pending]

    @staticmethod
    def _group_exists(g: int) -> bool:
        try:
            os.killpg(g, 0)
        except ProcessLookupError:
            return False
        except PermissionError:
            return True                             # 组内仍有进程（只是无权发信号）
        return True

    def close(self):
        """关闭作业。POSIX 返回强杀后仍未确认清空的 pgid 清单（空 = 已清空），由调用方按失败处理（迁移审查 R1 B01）；
        Windows 返回 None（KILL_ON_JOB_CLOSE 由系统完成）。"""
        if self.posix:
            return self._kill_groups()
        if self.h:
            self.k.CloseHandle(self.h)          # KILL_ON_JOB_CLOSE：仍在作业内的进程随之终止
            self.h = None


def close_job_and_judge(ctx, code: int, cleanup_exit: int, alarm=None) -> int:
    """迁移审查 R1 B01（设计 v5 §6.1"整组清空超时按失败处理"）：在记录 done 之前关闭作业。进程组清空未能确认 →
    runs.csv 记 job_close / alarm（detail 以 job_cleanup_failed 开头）并报警；原退出码为 0 时改为 cleanup_exit，
    已非零则保留原值（更具体的失败）。锁由调用方 finally 照常释放。stocks_job 共用本函数。"""
    job = ctx._job
    if job is None:
        return code
    alive = job.close() or []
    if not alive:
        return code
    msg = f"job_cleanup_failed:进程组 {alive} 强杀后未能确认清空；本次按失败结束"
    ctx.record("job_close", "alarm", msg)
    (alarm or wx_alarm)(msg)
    return cleanup_exit if code == 0 else code


def _save_restore_evidence(partial, target, rel):
    """写入覆盖前的现场及旁注。重复恢复复用同一份字节，异值保留独立序号。"""
    root = partial.parent / "restore_evidence"
    try:
        try:
            current = target.read_bytes()
        except FileNotFoundError:
            current = None
        base = root / rel
        evidence = base
        number = 0
        while True:
            note = evidence.with_name(evidence.name + ".json")
            if evidence.exists():
                if current is not None and evidence.read_bytes() == current:
                    fsync_parent(evidence)
                    break
            elif not note.exists():
                if current is not None:
                    atomic_write_bytes(evidence, current)
                break
            elif current is None:
                break
            number += 1
            evidence = base.with_name(f"{base.name}_{number}")
        if note.exists():
            fsync_parent(note)
        else:
            write_json_atomic(note, {
                "rel": rel, "current_exists": current is not None,
                "sha256": sha256_bytes(current) if current is not None else None,
                "saved_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            })
    except OSError as ex:
        raise RestoreError(f"保存恢复现场 {rel} 失败：{ex}") from ex


def report_restore_evidence(partial, ctx, alarm):
    root = partial.parent / "restore_evidence"
    if root.is_dir():
        files = sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())
        message = ctx.redact(f"恢复现场已保存至 {root}，请核对：{', '.join(files)}")
        alarm(message)
        ctx.record("restore_evidence", "alarm", message)


def _restore_file(store: Path, bdir: Path, partial: Path, e: dict):
    """把一个受管文件恢复为备份字节与存在性。备份为"无"、当前存在 → 改名移入 store_partial/（不删除）。"""
    target = store / e["rel"]
    if e["exists"]:
        data = (bdir / e["rel"]).read_bytes()
        if sha256_bytes(data) != e["sha256"]:
            raise RestoreError(f"备份 {e['rel']} 的字节与清单哈希不符")
        _save_restore_evidence(partial, target, e["rel"])
        atomic_write_bytes(target, data)
    elif target.exists():
        dst = unique_path(partial / e["rel"])
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(target), str(dst))
        fsync_parent(dst)
        fsync_parent(target)


def restore_group(store: Path, bdir: Path, partial: Path, entries) -> str:
    """组恢复规则（门槛与本轮末尾共用）：任一文件与备份不同 → 整组按备份恢复，并核验三者与备份一致。"""
    def differs(e):
        return file_state(store / e["rel"]) != (e["exists"], e["sha256"] if e["exists"] else None)
    changed = [e for e in entries if differs(e)]
    # 上次中断可能落在替换后、目录同步前，字节相同也要补同步。
    for e in entries:
        if e not in changed:
            saved = partial.parent / "restore_evidence" / e["rel"]
            if saved.with_name(saved.name + ".json").exists():
                fsync_parent(store / e["rel"])
            if (partial / e["rel"]).exists():
                fsync_parent(partial / e["rel"])
                fsync_parent(store / e["rel"])
    if not changed:
        return "unchanged_old"
    for e in changed:
        _restore_file(store, bdir, partial, e)
    bad = [e["rel"] for e in entries if differs(e)]
    if bad:
        raise RestoreError(f"恢复后与备份不一致：{bad}")
    return "restored"


def unit_ok(log: dict, u: str) -> bool:
    v = log.get(u)
    if not (isinstance(v, str) and v.startswith("至 ")):
        return False
    for k in ("splits", "dividends"):
        w = log.get(f"{u}_{k}")
        if isinstance(w, str) and w.startswith("失败"):
            return False
    return True


def minimal_env(environ: dict, extra: dict) -> dict:
    up = {k.upper(): v for k, v in environ.items()}
    env = {k: up[k] for k in SYSTEM_ENV if k in up}
    env.update(extra)
    return env


def strip_eol(b: bytes) -> bytes:
    return b.rstrip(b"\r\n")
