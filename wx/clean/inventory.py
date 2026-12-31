"""T01b 盘点（规格 v5.5；只读原始文件）。

输出（WX_STORE/clean/v1_2/）：
- input_manifest.csv：每个输入文件的路径、大小、SHA-256、行数、日期范围、文件顺序（2.1 重复行排序用）
- inventory_v1_2.md：各项数量
- inv_basic_validity_by_year.csv：2.1 基础有效行的剔除原因按年计数（VWAP 越界只登记，不剔除）
- inv_events.csv：公司行动记录逐条的生效日、p(t)、核查范围名次、2.2b 处理步骤
- inv_dup_keys.csv：2.2b 疑似重复键与处理结果
- inv_d8_intervals.csv：同日拆股与现金分红的区间及影响上界 b（D8）
- inv_d9_keys.csv：核查范围内按 DA-4 相加了 ≥ 2 条记录的键（D9 样本框）

近似（实现前的盘点口径，报告中注明）：身份段暂以"代码"近似（身份段的划分待确认）；
类型证据按 2.6 规则 1（观察日 ≤ 当日的最新证据）：月度快照（按 FIGI 查 tickers_all 类型）与时点详情；
今日清单与当前详情的观察日在 2026 年，早于此的日子不可见。

运行：uv run python -m wx.clean.inventory
"""
import hashlib
import io
import json
import re
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import NamedTuple

import numpy as np
import pandas as pd

from wx import config as C

MKT = C.STORE / "market"
OUT = C.STORE / "clean" / "v1_2"
ROOT = C.ROOT
NUM = ["open", "high", "low", "close", "volume", "vwap"]
SCOPE_RANK = 800          # 2.2b 核查范围（v5.4 冻结）
RANK_MIN_ROWS = 20        # 不足 20 行不进入排名
RANK_WIN = 60
B_MIN = 0.001             # D8 样本框 b ≥ 0.1%

# M24-B §2.2 及 2026-12-20 勘误。绑定排序后的路径与摘要，防止表和清单同时被改写。
APPROVAL_SHA256 = "c57c4b8e9ad359dcff7e6f8943038642fd9d721b42ebdd257dee84b99089282b"
REFERENCE_PATHS = (
    "research/ca/corporate_actions.csv",
    "research/ca/excluded_tickers.csv",
    "research/ca/identity_v1_2.csv",
    "research/ca/manual_actions_v1_2.csv",
    "research/breadth/sic_map.csv",
)


class ReferenceTable(NamedTuple):
    data: bytes
    digest: str

    def read(self):
        return read_codes(io.BytesIO(self.data))


def _unique_approval(pairs):
    approved = dict(pairs)
    if len(approved) != len(pairs):
        raise ValueError("参考表批准清单存在重复键")
    return approved


def approved_tables(root: Path) -> dict[str, ReferenceTable]:
    """一次读取五份原始字节。入口和直接调用的读取函数都须通过此检查。"""
    try:
        manifest = Path(__file__).with_name("refs_approved_sha256.json")
        approved = json.loads(manifest.read_text(encoding="utf-8"), object_pairs_hook=_unique_approval)
    except (OSError, ValueError) as error:
        raise ValueError(f"参考表批准清单读取失败：{error}") from error
    if not isinstance(approved, dict) or set(approved) != set(REFERENCE_PATHS):
        raise ValueError("参考表批准清单与规定的五个路径不符")
    for name, digest in approved.items():
        if not isinstance(digest, str) or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError(f"参考表摘要格式错误：{name}")
    canonical = json.dumps(approved, sort_keys=True, separators=(",", ":")).encode("utf-8")
    if hashlib.sha256(canonical).hexdigest() != APPROVAL_SHA256:
        raise ValueError("参考表批准清单与签发基线不符")

    tables = {}
    for name in REFERENCE_PATHS:
        try:
            data = (root / name).read_bytes()
        except OSError as error:
            raise ValueError(f"参考表读取失败：{name}") from error
        digest = hashlib.sha256(data).hexdigest()
        if digest != approved[name]:
            raise ValueError(f"参考表 SHA-256 不符：{name}")
        tables[name] = ReferenceTable(data, digest)
    return tables


def sha256(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def read_codes(p, **kw):
    return pd.read_csv(p, dtype=str, keep_default_na=False, **kw)


def md(df, index=False):
    df = df.reset_index() if index else df
    cols = [str(c) for c in df.columns]
    out = ["| " + " | ".join(cols) + " |", "|" + "---|" * len(cols)]
    for r in df.itertuples(index=False):
        out.append("| " + " | ".join("" if (isinstance(v, float) and np.isnan(v)) else
                                      (f"{int(v):,}" if isinstance(v, (int, np.integer)) or (isinstance(v, float) and v.is_integer())
                                       else (f"{v:.4g}" if isinstance(v, float) else str(v)))
                                      for v in r) + " |")
    return "\n".join(out)


def rel(p):
    p = Path(p)
    for base, tag in [(C.STORE, "WX_STORE"), (ROOT, "REPO"), (C.SEED_TV, "TV")]:
        try:
            return f"{tag}/{p.relative_to(base).as_posix()}"
        except ValueError:
            pass
    return str(p)


# ---------------------------------------------------------------- 日线：基础有效行（2.1，v5.5）
def day_file(args):
    i, p = args
    na = {c: ["", "NaN", "nan"] for c in NUM}
    x = pd.read_csv(p, dtype={"ticker": str}, keep_default_na=False, na_values=na)
    for c in NUM:
        if c not in x:
            x[c] = np.nan
    x["src_row"] = np.arange(len(x))
    o, h, l, c, v, w = (x[k].to_numpy(float) for k in NUM)
    fin = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & np.isfinite(v)
    r = {}
    r["非有限数"] = ~fin
    r["价格≤0或成交量<0"] = fin & ~((o > 0) & (h > 0) & (l > 0) & (c > 0) & (v >= 0))
    ok = fin & ~r["价格≤0或成交量<0"]
    r["高低价不一致"] = ok & ~((l <= o) & (o <= h) & (l <= c) & (c <= h))
    ok &= ~r["高低价不一致"]
    r["成交量为0"] = ok & ~(v > 0)
    ok &= ~r["成交量为0"]
    wv = np.isfinite(w) & (w > 0)
    vwap_out = int((ok & wv & ~((l * 0.995 <= w) & (w <= h * 1.005))).sum())   # 3.5 只登记
    xs = x[ok].assign(dv=lambda d: d.close * d.volume)
    dup_tk = xs.ticker[xs.ticker.duplicated(keep=False)].unique()
    n_dup_extra, n_dup_conflict, drop_tk = 0, 0, set()
    if len(dup_tk):
        d = xs[xs.ticker.isin(dup_tk)].sort_values(["ticker", "dv", "volume", "src_row"], ascending=[True, False, False, True])
        for tk, g in d.groupby("ticker"):
            n_dup_extra += len(g) - 1
            a, b = g.iloc[0], g.iloc[1]
            if a.dv == b.dv and a.volume == b.volume and tuple(a[["open", "high", "low", "close"]]) != tuple(b[["open", "high", "low", "close"]]):
                n_dup_conflict += 1; drop_tk.add(tk)
        xs = pd.concat([xs[~xs.ticker.isin(dup_tk)], d.drop_duplicates("ticker", keep="first")])
        xs = xs[~xs.ticker.isin(drop_tk)]
    cnt = {k: int(v_.sum()) for k, v_ in r.items()}
    cnt.update({"VWAP越界（只登记，不剔除）": vwap_out, "重复行（多余）": n_dup_extra, "重复行冲突（当日缺失）": n_dup_conflict,
                "行数": len(x), "基础有效行": len(xs)})
    return i, xs.ticker.to_numpy(object), xs.close.to_numpy(float), xs.volume.to_numpy(float), cnt


def main():
    t0 = time.time()
    tables = approved_tables(ROOT)
    OUT.mkdir(parents=True, exist_ok=True)
    rows = []
    order = 0

    def add(p, role, n=None, dmin=None, dmax=None, note="", *, table=None):
        nonlocal order
        p = Path(p)
        if table is not None:
            n = len(table.read())
            size, digest = len(table.data), table.digest
        elif not p.exists():
            rows.append(dict(order=None, path=rel(p), role=role, exists=False, note="缺失：" + note)); return
        else:
            size, digest = p.stat().st_size, sha256(p)
        order += 1
        rows.append(dict(order=order, path=rel(p), role=role, exists=True, size=size, sha256=digest,
                         rows=n, date_min=dmin, date_max=dmax, note=note))

    # ---------------------------------------------------------- 日线
    print("日线", flush=True)
    files = [f for f in sorted((MKT / "grouped").rglob("*")) if f.is_file()]
    day_files = [f for f in files if f.name.endswith(".csv.gz")]
    dates = np.array([f.name[:10] for f in day_files])
    nd = len(dates)
    cats = {}
    parts, counts = [None] * nd, [None] * nd
    with ThreadPoolExecutor(8) as ex:
        for i, tks, cl, vol, cnt in ex.map(day_file, enumerate(day_files), chunksize=16):
            counts[i] = cnt
            code = np.fromiter((cats.setdefault(t, len(cats)) for t in tks), np.int32, len(tks))
            parts[i] = (code, np.full(len(code), i, np.int32), cl, vol)
            if i % 1000 == 0:
                print(f"  {i}/{nd} {time.time() - t0:.0f}s", flush=True)
    for f in files:
        if f.name.endswith(".csv.gz"):
            k = int(np.searchsorted(dates, f.name[:10]))
            add(f, "日线（v1.2 输入）", counts[k]["行数"], f.name[:10], f.name[:10])
        else:
            add(f, "休市标记", 0, f.name[:10], f.name[:10])
    cnt_df = pd.DataFrame(counts); cnt_df["year"] = [d[:4] for d in dates]
    valid_by_year = cnt_df.groupby("year").sum()
    valid_by_year.to_csv(OUT / "inv_basic_validity_by_year.csv", encoding="utf-8")
    tick = np.empty(len(cats), dtype=object)
    for t, k in cats.items():
        tick[k] = t
    code = np.concatenate([p[0] for p in parts]); di = np.concatenate([p[1] for p in parts])
    close = np.concatenate([p[2] for p in parts]); vol = np.concatenate([p[3] for p in parts])
    del parts
    o = np.lexsort((di, code))
    code, di, close, vol = code[o], di[o], close[o], vol[o]
    n = len(code)
    key = code.astype(np.int64) * nd + di
    first = np.r_[True, code[1:] != code[:-1]]
    print(f"有效行 {n:,}，代码 {len(cats):,}；{time.time() - t0:.0f}s", flush=True)

    # ---------------------------------------------------------- 参考文件
    print("参考文件", flush=True)
    sp = read_codes(MKT / "splits_all.csv")
    add(MKT / "splits_all.csv", "拆股记录（v1.2 输入）", len(sp), sp.execution_date.min(), sp.execution_date.max())
    dv = read_codes(MKT / "dividends_all.csv")
    add(MKT / "dividends_all.csv", "分红记录（v1.2 输入）", len(dv), dv.ex_dividend_date.min(), dv.ex_dividend_date.max(),
        "与 dividends/ 分年文件内容相同，v1.2 用本文件")
    for f in sorted((MKT / "dividends").glob("*.csv")):
        add(f, "分红分年文件（参考，不直接读）", len(read_codes(f, usecols=["id"])), f.stem + "-01-01", f.stem + "-12-31")
    ta = read_codes(MKT / "tickers_all.csv")
    add(MKT / "tickers_all.csv", "代码清单（今日清单证据）", len(ta))
    add(MKT / "tickers_cs.csv", "普通股代码清单（参考）", len(read_codes(MKT / "tickers_cs.csv", usecols=["ticker"])))
    pit = []
    for f in sorted((MKT / "tickers_pit").glob("*.csv")):
        x = read_codes(f, usecols=["ticker", "composite_figi"]); x["snap"] = f.stem; pit.append(x)
        add(f, "月度快照（类型证据）", len(x), f.stem, f.stem)
    pit = pd.concat(pit, ignore_index=True)

    def jl(p):
        return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    dpit = []
    for name, role in [("ticker_details.jsonl", "当前详情（今日清单证据、SIC）"),
                       ("ticker_details_pit.jsonl", "时点详情（类型证据、SIC）"),
                       ("ticker_details_pit_fill.jsonl", "时点详情补查（类型证据、SIC）"),
                       ("sec_sic.jsonl", "SEC 按 CIK 的 SIC")]:
        r_ = jl(MKT / name)
        ao = [x.get("as_of") for x in r_ if x.get("as_of")]
        add(MKT / name, role, len(r_), min(ao) if ao else None, max(ao) if ao else None)
        if "pit" in name:
            dpit += r_
    for name, role in [("research/ca/corporate_actions.csv", "人工公司行动清单（v1，3.3 的起点）"),
                       ("research/breadth/sic_map.csv", "SIC→行业映射"),
                       ("research/ca/excluded_tickers.csv", "测试代码清单（3.6）")]:
        add(ROOT / name, role, table=tables[name])
    add(ROOT / "docs/design/T01-v1.2_设计_v5.5.md", "规格（冻结 v5.5）")
    for n_ in ["S5TH", "S5FI", "S5TW"]:
        f = C.SEED_TV / f"INDEX_{n_}, 1D.csv"
        x = pd.read_csv(f) if f.exists() else None
        add(f, "TradingView 对照（D1）", None if x is None else len(x),
            None if x is None else x.time.min(), None if x is None else x.time.max())
    man = pd.DataFrame(rows)
    man.to_csv(OUT / "input_manifest.csv", index=False, encoding="utf-8")

    # ---------------------------------------------------------- 核查范围排名（2.2b，v5.4/v5.5）
    print("核查范围排名", flush=True)
    # 已观察类型（规则 1）：月度快照按 FIGI 查 tickers_all；时点详情按 as_of。观察日 ≤ 当日。
    tf = ta[ta.composite_figi != ""]
    noncs_figi = set(tf.composite_figi[~tf.type.isin(["CS", ""])])
    ev_pit = pd.DataFrame({"tk": pit.ticker, "obs": pit.snap,
                           "cs": [f not in noncs_figi if f else True for f in pit.composite_figi]})
    dp = pd.DataFrame(dpit)
    dp = dp[dp.type.notna() & dp.as_of.notna()]
    ev_dp = pd.DataFrame({"tk": dp.ticker_query, "obs": dp.as_of, "cs": dp.type.isin(["CS"])})
    tev = pd.concat([ev_pit, ev_dp], ignore_index=True)
    tev["code"] = tev.tk.map(cats).fillna(-1).astype(np.int64)
    tev = tev[tev.code >= 0]
    tev["edi"] = np.searchsorted(dates, tev.obs.to_numpy(str)).astype(np.int64)       # 观察日 ≤ 当日：从 ≥ 观察日的第一个交易日起可见
    tev = tev[tev.edi < nd]
    # 同一代码同一生效日多条证据：取最后出现者无意义，按 非普通股 优先？——不做取舍，记录冲突数；此处取"该日证据全为 CS 才算 CS"
    te = tev.groupby(["code", "edi"]).cs.all().reset_index()
    n_conflict_ev = int((tev.groupby(["code", "edi"]).cs.nunique() > 1).sum())
    rk = pd.DataFrame({"code": code.astype(np.int64), "di": di.astype(np.int64), "row": np.arange(n)})
    rk = pd.merge_asof(rk.sort_values("di"), te.sort_values("edi").rename(columns={"edi": "di"}),
                       on="di", by="code", direction="backward").sort_values("row")
    obs_cs = rk.cs.to_numpy(object)          # True=普通股，False=非普通股，NaN=未知
    pop_ok = np.array([x is not False for x in obs_cs], bool)   # 普通股或未知
    del rk
    dvl = close * vol
    gid = np.cumsum(first) - 1
    nth = np.arange(n) - np.flatnonzero(first)[gid] + 1   # 本代码第几个有效行（身份段以代码近似）
    med = pd.Series(dvl).rolling(RANK_WIN, min_periods=RANK_WIN).median().to_numpy().copy()
    small = nth < RANK_WIN
    sm = pd.Series(dvl[small]).groupby(gid[small]).expanding(min_periods=RANK_MIN_ROWS).median().reset_index(level=0, drop=True)
    med[small] = sm.sort_index().to_numpy()
    med[nth < RANK_MIN_ROWS] = np.nan
    elig = pop_ok & np.isfinite(med)
    idx = np.flatnonzero(elig)
    rr = pd.DataFrame({"di": di[idx], "m": -med[idx], "tk": tick[code[idx]], "row": idx}).sort_values(["di", "m", "tk"])
    rank = np.full(n, np.nan)
    rank[rr.row.to_numpy()] = rr.groupby("di").cumcount().to_numpy() + 1
    del rr
    print(f"  排名完成 {time.time() - t0:.0f}s", flush=True)

    # ---------------------------------------------------------- 公司行动记录
    print("事件", flush=True)
    lo, hi = dates[0], dates[-1]
    s = sp[(sp.execution_date >= lo) & (sp.execution_date <= hi)].copy()
    s = s.assign(kind="split", date=s.execution_date, right="拆股/合股", amount="", freq="",
                 s_ratio=s.split_to.astype(float) / s.split_from.astype(float))
    d = dv[(dv.ex_dividend_date >= lo) & (dv.ex_dividend_date <= hi)].copy()
    n_nonusd = int((d.currency != "USD").sum())
    d = d[d.currency == "USD"]
    d = d.assign(kind="cash", date=d.ex_dividend_date, right=d.dividend_type, amount=d.cash_amount, freq=d.frequency,
                 s_ratio=np.nan)
    ev = pd.concat([s[["ticker", "date", "kind", "right", "id", "amount", "freq", "s_ratio"]],
                    d[["ticker", "date", "kind", "right", "id", "amount", "freq", "s_ratio"]]], ignore_index=True)
    n_rec = len(ev)
    ev["code"] = ev.ticker.map(cats).fillna(-1).astype(np.int64)
    d0 = np.searchsorted(dates, ev.date.to_numpy(str))
    k_ = np.where(ev.code >= 0, ev.code.to_numpy() * nd + d0, -1)
    pos = np.searchsorted(key, k_)
    posc = np.clip(pos, 0, n - 1)
    has_t = (ev.code.to_numpy() >= 0) & (pos < n) & (code[posc] == ev.code.to_numpy())
    has_p = has_t & ~first[posc]
    ev["t"] = np.where(has_t, dates[di[posc]], "")
    ev["p_t"] = np.where(has_p, dates[di[np.clip(posc - 1, 0, n - 1)]], "")
    pr = np.clip(posc - 1, 0, n - 1)
    ev["c_prev"] = np.where(has_p, close[pr], np.nan)
    ev["rank_p"] = np.where(has_p, rank[pr], np.nan)
    ev["obs_type_p"] = np.where(has_p, pd.Series(obs_cs[pr]).map({True: "CS", False: "非普通股"}).fillna("未知"), "")
    ev["in_scope"] = has_p & (ev.rank_p <= SCOPE_RANK)
    ev["bind"] = np.select([ev.code < 0, ~has_t, has_t & first[posc] & (ev.t == ev.date), ~has_p, ev.t != ev.date],
                           ["代码不在日线", "段末之后", "未绑定（身份首日）", "未绑定（段首之前）", "停牌期间（复牌日生效）"],
                           "当日有行")
    evd = ev[has_p].copy()

    # 2.2b 五步（键 = 代码近似身份段, 行动类型, 执行日）
    n_step1 = int(evd.duplicated(["ticker", "kind", "date", "id"]).sum())
    evd = evd.drop_duplicates(["ticker", "kind", "date", "id"])
    cash = evd[evd.kind == "cash"].copy()
    cash["sub"] = cash.groupby(["ticker", "date", "amount", "right", "freq"]).id.transform("nunique")
    keyc = cash.groupby(["ticker", "date"])
    cash["n_key"] = keyc.id.transform("nunique")
    cash["has_sub"] = keyc["sub"].transform("max") >= 2
    cash["step"] = ""
    blocked = cash.in_scope & cash.has_sub
    cash.loc[blocked, "step"] = "3:范围内同值子组未处理，整键暂不使用"
    out_sub = ~cash.in_scope & (cash["sub"] >= 2)
    keep_min = cash[out_sub].groupby(["ticker", "date", "amount", "right", "freq"]).id.transform("min")
    cash.loc[out_sub, "step"] = np.where(cash.loc[out_sub, "id"] == keep_min, "3:DA-4b 保留", "3:DA-4b 舍弃")
    remain = ~blocked & (cash.step != "3:DA-4b 舍弃")
    cash["n_remain"] = cash[remain].groupby(["ticker", "date"]).id.transform("nunique")
    cash.loc[remain & (cash.n_remain >= 2), "step"] = cash.loc[remain & (cash.n_remain >= 2), "step"].where(
        cash.loc[remain & (cash.n_remain >= 2), "step"] != "", "4:DA-4 相加")
    cash.loc[remain & (cash.n_remain >= 2) & (cash.step == "3:DA-4b 保留"), "step"] = "3:DA-4b 保留→4:DA-4 相加"
    spl = evd[evd.kind == "split"].copy()
    spl["n_key"] = spl.groupby(["ticker", "date"]).id.transform("nunique")
    spl["step"] = np.where(spl.n_key >= 2, "5:不同 ID 拆股，交人工，暂不使用", "")
    keys = pd.concat([cash, spl])
    dupk = keys[keys.n_key >= 2]
    dupk.to_csv(OUT / "inv_dup_keys.csv", index=False, encoding="utf-8")
    kk = dupk.drop_duplicates(["ticker", "kind", "date"])
    def nkeys(mask):
        return int(dupk[mask].drop_duplicates(["ticker", "kind", "date"]).shape[0])
    dup_summary = pd.DataFrame([
        ("现金：同键 ≥ 2 个不同 ID（疑似重复键）", nkeys(dupk.kind == "cash")),
        ("  其中含同值子组", nkeys((dupk.kind == "cash") & dupk.has_sub)),
        ("  第 3 步 范围内同值子组未处理 → 整键暂不使用", nkeys(dupk.step.str.startswith("3:范围内"))),
        ("  第 3 步 范围外同值子组 → DA-4b 只留一条", nkeys(dupk.step.str.startswith("3:DA-4b"))),
        ("  第 4 步 剩余 ≥ 2 条相加（DA-4）", nkeys(dupk.step.str.contains("4:DA-4"))),
        ("    其中在核查范围内（D9 样本框）", nkeys(dupk.step.str.contains("4:DA-4") & dupk.in_scope)),
        ("拆股：同键 ≥ 2 个不同 ID（第 5 步，交人工）", nkeys(dupk.kind == "split")),
        ("  其中在核查范围内", nkeys((dupk.kind == "split") & dupk.in_scope)),
    ], columns=["项目", "键数"])
    d9 = dupk[dupk.step.str.contains("4:DA-4") & dupk.in_scope]
    d9.to_csv(OUT / "inv_d9_keys.csv", index=False, encoding="utf-8")

    # 多行动区间（同一生效日 ≥ 2 个行动；按 2.2b 处理后实际使用的记录计）
    used = pd.concat([cash[~cash.step.isin(["3:DA-4b 舍弃", "3:范围内同值子组未处理，整键暂不使用"])],
                      spl[spl.n_key == 1]])
    iv = used.groupby(["ticker", "t"]).agg(n=("id", "size"), kinds=("kind", lambda x: "+".join(sorted(set(x)))),
                                          susp=("bind", lambda x: (x == "停牌期间（复牌日生效）").any())).reset_index()
    multi = iv[iv.n >= 2]

    # D8：同日拆股与现金分红的区间，b = Σ N_before,j · d_j · |s_j − 1| / C_prev
    sdk = used.groupby(["ticker", "date"]).kind.agg(lambda x: {"split", "cash"} <= set(x))
    same_day_keys = set(sdk[sdk].index)
    d8_iv = used[[(a, b) in same_day_keys for a, b in zip(used.ticker, used.date)]][["ticker", "t"]].drop_duplicates()
    d8 = used.merge(d8_iv, on=["ticker", "t"]).sort_values(["ticker", "t", "date"])
    recs = []
    for (tk, t), g in d8.groupby(["ticker", "t"]):
        N, b = 1.0, 0.0
        cprev = g.c_prev.iloc[0]
        for dt_, gd in g.groupby("date", sort=True):
            sday = gd[gd.kind == "split"].s_ratio.astype(float)
            s_prod = float(np.prod(sday)) if len(sday) else 1.0
            cash_amt = pd.to_numeric(gd[gd.kind == "cash"].amount, errors="coerce").sum()
            if len(sday) and cash_amt:
                b += N * cash_amt * abs(s_prod - 1) / cprev if np.isfinite(cprev) and cprev > 0 else np.nan
            N *= s_prod
        recs.append(dict(ticker=tk, t=t, p_t=g.p_t.iloc[0], c_prev=cprev, b=b, rank_p=g.rank_p.iloc[0],
                         in_scope=bool(g.in_scope.iloc[0]), n_split_days=int(g[g.kind == "split"].date.nunique())))
    d8r = pd.DataFrame(recs)
    if len(d8r):
        d8r["class"] = np.select([~d8r.b.apply(np.isfinite), ~d8r.in_scope, d8r.b < B_MIN],
                                 ["b 不可计算", "范围外", "范围内但 b < 0.1%"], "样本框（范围内且 b ≥ 0.1%）")
    d8r.to_csv(OUT / "inv_d8_intervals.csv", index=False, encoding="utf-8")
    ev.drop(columns=["code"]).to_csv(OUT / "inv_events.csv", index=False, encoding="utf-8")

    # ---------------------------------------------------------- 报告
    L = []
    w = L.append
    w("# T01b 盘点（规格 v5.5，clean/v1_2）\n")
    w(f"生成：{time.strftime('%Y-%m-%d %H:%M')}；脚本 `wx/clean/inventory.py`；规格 `docs/design/T01-v1.2_设计_v5.5.md`。"
      f"运行 {time.time() - t0:.0f} 秒。只读原始文件，未做资格、宽度或池子计算。\n")
    w("**口径说明**：身份段的划分尚待确认，本盘点以**代码**近似身份段（与 v5.5 第 3.2 节的盘点注记相同）；"
      "核查范围按 2.2b：截至 p(t) 已观察类型（月度快照按 FIGI 查 `tickers_all`、时点详情按 as_of；观察日 ≤ 当日）为普通股或未知、"
      f"最近 60 个有效行原始成交额中位数（不足 20 行不排名）、并列按代码，名次 ≤ {SCOPE_RANK}。\n")
    w("## 1. 输入清单\n")
    w(f"`input_manifest.csv`：{int(man.exists.sum()):,} 个文件（日线 {len(day_files):,} 个，{dates[0]} 至 {dates[-1]}）。"
      f"缺失：{', '.join(man.path[~man.exists]) or '无'}。\n")
    big = man[man.exists & ~man.role.isin(["日线（v1.2 输入）", "休市标记", "月度快照（类型证据）", "分红分年文件（参考，不直接读）"])]
    w(md(big[["order", "path", "role", "size", "rows", "date_min", "date_max", "sha256"]].assign(
        sha256=lambda x: x.sha256.str[:16] + "…")))
    w("\n## 2. 基础有效行（2.1，v5.5：VWAP 不参与判定）\n")
    tot = valid_by_year.sum()
    w(f"全部 {int(tot['行数']):,} 行，基础有效行 {int(tot['基础有效行']):,}；剔除：成交量为 0 {int(tot['成交量为0']):,}、"
      f"高低价不一致 {int(tot['高低价不一致']):,}、价格≤0 {int(tot['价格≤0或成交量<0']):,}、非有限数 {int(tot['非有限数']):,}；"
      f"重复行 {int(tot['重复行（多余）']):,}。VWAP 越界（3.5 只登记）{int(tot['VWAP越界（只登记，不剔除）']):,} 行。按年见 `inv_basic_validity_by_year.csv`。\n")
    w("## 3. 公司行动记录的归属（3.2，代码近似身份段）\n")
    w(f"数据范围内拆股 {len(s):,} 条、USD 现金分红 {len(d):,} 条（非 USD {n_nonusd:,} 条不用），共 {n_rec:,} 条。\n")
    w(md(ev.groupby(["bind", "kind"]).size().unstack(fill_value=0).reset_index()))
    w(f"\n## 4. 2.2b 疑似重复键（五步）\n\n第 1 步按源记录 ID 合并：{n_step1:,} 条（源记录 ID 本身无重复）。\n")
    w(md(dup_summary))
    w(f"\n明细 `inv_dup_keys.csv`；D9 样本框 `inv_d9_keys.csv`。\n")
    w("## 5. 多行动合成区间（2.2b 处理后实际使用的记录，同一生效日 ≥ 2 个行动）\n")
    w(f"共 {len(multi):,} 个区间，其中含停牌期间行动的 {int(multi.susp.sum()):,} 个。按组合：{multi.kinds.value_counts().to_dict()}\n")
    w("## 6. D8：同日拆股与现金分红（影响上界 b）\n")
    if len(d8r):
        w(f"共 {len(d8r):,} 个区间（同日拆股 + 现金的执行日落在其中）。\n")
        w(md(d8r.groupby("class").agg(区间数=("t", "size"), b最大=("b", "max")).reset_index()))
        w(f"\n明细 `inv_d8_intervals.csv`。\n")
    else:
        w("无观察。\n")
    w("## 7. 核查范围\n")
    w(f"有 p(t) 的记录中，p(t) 名次 ≤ {SCOPE_RANK} 的 {int(ev.in_scope.sum()):,} 条（拆股 {int((ev.in_scope & ev.kind.eq('split')).sum()):,}，"
      f"现金 {int((ev.in_scope & ev.kind.eq('cash')).sum()):,}）；p(t) 无名次（不足 20 行或已观察为非普通股）的 "
      f"{int((has_p & np.isnan(ev.rank_p)).sum()):,} 条。同一代码同一生效日类型证据冲突 {n_conflict_ev:,} 处（按「全为普通股才算普通股」处理，只作盘点）。\n")
    (OUT / "inventory_v1_2.md").write_text("\n".join(L), encoding="utf-8")
    print(f"完成 {time.time() - t0:.0f}s；疑似重复键 现金 {nkeys(dupk.kind == 'cash')} 拆股 {nkeys(dupk.kind == 'split')}；"
          f"D8 区间 {len(d8r)}；D9 键 {d9.drop_duplicates(['ticker', 'date']).shape[0]}", flush=True)


if __name__ == "__main__":
    main()
