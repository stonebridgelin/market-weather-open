"""总回报序列与 STORE 读取（设计 v1.4 第 3.1 节）。读源只有调用方给出的 STORE 目录与受控公司行动文件。

load_tr 是 wx/data.py::load_etf 的逐字复制：wx 版本通过模块级 C.STORE、种子目录回退与 WX_CA 读源，
不能以显式路径参数调用，因此复制到这里，只把三处读源改成显式参数（_store / _raw / 公司行动表），
公式部分一字不改；逐位一致由 tests/test_stocks_features.py 核对。
"""
import csv
import datetime as dt
import io
import math
import os
from pathlib import Path

import numpy as np
import pandas as pd

from . import config as C


class CorporateActionsError(ValueError):
    """受控公司行动文件不合规或含尚未定义语义的行。"""


def _empty_wx_ca() -> pd.DataFrame:
    return pd.DataFrame({"ticker": pd.Series(dtype=str), "date": pd.Series(dtype="datetime64[ns]"),
                         "action": pd.Series(dtype=str), "param": pd.Series(dtype=str)})


def read_corporate_actions(data: bytes) -> pd.DataFrame:
    """表头必须恰为 ticker,date,type,ratio,note。阶段 1 只接受空表：非空行的 type / ratio 语义尚未经设计确认
    （问题清单 Q1），出现即拒绝，不猜测。返回 load_tr 内部使用的空表（wx 公司行动表同形）。"""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        raise CorporateActionsError("公司行动文件不是 UTF-8") from None
    rows = list(csv.reader(io.StringIO(text, newline="")))
    if not rows or ",".join(rows[0]) != C.CA_HEADER:
        raise CorporateActionsError(f"公司行动文件表头不是 {C.CA_HEADER}")
    if any(r for r in rows[1:]):
        raise CorporateActionsError("公司行动文件含数据行：阶段 1 只支持空表（语义待设计确认）")
    return _empty_wx_ca()


# ---------------------------------------------------------------- 复制自 wx/data.py（读源改为显式参数）
def _store(store, kind, t):
    return Path(store) / kind / f"{t}.csv"


def _raw(store, t):
    df = pd.read_csv(_store(store, "aggs", t), parse_dates=["date"]).set_index("date").sort_index()
    return df[~df.index.duplicated(keep="last")]


def load_tr(store, t: str, ca: pd.DataFrame = None, keep_all_segments: bool = False) -> pd.DataFrame:
    """Total-return series from UNADJUSTED bars + corporate actions.
    ret_tr(t) = ratio_t * (C_t + D_t) / C_{t-1} - 1, ratio_t = new shares per old share effective on t,
    D_t = cash dividend (or in-kind distribution value) per post-action share. Overrides in ca/corporate_actions.csv."""
    df = _raw(store, t)
    ca = _empty_wx_ca() if ca is None else ca
    ca = ca[ca.ticker == t]
    seg = pd.Series(0, index=df.index)
    for _, r in ca[ca.action == "identity_start"].sort_values("date").iterrows():
        if keep_all_segments: seg[seg.index >= r.date] += 1     # different security before/after: separate segments
        else: df = df[df.index >= r.date]; seg = seg[seg.index >= r.date]
    c = df["close"].astype(float)
    ratio = pd.Series(1.0, index=df.index)
    skip_split = set(ca[ca.action.isin(["ignore_split", "spinoff_inkind", "value_preserving"])].date)
    sp = _store(store, "splits", t)
    if os.path.exists(sp) and os.path.getsize(sp) > 0:
        s = pd.read_csv(sp, parse_dates=["execution_date"])
        for _, r in s.iterrows():
            nxt = ratio.index[ratio.index >= r["execution_date"]]
            if len(nxt) and nxt[0] not in skip_split and r["execution_date"] not in skip_split:
                ratio.loc[nxt[0]] *= r["split_to"] / r["split_from"]
    div = pd.Series(0.0, index=df.index)
    drop_div = set(ca[ca.action.isin(["spinoff_inkind", "value_preserving"])].date)
    dp = _store(store, "dividends", t)
    if os.path.exists(dp) and os.path.getsize(dp) > 0:
        dv = pd.read_csv(dp, parse_dates=["ex_dividend_date"])
        dv = dv[dv["dividend_type"].isin(["CD", "SC", "LT", "ST"]) | dv["dividend_type"].isna()]
        for _, r in dv.iterrows():
            nxt = div.index[div.index >= r["ex_dividend_date"]]
            if len(nxt) and nxt[0] not in drop_div:
                div.loc[nxt[0]] += float(r["cash_amount"])
    for _, r in ca[ca.action == "spinoff_inkind"].iterrows():
        other, sh = r.param.split(":")
        oc = _raw(store, other)["close"].astype(float)
        if r.date in div.index and r.date in oc.index:
            div.loc[r.date] += float(sh) * float(oc.loc[r.date])
    for _, r in ca[ca.action == "value_preserving"].iterrows():
        if r.date in c.index:
            i = c.index.get_loc(r.date)
            if i > 0: ratio.iloc[i] = c.iloc[i - 1] / c.iloc[i]
    pr = ratio * c / c.shift(1) - 1
    trr = ratio * (c + div) / c.shift(1) - 1
    brk = seg != seg.shift(1); brk.iloc[0] = False
    pr[brk] = np.nan; trr[brk] = np.nan
    out = pd.DataFrame({"close_raw": c, "split_ratio": ratio, "div": div, "ret_price": pr, "ret_tr": trr,
                        "high_raw": df["high"].astype(float), "low_raw": df["low"].astype(float), "volume": df["volume"].astype(float)})
    cum = ratio[::-1].cumprod()[::-1].shift(-1).fillna(1.0)
    out["adj_close"] = c / cum
    out["adj_high"] = out["high_raw"] / cum
    out["adj_low"] = out["low_raw"] / cum
    out["tr_index"] = (1 + out["ret_tr"].fillna(0)).cumprod()
    out["segment"] = seg
    return out


# ---------------------------------------------------------------- 组完整性（标准库；包装任务与计算共用）
def _is_date(s: str) -> bool:
    try:
        return len(s) == 10 and dt.date.fromisoformat(s).isoformat() == s
    except ValueError:
        return False


def group_status(store, t: str):
    """一组三文件是否构成"有效历史"：三文件都存在、UTF-8、表头符合约定；aggs 至少一行、日期严格递增、
    收盘为正有限数。返回 (是否有效, aggs 最新日期或 None)。"""
    store = Path(store)
    try:
        texts = {k: (store / k / f"{t}.csv").read_bytes().decode("utf-8") for k in C.KINDS}
    except (OSError, UnicodeDecodeError):
        return False, None
    for k in C.KINDS:
        lines = texts[k].splitlines()
        if not lines or lines[0] != C.HEADERS[k]:
            return False, None
    rows = list(csv.reader(io.StringIO(texts["aggs"], newline="")))[1:]
    rows = [r for r in rows if r]
    if not rows:
        return False, None
    prev = ""
    for r in rows:
        if len(r) < 5 or not _is_date(r[0]) or r[0] <= prev:
            return False, None
        try:
            c = float(r[4])
        except ValueError:
            return False, None
        if not (math.isfinite(c) and c > 0):
            return False, None
        prev = r[0]
    return True, prev


def store_last_date(store, t: str):
    ok, last = group_status(store, t)
    return last if ok else None


def spy_dates(store) -> list:
    """STORE 中 SPY 组的全部交易日（组无效 → 空表）。"""
    ok, _ = group_status(store, C.SPY)
    if not ok:
        return []
    rows = list(csv.reader(io.StringIO((Path(store) / "aggs" / f"{C.SPY}.csv").read_text(encoding="utf-8"), newline="")))
    return [r[0] for r in rows[1:] if r]
