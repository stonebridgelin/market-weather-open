"""规范行、链式主记录与半行修复（设计 §5.1、§5.3）。

- 主行规范字节 = fwd.canon 规范 JSON（含 row_hash）；row_hash = SHA-256(去掉 row_hash 字段后的规范字节)；
  prev_hash 链接上一行的 row_hash，首行 prev_hash = 64 个 0。
- 只追加文件（主行、盐、收据）末行不完整（无换行结尾）时的**唯一**修复规则：由已核验的暂存或已核验的令牌
  构造该行应有的规范字节；只有磁盘残尾与其前缀逐字节相同时，才截去残尾并写入完整行；否则保留现场并停止。
"""
from __future__ import annotations
import hashlib, json, os
from fwd import canon
from . import constants as K


class Incident(RuntimeError):
    """需要停止该日处理并记事故的情形（保留现场）。"""


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def row_hash_of(row: dict) -> str:
    return sha(canon.line_bytes({k: v for k, v in row.items() if k != "row_hash"}))


def seal_row(row: dict) -> tuple[dict, bytes]:
    """补上 row_hash，返回 (行, 规范字节)。"""
    r = dict(row)
    r.pop("row_hash", None)
    r["row_hash"] = row_hash_of(r)
    return r, canon.line_bytes(r)


def read_complete_lines(path: str) -> tuple[list[bytes], bytes]:
    """返回 (完整行列表, 末尾残片)。残片为空表示文件以换行结尾（或文件不存在/为空）。"""
    if not os.path.exists(path):
        return [], b""
    with open(path, "rb") as f:
        b = f.read()
    if not b:
        return [], b""
    parts = b.split(b"\n")
    return parts[:-1], parts[-1]


def append_line(path: str, line: bytes):
    """追加一行（文件须以完整行结尾）。"""
    _, tail = read_complete_lines(path)
    if tail:
        raise Incident(f"{os.path.basename(path)} 末行不完整，须先按唯一规则修复")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "ab") as f:
        f.write(line + b"\n")
        f.flush(); os.fsync(f.fileno())


def repair_tail(path: str, expected: list[bytes]) -> str:
    """半行修复。expected：可能被中断的那一行的规范字节（候选，通常只有一个）。
    返回 "clean"（无残尾）或 "repaired"；残尾不是唯一候选的前缀 → Incident（不改文件）。"""
    lines, tail = read_complete_lines(path)
    if not tail:
        return "clean"
    match = [e for e in dict.fromkeys(expected) if e.startswith(tail)]
    if len(match) != 1:
        why = "无法构造预期字节" if not expected else ("残尾与预期字节不符" if not match else "残尾匹配多个候选")
        raise Incident(f"{os.path.basename(path)} 末行不完整且{why}：保留现场")
    size = os.path.getsize(path)
    with open(path, "r+b") as f:
        f.truncate(size - len(tail))
        f.seek(0, os.SEEK_END)
        f.write(match[0] + b"\n")
        f.flush(); os.fsync(f.fileno())
    return "repaired"


def verify_chain(lines: list[bytes]) -> dict:
    """逐行核对：可解析、规范编码、schema、row_hash、prev 链接、日期严格递增。
    返回 dict(rows, hashes, first_break, reason)；first_break 起（含）全部"链不可信"。"""
    rows, hashes, prev, last = [], [], K.GENESIS, None
    for i, l in enumerate(lines):
        try:
            o = json.loads(l)
        except Exception:
            return dict(rows=rows, hashes=hashes, first_break=i, reason="无法解析")
        if not canon.is_canonical_line(l):
            return dict(rows=rows, hashes=hashes, first_break=i, reason="非规范编码")
        if o.get("schema") != K.SCHEMA:
            return dict(rows=rows, hashes=hashes, first_break=i, reason="schema 不符")
        if o.get("row_hash") != row_hash_of(o):
            return dict(rows=rows, hashes=hashes, first_break=i, reason="row_hash 与主行不符")
        if o.get("prev_hash") != prev:
            return dict(rows=rows, hashes=hashes, first_break=i, reason="prev_hash 不匹配")
        if last is not None and not o["date"] > last:
            return dict(rows=rows, hashes=hashes, first_break=i, reason="日期非严格递增")
        rows.append(o); hashes.append(o["row_hash"]); prev = o["row_hash"]; last = o["date"]
    return dict(rows=rows, hashes=hashes, first_break=None, reason=None)
