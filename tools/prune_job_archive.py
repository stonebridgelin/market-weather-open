"""清理已关闭任务中 30 天前的 store_before，保留运行目录其他内容。"""
import argparse
import datetime as dt
import json
import os
import re
import stat
import sys
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from job_common import FileLock, atomic_write_bytes, sha256_bytes
import stocks_job
import wx_job

RUN_NAME = re.compile(r"^([0-9]{8}T[0-9]{6}_[0-9]{6})(?:_[0-9]+)?$")
MANIFEST = "store_before.sha256"
STAGED_MANIFEST = MANIFEST + ".new"
MAX_DIRS = 50


@dataclass(frozen=True)
class Directory:
    """原路径只用于展示和根目录复核。"""
    path: Path
    fd: int
    parent: "Directory | None"

    @property
    def fd_path(self):
        """供仅接收路径的 FileLock 和 atomic_write_bytes 使用。"""
        return Path("/proc/self/fd") / str(self.fd)

    def stat(self, name):
        return os.stat(name, dir_fd=self.fd, follow_symlinks=False)

    def verify(self):
        if self.parent is None:
            current = self.path.stat()
        else:
            self.parent.verify()
            current = self.parent.stat(self.path.name)
        if not os.path.samestat(current, os.fstat(self.fd)):
            raise ValueError(f"目录已变化：{self.path.name}")

    def child(self, name, *, missing_ok=False):
        return open_directory(self.path / name, self, missing_ok=missing_ok)


@contextmanager
def open_directory(path, parent=None, *, missing_ok=False):
    # 只有传入的 data 路径可以跟随链接。后续只打开单个相对名称。
    flags = os.O_RDONLY | os.O_DIRECTORY
    try:
        if parent is None:
            fd = os.open(path, flags)
        else:
            fd = os.open(path.name, flags | os.O_NOFOLLOW, dir_fd=parent.fd)
    except FileNotFoundError:
        if not missing_ok:
            raise
        yield None
        return
    try:
        yield Directory(path, fd, parent)
    finally:
        os.close(fd)


def read_regular(fd, name, expected_size=None):
    def opener(filename, flags):
        return os.open(filename, flags | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=fd)

    with open(name, "rb", opener=opener) as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"不是普通文件：{name}")
        if expected_size is not None and info.st_size != expected_size:
            raise ValueError(f"删除前文件大小不符：{name}")
        return stream.read()


def identity(info):
    return info.st_dev, info.st_ino


def walk_regular(root):
    """根据本次打开的描述符记录各层目录身份，文件清单格式保持不变。"""
    rows, directories = [], {}

    def descend(directory, prefix):
        directories[prefix] = identity(os.fstat(directory.fd))
        for name in sorted(os.listdir(directory.fd)):
            rel = prefix / name
            if any(ch in name for ch in "\t\r\n"):
                raise ValueError("文件名不能写入逐行清单")
            mode = directory.stat(name).st_mode
            if stat.S_ISLNK(mode):
                raise ValueError(f"目录含符号链接：{rel}")
            if stat.S_ISDIR(mode):
                with directory.child(name) as child:
                    descend(child, rel)
            elif stat.S_ISREG(mode):
                data = read_regular(directory.fd, name)
                rows.append((rel.as_posix(), len(data), sha256_bytes(data)))
            else:
                raise ValueError(f"目录含特殊文件：{rel}")

    descend(root, PurePosixPath("."))
    return rows, directories


def manifest_bytes(rows):
    return "".join(f"{name}\t{size}\t{digest}\n" for name, size, digest in rows).encode()


def read_manifest(data):
    rows = []
    for line in data.decode("utf-8").splitlines():
        fields = line.split("\t")
        if len(fields) != 3 or not fields[0]:
            raise ValueError("清单格式异常")
        name, size, digest = fields
        relative = PurePosixPath(name)
        if relative.is_absolute() or any(part in ("", ".", "..") for part in relative.parts):
            raise ValueError("清单路径异常")
        if not size.isdecimal() or not re.fullmatch(r"[0-9a-f]{64}", digest):
            raise ValueError("清单条目异常")
        rows.append((name, int(size), digest))
    if len({row[0] for row in rows}) != len(rows):
        raise ValueError("清单含重复路径")
    return rows


def verify_remaining(rows, expected):
    wanted = {name: (size, digest) for name, size, digest in expected}
    if any(wanted.get(name) != (size, digest) for name, size, digest in rows):
        raise ValueError("残留文件与既有清单不符")


@dataclass
class Progress:
    released: int = 0


def walk_error(error):
    raise error


def check_directory(directories, path, info):
    if not stat.S_ISDIR(info.st_mode) or directories.get(path) != identity(info):
        raise ValueError(f"归档子目录已变化：{path}")


def remove_store(store, expected, directories, progress):
    """再次完整核对，再相对当前目录描述符逐个核验并删除。"""
    rows, current = walk_regular(store)
    verify_remaining(rows, expected)
    if current != directories:
        raise ValueError("归档目录集合或身份已变化")
    wanted = {name: (size, digest) for name, size, digest in rows}
    start = progress.released
    store.verify()
    with closing(os.fwalk(".", topdown=False, follow_symlinks=False,
                          onerror=walk_error, dir_fd=store.fd)) as walk:
        for directory, children, files, fd in walk:
            base = PurePosixPath(directory)
            check_directory(directories, base, os.fstat(fd))
            for name in files:
                rel = (base / name).as_posix()
                if rel not in wanted:
                    raise ValueError(f"删除前文件路径不符：{rel}")
                data = read_regular(fd, name, wanted[rel][0])
                if (len(data), sha256_bytes(data)) != wanted[rel]:
                    raise ValueError(f"删除前文件内容不符：{rel}")
                os.unlink(name, dir_fd=fd)
                progress.released += len(data)
            for name in children:
                info = os.stat(name, dir_fd=fd, follow_symlinks=False)
                check_directory(directories, base / name, info)
                os.rmdir(name, dir_fd=fd)
    store.verify()
    os.rmdir(store.path.name, dir_fd=store.parent.fd)
    return progress.released - start


def publish_manifest(run, data):
    """只替换临时清单。正式清单名若已被占用，保留先到者并停止清理。"""
    atomic_write_bytes(run.fd_path / STAGED_MANIFEST, data)
    try:
        os.link(STAGED_MANIFEST, MANIFEST, src_dir_fd=run.fd, dst_dir_fd=run.fd,
                follow_symlinks=False)
    finally:
        os.unlink(STAGED_MANIFEST, dir_fd=run.fd)
        os.fsync(run.fd)
    if read_regular(run.fd, MANIFEST) != data:
        raise ValueError("清单原子写入回读不符")


def process_store(store, dry_run, progress):
    run = store.parent
    rows, directories = walk_regular(store)
    try:
        mode = run.stat(MANIFEST).st_mode
    except FileNotFoundError:
        expected = rows
        if not dry_run:
            data = manifest_bytes(rows)
            store.verify()
            publish_manifest(run, data)
    else:
        if not stat.S_ISREG(mode):
            raise ValueError("清单不是普通文件")
        expected = read_manifest(read_regular(run.fd, MANIFEST))
        verify_remaining(rows, expected)
    if dry_run:
        store.verify()
        print(f"预演清单 {store.path}")
        print(manifest_bytes(rows).decode("utf-8"), end="")
        return sum(size for _, size, _ in rows)
    return remove_store(store, expected, directories, progress)


def old_directories(old, now, dry_run, log, progress):
    job = old.parent.path.name
    processed = []
    remaining = 0
    cutoff = now.date() - dt.timedelta(days=30)
    for name in sorted(os.listdir(old.fd)):
        start = progress.released
        try:
            match = RUN_NAME.fullmatch(name)
            if not match:
                raise ValueError("名称不识别")
            day = dt.datetime.strptime(match.group(1), "%Y%m%dT%H%M%S_%f").date()
            with old.child(name) as run:
                if day >= cutoff:
                    continue
                with run.child("store_before", missing_ok=True) as store:
                    # 已清理的运行目录永久保留，后续不计数、不刷日志。
                    if store is None:
                        continue
                    if len(processed) >= MAX_DIRS:
                        remaining += 1
                        continue
                    size = process_store(store, dry_run, progress)
        except (OSError, ValueError) as exc:
            partial = "" if dry_run else f"，本次已删 {progress.released - start} 字节"
            log.append(f"跳过 {job}/_old/{name}：{type(exc).__name__} {exc}{partial}")
            continue
        processed.append((name, int(not dry_run), size))
        action = "预演" if dry_run else "完成"
        log.append(f"{action} {job}/_old/{name}：{size} 字节")
    if remaining:
        log.append(f"{job}/_old 本次最多处理 {MAX_DIRS} 个目录，仍有 {remaining} 个候选")
    return processed


def prune_job(data, name, module, now, dry_run, log, progress):
    lock_name = f"{name}.lock"
    lock = None
    stage = "包装器锁"
    try:
        with data.child(name) as job:
            if not stat.S_ISREG(job.stat(lock_name).st_mode):
                raise ValueError("锁路径类型异常")
            lock = FileLock(job.fd_path / lock_name)
            if not lock.try_acquire():
                log.append(f"跳过 {name}：包装器锁忙")
                return []
            if not os.path.samestat(job.stat(lock_name), os.fstat(lock.f.fileno())):
                raise ValueError("包装器锁已变化")
            job.verify()
            stage = "txn.json"
            txn = json.loads(read_regular(job.fd, "txn.json").decode("utf-8"))
            problem = module._txn_structure_problem(txn)
            if problem or txn.get("state") != "closed":
                log.append(f"跳过 {name}：事务未关闭或结构异常（{problem or txn.get('state')}）")
                return []
            stage = "_old"
            with job.child("_old", missing_ok=True) as old:
                if old is None:
                    return []
                return old_directories(old, now, dry_run, log, progress)
    except (OSError, ValueError) as exc:
        log.append(f"跳过 {name}：{stage} {type(exc).__name__}")
        return []
    finally:
        if lock is not None:
            lock.release()


def prune(data, now=None, dry_run=False):
    now = now or dt.datetime.now().astimezone()
    log, processed = [], []
    progress = Progress()
    jobs = (("wx_job", wx_job), ("stocks_job", stocks_job))
    try:
        with open_directory(Path(data)) as root:
            for name, module in jobs:
                processed.extend(prune_job(root, name, module, now, dry_run, log, progress))
    except OSError as exc:
        # data 无法打开时沿用逐任务跳过的报告方式。
        log.extend(f"跳过 {name}：包装器锁 {type(exc).__name__}" for name, _ in jobs)
    print("\n".join(log))
    action = "预演待释放" if dry_run else "释放"
    total = sum(item[2] for item in processed) if dry_run else progress.released
    print(f"处理 {len(processed)} 个目录，{action} {total} 字节")
    return log, processed


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data", required=True, type=Path)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    try:
        prune(args.data, dry_run=args.dry_run)
    except (OSError, ValueError) as exc:
        print(f"清理失败：{type(exc).__name__}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
