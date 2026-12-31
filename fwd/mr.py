"""读取 market-risk 前瞻文件（设计 4.1）：冻结时刻只读一次。

实际格式（market-risk 2026-10-26 确认，工具已冻结）：UTF-8 无 BOM；开头若干 `#` 注释行，之后是列名行；
每个交易日两行，先 A 后 B；列为
  date, version, system_level, spx_evidence, qqq_evidence, all_valid, spx_close, qqq_close, computed_at, prev_hash, row_hash
computed_at 为 UTC（带 +00:00）。全文件一条链，A、B 行交替；首行 prev_hash = 64 个 0；
  row_hash = SHA-256(UTF-8(prev_hash + "|" + 前 9 列原文以英文逗号连接))，十六进制小写。

本模块逐行重算行哈希并核对链接。链从第一处不符的行起不可信（该行及之后的行都不采用）。
另按本项目自己的定义记录"文件前缀行数"（含注释与列名行）与"末行哈希"= SHA-256(最后一个数据行的字节，不含换行)。
"""
from __future__ import annotations
import csv, hashlib, io, json, os
import pandas as pd
from .config import sha256_bytes
from .timeutil import parse_iso, at_et

COLS = ["date", "version", "system_level", "spx_evidence", "qqq_evidence", "all_valid", "spx_close", "qqq_close",
        "computed_at", "prev_hash", "row_hash"]
GENESIS = "0" * 64


def row_hash(prev: str, first9: list[str]) -> str:
    return hashlib.sha256((prev + "|" + ",".join(first9)).encode("utf-8")).hexdigest()


def parse_file(path: str) -> dict:
    """读取并核对整条链。返回 dict(file_lines, last_line_hash, rows, first_break, header_ok)。
    rows 为数据行（dict，原文字符串），每行附 idx 与 trusted（在第一处断链之前）。"""
    with open(path, "rb") as f:
        raw = f.read()
    lines = [l.rstrip(b"\r") for l in raw.split(b"\n") if l.strip()]
    body = [l for l in lines if not l.startswith(b"#")]
    out = dict(file_lines=len(lines), last_line_hash=None, rows=[], first_break=None, header_ok=False)
    if not body:
        return out
    header = next(csv.reader([body[0].decode("utf-8")]))
    out["header_ok"] = [h.strip() for h in header] == COLS
    if not out["header_ok"]:
        out["first_break"] = 0
        return out
    data = body[1:]
    if data:
        out["last_line_hash"] = sha256_bytes(data[-1])
    prev = GENESIS
    for i, l in enumerate(data):
        f = next(csv.reader([l.decode("utf-8")]))
        r = dict(zip(COLS, f)) if len(f) == len(COLS) else None
        ok = r is not None and r["prev_hash"] == prev and row_hash(prev, f[:9]) == r["row_hash"]
        if not ok and out["first_break"] is None:
            out["first_break"] = i
        if r is None:
            r = dict(date=None, version=None)
        r["idx"] = i
        r["trusted"] = out["first_break"] is None
        out["rows"].append(r)
        if r.get("row_hash"):
            prev = r["row_hash"]
    return out


def meta_check(path: str, required: dict | None) -> tuple[bool, str]:
    """market-risk 说明文件（与 CSV 同目录的 .meta.json，工具首次写入时生成）须声明签发登记的工具与规则文件哈希。
    结构按 forward_track 1.0 的实际写法（已对照其源码 append_signals/run）：
      "tool_sha256_lf": <forward_track.py 的 LF 哈希>，"rule_files_sha256_lf": {文件名: LF 哈希}。
    逐项核对对应关系（I2-I03）。"""
    if not required:
        return True, "未登记要求"
    mp = path[:-4] + ".meta.json" if path.endswith(".csv") else path + ".meta.json"
    if not os.path.exists(mp):
        return False, "缺少说明文件 .meta.json"
    try:
        with open(mp, encoding="utf-8") as f:
            meta = json.load(f)
    except Exception as e:
        return False, f"说明文件不是合法 JSON（{type(e).__name__}）"
    rules = meta.get("rule_files_sha256_lf") if isinstance(meta, dict) else None
    if not isinstance(rules, dict):
        return False, "说明文件缺少 rule_files_sha256_lf"
    miss = []
    for k, v in required.items():
        got = meta.get("tool_sha256_lf") if k == "forward_track.py" else rules.get(k)
        if not isinstance(got, str) or got.lower() != v.lower():
            miss.append(k)
    return (not miss), ("ok" if not miss else f"说明文件中与登记不符的工具或规则文件哈希：{miss}")


def tool_check(tool_path: str | None, required: dict | None) -> tuple[bool, str]:
    """market-risk 说明文件只在首次写入时生成，之后工具若被改动不会反映在说明文件里；
    因此每日另按 forward_track 的口径（CRLF 换成 LF 后的 SHA-256）直接核对工具文件。未配置路径时不判。"""
    if not tool_path or not required or "forward_track.py" not in required:
        return True, "未配置工具路径"
    if not os.path.exists(tool_path):
        return False, "找不到 market-risk 工具文件"
    with open(tool_path, "rb") as f:
        h = hashlib.sha256(f.read().replace(b"\r\n", b"\n")).hexdigest()
    return (h == required["forward_track.py"]), ("ok" if h == required["forward_track.py"] else f"工具哈希 {h} 与登记不符")


def _variant(rows: list[dict], date: str, ver: str, cutoff, status_if_none="no_row") -> dict:
    same = [r for r in rows if r.get("date") == date and r.get("version") == ver]
    v = dict(status=status_if_none, level=None, row_hash=None, computed_at=None, all_valid=None, dup_rows=0)
    if not same:
        return v
    r = same[0]                                  # 同日同变体多行：以首次写入为准
    v.update(dup_rows=len(same) - 1, row_hash=r.get("row_hash"), computed_at=r.get("computed_at"),
             all_valid=r.get("all_valid"))
    if not r["trusted"]:
        v["status"] = "bad_chain"; return v
    try:
        ca = parse_iso(r["computed_at"])
    except Exception:
        v["status"] = "bad_value"; return v
    if cutoff is not None and ca > cutoff:
        v["status"] = "late"; return v
    if r.get("all_valid") != "1":                # 当日输入不全有效：按缺失（见 README_接口 第 2 节）
        v["status"] = "invalid"; return v
    try:
        lv = float(r["system_level"])
    except Exception:
        v["status"] = "bad_value"; return v
    if lv not in (0.0, 1.0, 2.0):
        v["status"] = "bad_value"; return v
    v.update(status="ok", level=lv)
    return v


def read_mr(path: str, proto: dict, date: str, cutoff_hhmmss: str | None, tool_path: str | None = None) -> dict:
    """当日 A、B。cutoff_hhmmss 为 ET 时刻（18:00:00）；None 表示不检查（只用于暖机行）。
    返回 dict(file_lines, last_line_hash, chain_first_break, A, B, status)，A/B 各为 _variant 的结果。
    status: ok（A、B 都可用）/ partial / no_file / 其他（A 的状态）。"""
    out = dict(file_lines=None, last_line_hash=None, chain_first_break=None, status="no_file",
               A=dict(status="no_file", level=None), B=dict(status="no_file", level=None))
    if not path or not os.path.exists(path):
        return out
    pf = parse_file(path)
    out.update(file_lines=pf["file_lines"], last_line_hash=pf["last_line_hash"], chain_first_break=pf["first_break"])
    mok, mmsg = meta_check(path, (proto or {}).get("meta_required_sha256"))
    tok, tmsg = tool_check(tool_path, (proto or {}).get("meta_required_sha256"))
    if mok and not tok:
        mok, mmsg = False, tmsg
    out["meta"] = mmsg
    if not mok:
        out["status"] = "bad_meta"
        out["A"] = dict(status="bad_meta", level=None); out["B"] = dict(status="bad_meta", level=None)
        return out
    if not pf["header_ok"]:
        out["status"] = "bad_header"
        out["A"] = dict(status="bad_header", level=None); out["B"] = dict(status="bad_header", level=None)
        return out
    cut = at_et(date, cutoff_hhmmss) if cutoff_hhmmss else None
    out["A"] = _variant(pf["rows"], str(date), "A", cut)
    out["B"] = _variant(pf["rows"], str(date), "B", cut)
    sa, sb = out["A"]["status"], out["B"]["status"]
    out["status"] = "ok" if sa == sb == "ok" else ("partial" if "ok" in (sa, sb) else sa)
    return out


def warmup_levels(path: str, before, cut=None, proto: dict | None = None) -> tuple[pd.Series, pd.Series]:
    """暖机期（日期 < T0）的 A、B system_level：取链可信、all_valid = 1 的首次写入行，不检查 computed_at
    （market-risk 首次运行时一次补写的暖机行，computed_at 都是首次运行时刻）。"""
    empty = lambda: pd.Series(dtype=float, index=pd.DatetimeIndex([]))
    if not path or not os.path.exists(path):
        return empty(), empty()
    if not meta_check(path, (proto or {}).get("meta_required_sha256"))[0]:
        return empty(), empty()
    pf = parse_file(path)
    out = {"A": {}, "B": {}}
    seen = set()
    for r in pf["rows"]:
        d, ver = r.get("date"), r.get("version")
        if d is None or ver not in out or not r["trusted"] or pd.Timestamp(d) >= pd.Timestamp(before):
            continue
        if (d, ver) in seen:                     # 以首次写入为准
            continue
        if cut is not None:                      # 只用 T0 冻结时刻已经写入的暖机行（I1-I04）
            try:
                if parse_iso(r["computed_at"]) > cut:
                    continue
            except Exception:
                continue
        seen.add((d, ver))
        if r.get("all_valid") == "1":
            try:
                out[ver][pd.Timestamp(d)] = float(r["system_level"])
            except Exception:
                pass
    mk = lambda d: pd.Series(d, dtype=float, index=pd.DatetimeIndex(sorted(d))) if d else empty()
    return mk(out["A"]), mk(out["B"])
