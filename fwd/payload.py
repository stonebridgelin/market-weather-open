"""预测载荷与链（设计 4.2）。文件 data/forward/rwarn_forward_payloads.jsonl：每行一个规范 JSON 载荷，
LF 结尾，只追加；payload_hash = SHA-256(行字节)。载荷不含任何依赖存证结果的字段。"""
from __future__ import annotations
import json, os
from . import canon

SCHEMA = "rfwd-payload-1"
FILE = "rwarn_forward_payloads.jsonl"


class ChainError(RuntimeError):
    pass


def path(data_dir: str) -> str:
    return os.path.join(data_dir, FILE)


def read_lines(data_dir: str) -> list[bytes]:
    p = path(data_dir)
    if not os.path.exists(p):
        return []
    with open(p, "rb") as f:
        b = f.read()
    if b and not b.endswith(b"\n"):
        raise ChainError("载荷文件末行没有 LF 结尾（可能被截断）")
    return [l for l in b.split(b"\n")[:-1]] if b else []


def load(data_dir: str) -> list[dict]:
    return [json.loads(l) for l in read_lines(data_dir)]


def tail(data_dir: str, genesis: str) -> tuple[str, str | None, int]:
    """(链尾哈希, 最后日期, 行数)。空文件时链尾 = 起始值。"""
    ls = read_lines(data_dir)
    if not ls:
        return genesis, None, 0
    return _h(ls[-1]), json.loads(ls[-1])["date"], len(ls)


def _h(b: bytes) -> str:
    import hashlib
    return hashlib.sha256(b).hexdigest()


def append(data_dir: str, payload: dict, genesis: str) -> tuple[str, int]:
    """追加一个载荷。要求日期严格递增、prev_payload_hash 等于当前链尾。返回 (payload_hash, 行数)。"""
    prev, last_date, n = tail(data_dir, genesis)
    if payload["prev_payload_hash"] != prev:
        raise ChainError("prev_payload_hash 与链尾不符")
    if last_date is not None and not payload["date"] > last_date:
        raise ChainError(f"日期 {payload['date']} 不晚于链上最后日期 {last_date}")
    b = canon.line_bytes(payload)
    with open(path(data_dir), "ab") as f:
        f.write(b + b"\n")
        f.flush(); os.fsync(f.fileno())
    return _h(b), n + 1


def verify(lines: list[bytes], genesis: str) -> dict:
    """逐行核对：规范编码、prev 链接、日期严格递增。返回 dict(hashes, first_break, reasons)。
    first_break = 第一个出问题的行号（0 起），其及之后所有行"链不可信"（设计 4.3 失败传播）。"""
    hashes, prev, last = [], genesis, None
    for i, l in enumerate(lines):
        h = _h(l)
        try:
            o = json.loads(l)
        except Exception:
            return dict(hashes=hashes, first_break=i, reason="无法解析")
        if not canon.is_canonical_line(l):
            return dict(hashes=hashes, first_break=i, reason="非规范编码")
        if o.get("prev_payload_hash") != prev:
            return dict(hashes=hashes, first_break=i, reason="prev_payload_hash 不匹配")
        if last is not None and not o["date"] > last:
            return dict(hashes=hashes, first_break=i, reason="日期非严格递增")
        hashes.append(h); prev = h; last = o["date"]
    return dict(hashes=hashes, first_break=None, reason=None)
