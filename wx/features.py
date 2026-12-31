"""Causal features (t-close information only). Same definitions as research run wx2_20261024_01."""
import numpy as np, pandas as pd
from .data import load_etf, load_ext
from . import config as C
EPS = 1e-6

def unit_frame(t):
    d = load_etf(t)
    r = np.log1p(d["ret_tr"]); p = d["tr_index"]
    f = pd.DataFrame(index=d.index)
    f["r"] = r; f["px"] = d["adj_close"]; f["tr"] = p
    sq = r ** 2
    f["rv1"] = np.log(r.abs() + 1e-4)
    for n in (5, 22, 66, 252):
        f[f"rv{n}_raw"] = np.sqrt(sq.rolling(n, min_periods=int(n * 0.8)).mean())
    for n in (5, 22, 66):
        f[f"rv{n}"] = np.log(f[f"rv{n}_raw"] + EPS)
    f["vol_regime"] = np.log((f["rv22_raw"] + EPS) / (f["rv252_raw"] + EPS))
    s66 = f["rv66_raw"]
    f["ret5"] = r.rolling(5).sum() / (s66 * np.sqrt(5))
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
    f["semi22"] = np.log((np.sqrt((np.minimum(r, 0) ** 2).rolling(22).mean()) + EPS) / (f["rv22_raw"] + EPS))
    return f

def vix_features(index, spy_rv22):
    m = pd.DataFrame({k: load_ext(k) for k in ["VIX", "VIX3M"]})
    m = m.reindex(m.index.union(index)).ffill(limit=3).reindex(index)
    o = pd.DataFrame(index=index)
    o["vix"] = m["VIX"]; o["vix3m"] = m["VIX3M"]
    o["vix_lvl"] = np.log(m["VIX"])
    o["vix_ts"] = np.log(m["VIX"] / m["VIX3M"])
    o["vix_d5"] = np.log(m["VIX"]).diff(5)
    o["vrp"] = np.log(m["VIX"] / 100 / np.sqrt(252)) - np.log(spy_rv22 + EPS)
    return o

def credit_obs(index):
    o = pd.DataFrame(index=index)
    for k in ["HY_OAS", "IG_OAS"]:
        try:
            s = load_ext(k).shift(1)  # published next morning: lag one observation
            o[k.lower()] = s.ffill(limit=3).reindex(index)
        except Exception:
            o[k.lower()] = np.nan
    return o

def sector_structure(index):
    rets = pd.concat({t: np.log1p(load_etf(t)["ret_tr"]) for t in C.SECTORS9}, axis=1).reindex(index)
    px = pd.concat({t: load_etf(t)["tr_index"] for t in C.SECTORS9}, axis=1).reindex(index)
    out = pd.DataFrame(index=index); R = rets.values; n = len(index)
    ar = np.full(n, np.nan); turb = np.full(n, np.nan)
    for i in range(252, n):
        w = R[i - 62:i + 1]
        if np.isnan(w).any(): continue
        ev = np.sort(np.linalg.eigvalsh(np.cov(w.T)))[::-1]
        ar[i] = ev[:2].sum() / ev.sum()
        hist = R[i - 252:i]
        if np.isnan(hist).any() or np.isnan(R[i]).any(): continue
        dv = R[i] - hist.mean(0)
        turb[i] = float(dv @ np.linalg.solve(np.cov(hist.T), dv))
    a = pd.Series(ar, index=index)
    out["ar"] = a
    out["d_ar"] = (a.rolling(15).mean() - a.rolling(252, min_periods=200).mean()) / a.rolling(252, min_periods=200).std()
    out["turb10"] = np.log(pd.Series(turb, index=index).rolling(10, min_periods=8).mean() / 9.0)
    for nma in (50, 200):
        ma = px.rolling(nma, min_periods=nma).mean()
        v = (px < ma).sum(axis=1) / px.notna().sum(axis=1)
        out[f"pct_below_ma{nma}"] = v.where(~ma.isna().any(axis=1))
    return out

def temperature(f, window=756):
    """Descriptive trend temperature: mean rolling percentile of four trend measures vs the unit's own
    last `window` days. Mapped to -4..+4. Observation only, not a forecast."""
    comps = ["dma50", "dma200", "ret22", "dd252"]
    pct = pd.DataFrame(index=f.index)
    for c in comps:
        x = f[c]
        pct[c] = x.rolling(window, min_periods=252).apply(lambda w: (w[:-1] < w[-1]).mean() + 0.5 * (w[:-1] == w[-1]).mean(), raw=True)
    t = pct.mean(axis=1)
    score = np.clip(np.floor(t * 9) - 4, -4, 4)
    return t, score
