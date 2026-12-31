"""池文件读取与状态规则（设计 v1.4 第 2 节）。只用标准库。

两条规则（ChatGPT R3 I02）：
- 是否进入更新列表按更新前基准 D_ref_prev：status = delisted 且 status_date ≤ D_ref_prev → 不更新；
- 输出是否为退市按更新后的 d_ref：status = delisted 且 status_date ≤ d_ref → 输出 delisted。
两个基准都未到生效日 → 按 active 处理。日期一律 YYYY-MM-DD 字符串比较。
"""
import csv
import datetime as dt
import io

from . import config as C


class UniverseError(ValueError):
    """池文件不合规（对应 universe_invalid）。"""


def _is_date(s: str) -> bool:
    try:
        return len(s) == 10 and dt.date.fromisoformat(s).isoformat() == s
    except ValueError:
        return False


def read_universe(data: bytes) -> list:
    """按原字节解析并校验池文件；返回行字典列表（sector_etf 的 "null" → None）。代码一律按字符串读取。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as ex:
        raise UniverseError(f"池文件不是 UTF-8：{ex}") from None
    if text.startswith("﻿"):
        raise UniverseError("池文件带 BOM")
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows or rows[0] != C.UNIVERSE_COLUMNS:
        raise UniverseError(f"池文件表头不符：{rows[0] if rows else None}")
    out, seen = [], set()
    for i, r in enumerate(rows[1:], start=2):
        if len(r) != len(C.UNIVERSE_COLUMNS):
            raise UniverseError(f"第 {i} 行列数不符")
        d = dict(zip(C.UNIVERSE_COLUMNS, r))
        t = d["ticker"]
        if not t or t != t.strip():
            raise UniverseError(f"第 {i} 行 ticker 为空或含空白")
        if t in seen:
            raise UniverseError(f"重复 ticker：{t}")
        seen.add(t)
        for k in ("name", "approval_ref"):
            if not d[k]:
                raise UniverseError(f"{t}：{k} 为空")
        if d["gics_sector"] not in C.SECTOR_ETF:
            raise UniverseError(f"{t}：未知 GICS 行业 {d['gics_sector']!r}")
        etf = None if d["sector_etf"] == C.NULL_TEXT else d["sector_etf"]
        if etf != C.SECTOR_ETF[d["gics_sector"]]:
            raise UniverseError(f"{t}：sector_etf {d['sector_etf']!r} 与行业 {d['gics_sector']} 的映射不符")
        d["sector_etf"] = etf
        if d["status"] not in C.UNIVERSE_STATUS:
            raise UniverseError(f"{t}：status {d['status']!r} 不在 {C.UNIVERSE_STATUS}")
        if not (_is_date(d["added_date"]) and _is_date(d["status_date"])):
            raise UniverseError(f"{t}：日期格式不是 YYYY-MM-DD")
        if d["status"] == "active" and d["status_date"] != d["added_date"]:
            raise UniverseError(f"{t}：active 行的 status_date 必须等于 added_date")
        out.append(d)
    if not out:
        raise UniverseError("池文件没有任何证券")
    return out


def in_update_list(row: dict, d_ref_prev: str) -> bool:
    return not (row["status"] == "delisted" and row["status_date"] <= d_ref_prev)


def delisted_effective(row: dict, d_ref: str) -> bool:
    return row["status"] == "delisted" and row["status_date"] <= d_ref


def update_list(rows, d_ref_prev: str) -> list:
    """10 个基准在前，其后为池中退市尚未生效（按 D_ref_prev）的股票，保持池文件顺序。"""
    out = list(C.BENCHMARKS)
    for r in rows:
        if in_update_list(r, d_ref_prev) and r["ticker"] not in out:
            out.append(r["ticker"])
    return out
