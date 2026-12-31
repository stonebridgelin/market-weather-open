"""R-warn 正式实现（设计 docs/design/R-warn_设计_v3.1.md，签发记录 reviews/R-warn/签发.md）。

纯函数，不读文件。主日历 = SPX 交易日（pd.DatetimeIndex，升序）。
缺失一律用 NaN（浮点 0/1/NaN），不把缺失当"不亮"。
"""
from __future__ import annotations
import math
import numpy as np
import pandas as pd

# ---------------------------------------------------------------- 3.1 映射
def map_external(obs: pd.Series, master: pd.DatetimeIndex, lag: int, max_age: int) -> pd.Series:
    """第 t 日可用值 = 观测日 <= 截止日的最近观测；截止日 = master[i - lag]。
    龄 = 主日历上严格晚于观测日、且不晚于截止日的交易日个数；龄 > max_age 为缺失。"""
    obs = obs.dropna().sort_index()
    obs = obs[~obs.index.duplicated(keep="last")]
    od = obs.index.values
    mv = master.values
    out = np.full(len(master), np.nan)
    for i in range(len(master)):
        ci = i - lag
        if ci < 0:
            continue
        cut = mv[ci]
        k = np.searchsorted(od, cut, side="right") - 1      # 最近一条 obs_date <= cut
        if k < 0:
            continue
        o = od[k]
        pos = np.searchsorted(mv, o, side="right") - 1        # 最后一个 <= o 的主日历日
        age = ci - pos
        if age <= max_age:
            out[i] = obs.values[k]
    return pd.Series(out, index=master)


def _flag(cond: pd.Series, *inputs: pd.Series) -> pd.Series:
    ok = pd.concat(inputs, axis=1).notna().all(axis=1)
    return cond.astype(float).where(ok)

# ---------------------------------------------------------------- 3.2 五盏灯
def lights(C: pd.Series, vix: pd.Series, oas: pd.Series, mmth: pd.Series, P: dict,
           C_l1: pd.Series | None = None, C_l5: pd.Series | None = None) -> pd.DataFrame:
    """C: SPX 收盘（L3 用）。C_l1/C_l5 用于 NDX 辅助检验（默认等于 C）。vix/oas/mmth 已按 3.1 映射。"""
    C_l1 = C if C_l1 is None else C_l1
    C_l5 = C if C_l5 is None else C_l5
    sma = C_l1.rolling(P["L1_sma"], min_periods=P["L1_sma"]).mean()
    L1 = _flag(C_l1 < sma, C_l1, sma)
    q = vix.rolling(P["L2_window"], min_periods=P["L2_window"]).quantile(P["L2_q"], interpolation="linear")
    L2 = _flag(vix > q, vix, q)
    r = np.log(C / C.shift(1))
    rv_s = r.rolling(P["L3_short"], min_periods=P["L3_short"]).std(ddof=1)
    rv_l = r.rolling(P["L3_long"], min_periods=P["L3_long"]).std(ddof=1)
    L3 = _flag(rv_s > P["L3_mult"] * rv_l, rv_s, rv_l)
    d = oas - oas.shift(P["L4_lookback"])
    L4 = _flag(d.round(9) >= P["L4_thresh"], d)          # 含等号；round(9) 消除两位小数相减的浮点误差
    H = C_l5.rolling(P["H_window"], min_periods=P["H_window"]).max()
    L5 = _flag((C_l5 >= P["L5_near"] * H) & (mmth < P["L5_mmth"]), C_l5, H, mmth)
    return pd.DataFrame(dict(L1=L1, L2=L2, L3=L3, L4=L4, L5=L5))

# ---------------------------------------------------------------- 3.3 组合
def combine(Ls: pd.DataFrame, P: dict) -> pd.DataFrame:
    A = Ls.notna().sum(axis=1)
    n = Ls.fillna(0).sum(axis=1)
    ok = A >= P["min_available"]
    W = (n >= P["W_k"]).astype(float).where(ok)
    W3 = (n >= P["W3_k"]).astype(float).where(ok)
    return pd.DataFrame(dict(A=A, n=n.where(ok), W=W, W3=W3))

# ---------------------------------------------------------------- 3.5 标签与事件
def labels(C: pd.Series, h: int, drop: float) -> pd.Series:
    v = C.values
    out = np.full(len(v), np.nan)
    for i in range(len(v) - h):
        out[i] = float(v[i + 1:i + 1 + h].min() <= (1 - drop) * v[i])
    return pd.Series(out, index=C.index)


def episodes(C: pd.Series, P: dict) -> pd.DataFrame:
    """3.5 按高点合并的大跌事件。返回 peak/first_trigger/triggers/trough/maxdd/unfinished（均为位置与日期）。"""
    w = P["H_window"]
    v = C.values
    n = len(v)
    events = []          # dict(peak_i, first_trig_i, trig_list)
    state = False
    for i in range(n):
        if i < w - 1:
            continue
        win = v[i - w + 1:i + 1]
        H = win.max()
        dd = 1 - v[i] / H
        if not state:
            if dd >= P["ep_on"]:
                state = True
                peak_i = i - w + 1 + int(np.argmax(win))       # argmax 取最早
                merged = False
                if events:
                    prev = events[-1]
                    seg = v[prev["peak_i"]:i]                    # 高点到本次触发前一交易日
                    lprev_i = prev["peak_i"] + int(np.argmin(seg))
                    if peak_i == prev["peak_i"] or peak_i <= lprev_i:
                        prev["trig"].append(i)
                        merged = True
                if not merged:
                    events.append(dict(peak_i=peak_i, first_i=i, trig=[i]))
        else:
            if dd < P["ep_off"]:
                state = False
    rows = []
    for k, e in enumerate(events):
        end = events[k + 1]["peak_i"] - 1 if k + 1 < len(events) else n - 1
        seg = v[e["peak_i"]:end + 1]
        low_i = e["peak_i"] + int(np.argmin(seg))
        rows.append(dict(peak=C.index[e["peak_i"]], first_trigger=C.index[e["first_i"]],
                         n_triggers=len(e["trig"]), trough=C.index[low_i],
                         peak_close=v[e["peak_i"]], trough_close=v[low_i],
                         maxdd=1 - v[low_i] / v[e["peak_i"]],
                         contains_first_trigger=bool(e["peak_i"] <= e["first_i"] <= end),
                         peak_i=e["peak_i"], first_i=e["first_i"], trough_i=low_i, end_i=end))
    df = pd.DataFrame(rows)
    if len(df):
        df["unfinished"] = False
        if state:
            df.loc[df.index[-1], "unfinished"] = True
    return df

# ---------------------------------------------------------------- 3.6 新亮与聚类
def new_alarms(X: pd.Series) -> pd.Series:
    """全日历新亮：X_t = 1 且之前最近一个非缺失值为 0（缺失段透明）。返回 bool Series。"""
    prev = X.ffill().shift(1)
    return (X == 1) & (prev == 0)


def clusters(pos: list[int], gap: int) -> list[int]:
    """按顺序：与上一个聚类首亮的距离 < gap 则并入，否则开新聚类。返回聚类首亮的位置。"""
    firsts = []
    for p in pos:
        if not firsts or p - firsts[-1] >= gap:
            firsts.append(p)
    return firsts


def clopper_pearson(k: int, n: int, a: float = 0.05):
    if n == 0:
        return (None, None)
    def cdf(x, p):  # P(X <= x)
        return sum(math.comb(n, j) * p ** j * (1 - p) ** (n - j) for j in range(0, x + 1))
    def solve(f):
        lo, hi = 0.0, 1.0
        for _ in range(200):
            m = (lo + hi) / 2
            if f(m):
                lo = m
            else:
                hi = m
        return (lo + hi) / 2
    lower = 0.0 if k == 0 else solve(lambda p: 1 - cdf(k - 1, p) < a / 2)
    upper = 1.0 if k == n else solve(lambda p: cdf(k, p) > a / 2)
    return (lower, upper)

# ---------------------------------------------------------------- 3.6 指标
def system_metrics(X: pd.Series, E: pd.Series, S: pd.Index, C: pd.Series, eps: pd.DataFrame,
                   T0, T_O, P: dict) -> dict:
    master = C.index
    pos_of = pd.Series(np.arange(len(master)), index=master)
    N = new_alarms(X)
    inS = pd.Series(False, index=master); inS[S] = True
    scored = master[(N & inS).values]
    sp = [int(pos_of[d]) for d in scored]
    first_pos = clusters(sp, P["cluster_gap"])
    firsts = master[first_pos]
    e_first = E.reindex(firsts)
    k1n = len(firsts); k1k = int((e_first == 1).sum())
    out = dict(n_S=len(S), K0=float(E.reindex(S).mean()) if len(S) else None)
    out["n_scored_new"] = len(scored)
    out["n_cluster_firsts"] = k1n
    out["K1"] = (k1k / k1n) if k1n else "无观察"
    out["K1_CI_indep_binom"] = clopper_pearson(k1k, k1n)
    e_all = E.reindex(scored)
    out["K1_all_scored_new_unclustered"] = float((e_all == 1).mean()) if len(scored) else "无观察"
    # K2/K3
    rows = []
    sel = eps[(eps.first_trigger >= T0) & (eps.first_trigger <= T_O)] if len(eps) else eps
    Npos = np.flatnonzero(N.values)
    for _, ev in sel.iterrows():
        lo = max(0, ev.peak_i - P["k2_pre"]); hi = ev.trough_i
        inwin = [p for p in Npos if lo <= p <= hi]
        r = dict(peak=ev.peak.date(), first_trigger=ev.first_trigger.date(), trough=ev.trough.date(),
                 maxdd=ev.maxdd, unfinished=bool(ev.unfinished), caught=bool(inwin))
        if inwin:
            f = inwin[0]
            r["first_alarm"] = master[f].date()
            r["stage"] = "高点前" if f < ev.peak_i else ("高点至触发" if f < ev.first_i else "触发至低点")
            cp, cl, cf = ev.peak_close, ev.trough_close, C.iloc[f]
            r["done_share"] = float(min(1, max(0, (cp - cf) / (cp - cl))))
        rows.append(r)
    out["episodes"] = rows
    out["n_episodes"] = len(rows)
    out["K2"] = (sum(r["caught"] for r in rows) / len(rows)) if rows else "无观察"
    ds = [r["done_share"] for r in rows if r["caught"] and not r["unfinished"]]
    dsu = [r["done_share"] for r in rows if r["caught"] and r["unfinished"]]
    out["K3_median"] = float(np.median(ds)) if ds else "无观察"
    out["K3_mean"] = float(np.mean(ds)) if ds else "无观察"
    out["K3_unfinished"] = dsu
    xs = X.reindex(S)
    out["K4"] = float((xs == 1).mean()) if len(S) else "无观察"
    fa = [d for d in firsts if E[d] == 0]
    out["K5"] = (len(fa) / (len(S) / 252)) if len(S) else "无观察"
    yrs = pd.Series([d.year for d in fa]).value_counts().sort_index()
    out["K5_by_year"] = {int(k): int(v) for k, v in yrs.items()}
    out["K5_all_scored_new_by_year"] = {int(k): int(v) for k, v in pd.Series([d.year for d in scored]).value_counts().sort_index().items()}
    nxt = (C.shift(-1) / C - 1).reindex(S)
    lr = np.log(C.shift(-1) / C).reindex(S)
    k6 = {}
    for st in (1, 0):
        m = (xs == st) & nxt.notna()
        k6[f"state{st}"] = dict(days=int(m.sum()), mean_next_ret=float(nxt[m].mean()) if m.any() else None,
                                sum_log_ret=float(lr[m].sum()))
    out["K6"] = k6
    return out


def k7_phase(W: pd.Series, E: pd.Series, S: pd.Index, gap: int, real_k1=None) -> dict:
    w = W.reindex(S).values.astype(float)
    e = E.reindex(S).values.astype(float)
    m = len(w)
    def k1(seq):
        prev = np.roll(seq, 1)
        new = np.flatnonzero((seq == 1) & (prev == 0))
        f = clusters(list(new), gap)
        if not f:
            return None
        return float(np.mean(e[f] == 1))
    if m < 2:
        return dict(status="无观察/不适用")
    # 实际值：同样按压缩序列与环形前状态计算，便于与平移同口径比较
    actual = k1(w)
    vals = [k1(np.roll(w, s)) for s in range(1, m)]
    vals = [v for v in vals if v is not None]
    if actual is None or not vals:
        return dict(status="无观察/不适用")
    v = np.array(vals)
    def pct(a):
        lt = float(np.mean(v < a)); le = float(np.mean(v <= a)); eq = float(np.mean(v == a))
        return dict(strict=lt, le=le, midrank=lt + eq / 2)
    out = dict(status="ok", n_shifts=len(vals), actual_compressed=actual, pct_of_compressed=pct(actual))
    if isinstance(real_k1, float):
        out["real_K1"] = real_k1; out["pct_of_real_K1"] = pct(real_k1)
    return out
