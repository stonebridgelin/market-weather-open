"""T05 测试共用：合成 STORE（三文件一组，格式同 stocks.update 写出的文件）与 wx 参照加载。

不联网、不读真实数据。合成行情为固定种子的对数随机游走，同一代码同一起点的前缀不随终点变化。
"""
import datetime as dt
import zlib
from pathlib import Path

import numpy as np
import pandas as pd

AGGS_HEADER = "date,open,high,low,close,volume,vwap,transactions"
SPLITS_HEADER = "execution_date,split_from,split_to"
DIVS_HEADER = "ex_dividend_date,cash_amount,currency,dividend_type,source"


def bdays(start: str, end: str, holidays=()) -> list:
    """start..end（含）的周一至周五，去掉 holidays。"""
    d, e = dt.date.fromisoformat(start), dt.date.fromisoformat(end)
    hol = set(holidays)
    out = []
    while d <= e:
        if d.weekday() < 5 and d.isoformat() not in hol:
            out.append(d.isoformat())
        d += dt.timedelta(days=1)
    return out


def walk(t: str, n: int, mu=0.0004, sigma=0.012, p0=50.0, beta_to=None, beta=1.0, noise=0.006):
    """固定种子随机游走收盘价。beta_to 给定（另一条收盘价数组）时，日对数收益 = beta·基准 + 噪声。"""
    rng = np.random.default_rng(zlib.crc32(t.encode("utf-8")))
    if beta_to is None:
        r = rng.normal(mu, sigma, n)
    else:
        rb = np.diff(np.log(beta_to), prepend=np.log(beta_to[0]))[:n]
        r = beta * rb + rng.normal(0.0, noise, n)
    r[0] = 0.0
    return p0 * np.exp(np.cumsum(r))


def write_group(store: Path, t: str, dates, closes, splits=(), divs=()):
    """写一组三文件。closes 为未复权收盘；splits = [(date, split_from, split_to)]；divs = [(date, cash)]。"""
    store = Path(store)
    for k in ("aggs", "splits", "dividends"):
        (store / k).mkdir(parents=True, exist_ok=True)
    lines = [AGGS_HEADER]
    for d, c in zip(dates, closes):
        c = float(c)
        lines.append(f"{d},{c * 0.995!r},{c * 1.01!r},{c * 0.99!r},{c!r},{1000000.0!r},,")
    (store / "aggs" / f"{t}.csv").write_text("\n".join(lines) + "\n", encoding="utf-8")
    sp = [SPLITS_HEADER] + [f"{d},{a},{b}" for d, a, b in splits]
    (store / "splits" / f"{t}.csv").write_text("\n".join(sp) + "\n", encoding="utf-8")
    dv = [DIVS_HEADER] + [f"{d},{a!r},USD,CD,yahoo" for d, a in divs]
    (store / "dividends" / f"{t}.csv").write_text("\n".join(dv) + "\n", encoding="utf-8")


def wx_reference(monkeypatch, store: Path):
    """把 wx.data 指向合成 STORE、公司行动表置空，返回 (wx.data, wx.features) 作为参照实现。"""
    import wx.config as WC
    import wx.data as WD
    import wx.features as WF
    monkeypatch.setattr(WC, "STORE", Path(store))
    monkeypatch.setattr(WC, "SEED_MERGED", Path(store) / "_no_seed")
    monkeypatch.setattr(WD, "_CA", pd.DataFrame({"ticker": pd.Series(dtype=str), "date": pd.Series(dtype="datetime64[ns]"),
                                                 "action": pd.Series(dtype=str), "param": pd.Series(dtype=str)}))
    return WD, WF


def ols_slope(x, y):
    x = np.asarray(x, float)
    y = np.asarray(y, float)
    xm, ym = x - x.mean(), y - y.mean()
    return float((xm * ym).sum() / (xm * xm).sum())
