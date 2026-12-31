"""状态机版本 SM-1/2/3（设计 2.1，只报告）。

每个交易日按日初状态只走一个分支：
  灭：W = 1 且（T0 起）当日按时 → 开启，计数器 = 0；否则保持灭。
  亮：本候选所需输入齐全、（T0 起）当日按时、解除条件为真 → 计数器 + 1，达到天数则熄灯并清零
      （熄灯当日不检查开启）；条件为假或输入缺失/不按时 → 保持亮，计数器 = 0。
从 warmup_start（1997-01-02）起运行，初始灭、计数器 0；暖机期不要求收据，算法相同（L5 固定缺失）。
"""
from __future__ import annotations
import csv, json, os
import numpy as np
import pandas as pd

NAMES = ["SM1", "SM2", "SM3", "SM4"]
ANGLES = ["A1", "A2", "A3", "A4", "A5"]


def _to_ints(x: np.ndarray):
    """浮点数组 → (Python 整数列表, 公分母 D)：每个有限值精确等于 整数 / D（浮点数是二进制有理数）。NaN 记 None。"""
    rat = [None if np.isnan(v) else float(v).as_integer_ratio() for v in x]
    D = max([d for r in rat if r for d in [r[1]]], default=1)
    return [None if r is None else r[0] * (D // r[1]) for r in rat], D


def _prefix(ints, power=1):
    out, acc = [0], 0
    for v in ints:
        acc += 0 if v is None else v ** power
        out.append(acc)
    return out


def sm4_angles(df: pd.DataFrame, P: dict) -> tuple[pd.DataFrame, pd.DataFrame]:
    """SM-4 五个角度（R-sm2 设计 v1.1 第 2 节）：返回 (可用, 好转) 两个布尔表，列 A1–A5。
    各角度的可用性分别计算；窗口一律要求主日历上连续完整（min_periods = 窗长，不跳过缺失）。
    A1、A3、A4 的不等号**对每个可用日都按精确算术判断**（V1-B01、V2-B01）：把记录的浮点值（及按 log(C_t/C_t−1)
    计算的浮点收益）换成同一分母的整数，用整数前缀和精确求窗口和与平方和，交叉相乘比较；中位数取窗口的中间值后用
    有理数比较。不做量化，也不依赖浮点误差门槛。A2 按设计对差值 round(9)。"""
    from fractions import Fraction as F
    q = P["sm"]["SM4"]
    n = len(df)
    # A1：VIX < 含当日 w 日中位数（严格小于）
    v = df["vix_avail"]
    w = q["vix_window"]
    full = v.notna().astype(float).rolling(w, min_periods=w).sum().eq(w).to_numpy()
    vv = v.to_numpy(float)
    a1 = full & ~np.isnan(vv)
    g1 = np.zeros(n, dtype=bool)
    for i in np.where(a1)[0]:
        win = vv[i - w + 1:i + 1]
        if w % 2:
            g1[i] = vv[i] < np.partition(win, w // 2)[w // 2]
        else:
            part = np.partition(win, [w // 2 - 1, w // 2])
            g1[i] = 2 * F(vv[i]) < F(part[w // 2 - 1]) + F(part[w // 2])
    # A2：OAS_t − OAS_{t−k} ≤ 0（差值 round(9)，按设计）
    od = (df["oas_avail"] - df["oas_avail"].shift(q["oas_lookback"])).round(9)
    a2 = od.notna().to_numpy()
    g2 = a2 & (od <= 0).to_numpy()
    # A3：RV20 ≤ RV252（含等号）：比较样本方差，整数精确
    C = df["C"].to_numpy(float)
    r = np.full(n, np.nan)
    r[1:] = np.log(C[1:] / C[:-1])
    ri, _ = _to_ints(r)
    S1, S2 = _prefix(ri, 1), _prefix(ri, 2)
    okr = (~np.isnan(r)).astype(int)
    cnt = np.concatenate([[0], np.cumsum(okr)])
    ns, nl = q["rv_short"], q["rv_long"]
    a3 = np.zeros(n, dtype=bool); g3 = np.zeros(n, dtype=bool)
    for i in range(max(ns, nl) - 1, n):
        if cnt[i + 1] - cnt[i + 1 - ns] == ns and cnt[i + 1] - cnt[i + 1 - nl] == nl:
            a3[i] = True
            s1a, s2a = S1[i + 1] - S1[i + 1 - ns], S2[i + 1] - S2[i + 1 - ns]
            s1b, s2b = S1[i + 1] - S1[i + 1 - nl], S2[i + 1] - S2[i + 1 - nl]
            # var = (k·Σx² − (Σx)²) / (k(k−1))；交叉相乘（分母为正）
            g3[i] = (ns * s2a - s1a * s1a) * nl * (nl - 1) <= (nl * s2b - s1b * s1b) * ns * (ns - 1)
    # A4：收盘 > 含当日 k 日均值（严格大于）：k·C > Σ，整数精确
    k = q["sma"]
    ci, _ = _to_ints(C)
    SC = _prefix(ci, 1)
    okc = (~np.isnan(C)).astype(int)
    cc = np.concatenate([[0], np.cumsum(okc)])
    a4 = np.zeros(n, dtype=bool); g4 = np.zeros(n, dtype=bool)
    for i in range(k - 1, n):
        if cc[i + 1] - cc[i + 1 - k] == k:
            a4[i] = True
            g4[i] = k * ci[i] > SC[i + 1] - SC[i + 1 - k]
    m = df["mrA"] if "mrA" in df else pd.Series(np.nan, index=df.index)
    a5 = m.notna().to_numpy()
    g5 = a5 & (m == 0).to_numpy()
    A = pd.DataFrame(dict(A1=a1, A2=a2, A3=a3, A4=a4, A5=a5), index=df.index)
    G = pd.DataFrame(dict(A1=g1, A2=g2, A3=g3, A4=g4, A5=g5), index=df.index)
    return A, G


def release_inputs(df: pd.DataFrame, P: dict) -> dict:
    """每个候选的 (输入齐全, 条件) 两列布尔序列。df 列：n_lit, n_available, vix_avail, oas_avail, C, sma200。"""
    sp = P["sm"]
    out = {}
    # SM-1：亮灯数 = 0 且 n_available ≥ 4
    ok1 = df["n_available"].ge(4) & df["n_lit"].notna()
    out["SM1"] = (ok1, ok1 & df["n_lit"].eq(0))
    # SM-2：VIX < 含当日 252 日中位数（窗内任一缺失 → 缺失）；OAS − 20 日前 ≤ 0
    w = sp["SM2"]["vix_window"]
    v = df["vix_avail"]
    med = v.rolling(w, min_periods=w).median()          # 窗内有 NaN 时结果为 NaN（min_periods = 窗长）
    full = v.notna().astype(float).rolling(w, min_periods=w).sum().eq(w)
    od = (df["oas_avail"] - df["oas_avail"].shift(sp["SM2"]["oas_lookback"])).round(9)
    ok2 = full & med.notna() & v.notna() & od.notna()
    out["SM2"] = (ok2, ok2 & (v < med) & (od <= 0))
    # SM-3：C > SMA200 × 1.02
    ok3 = df["C"].notna() & df["sma200"].notna()
    out["SM3"] = (ok3, ok3 & (df["C"] > df["sma200"] * sp["SM3"]["mult"]))
    # SM-4：可用角度 ≥ n_available_min 且好转角度 ≥ n_good_min（R-sm2）；参数文件无 SM4 时（R-sm 复算旧参数）不计算
    if "SM4" not in sp:
        return out
    A, G = sm4_angles(df, P)
    na, ng = A.sum(axis=1), G.sum(axis=1)
    ok4 = na >= sp["SM4"]["n_available_min"]
    out["SM4"] = (ok4, ok4 & (ng >= sp["SM4"]["n_good_min"]))
    return out


def run_sm(df: pd.DataFrame, on_time: pd.Series, T0, P: dict) -> dict[str, pd.DataFrame]:
    """df 从 warmup_start 起的主日历；on_time 只对 t ≥ T0 有意义（之前视为满足）。
    返回各候选逐日 state(0/1)、counter、event('open'/'close'/'')。"""
    T0 = pd.Timestamp(T0)
    rel = release_inputs(df, P)
    res = {}
    W = df["W"].values
    ot = on_time.reindex(df.index, fill_value=False).values.astype(bool)
    after = (df.index >= T0)
    for name in [n for n in NAMES if n in P["sm"]]:
        need = P["sm"][name]["days"]
        ok, cond = rel[name][0].values, rel[name][1].values
        st, cnt = 0, 0
        S, Cn, Ev = [], [], []
        for i in range(len(df)):
            timely = (not after[i]) or ot[i]
            ev = ""
            if st == 0:
                if timely and W[i] == 1:
                    st, cnt, ev = 1, 0, "open"
            else:
                if ok[i] and timely and cond[i]:
                    cnt += 1
                    if cnt >= need:
                        st, cnt, ev = 0, 0, "close"
                else:
                    cnt = 0
            S.append(st); Cn.append(cnt); Ev.append(ev)
        res[name] = pd.DataFrame(dict(state=S, counter=Cn, event=Ev), index=df.index)
    return res


def cycles(st: pd.DataFrame, C: pd.Series, T0, T_R, T_M, P: dict) -> list[dict]:
    """循环报告（设计 2.1 报告定义表）。C 为结果价格（主日历）。"""
    idx = st.index
    pos = {d: i for i, d in enumerate(idx)}
    T0, T_R, T_M = pd.Timestamp(T0), pd.Timestamp(T_R), pd.Timestamp(T_M)
    opens = [d for d in idx[st["event"].eq("open").values]]
    closes = [d for d in idx[st["event"].eq("close").values]]
    out = []
    # T0 时已亮：左截尾
    if T0 in pos:
        i0 = pos[T0]
        prev_on = st["state"].iloc[i0 - 1] == 1 if i0 > 0 else False
        if prev_on and st["event"].iloc[i0] != "open":
            o = max([d for d in opens if d < T0], default=None)
            c = min([d for d in closes if d >= T0], default=None)
            out.append(dict(kind="左截尾", open=str(o.date()) if o is not None else None,
                            close=str(c.date()) if c is not None and c <= T_R else None))
    fl = P["sm"]["flicker_len"]; pw = P["sm"]["post_window"]
    Cv = C.reindex(idx)
    for o in opens:
        if not (T0 <= o <= T_R):
            continue
        c = min([d for d in closes if d > o], default=None)
        io = pos[o]
        hw = Cv.iloc[max(0, io - 251):io + 1]
        # 开启时回撤：含开启日的 252 日窗须完整，否则不可确认（不把不完整窗当完整窗，I1-I01）
        dd_open = float(1 - Cv.iloc[io] / hw.max()) if len(hw) == 252 and hw.notna().all() else "不可确认"
        r = dict(kind="纳入", open=str(o.date()), dd_at_open=dd_open)
        if c is None or c > T_M:
            r.update(kind="右截尾", close=None, days_so_far=int(pos[T_R] - io) if T_R in pos else None)
            out.append(r); continue
        if c > T_R:
            r.update(kind="记录期后解除", close=str(c.date()), length=int(pos[c] - io))
            out.append(r); continue
        ic = pos[c]
        cyc = Cv.iloc[io:ic + 1]
        post = Cv.iloc[ic + 1:ic + 1 + pw]
        r.update(close=str(c.date()), length=int(ic - io), flicker=bool(ic - io < fl))
        if cyc.notna().all():
            low = cyc.min()
            r.update(cycle_low=float(low), rebound_at_close=float(Cv.iloc[ic] / low - 1))
        else:                                        # 循环内有缺价：低点可能更低，不能当作已知
            low = None
            r.update(cycle_low="不可确认（循环内缺价）", rebound_at_close="不可确认（循环内缺价）")
        if len(post) == pw and post.notna().all() and not pd.isna(Cv.iloc[ic]):
            mn = post.min()
            r["post_maxdd"] = float(max(0.0, 1 - mn / Cv.iloc[ic]))
            # 同窗口内峰谷回撤：只在熄灯后第 1–60 日之内（不含熄灯日）
            r["post_peak_to_trough"] = float((1 - post / post.cummax()).max())
            r["new_low_after_close"] = bool(mn < low) if low is not None else "不可确认（循环内缺价）"
        else:
            r["post_maxdd"] = r["post_peak_to_trough"] = r["new_low_after_close"] = "未成熟或缺价"
        out.append(r)
    return out


def time_on_share(st: pd.DataFrame, T0, T_R, S_f=None) -> dict:
    m = (st.index >= pd.Timestamp(T0)) & (st.index <= pd.Timestamp(T_R))
    out = dict(all_days=float(st["state"][m].mean()) if m.any() else None)
    if S_f is not None and len(S_f):
        out["in_S_f"] = float(st["state"].reindex(S_f).mean())
    return out


# ---------------------------------------------------------------- 派生台账
LEDGER = "sm_forward.csv"
FRAME_COLS = ["W", "n_lit", "n_available", "vix_avail", "oas_avail", "C", "sma200", "mrA"]   # T0 起只取载荷值的列


def build_frame(env, engine, RP, store, cal, payloads: list[dict], upto_date: str, upto=None) -> pd.DataFrame:
    """暖机（seed + 首次取值）计算的逐日值，再用各日载荷中的数值覆盖（窗口取各日载荷记录的数值）。
    upto：暖机输入的版本边界（T0 冻结时刻，I1-I04）；缺省（None）即取 T0 冻结时刻（T0 日 input_cutoff）。
    T0 起的各列一律先置缺失，只由各日载荷填入：没有载荷的交易日（例如评价时某次休市登记无效、该日成为交易日）
    在窗口中为缺失，不保留 compute_day 用 T0 前快照映射出的值（R-sm2 Gemini R1-B01）。"""
    from .daily import compute_day
    from .timeutil import at_et
    if upto is None:
        upto = at_et(env.params["T0"], env.params["input_cutoff"])
    df = compute_day(env, engine, RP, store, cal, upto_date, upto)
    df = df[df.index >= pd.Timestamp(env.params["warmup_start"])].copy()
    df = df.rename(columns={"A": "n_available", "n": "n_lit"})
    # SM-4 的 A5：T0 前为暖机 A（导出 v2.0 信号 + 前瞻文件暖机行，T0 冻结时刻之前取得，同评价 assemble）；
    # T0 起只用各日载荷实际采用的 mr_A（缺失、迟到、失效 → 缺失）
    from .mr import warmup_levels
    T0 = pd.Timestamp(env.params["T0"])
    wA, _ = warmup_levels(env.mr_file, T0, upto, env.params["mr"])
    sA = store.seed["mr"]
    obsA = (pd.concat([sA, wA[wA.index > sA.index.max()]]) if len(wA) else sA) if len(sA) else wA
    mA = engine.map_external(obsA, df.index, 0, RP["max_age"]) if len(obsA) else pd.Series(np.nan, index=df.index)
    df["mrA"] = mA.where(df.index < T0)
    for col in FRAME_COLS:                              # T0 起只取载荷值（列不存在则建为缺失）
        df[col] = (df[col] if col in df else pd.Series(np.nan, index=df.index)).where(df.index < T0)
    for p in payloads:
        d = pd.Timestamp(p["date"])
        if d not in df.index:
            continue
        for col, key in (("W", "W"), ("n_lit", "n_lit"), ("n_available", "n_available"), ("vix_avail", "vix_avail"),
                         ("oas_avail", "oas_avail"), ("C", "spx_close"), ("sma200", "sma200"), ("mrA", "mr_A")):
            v = p.get(key)
            df.at[d, col] = np.nan if v is None else float(v)
    return df


def _ledger_prefix(path, pays, hashes):
    """先核对台账，再做可容错的派生计算。空文件仍由写入端补表头。"""
    from .fsio import LocalStoreError

    written = {}
    try:
        stream = open(path, encoding="utf-8", newline="")
    except FileNotFoundError:
        return written
    try:
        with stream:
            rows = csv.DictReader(stream, strict=True)
            if rows.fieldnames is None:
                return written
            if any(rows.fieldnames.count(k) != 1 for k in ("date", "payload_hash", "on_time_local")):
                raise LocalStoreError(f"{path} 台账必要列缺失或重复")
            for i, row in enumerate(rows):
                if (i >= len(pays) or row["date"] != pays[i]["date"]
                        or row["payload_hash"] != hashes[pays[i]["date"]] or row["on_time_local"] is None):
                    raise LocalStoreError(f"{path} 第 {rows.line_num} 行与载荷前缀不符或缺字段")
                written[row["date"]] = row["on_time_local"] == "True"
    except (UnicodeError, csv.Error) as exc:
        raise LocalStoreError(f"{path} 台账解析失败") from exc
    return written


def update_ledger(env, engine, RP, store, cal, trust=None, compromised=None):
    """派生台账只追加**已定稿**的日子（Gemini-B4）：某日按时预判为真，或**可信地证明**已过该日存证期限才写入；
    按日期顺序写到第一个未定稿日为止，之后的日子留待下次运行。网站以 ledger_pending 显示尚未写入台账的日子。
    "已过期限"不看本机墙钟（v8R5-B02：校时之后墙钟可能跳变），也不看载荷的日期标签（日期来自本机时钟，本机日期错
    一天时"更晚日期"的载荷的校时令牌可能就签发在本日 19:00 之前）：须存在任一载荷（不限日期），其 start 或 freeze
    校时令牌按保存文件复核通过，且令牌的可信下界 genTime − accuracy（clockcheck.trusted_lower_bound）严格晚于
    本日存证期限（attest_deadline，19:00 ET）。补写日载荷所带的校时记录不在其日期的目录下，复核不通过、不提供证据，
    由当次运行日的载荷提供。
    台账只追加、自身轨迹须连续（R-sm2 Gemini R1-I01）：传给 run_sm 的按时序列中，**已写入台账的日期固定使用台账
    记录的 on_time_local**（"True" → 真，其余含空值 → 假，与当时 run_sm 把未判定按 False 处理一致），未写入的日期用
    本次 local_on_time 的结果；新写行的 on_time_local 仍记本次结果。这样事后登记的 TSA 泄露不会让新追加行与已写行
    前后矛盾（例如没有 close 事件却从 1 变 0）。**适用范围**：只在主日历不变时成立；若泄露登记使某次非计划休市登记
    失效、该日重新进入主日历（多为无载荷的缺失日），从头重算的窗口与计数会与已写行不同，仍可能出现无事件的跳变
    （ChatGPT v8R8-I01，实现说明 R16）。
    泄露登记事后更新导致的改判以正式评价为准（实现说明 R9）：正式评价 evaluate.sm_report 用其自身的按时判定从头
    重算，不读本台账，不受此处固定的影响；台账只保证自身轨迹连续。"""
    from . import payload as PL, ontime
    from .daily import load_trust
    P = env.params
    lines = PL.read_lines(env.data_dir)
    pays = [json.loads(line) for line in lines]
    hashes = {pay["date"]: PL._h(line) for pay, line in zip(pays, lines)}
    p = os.path.join(env.data_dir, LEDGER)
    written = _ledger_prefix(p, pays, hashes)
    if not pays:
        return
    roots, inter = trust if trust else load_trust(env)
    ot = ontime.local_on_time(env.data_dir, P, roots, inter, compromised)
    from .timeutil import at_et
    df = build_frame(env, engine, RP, store, cal, pays, pays[-1]["date"], upto=at_et(P["T0"], P["input_cutoff"]))
    from .receipts import _writer
    have = set(written)
    on = pd.Series({pd.Timestamp(k): bool(v) for k, v in {**ot, **written}.items()}, dtype=bool)
    res = run_sm(df, on, P["T0"], P)
    cols = ["date", "payload_hash", "on_time_local"] + [f"{n}_{k}" for n in NAMES for k in ("state", "counter", "event")] \
        + ["SM4_angles", "SM4_n_available", "SM4_n_good"]
    A4, G4 = sm4_angles(df, P) if "SM4" in P["sm"] else (pd.DataFrame(), pd.DataFrame())
    w = _writer(p, cols)
    from . import clockcheck as CK
    lb_cache = {}                                   # (载荷日期, 阶段) → 校时令牌真实签发时刻的可信下界（或 None）
    latest = []                                     # 全部载荷中可信下界的最大值（首次需要时计算一次）

    def max_lower_bound():
        if not latest:
            best = None
            for q in pays:
                cc = q.get("clock_check") or {}
                for ph in ("start", "freeze"):
                    k = (q["date"], ph)
                    if k not in lb_cache:
                        lb_cache[k] = CK.trusted_lower_bound(env.data_dir, q["date"], cc.get(ph), P, roots, inter,
                                                             compromised)
                    if lb_cache[k] is not None and (best is None or lb_cache[k] > best):
                        best = lb_cache[k]
            latest.append(best)
        return latest[0]

    def past_deadline(d):
        lb = max_lower_bound()
        return lb is not None and lb > at_et(d, P["attest_deadline"])
    for pl in pays:
        d = pl["date"]
        if d in have:
            continue
        if not (ot.get(d) is True or past_deadline(d)):
            break                                   # 未定稿：本日及之后留待下次运行（保持连续前缀）
        t = pd.Timestamp(d)
        row = dict(date=d, payload_hash=hashes[d], on_time_local=ot.get(d))
        for n in NAMES:
            row[f"{n}_state"] = int(res[n].at[t, "state"]); row[f"{n}_counter"] = int(res[n].at[t, "counter"])
            row[f"{n}_event"] = res[n].at[t, "event"]
        if t in A4.index:                         # 逐日诊断：每角度 1 = 好转、0 = 未好转、- = 缺失
            row["SM4_angles"] = " ".join(("1" if G4.at[t, a] else "0") if A4.at[t, a] else "-" for a in ANGLES)
            row["SM4_n_available"] = int(A4.loc[t].sum()); row["SM4_n_good"] = int(G4.loc[t].sum())
        w.writerow(row)
