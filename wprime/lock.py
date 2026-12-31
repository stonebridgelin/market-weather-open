"""W′ 独立的操作系统级排他锁 data/forward/wprime/.lock（非阻塞；与记录器的锁互不相关，设计 §5.1）。
进程结束（含被强制结束）时由系统释放。取不到锁 → 调用方立即退出，不做任何写入。"""
from __future__ import annotations
import os


class LockBusy(RuntimeError):
    pass


def _try_lock(f) -> bool:
    try:
        f.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def _unlock(f):
    f.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class WLock:
    def __init__(self, path: str):
        self.p = path
        self.f = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.p), exist_ok=True)
        f = open(self.p, "a+b")
        if not _try_lock(f):
            f.close()
            raise LockBusy("另一运行持有锁")
        self.f = f
        return self

    def __exit__(self, *a):
        try:
            _unlock(self.f)
        finally:
            self.f.close(); self.f = None
