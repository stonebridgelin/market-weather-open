"""G2 与 W′ 计算、L4 自检（设计 §3；预登记 §2）。

- 数据视图：`fwd.store.Store.obs("oas", upto)`，upto = 源载荷 `snapshot_frozen_at`；主日历同 `fwd.daily.compute_day`；
  映射 `engine.map_external(oas, master, RP["L4_lag"], RP["max_age"])`（与现行 L4 同一序列、同一映射）。
- G2 = reb60 ≥ 0.15 AND mom20 ≥ 0.075 AND pull10 ≤ 0.15，三值 AND（任一 0 → 0；否则任一缺失 → 缺失；否则 1）；
  三个量各自算完后 round(·, 9)，比较用舍入值。
- W′：五盏灯 L1、L2、L3、G2、L5（G2 占 L4 的位置），组合直接调用冻结的 `engine.combine`（A ≥ 4 时 n ≥ 2 → 1）。
"""
from __future__ import annotations
import math
from dataclasses import dataclass
import numpy as np
import pandas as pd
from fwd import canon
from fwd.timeutil import parse_iso
from . import constants as K


@dataclass
class Ctx:
    """一次运行的只读计算上下文（记录器参数、冻结引擎、观测存储、日历）。测试可注入合成存储。"""
    P: dict
    engine: object
    RP: dict
    store: object
    cal: object

    @property
    def env(self):
        class _E:                               # fwd.daily.compute_day 只读 env.params
            pass
        e = _E(); e.params = self.P
        return e


def _r9(x):
    """round(·, 9)（Python 内置舍入）；缺失保持缺失。"""
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return round(float(x), K.ROUND_DIGITS)


def and3(vals) -> int | None:
    """三值 AND：任一 0 → 0；否则任一缺失 → 缺失；否则 1。"""
    vals = list(vals)
    if any(v == 0 for v in vals if v is not None):
        return 0
    if any(v is None for v in vals):
        return None
    return 1


def g2_components(H: pd.Series) -> pd.DataFrame:
    """H：已映射到主日历的 HY OAS（缺失为 NaN）。返回逐日 reb60、mom20、pull10（已 round 9，缺失为 None）与 G2。"""
    H = H.astype(float)
    m = H.rolling(K.G2_REB_WINDOW, min_periods=K.G2_REB_WINDOW).min()        # 60 个值全非缺失
    reb = ((H - m) / m).where(m > 0)
    lag = H.shift(K.G2_MOM_LAG)
    mom = ((H - lag) / lag).where(lag > 0)                                     # 两端非缺失且分母 > 0
    pull = H.rolling(K.G2_PULL_WINDOW, min_periods=K.G2_PULL_WINDOW).max() - H  # 10 个值全非缺失
    rows = []
    for d in H.index:
        r, mo, pu = _r9(reb[d]), _r9(mom[d]), _r9(pull[d])
        c = [None if r is None else int(r >= K.G2_REB_MIN),
             None if mo is None else int(mo >= K.G2_MOM_MIN),
             None if pu is None else int(pu <= K.G2_PULL_MAX)]
        rows.append(dict(reb60=r, mom20=mo, pull10=pu, G2=and3(c)))
    return pd.DataFrame(rows, index=H.index, dtype=object)      # object：缺失保持 None，不变成 NaN


def combine_prime(ctx: Ctx, L1, L2, L3, G2, L5) -> dict:
    """W′ 组合：冻结 engine.combine（R-warn v3.1 §3.3）作用于 [L1, L2, L3, G2, L5]。"""
    f = lambda v: np.nan if v is None else float(v)
    Ls = pd.DataFrame([dict(L1=f(L1), L2=f(L2), L3=f(L3), L4=f(G2), L5=f(L5))])
    k = ctx.engine.combine(Ls, ctx.RP).iloc[0]
    return dict(A_prime=int(k["A"]), n_prime=None if pd.isna(k["n"]) else int(k["n"]), W_prime=canon.flag(k["W"]))


def avail_obs_date(obs: pd.Series, master: pd.DatetimeIndex, date, lag: int, max_age: int):
    """H_t 来自哪个观测日（与 engine.map_external 同一规则）；无可用值 → None。"""
    i = master.get_loc(pd.Timestamp(date))
    ci = i - lag
    if ci < 0:
        return None
    o = obs.dropna()
    o = o[o.index <= master[ci]]
    if o.empty:
        return None
    od = o.index[-1]
    pos = master.searchsorted(od, side="right") - 1
    return str(od.date()) if ci - pos <= max_age else None


def frame_at(ctx: Ctx, date: str, upto) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    """同一视图（upto）下：记录器口径的完整帧（L1–L5、W）、G2 分量帧、原始 OAS 观测。"""
    from fwd.daily import compute_day
    df = compute_day(ctx.env, ctx.engine, ctx.RP, ctx.store, ctx.cal, date, upto)
    master = df.index
    oas = ctx.store.obs("oas", upto)
    H = ctx.engine.map_external(oas, master, ctx.RP["L4_lag"], ctx.RP["max_age"])
    return df, g2_components(H), oas


def compute_from_payload(ctx: Ctx, payload: dict) -> dict:
    """对一份源载荷计算 G2、W′ 与 L4 自检。返回主行的计算字段（不含链与版本字段）。

    Gemini S01：上线前分支对有源载荷之日取 Store.obs('oas', source_payload.snapshot_frozen_at)，即预登记 §3
    所述"当时 STORE 中的数据"按各日快照截点的精确无后视实现。（上线后分支用同一函数、同一视图。）"""
    date = payload["date"]
    upto = parse_iso(payload["snapshot_frozen_at"])
    df, g, oas = frame_at(ctx, date, upto)
    d = pd.Timestamp(date)
    gr = g.loc[d]
    L4_re = canon.flag(df.loc[d, "L4"])
    L4_pay = payload.get("L4")
    ok = L4_re == L4_pay
    out = dict(upto=payload["snapshot_frozen_at"],
               hy_obs_date=avail_obs_date(oas, df.index, date, ctx.RP["L4_lag"], ctx.RP["max_age"]),
               reb60=gr["reb60"], mom20=gr["mom20"], pull10=gr["pull10"],
               G2=gr["G2"],
               L1=payload.get("L1"), L2=payload.get("L2"), L3=payload.get("L3"), L5=payload.get("L5"),
               L4_payload=L4_pay, L4_recomputed=L4_re, W=payload.get("W"))
    if ok:
        out.update(combine_prime(ctx, out["L1"], out["L2"], out["L3"], out["G2"], out["L5"]))
        out["status"] = "computed"
    else:
        out.update(A_prime=None, n_prime=None, W_prime=None)   # 自检失败：不给 W′
        out["status"] = "selfcheck_fail"
    return out
