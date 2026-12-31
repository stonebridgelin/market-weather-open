"""记录器写盘原语。调用方持运行锁，目录由各证据的写入方创建。"""
import os
import secrets
from pathlib import Path


class LocalStoreError(RuntimeError):
    """本地证据不完整、冲突或写入失败，必须停止。"""


def _sync_dir(directory):
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_all(f, data):
    view = memoryview(data)
    while view:
        n = f.write(view)
        if not n:
            raise OSError("未写满")
        view = view[n:]
    f.flush()
    os.fsync(f.fileno())


def _install(path, data, old=None):
    path = Path(path)
    tmp = path.with_name(".fwdtmp." + secrets.token_hex(16))
    owned = placed = False
    try:
        if old is not None and path.read_bytes() != old:
            raise LocalStoreError(f"{path} 旧内容不符")
        with tmp.open("xb", buffering=0) as f:
            owned = True
            _write_all(f, data)
        if old is None:
            try:
                os.link(tmp, path)
            except FileExistsError:
                if path.read_bytes() != data:
                    raise LocalStoreError(f"{path} 已存在且内容不同")
            placed = True
            tmp.unlink()
        else:
            os.replace(tmp, path)
            placed = True
        _sync_dir(path.parent)
    except OSError as exc:
        raise LocalStoreError(f"{path} 写入失败：{exc}") from exc
    finally:
        if owned and not placed:
            try:
                tmp.unlink()
            except OSError:
                pass


def write_new(path, data):
    """完整落位，同名仅接受相同字节。"""
    _install(path, data)


def replace_checked(path, old, new):
    """在运行锁内确认旧字节后替换。"""
    _install(path, new, old)


def append_line(path, line):
    if not isinstance(line, bytes) or not line.endswith(b"\n") or b"\n" in line[:-1]:
        raise LocalStoreError(f"{path} 须为单行且以 LF 结束")
    path = Path(path)
    try:
        try:
            f = path.open("xb", buffering=0)
            created = True
        except FileExistsError:
            f = path.open("a+b", buffering=0)
            created = False
        with f:
            if f.seek(0, os.SEEK_END):
                f.seek(-1, os.SEEK_END)
                if f.read(1) != b"\n":
                    raise LocalStoreError(f"{path} 末行缺 LF")
            _write_all(f, line)
        if created:
            _sync_dir(path.parent)
    except OSError as exc:
        raise LocalStoreError(f"{path} 追加失败：{exc}") from exc
