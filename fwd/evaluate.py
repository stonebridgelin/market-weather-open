"""到期评价（设计 5，一次性）与 252 日运行报告（只报运行完整性，不算表现）。

唯一流程（5.2）：各系统取载荷值 → 不按时的日子先置缺失 → 在"已按时承诺状态序列"上按缺失透明规则识别
全日历新亮（暖机状态参与）→ 只保留 t ≥ T0 且 t ∈ S_f 的新亮 → 60 日聚类。
"""
from __future__ import annotations
import json, os
import numpy as np
import pandas as pd
from . import payload as PL, ontime, publish as PB, sm as SM
from .cal import Calendar
from .compute import pu_series
from .config import Env, import_engine

SYSTEMS = ["W", "W3", "S1", "A", "B", "PU", "PU_B"]


def horizons(cal: Calendar, P: dict) -> dict:
    T0 = pd.Timestamp(P["T0"])
    T_R = cal.offset(T0, P["record_days"])                  # T0 起第 504 个交易日（含 T0）
    T_M = cal.offset(T_R, P["maturity_days"] + 1)           # T_R 之后第 60 个交易日
    T_ops = cal.offset(T0, P["ops_report_day"])
    return dict(T0=T0, T_R=T_R, T_M=T_M, T_ops=T_ops)


def safe_labels(engine, C: pd.Series, h: int, drop: float) -> pd.Series:
    """engine.labels（冻结），另把当日价缺失或未来 h 日窗口含缺失的日子置为缺失
    （engine 在窗口含 NaN 时会给出 0，这里不把缺失当作"未出事"）。"""
    E = engine.labels(C, h, drop)
    v = C.values
    bad = np.zeros(len(v), dtype=bool)
    for i in range(len(v)):
        if np.isnan(v[i]) or i + h >= len(v) or np.isnan(v[i + 1:i + 1 + h]).any():
            bad[i] = True
    return E.where(~bad)


def k8(F: list, E: pd.Series, vix: pd.Series, S: pd.Index, edges: list[float]) -> dict:
    """K8：分档 (−∞,15) [15,20) [20,25) [25,30) [30,∞)；q_b = S_f 中该档 E 均值。"""
    def b(x):
        return int(np.searchsorted(edges, x, side="right"))   # 20 → [20,25) 档
    vb = vix.reindex(S).map(b)
    eS = E.reindex(S)
    q = {}
    for k in range(len(edges) + 1):
        m = vb == k
        q[k] = float(eS[m].mean()) if m.any() else None
    if not F:
        return dict(K8="无观察", actual="无观察", bins_q=q)
    exp, miss = 0.0, 0
    for f in F:
        qb = q.get(b(vix[f]))
        if qb is None:
            miss += 1
        else:
            exp += qb
    return dict(K8=exp, actual=float(E.reindex(F).sum()), bins_q=q, firsts_without_bin_rate=miss)


def system_eval(engine, X: pd.Series, E: pd.Series, S: pd.Index, C: pd.Series, eps: pd.DataFrame, T0, T_R,
                vix: pd.Series, P: dict, RP: dict) -> dict:
    master = X.index
    pos = pd.Series(np.arange(len(master)), index=master)
    N = engine.new_alarms(X)
    inS = pd.Series(False, index=master); inS[S] = True
    scored = master[(N & inS & (master >= T0)).values]
    firsts = list(master[engine.clusters([int(pos[d]) for d in scored], RP["cluster_gap"])])
    k1k = int((E.reindex(firsts) == 1).sum()); k1n = len(firsts)
    out = dict(n_S=len(S), K0=float(E.reindex(S).mean()) if len(S) else None, n_scored_new=len(scored),
               n_cluster_firsts=k1n, cluster_firsts=[str(d.date()) for d in firsts],
               K1=(k1k / k1n) if k1n else "无观察", K1_hits=k1k,
               K1_CI_indep_binom=engine.clopper_pearson(k1k, k1n))
    e_all = E.reindex(scored)
    out["K1_all_scored_new_unclustered"] = float((e_all == 1).mean()) if len(scored) else "无观察"
    rows = []
    if eps is None:                                    # 结果价格有未补齐的缺口：事件表不可确认（I1-B05）
        out.update(episodes="不可计算（结果价格缺口未补齐）", K2="不可计算", K3_median="不可计算", K3_mean="不可计算",
                   K3_unfinished="不可计算")
        sel = None
    else:
        sel = eps[(eps.first_trigger >= T0) & (eps.first_trigger <= T_R)] if len(eps) else eps
    sp = [int(pos[d]) for d in scored]
    for _, ev in ([] if sel is None else sel.iterrows()):
        lo = max(int(pos[T0]), ev.peak_i - RP["k2_pre"]); hi = ev.trough_i
        inwin = [p for p in sp if lo <= p <= hi]
        r = dict(peak=str(ev.peak.date()), first_trigger=str(ev.first_trigger.date()), trough=str(ev.trough.date()),
                 maxdd=float(ev.maxdd), unfinished=bool(ev.unfinished), caught=bool(inwin))
        if inwin:
            f = inwin[0]
            r["first_alarm"] = str(master[f].date())
            r["stage"] = "高点前" if f < ev.peak_i else ("高点至触发" if f < ev.first_i else "触发至低点")
            cp, cl, cf = ev.peak_close, ev.trough_close, C.iloc[f]
            r["done_share"] = float(min(1, max(0, (cp - cf) / (cp - cl)))) if cp != cl else None
        rows.append(r)
    if sel is not None:
        out["episodes"] = rows
        out["K2"] = (sum(r["caught"] for r in rows) / len(rows)) if rows else "无观察"
        ds = [r["done_share"] for r in rows if r["caught"] and not r["unfinished"] and r.get("done_share") is not None]
        out["K3_median"] = float(np.median(ds)) if ds else "无观察"
        out["K3_mean"] = float(np.mean(ds)) if ds else "无观察"
        out["K3_unfinished"] = [r["done_share"] for r in rows if r["caught"] and r["unfinished"]]
    xs = X.reindex(S)
    out["K4"] = float((xs == 1).mean()) if len(S) else "无观察"
    fa = [d for d in firsts if E[d] == 0]
    out["K5"] = (len(fa) / (len(S) / 252)) if len(S) else "无观察"
    out["K5_by_year"] = {int(k): int(v) for k, v in pd.Series([d.year for d in fa], dtype=int).value_counts().sort_index().items()}
    out["K5_all_scored_new_by_year"] = {int(k): int(v) for k, v in
                                        pd.Series([d.year for d in scored], dtype=int).value_counts().sort_index().items()}
    nxt = (C.shift(-1) / C - 1).reindex(S)
    lr = np.log(C.shift(-1) / C).reindex(S)
    k6 = {}
    for st in (1, 0):
        m = (xs == st) & nxt.notna()
        k6[f"state{st}"] = dict(days=int(m.sum()), mean_next_ret=float(nxt[m].mean()) if m.any() else None,
                                sum_log_ret=float(lr[m].sum()))
    out["K6"] = k6
    out["K7"] = engine.k7_phase(X, E, S, RP["cluster_gap"], real_k1=out["K1"] if isinstance(out["K1"], float) else None)
    out["K8"] = k8(firsts, E, vix, S, P["k8_edges"])
    out["_firsts"] = firsts
    return out


def medium_eval(engine, X, E5, S, C, eps5, T0, T_R, vix, P, RP, firsts) -> dict:
    big = P["medium"]["big"]
    k1k = int((E5.reindex(firsts) == 1).sum())
    base = system_eval(engine, X, E5, S, C, eps5, T0, T_R, vix, P, RP)
    groups = {}
    if not isinstance(base["episodes"], list):
        return dict(K0_5=base["K0"], K1_5=(k1k / len(firsts)) if firsts else "无观察", K1_5_hits=k1k,
                    K2_5="不可计算", K3_5_median="不可计算", K8_5=k8(firsts, E5, vix, S, P["k8_edges"]),
                    episodes_5=base["episodes"], groups="不可计算")
    # 恰好 10% 归入 ≥ 10% 组：比较前 round(9)，消除 1 − 90/100 = 0.0999…98 这类浮点误差
    for name, cond in (("5-10", lambda m: round(m, 9) < big), (">=10", lambda m: round(m, 9) >= big)):
        ev = [e for e in base["episodes"] if cond(e["maxdd"])]
        groups[name] = dict(n=len(ev), caught=sum(e["caught"] for e in ev),
                            K2_5=(sum(e["caught"] for e in ev) / len(ev)) if ev else "无观察")
    return dict(K0_5=base["K0"], K1_5=(k1k / len(firsts)) if firsts else "无观察", K1_5_hits=k1k,
                K2_5=base["K2"], K3_5_median=base["K3_median"], K8_5=k8(firsts, E5, vix, S, P["k8_edges"]),
                episodes_5=base["episodes"], groups=groups)


def upgrade_W(r: dict) -> dict:
    """5.3 预先登记的升级规则（只对 W）。"""
    n1, K1, K0, K8v, K2 = r["n_cluster_firsts"], r["K1"], r["K0"], r["K8"], r["K2"]
    checks = dict(firsts_ge_8=n1 >= 8,
                  lift=isinstance(K1, float) and K0 is not None and K1 >= 1.5 * K0,
                  beats_k8=isinstance(K8v["K8"], float) and K8v["actual"] > K8v["K8"],
                  k2=(isinstance(K2, float) and K2 >= 0.8) if isinstance(r["episodes"], list) and r["episodes"] else None)
    if not isinstance(r["episodes"], list):
        verdict = "结果价格缺口未补齐，未能评价"
    elif not r["episodes"]:
        verdict = "报到无法评价，不升级"
    elif all(checks.values()):
        verdict = "本期达到预先登记的候选条件，真实效果仍不确定"
    elif n1 < 8 or not isinstance(K1, float):
        verdict = "样本或覆盖不足，未能评价"
    else:
        verdict = "可计算但未达标"
    return dict(checks=checks, verdict=verdict)


def assemble(env: Env, engine, RP, store, cal, pays: list[dict], ot: dict, H: dict, fill_prices=None,
             t0_cut=None, price_cutoff=None):
    """主日历上的各系统（已按时承诺序列）、结果价格、VIX、mr。
    - 暖机状态（T0 前）只用 T0 冻结时刻已经取得的观测（t0_cut，I1-I04），之后才首次取得的旧观测不改写 T0 前态；
    - 结果价格（I1-B05）：载荷中的当日收盘 → 首次取到的 Yahoo 值（截至 price_cutoff，即 T_M 后第 5 个交易日，
      自动补价并标注）→ 外部补价文件（须带取得时刻，且不晚于 price_cutoff）；仍缺则保持缺失并报告。"""
    from .daily import compute_day
    P = env.params
    T0, T_M = H["T0"], H["T_M"]
    df = compute_day(env, engine, RP, store, cal, str(T_M.date()), t0_cut)
    master = df.index
    # 暖机期 A：v2.0 导出信号（≤ seed_end）+ market-risk 前瞻文件的暖机行（2026-09-28 起、T0 前）；B 只有后者
    from .mr import warmup_levels
    wA, wB = warmup_levels(env.mr_file, T0, t0_cut, P["mr"])
    sA = store.seed["mr"]
    obsA = (pd.concat([sA, wA[wA.index > sA.index.max()]]) if len(wA) else sA) if len(sA) else wA
    mapA = engine.map_external(obsA, master, 0, RP["max_age"]) if len(obsA) else pd.Series(np.nan, index=master)
    mapB = engine.map_external(wB, master, 0, RP["max_age"]) if len(wB) else pd.Series(np.nan, index=master)
    sysdf = pd.DataFrame(index=master, dtype=float)
    pre = master < T0
    sysdf["W"] = df["W"].where(pre); sysdf["W3"] = df["W3"].where(pre); sysdf["S1"] = df["S1"].where(pre)
    sysdf["A"] = (mapA >= 1).astype(float).where(mapA.notna() & pre)
    sysdf["B"] = (mapB >= 1).astype(float).where(mapB.notna() & pre)
    sysdf["PU"] = pu_series(mapA.where(pre), df).where(pre)
    sysdf["PU_B"] = pu_series(mapB.where(pre), df).where(pre)
    vix = df["vix_avail"].where(pre)
    mrA = pd.Series(np.nan, index=master); mrB = pd.Series(np.nan, index=master)
    C = df["C"].where(pre)
    price_src = pd.Series("", index=master)
    price_src[pre] = "种子/首次取值"
    price_at = {}                                  # 每个采用价格的取得时刻（I2-B03）
    from .timeutil import parse_iso as _pi
    for p in pays:
        d = pd.Timestamp(p["date"])
        if d not in master or d < T0:
            continue
        sp = p["inputs"]["spx"]
        if sp.get("observation_date") == p["date"] and p.get("spx_close") is not None and sp.get("received_at") \
                and (price_cutoff is None or _pi(sp["received_at"]) <= price_cutoff):
            C[d] = p["spx_close"]; price_src[d] = "载荷"; price_at[d] = sp["received_at"]
        if not ot.get(p["date"], False):
            continue                               # 不按时：系统状态保持缺失
        for k in ("W", "W3", "S1", "PU"):
            sysdf.at[d, k] = np.nan if p.get(k) is None else float(p[k])
        sysdf.at[d, "PU_B"] = np.nan if p.get("PU_B") is None else float(p["PU_B"])
        sysdf.at[d, "A"] = np.nan if p.get("mr_A") is None else float(p["mr_A"] >= 1)
        sysdf.at[d, "B"] = np.nan if p.get("mr_B") is None else float(p["mr_B"] >= 1)
        mrA[d] = np.nan if p.get("mr_A") is None else p["mr_A"]
        mrB[d] = np.nan if p.get("mr_B") is None else p["mr_B"]
        vix[d] = np.nan if p.get("vix_avail") is None else p["vix_avail"]
    # 结果价格自动补价：首次取到的 Yahoo 收盘（截至 price_cutoff）
    fs, fsrc = store.first_seen("spx", price_cutoff)
    for d in master[(master >= T0) & C.isna().values]:
        if d in fs.index and not pd.isna(fs[d]):
            C[d] = float(fs[d]); price_src[d] = "首次取值补价"; price_at[d] = fsrc[d]["received_at"]
    # 外部补价文件：只用取得时刻不晚于 price_cutoff 的行
    if fill_prices is not None and len(fill_prices):
        fp = fill_prices
        if price_cutoff is not None:
            from .timeutil import parse_iso
            fp = fp[[parse_iso(str(x)) <= price_cutoff for x in fp["received_at"]]]
        fpi = fp.set_index("date")
        for d in master[(master >= T0) & C.isna().values]:
            if d in fpi.index and not pd.isna(fpi.loc[d, "close"]):
                C[d] = float(fpi.loc[d, "close"]); price_src[d] = "补价文件"; price_at[d] = str(fpi.loc[d, "received_at"])
    price_src[(master >= T0) & C.isna().values] = "缺价"
    return dict(master=master, df=df, sys=sysdf, C=C, price_src=price_src, price_at=price_at, vix=vix, mrA=mrA, mrB=mrB)


def public_calendar(env: Env, sha: str | None, trust=None, compromised=None):
    """评价唯一日历（设计补充 C1）：有公开评价基准时，用该提交中的完整登记文件与证据做有效性检查；
    没有时（只在测试与本地预判）用本地登记。返回 (Calendar, 报告)。"""
    from .daily import load_trust
    from . import closures as CL
    roots, inter = trust if trust else load_trust(env)
    if env.site_dir and sha:
        shut, rep = CL.public_valid(env.site_dir, sha, env.params, roots, inter, compromised)
    else:
        shut, probs = CL.local_valid(env.params, roots, inter, compromised=compromised)
        rep = dict(source="local", problems=probs)
    return Calendar.load(shut=shut), dict(rep, valid=sorted(shut))


TRUST_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "trust")
COMPROMISED_NAME = "compromised.json"          # 位于 TRUST_DIR 下，随 trust/ 清单一起登记


def parse_compromised(raw: bytes, P: dict) -> dict:
    """解析并校验泄露登记字节（I5-I01）：JSON 对象；键须为已登记的 TSA 服务名；值须为带时区的 ISO 时点。"""
    import datetime as _dt
    try:
        d = json.loads(raw.decode("utf-8"))
    except Exception as e:
        raise RuntimeError(f"trust/compromised.json 不是有效的 UTF-8 JSON：{e}")
    if not isinstance(d, dict):
        raise RuntimeError("trust/compromised.json 须为 {服务名: 泄露时点} 的对象")
    names = {s["name"] for s in P["tsa"]}
    for k, v in d.items():
        if k not in names:
            raise RuntimeError(f"trust/compromised.json 的服务名 {k!r} 不在登记的 TSA 服务 {sorted(names)} 中")
        try:
            t = _dt.datetime.fromisoformat(v) if isinstance(v, str) else None
        except ValueError:
            t = None
        if t is None or t.tzinfo is None:
            raise RuntimeError(f"trust/compromised.json 中 {k} 的泄露时点 {v!r} 须为带时区的 ISO 时点")
    return d


def load_compromised(P: dict, path: str | None = None) -> tuple[dict, str | None]:
    """已公布的 TSA 密钥泄露登记：只读一次原字节，解析与哈希都来自这同一份字节（I5-B01）。
    返回 (登记, 字节 SHA-256)；文件不存在 → ({}, None)。"""
    import hashlib
    path = path or os.path.join(TRUST_DIR, COMPROMISED_NAME)
    if not os.path.exists(path):
        return {}, None
    with open(path, "rb") as f:
        raw = f.read()
    return parse_compromised(raw, P), hashlib.sha256(raw).hexdigest()


def trust_manifest() -> dict:
    """fwd/trust/ 下全部文件（根证书、中间证书、泄露登记）的 SHA-256，键为相对路径。"""
    from .config import sha256_file
    out = {}
    if os.path.isdir(TRUST_DIR):
        for dp, _, fns in os.walk(TRUST_DIR):
            for fn in sorted(fns):
                q = os.path.join(dp, fn)
                out[os.path.relpath(q, TRUST_DIR).replace(os.sep, "/")] = sha256_file(q)
    return out


def resolve_context(env: Env, site_dir: str | None, ref: str = "origin/main", trust=None, compromised=None) -> dict:
    """评价上下文（I4-B01）：公开评价基准 SHA、信任材料、泄露登记、唯一日历与期限只解析一次，
    期限检查、评价正文、状态机、按时判定与运行报告全部使用这同一份上下文，不再各自重建。
    版本绑定（I5-B01）：读取信任材料与泄露登记前后各取一次 trust/ 清单，两者须相同；泄露登记的解析
    与哈希来自同一份字节，且须等于清单中的该文件哈希。上下文记录实际读取版本，出具前再与输入清单核对。"""
    from .daily import load_trust
    tm0 = trust_manifest()
    roots, inter = trust if trust else load_trust(env)
    if compromised is None:
        compromised, csha = load_compromised(env.params)
        csrc = "file"
    else:
        compromised, csha, csrc = dict(compromised), None, "injected"
    tm1 = trust_manifest()
    if tm0 != tm1:
        raise RuntimeError("读取信任材料或泄露登记期间 fwd/trust/ 发生变化，请重新运行")
    if csrc == "file" and tm1.get(COMPROMISED_NAME) != csha:
        raise RuntimeError("泄露登记的解析版本与 fwd/trust/ 清单不一致，请重新运行")
    sha = PB.git(site_dir, "rev-parse", "--verify", ref + "^{commit}", check=False).stdout.strip() if site_dir else None
    if site_dir and not sha:
        raise RuntimeError(f"无法解析公开仓库评价基准 {ref}")
    cal, clo = public_calendar(env, sha, (roots, inter), compromised)
    return dict(sha=sha, roots=roots, inter=inter, compromised=compromised, cal=cal, clo=clo,
                H=horizons(cal, env.params), trust_manifest=tm1, compromised_sha256=csha,
                compromised_source=csrc, trust_source="injected" if trust else "file")


def evaluate(env: Env, site_dir: str | None, fill_prices: pd.Series | None = None, compromised=None,
             with_medium: bool = True, with_sm: bool = True, trust=None, ref: str = "origin/main",
             ctx: dict | None = None) -> dict:
    from .store import Store, SnapshotIndex, load_seed
    P = env.params
    engine, run_mod = import_engine(P)
    RP = run_mod.PARAMS
    if ctx is None:
        ctx = resolve_context(env, site_dir, ref, trust, compromised)
    elif compromised is not None or trust is not None:
        raise RuntimeError("已给出评价上下文时不得另传 trust/compromised（避免两套口径）")
    sha, roots, inter, compromised = ctx["sha"], ctx["roots"], ctx["inter"], ctx["compromised"]
    cal, clo, H = ctx["cal"], ctx["clo"], ctx["H"]
    T0, T_R, T_M = H["T0"], H["T_R"], H["T_M"]
    store = Store(load_seed(env.data_dir, P["seed_end"]), SnapshotIndex(env.data_dir), P["seed_end"])
    dl = PB.day_list_history(site_dir, sha, P["site_repo"]["attest_dir"]) if site_dir else None
    otl = ontime.evaluate_on_time(env.data_dir, P, dl, roots, inter, compromised)
    ot = {r["date"]: r["on_time"] for r in otl}
    pays = PL.load(env.data_dir)
    from .timeutil import parse_iso, at_et
    # 暖机版本边界固定为 T0 当日输入截止（I2-I01）：漏跑 T0 时也不因补写日而放宽"当时可得"
    t0_cut = at_et(T0.date(), P["input_cutoff"])
    price_cutoff = at_et(cal.offset(T_M, P["result_price_extra_days"] + 1).date(), "23:59:59")
    A = assemble(env, engine, RP, store, cal, pays, ot, H, fill_prices, t0_cut=t0_cut, price_cutoff=price_cutoff)
    master, C = A["master"], A["C"]
    Cm = C[master <= T_M]
    E = safe_labels(engine, Cm, RP["label_h"], RP["label_drop"]).reindex(master)
    rng = (master >= T0) & (master <= T_R)
    payd = {p["date"]: p for p in pays}
    excl = {}
    S = []
    for d in master[rng]:
        ds = str(d.date()); why = []
        if not ot.get(ds, False):
            why.append("不按时" if ds in payd else "无载荷")
        s = A["sys"].loc[d]
        if pd.isna(s["W"]) or pd.isna(s["S1"]):
            why.append("W/S1 缺失")
        if pd.isna(A["mrA"][d]) or pd.isna(A["mrB"][d]):
            why.append("mr_A/mr_B 缺失")
        if pd.isna(A["vix"][d]):
            why.append("VIX 缺失")
        if pd.isna(E[d]):
            why.append("标签未成熟或不可计算")
        if why:
            excl[ds] = why
        else:
            S.append(d)
    S = pd.DatetimeIndex(S)
    # 事件：在完整主日历上运行，不压缩缺价日（I1-B05）。从 T0 前 252 个交易日到 T_M 之间仍有缺价 → 事件表不可确认
    i0 = max(0, int(np.searchsorted(master, T0)) - RP["H_window"])
    win = Cm.iloc[i0:]
    gaps = [str(d.date()) for d in win.index[win.isna().values]]
    first_valid = Cm.first_valid_index()
    Cc = Cm[Cm.index >= first_valid]
    eps = None if gaps else _eps_positions(engine.episodes(Cc, RP), master)
    res = dict(horizons={k: str(v.date()) for k, v in H.items()}, n_days=int(rng.sum()), n_S_f=len(S),
               excluded=excl, on_time=otl, raw_base_rate_all_matured=float(E[rng].mean()) if E[rng].notna().any() else None,
               price_sources={k: int(v) for k, v in A["price_src"][rng].value_counts().items()},
               price_gaps=gaps, price_version_cutoff=price_cutoff.isoformat(), warmup_version_cutoff=t0_cut.isoformat(),
               price_provenance={str(d.date()): dict(source=A["price_src"][d], received_at=A["price_at"].get(d))
                                 for d in master[(master >= T0) & (master <= T_M)]},
               day_list_conflicts=dl["conflicts"] if dl else "未检查", calendar_closures=clo, site_commit=sha,
               tsa_compromised_used=compromised, tsa_compromised_source=ctx["compromised_source"],
               tsa_compromised_sha256=ctx["compromised_sha256"], trust_source=ctx["trust_source"])
    res["coverage_on_time_by_system"] = {k: float(A["sys"][k][rng].notna().mean()) for k in SYSTEMS}
    firsts = {}
    for k in SYSTEMS:
        r = system_eval(engine, A["sys"][k], E, S, C, eps, T0, T_R, A["vix"], P, RP)
        firsts[k] = r.pop("_firsts")
        res[k] = r
    res["upgrade_W"] = upgrade_W(res["W"])
    if with_medium:
        E5 = safe_labels(engine, Cm, RP["label_h"], P["medium"]["label_drop"]).reindex(master)
        P5 = dict(RP, ep_on=P["medium"]["ep_on"], ep_off=P["medium"]["ep_off"])
        eps5 = None if gaps else _eps_positions(engine.episodes(Cc, P5), master)
        res["medium_5_4"] = {k: medium_eval(engine, A["sys"][k], E5, S, C, eps5, T0, T_R, A["vix"], P, RP, firsts[k])
                             for k in SYSTEMS}
    if with_sm:
        res["state_machines"] = sm_report(env, engine, RP, store, cal, pays, ot, H, A, E, S, eps, P, t0_cut)
    return res


def _eps_positions(eps: pd.DataFrame, master: pd.DatetimeIndex) -> pd.DataFrame:
    if not len(eps):
        return eps
    pos = pd.Series(np.arange(len(master)), index=master)
    eps = eps.copy()
    eps["peak_i"] = pos.reindex(eps["peak"]).values.astype(int)
    eps["first_i"] = pos.reindex(eps["first_trigger"]).values.astype(int)
    eps["trough_i"] = pos.reindex(eps["trough"]).values.astype(int)
    return eps


def sm_report(env, engine, RP, store, cal, pays, ot, H, A, E, S, eps, P, t0_cut=None) -> dict:
    T0, T_R, T_M = H["T0"], H["T_R"], H["T_M"]
    df = SM.build_frame(env, engine, RP, store, cal, pays, str(T_M.date()), upto=t0_cut)
    on = pd.Series({pd.Timestamp(k): v for k, v in ot.items()}, dtype=bool)
    res = SM.run_sm(df, on, T0, P)
    out = {}
    for n, st in res.items():
        opens = pd.Series(np.where(st["event"].eq("open"), 1.0, 0.0), index=st.index)
        # 以开启日为新亮：构造 0/1 序列使 new_alarms 恰在开启日为真
        X = opens.reindex(A["master"]).fillna(0.0)
        r = system_eval(engine, X, E, S, A["C"], eps, T0, T_R, A["vix"], P, RP)
        r.pop("_firsts")
        cyc = SM.cycles(st, A["C"], T0, T_R, T_M, P)
        out[n] = dict(cycles=cyc, time_on=SM.time_on_share(st, T0, T_R, S),
                      K0=r["K0"], K1=r["K1"], K2=r["K2"], K3_median=r["K3_median"],
                      K4=float(st["state"].reindex(S).mean()) if len(S) else "无观察",
                      n_opens_in_record=int(((st["event"] == "open") & (st.index >= T0) & (st.index <= T_R)).sum()))
    return out


def revision_summary(data_dir: str) -> dict:
    """修订按来源与快照 kind 对汇总（设计补充 C3 第 2 节规则 3）：用修订行的 first_snapshot / new_snapshot 到
    snapshots/index.jsonl 查各自的 kind；cboe_csv→yahoo_chart 是来源切换造成的跨源差异，与同源修订分开计数。
    修订文件本身（7 列）不变。"""
    import csv
    p = os.path.join(data_dir, "rwarn_forward_revisions.csv")
    if not os.path.exists(p):
        return {}
    from .store import SnapshotIndex
    kind = {r["file"]: r["kind"] for r in SnapshotIndex(data_dir).records()}
    out: dict = {}
    with open(p, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            k = f"{kind.get(row['first_snapshot'], '未知')}→{kind.get(row['new_snapshot'], '未知')}"
            src = out.setdefault(row["source"], {})
            src[k] = src.get(k, 0) + 1
    return out


def vix_non_same_day(data_dir: str, start=None, end=None) -> dict:
    """按载荷记录的观测日统计 VIX 非当日的天数（C3 第 2 节规则 5；描述性，不改按时判定）。"""
    rows = []
    for p in PL.load(data_dir):
        d = p["date"]
        if (start is not None and pd.Timestamp(d) < pd.Timestamp(start)) or (end is not None and pd.Timestamp(d) > pd.Timestamp(end)):
            continue
        od = ((p.get("inputs") or {}).get("vix") or {}).get("observation_date")
        if od != d:
            rows.append(d)
    return dict(days=len(rows), dates=rows)


def ops_report(env: Env, site_dir: str | None, trust=None, ref: str = "origin/main", compromised=None,
               ctx: dict | None = None) -> dict:
    """252 日运行报告：只报按时率、缺失、存证、故障；不计算任何表现指标。
    日历、泄露登记与按时判定使用同一份评价上下文（I4-B01）。"""
    P = env.params
    if ctx is None:
        ctx = resolve_context(env, site_dir, ref, trust, compromised)
    elif compromised is not None or trust is not None:
        raise RuntimeError("已给出评价上下文时不得另传 trust/compromised（避免两套口径）")   # I5-S01
    sha, roots, inter, cal, H = ctx["sha"], ctx["roots"], ctx["inter"], ctx["cal"], ctx["H"]
    dl = PB.day_list_history(site_dir, sha, P["site_repo"]["attest_dir"]) if site_dir else None
    otl = ontime.evaluate_on_time(env.data_dir, P, dl, roots, inter, ctx["compromised"])
    sess = cal.sessions(H["T0"], H["T_ops"])
    have = {r["date"]: r for r in otl}
    reasons = {}
    for r in otl:
        for w in r["reasons"]:
            reasons[w] = reasons.get(w, 0) + 1
    return dict(period=[str(H["T0"].date()), str(H["T_ops"].date())], sessions=len(sess),
                payloads=sum(1 for d in sess if str(d.date()) in have),
                on_time=sum(1 for d in sess if have.get(str(d.date()), {}).get("on_time")),
                missing_days=[str(d.date()) for d in sess if str(d.date()) not in have],
                not_on_time_reasons=reasons, day_list_conflicts=dl["conflicts"] if dl else "未检查",
                site_commit=sha, calendar_closures=ctx["clo"], tsa_compromised_used=ctx["compromised"],
                tsa_compromised_source=ctx["compromised_source"], tsa_compromised_sha256=ctx["compromised_sha256"],
                revisions_by_kind=revision_summary(env.data_dir),
                vix_non_same_day=vix_non_same_day(env.data_dir, H["T0"], H["T_ops"]),
                local_push_state=_push_state(site_dir, ref))


def _push_state(site_dir: str | None, ref: str) -> dict | str:
    """本地提交与评价基准的关系（Gemini-I1，只报告、不联网）：有尚未推送的本地提交时，评价基准缺少这些日子；
    评价前须先 git fetch，并按签发记录第 8 步在 GitHub 网页核对基准提交。"""
    if not site_dir:
        return "未检查"
    head = PB.git(site_dir, "rev-parse", "HEAD", check=False)
    base = PB.git(site_dir, "rev-parse", ref, check=False)
    if head.returncode != 0 or base.returncode != 0:
        return f"无法解析 HEAD 或 {ref}"
    h, b = head.stdout.strip(), base.stdout.strip()

    def count(rng):
        r = PB.git(site_dir, "rev-list", "--count", rng, check=False)
        return int(r.stdout.strip()) if r.returncode == 0 and r.stdout.strip().isdigit() else None
    ahead, behind = count(f"{ref}..HEAD"), count(f"HEAD..{ref}")      # v8R5-I01：先比 SHA，再分别数领先与落后
    if h == b:
        state, note = "same", "本地 HEAD 与基准是同一提交（本机克隆的状态；评价前仍须 git fetch 并在 GitHub 网页核对）"
    elif ahead is None or behind is None:
        state, note = "unknown", "无法判定本地 HEAD 与基准的关系"
    elif ahead and behind:
        state, note = "diverged", "本地 HEAD 与基准已分叉：须人工核对后再出正式报告"
    elif ahead:
        state, note = "ahead", f"本地有 {ahead} 个未推送的提交：先完成推送并 git fetch，再出正式报告"
    else:
        state, note = "behind", f"本地 HEAD 落后基准 {behind} 个提交：须人工核对本机克隆后再出正式报告"
    return dict(head=h, base=b, state=state, unpushed_commits=ahead, behind_commits=behind, note=note)


# ---------------------------------------------------------------- 正式评价入口（I1-B06）
OFFICIAL = "evaluation.json"


def input_manifest(env: Env, site_dir: str | None, site_sha: str | None) -> dict:
    """评价输入清单（I2-B04）：实际参与计算的全部输入的 SHA-256 —— 数据目录（载荷、收据、快照索引与正文、
    存证摘要、令牌、修订、种子存档与清单）、market-risk 前瞻文件与说明文件、外部补价文件、参数与签发登记、
    冻结代码，以及公开仓库评价基准提交（已解析的 SHA）中的日清单与休市登记。"""
    from .config import sha256_file, PARAMS_FILE, REGISTERED_FILE, ROOT
    files = {}
    for dp, _, fns in os.walk(env.data_dir):
        for fn in sorted(fns):
            q = os.path.join(dp, fn)
            rel = os.path.relpath(q, env.data_dir).replace(os.sep, "/")
            if rel.startswith(("logs/", "evaluation")) or rel in (".run.lock", ".run.busy"):
                continue
            files["data/" + rel] = sha256_file(q)
    for k, q in dict(mr=env.mr_file, mr_meta=(env.mr_file or "")[:-4] + ".meta.json", mr_tool=env.mr_tool,
                     params=PARAMS_FILE, registered=REGISTERED_FILE,
                     engine=os.path.join(ROOT, env.params["engine_file"]),
                     run=os.path.join(ROOT, env.params["rwarn_run_file"])).items():
        files[k] = sha256_file(q) if q and os.path.exists(q) else None
    for k, v in trust_manifest().items():                  # 信任根、中间证书、泄露登记
        files["trust/" + k] = v
    for k, q in (env.backup or {}).items():
        if q and os.path.exists(q):
            files["backup/" + k] = sha256_file(q)
    site = {}
    if site_dir and site_sha:
        ad = env.params["site_repo"]["attest_dir"]
        for rel in (f"{ad}/day_list.csv", f"{ad}/calendar/closures.json"):
            b = PB.git_bytes(site_dir, "show", f"{site_sha}:{rel}")         # blob 原字节（I3-I02）
            site[rel] = __import__("hashlib").sha256(b).hexdigest() if b is not None else None
    return dict(files=files, site_commit=site_sha, site_files=site)


def official_evaluate(env: Env, now, fill_bytes: bytes | None = None, after_deadline: bool = False, audit: bool = False,
                      registered: dict | None = None, ref: str = "origin/main", test_mode: bool = False, **kw) -> str:
    """只评价一次：正式结果写入 evaluation.json（已存在则拒绝，不覆盖）；复核重算写单独的审计文件。
    - 必须有公开仓库：评价基准解析为提交 SHA，计算全程使用该 SHA（I2-B04）；
    - 计算前后各生成一次输入清单，两者不一致则不出具结果；
    - 期限：T_M 之后才允许；T_M 之后第 20 个交易日之后拒绝，除非明确登记"超过执行期限"；
    - test_mode：只用于合成数据测试，参数可与磁盘不同，但不得使用正式数据目录，输出文件名带 TEST。"""
    from .config import check_frozen, ROOT
    from .timeutil import ET
    P = env.params
    if test_mode:
        # 不得使用正式数据目录：默认目录与本机配置（fwd/local.json）中的目录，规范化后比较；
        # 并要求测试目录带有合成环境标记文件 .synthetic（I3-I04）
        from .config import default_env
        norm = lambda x: os.path.normcase(os.path.realpath(x))
        official = {norm(os.path.join(ROOT, "data", "forward")), norm(default_env().data_dir)}
        if norm(env.data_dir) in official or not os.path.exists(os.path.join(env.data_dir, ".synthetic")):
            raise RuntimeError("test_mode 只能用于带 .synthetic 标记的合成数据目录，不得使用正式数据目录")
    else:
        if "compromised" in kw or "trust" in kw:          # 正式评价只用登记文件（I5-S01）；注入只允许 test_mode
            raise RuntimeError("正式评价的信任材料与泄露登记只能来自 fwd/trust/，不得以参数注入")
        check_frozen(env, registered, require=True)
    if not env.site_dir:
        raise RuntimeError("正式评价必须读取公开仓库的完整历史（site_dir 未配置）")
    # 期限、成熟日与评价正文共用同一份上下文（同一公开 SHA、信任材料、泄露登记、唯一日历）（I4-B01）
    ctx = resolve_context(env, env.site_dir, ref, kw.pop("trust", None), kw.pop("compromised", None))
    sha, cal, H = ctx["sha"], ctx["cal"], ctx["H"]
    today = pd.Timestamp(now.astimezone(ET).date())
    if today <= H["T_M"]:
        raise RuntimeError(f"评价只在 T_M（{H['T_M'].date()}）之后进行一次；不设中途看成绩")
    deadline = cal.offset(H["T_M"], P["evaluation_deadline_days"] + 1)
    late = today > deadline
    if late and not after_deadline and not audit:
        raise RuntimeError(f"已过评价执行期限（T_M 后第 {P['evaluation_deadline_days']} 个交易日 {deadline.date()}）；"
                           "如需仍然出具，须显式登记 --after-deadline，结果将标注超期")
    off = os.path.join(env.data_dir, "evaluation.TEST.json" if test_mode else OFFICIAL)
    if not audit and os.path.exists(off):
        raise RuntimeError("正式评价已经出具过一次，不得覆盖；复核请用 --audit")
    # 外部补价：只接受字节，哈希与解析都来自同一份字节（I3-B04）
    fill_prices, fill_sha = None, None
    if fill_bytes is not None:
        import hashlib, io
        fill_sha = hashlib.sha256(fill_bytes).hexdigest()
        fill_prices = pd.read_csv(io.BytesIO(fill_bytes), parse_dates=["date"])
        need = {"date", "close", "received_at", "source"}
        if not need <= set(fill_prices.columns):
            raise RuntimeError(f"补价文件须有列 {sorted(need)}")
    man = input_manifest(env, env.site_dir, sha)
    man["files"]["fill_prices"] = fill_sha
    res = evaluate(env, env.site_dir, fill_prices, ref=sha, ctx=ctx, **kw)
    man2 = input_manifest(env, env.site_dir, sha); man2["files"]["fill_prices"] = fill_sha
    if man2 != man:
        raise RuntimeError("评价期间输入发生变化（前后清单不一致），不出具结果")
    tm = {k[len("trust/"):]: v for k, v in man["files"].items() if k.startswith("trust/")}
    if tm != ctx["trust_manifest"]:                        # 清单记录的 trust/ 版本必须就是上下文实际读入的版本（I5-B01）
        raise RuntimeError("信任材料或泄露登记在解析之后发生变化：输入清单与实际使用的版本不一致，不出具结果")
    if res["horizons"] != {k: str(v.date()) for k, v in H.items()} or res["site_commit"] != sha:
        raise RuntimeError("评价正文与入口使用的日历或基准不一致，不出具结果")     # 防御：同一上下文必然一致
    res["evaluation_inputs"] = man
    res["evaluated_on"] = str(today.date())
    res["evaluation_deadline"] = str(deadline.date())
    res["after_deadline"] = bool(late)
    res["test_mode"] = bool(test_mode)
    path = os.path.join(env.data_dir, f"evaluation_audit_{now.strftime('%Y%m%dT%H%M%S')}.json") if audit else off
    with open(path, "x", encoding="utf-8") as f:              # 只新建，不覆盖
        json.dump(res, f, ensure_ascii=False, indent=1, default=str)
    return path
