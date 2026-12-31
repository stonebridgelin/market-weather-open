"""只读核验一个备份完整对。仅在临时空目录内展开，退出时清理。"""
import argparse
import hashlib
import os
from pathlib import Path, PurePosixPath
import re
import tarfile
import tempfile


def digest(path: Path) -> str:
    with path.open("rb") as src:
        return hashlib.file_digest(src, "sha256").hexdigest()


def check_files(root: Path, files: set[str]) -> int:
    manifest = root / "FILES.sha256"
    if "FILES.sha256" not in files or manifest.is_symlink():
        raise ValueError("缺少普通文件 FILES.sha256")
    files.remove("FILES.sha256")
    total = len(files)
    with manifest.open(encoding="utf-8") as src:
        for line in src:
            name, size, expected = line.rstrip("\n").split("\t")
            if name not in files:
                raise ValueError("清单重复或存在包外路径")
            files.remove(name)
            path = root / name
            if path.is_symlink():
                target = os.fsencode(os.readlink(path))
                actual_size, actual = len(target), hashlib.sha256(target).hexdigest()
            else:
                actual_size, actual = path.stat().st_size, digest(path)
            if str(actual_size) != size or expected != actual:
                raise ValueError("文件大小或摘要与清单不符")
    if files or not total:
        raise ValueError("清单为空或未覆盖全部文件")
    return total


def verify(archive: Path) -> int:
    side = archive.with_name(archive.name + ".sha256")
    if any(p.is_symlink() or not p.is_file() for p in (archive, side)):
        raise ValueError("需要两个普通文件")
    expected = side.read_text(encoding="utf-8").removesuffix("\n")
    if not re.fullmatch(r"[0-9a-f]{64}  " + re.escape(archive.name), expected) or digest(archive) != expected[:64]:
        raise ValueError("配对文件名或归档 SHA-256 不符")

    with tempfile.TemporaryDirectory() as tmp, tarfile.open(archive, "r:gz") as tar:
        root = Path(tmp).resolve()
        seen, files, regular = set(), set(), set()
        members = tar.getmembers()
        for m in members:
            path = PurePosixPath(m.name)
            if (not path.parts or path.is_absolute() or ".." in path.parts or str(path) != m.name
                    or m.name in seen or any(c in m.name for c in "\r\n\t")):
                raise ValueError("归档路径非法或重复")
            seen.add(m.name)
            if m.isdir():
                continue
            if m.isreg():
                regular.add(m.name)
            elif m.islnk():
                # 只允许指向包内已出现的普通文件，禁止通过链接递归解包。
                if m.linkname not in regular:
                    raise ValueError("硬链目标非法")
            elif not m.issym() or os.path.isabs(m.linkname):
                raise ValueError("特殊文件或绝对符号链接")
            files.add(m.name)
        if "FILES.sha256" not in regular:
            raise ValueError("缺少普通文件清单")
        for m in members:
            if any(str(parent) in files for parent in PurePosixPath(m.name).parents):
                raise ValueError("文件或链接不能作为成员的父目录")
        # data 过滤器在每次写入前按已展开的链接重新检查边界。
        tar.extractall(root, members=members, filter="data")
        for name in files:
            path = root / name
            if path.is_symlink() and not path.resolve().is_relative_to(root):
                raise ValueError("符号链接指向包外")
        return check_files(root, files)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="与 .sha256 同目录的 .tar.gz 文件")
    args = parser.parse_args()
    try:
        count = verify(args.archive)
    except (ValueError, RuntimeError, OSError, EOFError, tarfile.TarError) as exc:
        print(f"备份核验失败（{type(exc).__name__}）")
        return 1
    print(f"配对及 FILES.sha256 核验通过，共 {count} 件")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
