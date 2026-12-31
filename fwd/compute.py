"""用冻结的 engine.py 计算 R-warn 灯与系统状态（L5 在前瞻版本固定缺失，W 实际按 4 盏运行）。

compute_frame 对整个主日历计算；每日记录取最后一行。因为 engine 的窗口与映射只用当日及以前的数据，
"每天追加一天"与"一次性计算"在相同输入下逐行一致（验收 1）。
"""
from __future__ import annotations
import numpy as np
import pandas as pd


def compute_frame(engine, RP: dict, master: pd.DatetimeIndex, spx: pd.Series, vix: pd.Series,
                  oas: pd.Series) -> pd.DataFrame:
    C = spx.reindex(master)
    v = engine.map_external(vix, master, 0, RP["max_age"])
    o = engine.map_external(oas, master, RP["L4_lag"], RP["max_age"])
    mmth = pd.Series(np.nan, index=master)               # L5 前瞻期固定缺失（设计 2）
    L = engine.lights(C, v, o, mmth, RP)
    K = engine.combine(L, RP)
    df = pd.concat([L, K], axis=1)
    df["S1"] = L["L1"]
    df["C"] = C
    df["vix_avail"] = v
    df["oas_avail"] = o
    df["sma200"] = C.rolling(RP["L1_sma"], min_periods=RP["L1_sma"]).mean()
    return df


def pu(mr_level, L2, L3, L4):
    """PU 真值表（设计 2）。mr_level 为 None 表示缺失/迟到/不按时。返回 (PU, 可用盏数, 缺哪盏)。"""
    vals = {"L2": L2, "L3": L3, "L4": L4}
    avail = {k: v for k, v in vals.items() if v is not None and not (isinstance(v, float) and np.isnan(v))}
    missing = sorted(set(vals) - set(avail))
    if mr_level is None or (isinstance(mr_level, float) and np.isnan(mr_level)):
        return None, len(avail), missing
    if not avail:
        return None, 0, missing
    if mr_level >= 1:
        return (1 if any(int(v) == 1 for v in avail.values()) else 0), len(avail), missing
    return 0, len(avail), missing


def pu_series(mr: pd.Series, df: pd.DataFrame) -> pd.Series:
    out = []
    for d in df.index:
        m = mr.get(d, np.nan)
        r = df.loc[d]
        p, _, _ = pu(None if pd.isna(m) else float(m),
                     None if pd.isna(r.L2) else float(r.L2), None if pd.isna(r.L3) else float(r.L3),
                     None if pd.isna(r.L4) else float(r.L4))
        out.append(np.nan if p is None else float(p))
    return pd.Series(out, index=df.index)
