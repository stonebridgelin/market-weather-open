"""Compute today's weather and write site/data/latest.json, history.json, and append forecast_log.csv.
Run: python -m wx.compute"""
import json, datetime as dt
import numpy as np, pandas as pd
from . import config as C
from .features import unit_frame, vix_features, credit_obs, sector_structure, temperature
from .model import predict, params

LEVELS = ["平静", "正常", "偏高", "风暴"]
ANN = np.sqrt(252)

def pct_rank(x, dist):
    return float(min(1.0, max(0.0, np.searchsorted(np.array(dist), x) / (len(dist) - 1)))) if np.isfinite(x) else None

def r(x, n=4):
    return None if x is None or (isinstance(x, float) and not np.isfinite(x)) else round(float(x), n)

def build():
    prm = params()
    spy = unit_frame("SPY")
    idx = spy.index
    vix = vix_features(idx, spy["rv22_raw"])
    cred = credit_obs(idx)
    sect = sector_structure(idx)
    frames = {}
    for u in C.UNITS:
        f = unit_frame(u)
        f = f.join(vix.drop(columns=["vix", "vix3m"]), how="left") if u != "SPY" else f.join(vix.drop(columns=["vix", "vix3m"]))
        f["temp_pct"], f["temp"] = temperature(f)
        for tgt in ["y_logrv20", "y_logrv5", "cold20", "warm20", "shock1"]:
            p, name = predict(f, tgt, u)
            f[f"p_{tgt}"] = p; f[f"m_{tgt}"] = name
            if name != "B1":  # explicit, labelled degradation when an external input (VIX) is missing that day
                pb, _ = predict(f, tgt, u, "B1")
                miss = p.isna() & pb.notna()
                f.loc[miss, f"p_{tgt}"] = pb[miss]
                f.loc[miss, f"m_{tgt}"] = "B1（VIX缺失，降级）"
        f["vol20_fc"] = np.exp(f["p_y_logrv20"]) * ANN
        f["vol5_fc"] = np.exp(f["p_y_logrv5"]) * ANN
        f["vol_normal"] = f["rv252_raw"] * ANN
        f["vol22_now"] = f["rv22_raw"] * ANN
        f["storm_ratio"] = f["vol20_fc"] / f["vol_normal"]
        f["storm_level"] = np.digitize(f["storm_ratio"], prm["storm_ratio_cuts"]).astype(float)
        f.loc[f["storm_ratio"].isna(), "storm_level"] = np.nan
        f["cold_alert"] = (f["p_cold20"] >= prm["thresholds"]["cold20"]["0.1"]).astype(float).where(f["p_cold20"].notna())
        frames[u] = f
    return frames, vix, cred, sect

def unit_record(u, f):
    last = f.dropna(subset=["temp", "p_y_logrv20"]).index[-1]
    row = f.loc[last]; prm = params()
    t5 = f["temp"].shift(5).loc[last]
    lvl = row["storm_level"]
    return dict(
        unit=u, name=C.NAMES[u], date=str(last.date()), close=r(row["px"], 2),
        temperature=dict(score=int(row["temp"]), pct=r(row["temp_pct"], 3), change_5d=None if pd.isna(t5) else int(row["temp"] - t5),
                         above_ma50=bool(row["above_ma50"]), above_ma200=bool(row["above_ma200"]),
                         pct_vs_ma50=r(row["pct_ma50"]), pct_vs_ma200=r(row["pct_ma200"]), ret_22d=r(row["ret22_pct"]), drawdown_252d=r(row["dd252_pct"])),
        storm=dict(level=LEVELS[int(lvl)], level_index=int(lvl), vol20_forecast=r(row["vol20_fc"]), vol5_forecast=r(row["vol5_fc"]),
                   vol_now_22d=r(row["vol22_now"]), vol_normal_1y=r(row["vol_normal"]), ratio_vs_normal=r(row["storm_ratio"], 3),
                   model=row["m_y_logrv20"]),
        tails=dict(cold20_prob=r(row["p_cold20"]), warm20_prob=r(row["p_warm20"]), cold20_rank_vs_dev=r(pct_rank(row["p_cold20"], prm["dev_dist"]["cold20"]), 3),
                   warm20_rank_vs_dev=r(pct_rank(row["p_warm20"], prm["dev_dist"]["warm20"]), 3), cold_alert=bool(row["cold_alert"]),
                   shock1_prob=r(row["p_shock1"])),
        direction="无可靠判断")

def main():
    frames, vix, cred, sect = build()
    prm = params()
    units = [unit_record(u, frames[u]) for u in C.UNITS]
    last = max(pd.Timestamp(x["date"]) for x in units)
    sl = sect.dropna(subset=["ar"]).iloc[-1]
    vl = vix.dropna(subset=["vix"]).iloc[-1]
    cl = cred.dropna(how="all").iloc[-1] if cred.notna().any().any() else None
    sectors = [x for x in units if x["unit"] in C.SECTORS9]
    market = dict(
        sectors_above_ma50=sum(x["temperature"]["above_ma50"] for x in sectors), sectors_above_ma200=sum(x["temperature"]["above_ma200"] for x in sectors),
        sectors_total=len(sectors), sectors_storm_or_high=sum(x["storm"]["level_index"] >= 2 for x in sectors),
        sectors_cold_alert=sum(x["tails"]["cold_alert"] for x in sectors),
        absorption_ratio=r(sl["ar"]), absorption_change_z=r(sl["d_ar"], 3), turbulence_log=r(sl["turb10"], 3),
        vix=r(vl["vix"], 2), vix3m=r(vl["vix3m"], 2), vix_term=r(vl["vix"] / vl["vix3m"], 3), vix_date=str(vix.dropna(subset=["vix"]).index[-1].date()),
        hy_oas=None if cl is None else r(cl.get("hy_oas"), 2), ig_oas=None if cl is None else r(cl.get("ig_oas"), 2),
        credit_date=None if cl is None else str(cred.dropna(how="all").index[-1].date()))
    data_through = {u: frames[u].index[-1].strftime("%Y-%m-%d") for u in C.UNITS}
    out = dict(schema="wx-latest/1", generated_at=dt.datetime.now().isoformat(timespec="seconds"), version=prm["version"],
               model_train_end=prm["train_end"], as_of=str(last.date()), data_through=data_through,
               legend=dict(temperature="观察：趋势位置的历史分位（−4极冷…+4极热），不是预测",
                           storm="预报（已验证）：未来20日年化波动预测；等级按开发期分位切分",
                           tails="弱技能：未来20日显著下探/上冲概率，只宜看排序；两者常同时升高",
                           direction="方向：历史验证无技能，不输出"),
               market=market, units=units)
    C.SITE.joinpath("data").mkdir(parents=True, exist_ok=True)
    json.dump(out, open(C.SITE / "data" / "latest.json", "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    # history: last 3 years
    hist = {"schema": "wx-history/1", "as_of": out["as_of"], "units": {}}
    start = last - pd.Timedelta(days=3 * 366)
    for u, f in frames.items():
        h = f[f.index >= start]
        fwd = np.sqrt((pd.concat([f["r"].shift(-j) for j in range(1, 21)], axis=1) ** 2).mean(axis=1, skipna=False)) * ANN
        fwd = fwd[fwd.index >= start]
        hist["units"][u] = dict(date=[d.strftime("%Y-%m-%d") for d in h.index], close=[r(x, 2) for x in h["px"]],
                                temp=[None if pd.isna(x) else int(x) for x in h["temp"]],
                                vol20_fc=[r(x) for x in h["vol20_fc"]], vol20_realized_later=[r(x) for x in fwd],
                                vol_normal=[r(x) for x in h["vol_normal"]], storm_level=[None if pd.isna(x) else int(x) for x in h["storm_level"]],
                                cold20=[r(x) for x in h["p_cold20"]], warm20=[r(x) for x in h["p_warm20"]])
    json.dump(hist, open(C.SITE / "data" / "history.json", "w", encoding="utf-8"), ensure_ascii=False)
    # forward log (append-only)
    log = C.SITE / "data" / "forecast_log.csv"
    rows = [dict(logged_at=out["generated_at"], version=out["version"], date=x["date"], unit=x["unit"], temp=x["temperature"]["score"],
                 storm_level=x["storm"]["level"], vol20_fc=x["storm"]["vol20_forecast"], vol_normal=x["storm"]["vol_normal_1y"],
                 cold20=x["tails"]["cold20_prob"], warm20=x["tails"]["warm20_prob"], cold_alert=x["tails"]["cold_alert"], shock1=x["tails"]["shock1_prob"]) for x in units]
    new = pd.DataFrame(rows)
    if log.exists():
        old = pd.read_csv(log)
        new = new[~(new.date + new.unit).isin(old.date + old.unit)]
        new = pd.concat([old, new], ignore_index=True)
    new.to_csv(log, index=False)
    # combined bundle for single-file viewing
    try:
        val = json.load(open(C.SITE / "data" / "validation.json", encoding="utf-8"))
    except Exception:
        val = None
    with open(C.SITE / "data" / "bundle.js", "w", encoding="utf-8") as fh:
        fh.write("window.WX_DATA = " + json.dumps({"latest": out, "history": hist, "validation": val}, ensure_ascii=False) + ";")
    print("as_of", out["as_of"], "units", len(units))
    return out

if __name__ == "__main__":
    main()
