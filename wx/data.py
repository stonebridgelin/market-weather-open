"""Read-only loaders for the weather store. Polygon aggs are UNADJUSTED; we build
split-adjusted and total-return series. Identical logic to research run wx2_20261024_01."""
import os
import numpy as np, pandas as pd
from . import config as C

def _store(kind, t):
    p = C.STORE / kind / f"{t}.csv"
    return p if p.exists() else C.SEED_MERGED / kind / f"{t}.csv"

CA_FILE = os.environ.get("WX_CA", str(C.ROOT / "wx" / "corporate_actions.csv"))
_CA = None
def corporate_actions():
    global _CA
    if _CA is None:
        _CA = pd.read_csv(CA_FILE, parse_dates=["date"]) if os.path.exists(CA_FILE) else pd.DataFrame(columns=["ticker", "date", "action", "param"])
    return _CA

def _raw(t):
    df = pd.read_csv(_store("aggs", t), parse_dates=["date"]).set_index("date").sort_index()
    return df[~df.index.duplicated(keep="last")]

def load_etf(t: str, keep_all_segments: bool = False) -> pd.DataFrame:
    """Total-return series from UNADJUSTED bars + corporate actions.
    ret_tr(t) = ratio_t * (C_t + D_t) / C_{t-1} - 1, ratio_t = new shares per old share effective on t,
    D_t = cash dividend (or in-kind distribution value) per post-action share. Overrides in ca/corporate_actions.csv."""
    df = _raw(t)
    ca = corporate_actions(); ca = ca[ca.ticker == t]
    seg = pd.Series(0, index=df.index)
    for _, r in ca[ca.action == "identity_start"].sort_values("date").iterrows():
        if keep_all_segments: seg[seg.index >= r.date] += 1     # different security before/after: separate segments
        else: df = df[df.index >= r.date]; seg = seg[seg.index >= r.date]
    c = df["close"].astype(float)
    ratio = pd.Series(1.0, index=df.index)
    skip_split = set(ca[ca.action.isin(["ignore_split", "spinoff_inkind", "value_preserving"])].date)
    sp = _store("splits", t)
    if os.path.exists(sp) and os.path.getsize(sp) > 0:
        s = pd.read_csv(sp, parse_dates=["execution_date"])
        for _, r in s.iterrows():
            nxt = ratio.index[ratio.index >= r["execution_date"]]
            if len(nxt) and nxt[0] not in skip_split and r["execution_date"] not in skip_split:
                ratio.loc[nxt[0]] *= r["split_to"] / r["split_from"]
    div = pd.Series(0.0, index=df.index)
    drop_div = set(ca[ca.action.isin(["spinoff_inkind", "value_preserving"])].date)
    dp = _store("dividends", t)
    if os.path.exists(dp) and os.path.getsize(dp) > 0:
        dv = pd.read_csv(dp, parse_dates=["ex_dividend_date"])
        dv = dv[dv["dividend_type"].isin(["CD", "SC", "LT", "ST"]) | dv["dividend_type"].isna()]
        for _, r in dv.iterrows():
            nxt = div.index[div.index >= r["ex_dividend_date"]]
            if len(nxt) and nxt[0] not in drop_div:
                div.loc[nxt[0]] += float(r["cash_amount"])
    for _, r in ca[ca.action == "spinoff_inkind"].iterrows():
        other, sh = r.param.split(":")
        oc = _raw(other)["close"].astype(float)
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

def load_ext(name: str) -> pd.Series:
    """Standard store file ext/{name}.csv with columns date,value; falls back to TradingView seed."""
    p = C.STORE / "ext" / f"{name}.csv"
    if p.exists():
        s = pd.read_csv(p, parse_dates=["date"]).set_index("date")["value"].astype(float)
    else:
        tvf = C.SEED_TV / f"{C.EXT[name][2]}, 1D.csv"
        df = pd.read_csv(tvf); df["time"] = pd.to_datetime(df["time"])
        s = df.set_index("time")["close"].astype(float)
    s = s.sort_index()
    return s[~s.index.duplicated(keep="last")].dropna()
