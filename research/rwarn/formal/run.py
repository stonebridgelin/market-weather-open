"""R-warn 检验运行器。用法：
  python run.py fixtures   # 先测：固定用例（合成数据）
  python run.py dev        # 先测：正式实现重跑挑灯期（全部输入截断到 2012-12-31）
  python run.py test       # 开：检验期，只运行一次（要求 fixtures 与 dev 已通过）
"""
from __future__ import annotations
import hashlib, json, os, sys, datetime as dt
import numpy as np, pandas as pd
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine as E_

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", "..", ".."))
DESIGN = os.path.join(ROOT, "docs", "design", "R-warn_设计_v3.1.md")
DESIGN_SHA = "6b05e15e6c8c6cc272dee142424a4a4507b783baa0f2c71afd63fbf8be16ab0d"
TV = os.environ.get("WX_TV_EXPORT", os.path.abspath(os.path.join(ROOT, "..", "stock_helper", "data", "tradingview_2026-09-26", "2026-09-26")))
VIX_FRED = os.environ.get("WX_FRED_VIX", os.path.abspath(os.path.join(ROOT, "..", "stock_helper", "data_probe", "结果", "raw", "fred_VIXCLS.json")))
EXT = os.path.join(ROOT, "data", "external")

PARAMS = dict(
    design="R-warn v3.1", max_age=3,
    L1_sma=200, L2_window=252, L2_q=0.8, L3_short=20, L3_long=252, L3_mult=1.5,
    L4_lookback=60, L4_thresh=1.0, L4_lag=1, H_window=252, L5_near=0.97, L5_mmth=50.0,
    min_available=4, W_k=2, W3_k=3,
    label_h=60, label_drop=0.10, ep_on=0.10, ep_off=0.05,
    cluster_gap=60, k2_pre=60,
    T0="2013-01-02", T0_2023="2023-01-03", dev_start="1997-01-02", dev_end="2012-12-31",
    gates=dict(G1_lift=1.5, G3_k2=0.80, G4_k4=0.25, G5_k5=2.0),
)
PARAMS_JSON = json.dumps(PARAMS, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
PARAMS_SHA = hashlib.sha256(PARAMS_JSON.encode("utf-8")).hexdigest()


def sha(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        h.update(f.read())
    return h.hexdigest()

# ---------------------------------------------------------------- 数据
def tv(name):
    p = os.path.join(TV, f"{name}, 1D.csv")
    d = pd.read_csv(p, parse_dates=["time"]).set_index("time")["close"].astype(float)
    return d[~d.index.duplicated(keep="last")].sort_index(), p


def load_inputs(cut=None):
    spx, p1 = tv("SP_DLY_SPX"); ndx, p2 = tv("NASDAQ_DLY_NDX")
    oas, p3 = tv("FRED_BAMLH0A0HYM2"); mmth, p4 = tv("INDEX_MMTH")
    vx = json.load(open(VIX_FRED, encoding="utf-8")); vx = vx["observations"] if isinstance(vx, dict) else vx
    vix = pd.Series({pd.Timestamp(o["date"]): float(o["value"]) for o in vx if o["value"] not in (".", "")}).sort_index()
    # 实现修正 F1（2026-10-25）：本地 FRED VIXCLS 文件只到 2016-12-30（截止原因待核对）。设计要求的是 CBOE 收盘；
    # FRED 文件末日之后用 TradingView CBOE_DLY_VIX（同为 CBOE 收盘）补齐，不覆盖重叠日。重叠 3,712 天：2,937 天相同、767 天差 ≤1e-5、8 天差更大（见实现修正记录）。
    cboe, p_cboe = tv("CBOE_DLY_VIX")
    vix = pd.concat([vix, cboe[cboe.index > vix.index.max()]]).sort_index()
    f1 = os.path.join(EXT, "market_risk_v2_0_signals.csv"); f2 = os.path.join(EXT, "market_risk_v2_0_signals_2023plus.csv")
    m1 = pd.read_csv(f1, comment="#", parse_dates=["date"]); m2 = pd.read_csv(f2, comment="#", parse_dates=["date"])
    mr = pd.concat([m1, m2]).drop_duplicates("date", keep="first").set_index("date").sort_index()
    paths = [p1, p2, p3, p4, VIX_FRED, p_cboe, f1, f2]
    raw = dict(spx=spx, ndx=ndx, oas=oas, mmth=mmth, vix=vix, mr=mr["system_level"].astype(float))
    if cut is not None:
        raw = {k: v[v.index <= pd.Timestamp(cut)] for k, v in raw.items()}
    manifest = [dict(path=p, bytes=os.path.getsize(p), sha256=sha(p)) for p in paths]
    return raw, manifest, mr


def build(raw, P, index="spx"):
    C = raw["spx"]; master = C.index
    vix = E_.map_external(raw["vix"], master, 0, P["max_age"])
    oas = E_.map_external(raw["oas"], master, P["L4_lag"], P["max_age"])
    mmth = E_.map_external(raw["mmth"], master, 0, P["max_age"])
    mr = E_.map_external(raw["mr"], master, 0, P["max_age"])
    if index == "spx":
        Cx = C
        L = E_.lights(C, vix, oas, mmth, P)
    else:
        Cx = raw["ndx"].reindex(master)              # NDX 收盘按 SPX 交易日对齐，缺失即缺失
        L = E_.lights(C, vix, oas, mmth, P, C_l1=Cx, C_l5=Cx)
    K = E_.combine(L, P)
    df = pd.concat([L, K], axis=1)
    df["S1"] = L["L1"]
    df["M"] = (mr >= 1).astype(float).where(mr.notna())
    Cl = Cx.dropna()
    df["E"] = E_.labels(Cl, P["label_h"], P["label_drop"]).reindex(master)
    df["C"] = Cx
    eps = E_.episodes(Cl, P)
    # 事件位置换算到主日历
    if len(eps):
        pos = pd.Series(np.arange(len(master)), index=master)
        for c in ["peak", "first_trigger", "trough"]:
            eps[c + "_i"] = pos.reindex(eps[c]).values
        eps["peak_i"] = eps["peak_i"].astype(int); eps["first_i"] = eps["first_trigger_i"].astype(int); eps["trough_i"] = eps["trough_i"].astype(int)
    return df, eps


def scoring(df, start, end_label):
    m = (df.index >= pd.Timestamp(start)) & (df.index <= end_label)
    sub = df[m]
    ok = sub[["W", "S1", "M", "E"]].notna().all(axis=1)
    return sub.index[ok.values]


def evaluate(df, eps, P, start, T_O):
    T_L = df["E"].dropna().index.max()
    S = scoring(df, start, T_L)
    C = df["C"]
    res = dict(T0=str(pd.Timestamp(start).date()), T_L=str(T_L.date()), T_O=str(T_O.date()), n_S=len(S))
    rng = (df.index >= pd.Timestamp(start)) & (df.index <= T_L)
    res["coverage"] = {k: float(df.loc[rng, k].notna().mean()) for k in ["W", "S1", "M", "E"]}
    res["raw_base_rate_all_labelled"] = float(df.loc[rng, "E"].mean())
    deg = df.loc[rng & (df["A"] == 4)]
    res["degraded_days"] = dict(all=len(deg), in_S=int(deg.index.isin(S).sum()), in_S_W1=int(((deg["W"] == 1) & deg.index.isin(S)).sum()))
    for name in ["W", "W3", "S1", "M"]:
        res[name] = E_.system_metrics(df[name], df["E"], S, C, eps, pd.Timestamp(start), T_O, P)
    res["K7_W"] = E_.k7_phase(df["W"], df["E"], S, P["cluster_gap"], real_k1=res["W"]["K1"])
    return res


def gates(res, P):
    g = P["gates"]; W = res["W"]
    num = lambda x: isinstance(x, (int, float)) and not isinstance(x, bool)
    out = {}
    out["G1"] = num(W["K1"]) and num(W["K0"]) and W["K1"] >= g["G1_lift"] * W["K0"]
    out["G2"] = num(W["K1"]) and num(res["S1"]["K1"]) and num(res["M"]["K1"]) and W["K1"] > res["S1"]["K1"] and W["K1"] > res["M"]["K1"]
    out["G3"] = num(W["K2"]) and W["K2"] >= g["G3_k2"]
    out["G4"] = num(W["K4"]) and W["K4"] <= g["G4_k4"]
    out["G5"] = num(W["K5"]) and W["K5"] <= g["G5_k5"]
    out["all_pass"] = all(out[k] for k in ["G1", "G2", "G3", "G4", "G5"])
    return out

# ---------------------------------------------------------------- 先测：固定用例
def fixtures():
    P = PARAMS; checks = []
    def ck(name, cond):
        checks.append(dict(case=name, passed=bool(cond)))
        assert cond, name
    def path(vals, warm=252):
        idx = pd.bdate_range("2000-01-03", periods=warm + len(vals))
        return pd.Series([100.0] * warm + list(vals), index=idx)
    def ep(vals):
        return E_.episodes(path(vals), P)
    e = ep([89, 96, 89]); ck("100-89-96-89 一个事件", len(e) == 1 and abs(e.maxdd[0] - 0.11) < 1e-12 and e.trough_close[0] == 89 and e.n_triggers[0] == 2)
    ck("100-89-96-89 低点取第一个89", e.trough[0] == path([89, 96, 89]).index[252])
    e = ep([89, 110, 89]); ck("100-89-110-89 两个事件", len(e) == 2 and abs(e.maxdd[0] - 0.11) < 1e-12 and abs(e.maxdd[1] - 21 / 110) < 1e-12)
    e = ep([89, 110, 88]); ck("100-89-110-88 两个事件", len(e) == 2 and abs(e.maxdd[1] - 0.2) < 1e-12)
    roll = [91, 89] + [89] * 250 + [80]
    e = E_.episodes(path(roll, warm=1), P)
    ck("滚动高点过期例 一个事件 20%", len(e) == 1 and abs(e.maxdd[0] - 0.2) < 1e-12)
    for vals in ([89, 96, 89], [89, 110, 89], [89, 110, 88]):
        e = ep(vals); ck(f"事件含首次触发且跌幅>=10% {vals}", e.contains_first_trigger.all() and (e.maxdd >= 0.10 - 1e-12).all())
    # 首次满窗
    C = path([100] * 10, warm=190)
    L = E_.lights(C, C * 0 + 20, C * 0 + 5, C * 0 + 60, P)
    ck("L1 第200个收盘才有值", L["L1"].iloc[198] != L["L1"].iloc[198] and L["L1"].iloc[199] == L["L1"].iloc[199])
    # L4 滞后与等号、龄限
    master = pd.bdate_range("2010-01-04", periods=80)
    obs = pd.Series(5.0, index=master); obs.iloc[70] = 6.0
    m = E_.map_external(obs, master, 1, 3)
    ck("OAS 滞后：新值当天不用", m.iloc[70] == 5.0 and m.iloc[71] == 6.0)
    d = (m - m.shift(60)).round(9)
    ck("L4 等号：差 1.00 亮", d.iloc[71] == 1.0 and (d.iloc[71] >= 1.0))
    obs2 = pd.Series([1.0], index=[master[10]])
    m2 = E_.map_external(obs2, master, 0, 3)
    ck("沿用第3日可用、第4日缺失", m2.iloc[13] == 1.0 and np.isnan(m2.iloc[14]))
    m3 = E_.map_external(obs2, master, 1, 3)
    ck("滞后1日的龄限", np.isnan(m3.iloc[10]) and m3.iloc[11] == 1.0 and m3.iloc[14] == 1.0 and np.isnan(m3.iloc[15]))
    # 缺失恢复
    nan = np.nan
    for seq, exp in (([0, nan, 1], [2]), ([1, nan, 1], []), ([0, 1, nan, 1], [1]), ([nan, 1, 0], [])):
        got = list(np.flatnonzero(E_.new_alarms(pd.Series(seq, dtype=float)).values))
        ck(f"新亮 {seq}", got == exp)
    # 阈值等号（严格）
    C = pd.Series([100.0] * 200, index=pd.bdate_range("2001-01-01", periods=200))
    L = E_.lights(C, C * 0 + 20, C * 0 + 5, C * 0 + 60, P)
    ck("L1 等于均线不亮", L["L1"].iloc[-1] == 0)
    # 聚类
    ck("聚类 0/59/60", E_.clusters([0, 59, 60], 60) == [0, 60])
    ck("聚类 0/59/118", E_.clusters([0, 59, 118], 60) == [0, 118])
    # 检验首日已亮不算新亮（历史连续带入）
    X = pd.Series([0, 1, 1, 1], dtype=float)
    ck("首日已亮不算新亮", list(np.flatnonzero(E_.new_alarms(X).values)) == [1])
    # 全亮 / 全灭 → 无观察；K7 无观察
    idx = pd.bdate_range("2015-01-01", periods=300)
    Cc = pd.Series(np.linspace(100, 120, 300), index=idx)
    Ee = pd.Series(0.0, index=idx); eps0 = E_.episodes(Cc, P)
    for v in (1.0, 0.0):
        X = pd.Series(v, index=idx)
        r = E_.system_metrics(X, Ee, idx, Cc, eps0, idx[0], idx[-1], P)
        ck(f"全{'亮' if v else '灭'} K1 无观察", r["K1"] == "无观察")
        ck(f"全{'亮' if v else '灭'} K7 无观察", E_.k7_phase(X, Ee, idx, 60)["status"] == "无观察/不适用")
    ck("|S|<2 K7 不适用", E_.k7_phase(pd.Series([1.0], index=idx[:1]), Ee, idx[:1], 60)["status"] == "无观察/不适用")
    # market-risk 拼接边界
    raw, _, mr = load_inputs()
    a, b = mr.loc["2022-12-30", "system_level"], mr.loc["2023-01-03", "system_level"]
    Mx = (raw["mr"] >= 1).astype(float)
    na = E_.new_alarms(Mx)
    ck("market-risk 拼接：2022-12-30 与 2023-01-03 连续，不制造新亮", a == b and not bool(na.loc["2023-01-03"]))
    # Clopper–Pearson 参考值（独立二项模型）
    lo, hi = E_.clopper_pearson(5, 6)
    ck("CP 5/6 = [0.359,0.996]", abs(lo - 0.3588) < 5e-4 and abs(hi - 0.9958) < 5e-4)
    return checks


def jdump(o, p):
    def conv(x):
        if isinstance(x, (np.integer,)): return int(x)
        if isinstance(x, (np.floating,)): return float(x)
        if isinstance(x, (pd.Timestamp, dt.date)): return str(x)
        if isinstance(x, tuple): return list(x)
        raise TypeError(type(x))
    json.dump(o, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=1, default=conv)


def main(stage):
    outdir = os.path.join(HERE, "..", stage if stage != "fixtures" else "fixtures")
    os.makedirs(outdir, exist_ok=True)
    head = dict(stage=stage, run_at=dt.datetime.now().isoformat(timespec="seconds"),
                design_sha256_expected=DESIGN_SHA, design_sha256_actual=sha(DESIGN), params_sha256=PARAMS_SHA)
    assert head["design_sha256_actual"] == DESIGN_SHA, "设计文件哈希与签发记录不一致"
    open(os.path.join(outdir, "params.json"), "w", encoding="utf-8").write(PARAMS_JSON)
    if stage == "fixtures":
        checks = fixtures()
        jdump(dict(head, n=len(checks), all_passed=all(c["passed"] for c in checks), checks=checks), os.path.join(outdir, "fixtures.json"))
        print("fixtures", len(checks), "passed"); return
    if stage == "dev":
        raw, man, _ = load_inputs(cut=PARAMS["dev_end"])
        df, eps = build(raw, PARAMS)
        res = evaluate(df, eps, PARAMS, PARAMS["dev_start"], df.index.max())
        res["gates_if_applied_dev_only"] = gates(res, PARAMS)
        jdump(dict(head, manifest=man, result=res), os.path.join(outdir, "dev_metrics.json"))
        eps.drop(columns=[c for c in eps.columns if c.endswith("_i")]).to_csv(os.path.join(outdir, "episodes_dev.csv"), index=False)
        print(json.dumps({k: res[k] for k in ["T0", "T_L", "n_S"]}, ensure_ascii=False))
        for s in ["W", "W3", "S1", "M"]:
            r = res[s]; print(s, "K0", round(r["K0"], 3), "K1", r["K1"] if isinstance(r["K1"], str) else round(r["K1"], 3), "n1", r["n_cluster_firsts"], "K2", r["K2"], "K3med", r["K3_median"], "K4", round(r["K4"], 3), "K5", round(r["K5"], 2))
        return
    if stage == "test":
        for need in [os.path.join(HERE, "..", "fixtures", "fixtures.json"), os.path.join(HERE, "..", "dev", "dev_metrics.json")]:
            assert os.path.exists(need), f"先测未完成：缺 {need}"
        assert json.load(open(os.path.join(HERE, "..", "fixtures", "fixtures.json"), encoding="utf-8"))["all_passed"]
        lock = os.path.join(outdir, "RUN_ONCE.lock")
        assert not os.path.exists(lock), "检验期已运行过一次；如需因实现错误重跑，先在报告中登记并手动移走此文件"
        raw, man, _ = load_inputs()
        df, eps = build(raw, PARAMS)
        T_O = df.index.max()
        res = evaluate(df, eps, PARAMS, PARAMS["T0"], T_O)
        res["gates"] = gates(res, PARAMS)
        res2023 = evaluate(df, eps, PARAMS, PARAMS["T0_2023"], T_O)
        dfn, epsn = build(raw, PARAMS, index="ndx")
        resn = evaluate(dfn, epsn, PARAMS, PARAMS["T0"], T_O)
        # 截断检查：5 个检验期日期
        rng = np.random.default_rng(20261025)
        cand = df.index[(df.index >= pd.Timestamp(PARAMS["T0"])) & df["W"].notna()]
        picks = sorted(rng.choice(len(cand), 5, replace=False))
        trunc = []
        for k in picks:
            d = cand[k]
            rt, _, _ = load_inputs(cut=d)
            dt_, _ = build(rt, PARAMS)
            cols = ["L1", "L2", "L3", "L4", "L5", "W", "S1", "M"]
            a = df.loc[d, cols]; b = dt_.loc[d, cols]
            same = all((np.isnan(x) and np.isnan(y)) or x == y for x, y in zip(a.values, b.values))
            trunc.append(dict(date=str(d.date()), identical=bool(same)))
        open(lock, "w").write(head["run_at"])
        jdump(dict(head, manifest=man, result=res, result_2023plus=res2023, ndx_aux=resn, truncation_check=trunc), os.path.join(outdir, "metrics.json"))
        df.to_csv(os.path.join(outdir, "lights_test.csv"))
        eps.drop(columns=[c for c in eps.columns if c.endswith("_i")]).to_csv(os.path.join(outdir, "episodes_test.csv"), index=False)
        N = E_.new_alarms(df["W"]); al = df.loc[N, ["W", "n", "E"]]; al.to_csv(os.path.join(outdir, "alarms_test.csv"))
        pd.DataFrame(man).to_csv(os.path.join(outdir, "input_manifest.csv"), index=False)
        print("done; gates", res["gates"]); return


if __name__ == "__main__":
    main(sys.argv[1])
