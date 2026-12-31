"""规范 JSON 编码（设计 4.2）：按键名排序、UTF-8、无多余空白；空值 null，布尔 true/false，
数值为最短往返十进制（Python repr），时间为带偏移的 ISO 8601 字符串（由调用方先转成字符串）。
每个载荷一行（LF 结尾）；哈希 = SHA-256(该行字节，不含结尾 LF)。"""
from __future__ import annotations
import hashlib, json, math


def clean(o):
    """把 numpy / pandas 标量与 NaN 转成 JSON 原生值；NaN → None。浮点整数值保留为浮点（数值类字段），
    0/1 灯值由调用方先转成 int。"""
    try:
        import numpy as np
        if isinstance(o, np.bool_):
            return bool(o)
        if isinstance(o, np.integer):
            return int(o)
        if isinstance(o, np.floating):
            o = float(o)
    except ImportError:  # pragma: no cover
        pass
    if isinstance(o, float):
        return None if (math.isnan(o) or math.isinf(o)) else o
    if isinstance(o, dict):
        return {str(k): clean(v) for k, v in o.items()}
    if isinstance(o, (list, tuple)):
        return [clean(v) for v in o]
    return o


def dumps(o) -> str:
    return json.dumps(clean(o), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)


def line_bytes(o) -> bytes:
    """规范字节（不含结尾 LF）。"""
    return dumps(o).encode("utf-8")


def hash_obj(o) -> str:
    return hashlib.sha256(line_bytes(o)).hexdigest()


def is_canonical_line(b: bytes) -> bool:
    """一行字节是否正是其解析结果的规范编码（防止空白、键序等变体）。"""
    try:
        return line_bytes(json.loads(b.decode("utf-8"))) == b
    except Exception:
        return False


def flag(x):
    """灯值：NaN → None，否则 0/1 整数。"""
    if x is None:
        return None
    x = float(x)
    if math.isnan(x):
        return None
    return int(x)


def num(x):
    if x is None:
        return None
    x = float(x)
    return None if math.isnan(x) else x
