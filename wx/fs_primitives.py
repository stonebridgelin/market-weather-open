"""行情更新和包装作业共用的文件操作。启动器在导入业务包前按路径加载。"""
import errno
import os
import secrets
import stat
from pathlib import Path


class DirSyncFailed(OSError):
    """目录项已经改变，持久化尚未确认。"""


def fsync_parent(path):
    """严格同步父目录。失败时不得重新替换已提交的文件。"""
    if os.name == "nt":
        return
    parent = Path(path).parent
    try:
        fd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as ex:
        raise DirSyncFailed(ex.errno, "父目录同步失败", str(parent)) from ex


def ensure_directory(directory):
    """新建的每级目录都要在其父目录落盘。"""
    if directory.is_dir():
        return
    if directory != directory.parent:
        ensure_directory(directory.parent)
    directory.mkdir(exist_ok=True)
    fsync_parent(directory)


def atomic_write_bytes(path, data):
    path = Path(path)
    ensure_directory(path.parent)
    try:
        mode = stat.S_IMODE(path.stat().st_mode)
    except FileNotFoundError:
        mode = None
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0)
    tmp = path.with_name(f".{path.name}.{secrets.token_hex(16)}.tmp")
    fd = os.open(tmp, flags, 0o666 if mode is None else mode)
    try:
        try:
            view = memoryview(data)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError(errno.EIO, "写入未取得进展")
                view = view[written:]
            if mode is not None and os.name != "nt":
                os.fchmod(fd, mode)
            os.fsync(fd)
        finally:
            os.close(fd)
        os.replace(tmp, path)
    except BaseException as ex:
        try:
            tmp.unlink(missing_ok=True)
        except OSError as cleanup:
            ex.add_note(f"临时文件清理失败：{cleanup}")
        raise
    fsync_parent(path)


def atomic_write_text(path, text):
    atomic_write_bytes(path, text.encode("utf-8"))


class FileLock:
    """非阻塞独占锁。只有锁竞争才返回 False。"""

    def __init__(self, path):
        self.path = Path(path)
        self.f = None

    def try_acquire(self):
        if self.f is not None:
            return True
        self.path.parent.mkdir(parents=True, exist_ok=True)
        f = open(self.path, "a+b")
        try:
            if os.name == "nt":
                import msvcrt
                f.seek(0)
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as ex:
            f.close()
            if os.name == "nt" or ex.errno in (errno.EWOULDBLOCK, errno.EAGAIN):
                return False
            raise
        self.f = f
        return True

    def release(self):
        if self.f is None:
            return
        try:
            self.f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(self.f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.f.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            self.f.close()
            self.f = None
