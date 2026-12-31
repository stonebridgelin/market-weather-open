"""个股特征（设计 v1.4 第 3.1 节）。只用当日收盘及以前的数据。

- trend_frame：wx/features.py::unit_frame 中趋势量相关各行的逐字复制（wx 版本内部调用 wx.data.load_etf，
  会读 wx STORE，不能以显式路径调用）；输入改为已构造的总回报表。逐位一致由测试核对。
- temperature：各分量仅比较窗口内有限值；四项分位均可用才出温度。四项窗口全有限时与 wx 逐位相同。
- beta：唯一公式（第 3.1 节）；函数层不舍入。
"""
import math

import numpy as np
import pandas as pd

from . import config as C

EPS = 1e-6
COMPS = ["dma50", "dma200", "ret22", "dd252"]


def trend_frame(d: pd.DataFrame) -> pd.DataFrame:
    """复制自 wx/features.py::unit_frame（只保留趋势量所需的行，公式不变）。d 为 load_tr 的输出。"""
    r = np.log1p(d["ret_tr"]); p = d["tr_index"]
    f = pd.DataFrame(index=d.index)
    f["r"] = r; f["px"] = d["adj_close"]; f["tr"] = p
    sq = r ** 2
    for n in (66,):
        f[f"rv{n}_raw"] = np.sqrt(sq.rolling(n, min_periods=int(n * 0.8)).mean())
    s66 = f["rv66_raw"]
    f["ret22"] = r.rolling(22).sum() / (s66 * np.sqrt(22))
    lp = np.log(p)
    for n in (50, 200):
        ma = p.rolling(n, min_periods=n).mean()
        f[f"dma{n}"] = (lp - np.log(ma)) / (s66 * np.sqrt(n))
        f[f"above_ma{n}"] = (p > ma).astype(float).where(ma.notna())
        f[f"pct_ma{n}"] = (p / ma - 1)
    f["dd252"] = (lp - np.log(p.rolling(252, min_periods=200).max())) / (s66 * np.sqrt(22))
    f["dd252_pct"] = p / p.rolling(252, min_periods=200).max() - 1
    f["ret22_pct"] = np.exp(r.rolling(22).sum()) - 1
    return f


def temperature(f: pd.DataFrame, window: int = C.TEMP_WINDOW):
    """四项趋势量 window 日滚动分位均值映射到 −4…4（min_periods = 252）；任一分位不可用 → NaN。"""
    def percentile(w):
        if not np.isfinite(w[-1]):
            return np.nan
        v = w[np.isfinite(w)]
        if len(v) < C.TEMP_MIN_PERIODS:
            return np.nan
        return (v[:-1] < v[-1]).mean() + 0.5 * (v[:-1] == v[-1]).mean()

    pct = f[COMPS].rolling(window, min_periods=C.TEMP_MIN_PERIODS).apply(percentile, raw=True)
    t = pct.mean(axis=1, skipna=False)
    score = np.clip(np.floor(t * 9) - 4, -4, 4)
    return t, score


def temp_window_counts(f: pd.DataFrame, window: int = C.TEMP_WINDOW) -> pd.Series:
    """每行最近 window 个位置中，四项各自有限值计数的最小值。"""
    return np.isfinite(f[COMPS]).rolling(window, min_periods=1).sum().min(axis=1).astype(int)


def value_at(series: pd.Series, pos: int = -1):
    """取位置 pos 的值；NaN / 无穷 / 越界 → None（不回退到更早日期）。"""
    try:
        v = series.iloc[pos]
    except IndexError:
        return None
    if v is None:
        return None
    v = float(v)
    return v if math.isfinite(v) else None


def temp_change_5d(score: pd.Series):
    """末行温度 − 第 5 个更早交易日（位置 −6）的温度；任一缺失 → None。"""
    if len(score) < 6:
        return None
    a, b = value_at(score, -1), value_at(score, -6)
    if a is None or b is None:
        return None
    return int(a - b)


def _one_day_log_ret(ret_tr: pd.Series, cal: pd.DatetimeIndex, w: pd.DatetimeIndex) -> pd.Series:
    """窗口 w 上的单日对数收益（阶段 1 Q3 裁定，2026-10-31）：只在相邻两个 SPY 交易日 (t−1, t) 该序列都有行时定义，
    即该序列自身的上一行恰为日历上的前一交易日；否则为缺失。缺 t 日 → r_t 与 r_{t+1} 都缺失，不用跨两日的收益。"""
    # 修复 2（Gemini W1 S01）：显式写出"收盘非空才参与"。序列的行 = 有收盘的日子（aggs 缺日为整行缺失），
    # 因此"上一行恰为前一交易日"即"t−1 与 t 都有收盘"。这里不能用 ret_tr.dropna()：序列首行（及分段起点）
    # ret_tr 为 NaN 但收盘存在，删掉会把其后一日（Q3 下应参与）误剔除，改变行为。
    # 某日收盘为 NaN 时，ret_tr 在该日与次日都为 NaN，由下面的 r.notna() 剔除，与 Q3 一致。
    s = ret_tr.sort_index()
    own_prev = pd.Series(s.index, index=s.index).shift(1)            # 该序列自身的上一行日期
    pos = cal.get_indexer(w)
    cal_prev = pd.Series([cal[i - 1] if i > 0 else pd.NaT for i in pos], index=w)
    adjacent = own_prev.reindex(w).eq(cal_prev)                        # t−1、t 都有行；NaT 比较为 False
    r = np.log1p(s.reindex(w))
    return r.where(adjacent & r.notna())


def beta(stock_ret_tr: pd.Series, bench_ret_tr: pd.Series, calendar, last):
    """窗口 = 交易日历（本 STORE 中 SPY 的交易日）中 ≤ last 的最近 252 日；收益按 _one_day_log_ret（Q3 规则）定义，
    取该股与基准收益都非缺失的交易日对，m < 200 → None；带截距 OLS 斜率，分母 ≤ 1e−18 → None。"""
    cal = pd.DatetimeIndex(calendar)
    w = cal[cal <= pd.Timestamp(last)][-C.BETA_WINDOW:]
    y = _one_day_log_ret(stock_ret_tr, cal, w)
    x = _one_day_log_ret(bench_ret_tr, cal, w)
    ok = x.notna() & y.notna() & np.isfinite(x) & np.isfinite(y)
    m = int(ok.sum())
    if m < C.BETA_MIN_PAIRS:
        return None
    xv, yv = x[ok].to_numpy(float), y[ok].to_numpy(float)
    xm, ym = xv - xv.mean(), yv - yv.mean()
    den = float((xm * xm).sum())
    if not den > C.BETA_DENOM_MIN:
        return None
    b = float((xm * ym).sum() / den)
    return b if math.isfinite(b) else None


def lag_days(last, spy_dates, d_ref: str):
    """last 之后、d_ref（含）之前的 SPY 交易日数；last 为 None → None。"""
    if last is None:
        return None
    return sum(1 for d in spy_dates if last < d <= d_ref)


def is_stale(last, spy_dates, d_ref: str) -> bool:
    lag = lag_days(last, spy_dates, d_ref)
    return lag is None or lag >= C.STALE_LAG
