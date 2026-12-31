"""来源切换核对（设计补充 C3 第 3 节；记录器 8.8）：前瞻 VIX 由 CBOE 改为 Yahoo ^VIX 前做一次。

- 正式接续基线 = 冻结暖机种子（≤ seed_end）+ 记录器已采用的首次取值（store.first_seen）；唯一基线。
- 替换诊断序列 = 基线上把"基线与 Yahoo 快照都有值"的共同日换成 Yahoo 值；只作诊断，不写入载荷、种子或首次取值。
- 比较：共同日逐日差值；在主日历上用同一 compute_frame 与 SM 函数分别计算两条序列，逐个共同日比较
  L2、SM-2 解除条件、SM-4 的 A1（含暖机，窗口完整）；最新 CBOE 快照只作参考，单独列出。
- 判定（8.8.1，ChatGPT 8.8 R1-I01）：先收集全部差异与不可计算项。任一共同日任一项结果不同 → 停止（同时列出
  不可计算项）；无差异而共同日为空、或任一项在全部共同日上不可计算 → 核对未完成；否则通过。
  精度差异按 DA-F1 接受，不增加舍入或容差（第 3 节能力边界）。
"""
from __future__ import annotations
import hashlib, os
import numpy as np
import pandas as pd
from .cal import master_calendar
from .compute import compute_frame
from .sm import release_inputs, sm4_angles
from .sources import parse_body, sanity, SourceError

ITEMS = ("L2", "SM2", "SM4_A1")
PRIORITY = ("正式基线 = 冻结暖机种子（≤ seed_end）+ 记录器已采用的首次取值（first_seen）；"
            "替换诊断序列只在共同日改用 Yahoo 值，仅作诊断，不写入载荷、种子或首次取值；"
            "最新 CBOE 快照只作参考比较，不覆盖基线")


def _items(engine, RP: dict, P: dict, master, spx, vix, oas) -> dict:
    """三项的 (可计算, 结果) 序列：L2；SM-2 解除条件；SM-4 的 A1。"""
    df = compute_frame(engine, RP, master, spx, vix, oas)
    x = df.rename(columns={"n": "n_lit", "A": "n_available"})
    ok2, c2 = release_inputs(x, P)["SM2"]
    A, G = sm4_angles(x, P)
    return {"L2": (df["L2"].notna(), df["L2"]), "SM2": (ok2, c2), "SM4_A1": (A["A1"], G["A1"])}


def compare_series(engine, RP: dict, P: dict, master: pd.DatetimeIndex, spx: pd.Series, oas: pd.Series,
                   vix_base: pd.Series, vix_diag: pd.Series, common) -> dict:
    """逐个共同日比较基线与替换诊断序列的三项结果。返回 {项: {comparable_days, differ, missing}}。"""
    a = _items(engine, RP, P, master, spx, vix_base, oas)
    b = _items(engine, RP, P, master, spx, vix_diag, oas)
    mset = set(master)
    out = {}
    for k in ITEMS:
        oka, va = a[k]
        okb, vb = b[k]
        comp, differ, missing = 0, [], []
        for d in common:
            d = pd.Timestamp(d)
            if d not in mset or not (bool(oka[d]) and bool(okb[d])):
                missing.append(str(d.date())); continue
            comp += 1
            if float(va[d]) != float(vb[d]):
                differ.append(str(d.date()))
        out[k] = dict(comparable_days=comp, differ=differ, missing=missing)
    return out


def verdict(items: dict, n_common: int) -> dict:
    """先收集全部差异与不可计算项，再判定（8.8.1，R1-I01）：已发现的差异不得被另一项不可计算遮住。"""
    if n_common == 0:
        return dict(status="核对未完成", reason="共同日为空")
    diff = {k: items[k]["differ"] for k in ITEMS if items[k]["differ"]}
    bad = [k for k in ITEMS if items[k]["comparable_days"] == 0]
    nc = f"{'、'.join(bad)} 在全部共同日上不可计算" if bad else ""
    if diff:
        return dict(status="停止", reason="共同日上结果不同：" + "；".join(f"{k} {v}" for k, v in diff.items()) +
                    "（由发起人决定，不自动接受）" + (f"；另：{nc}" if nc else ""))
    if bad:
        return dict(status="核对未完成", reason=nc)
    return dict(status="通过", reason="全部共同日上 L2、SM-2 解除条件、SM-4 A1 一致")


def _rng(s: pd.Series):
    return [str(s.index.min().date()), str(s.index.max().date())] if len(s) else None


def _diffs(a: pd.Series, b: pd.Series, days) -> dict:
    rows = []
    for d in days:
        x, y = float(a[d]), float(b[d])
        rows.append(dict(date=str(pd.Timestamp(d).date()), base=x, other=y, abs_diff=abs(y - x),
                         rel_diff=abs(y - x) / abs(x) if x else None))
    ab = [r["abs_diff"] for r in rows]
    rl = [r["rel_diff"] for r in rows if r["rel_diff"] is not None]
    return dict(rows=rows, n=len(rows), max_abs_diff=max(ab) if ab else None, max_rel_diff=max(rl) if rl else None,
                n_identical=sum(1 for v in ab if v == 0))


def _latest_cboe(store):
    recs = [r for r in store.index.records() if r["source"] == "vix" and r["kind"] == "cboe_csv" and r["used"]]
    return max(recs, key=lambda r: r["received_at"]) if recs else None


def splice_vix_report(env, engine, RP: dict, store, seed: dict, cal, yahoo_body: bytes, yahoo_file=None,
                      received_at=None, cboe_rec=None) -> dict:
    """第 3 节核对。日期、单位或字段错误 → 抛出 SourceError（停止）。"""
    P = env.params
    ser = parse_body("yahoo_chart", yahoo_body, "vix")              # 同一解析规则（含收盘门槛）
    sanity("vix", ser, since=P["seed_end"])
    if ser.empty:
        raise SourceError("Yahoo ^VIX 快照没有任何观测")
    base = store.obs("vix")
    fs, src = store.first_seen("vix")
    common = sorted(set(ser.index) & set(base.index))
    diag = base.copy()
    if common:
        diag.loc[common] = ser.loc[common].values
    end = max(common) if common else base.index.max()
    master = master_calendar(seed["spx"].index, cal, P["seed_end"], end)
    items = compare_series(engine, RP, P, master, store.obs("spx"), store.obs("oas"), base, diag, common)
    v = verdict(items, len(common))
    dd = _diffs(base, ser, common)
    seed_end = pd.Timestamp(P["seed_end"])
    man_p = os.path.join(env.data_dir, "seed", "seed_manifest.json")
    cref = cboe_rec or _latest_cboe(store)
    if cref is None:
        cboe = dict(status="无（索引中没有已采用的 CBOE 快照）")
    else:
        c = store.index.parsed(cref)
        cc = sorted(set(c.index) & set(base.index) & set(c.index[c.index > seed_end]))
        cd = _diffs(base, c, cc)
        cboe = dict(status="参考", file=cref["file"], sha256=cref["sha256"], received_at=cref["received_at"],
                    date_range=_rng(c), common_days=cd["n"], max_abs_diff=cd["max_abs_diff"],
                    max_rel_diff=cd["max_rel_diff"], differ_days=[r["date"] for r in cd["rows"] if r["abs_diff"] != 0])
    meta_rmt = None
    try:
        import json as _j
        meta_rmt = _j.loads(yahoo_body.decode("utf-8"))["chart"]["result"][0]["meta"].get("regularMarketTime")
    except Exception:
        pass
    return dict(
        status=v["status"], reason=v["reason"], priority=PRIORITY,
        sources=dict(
            baseline=dict(desc="冻结暖机种子（≤ seed_end）+ 记录器首次取值", date_range=_rng(base), n=len(base),
                          seed_manifest_sha256=hashlib.sha256(open(man_p, "rb").read()).hexdigest() if os.path.exists(man_p) else None,
                          first_seen_days=len(fs), first_seen_snapshots=sorted({r["sha256"] for r in src.values()})),
            yahoo=dict(file=yahoo_file, sha256=hashlib.sha256(yahoo_body).hexdigest(), received_at=received_at,
                       regularMarketTime=meta_rmt, date_range=_rng(ser), n=len(ser)),
            cboe_reference=cboe),
        n_common=len(common), common_days=[str(d.date()) for d in common],
        common_before_seed_end=[str(d.date()) for d in common if d <= seed_end],
        yahoo_only_days=[str(d.date()) for d in ser.index if d not in set(base.index)],
        max_abs_diff=dd["max_abs_diff"], max_rel_diff=dd["max_rel_diff"], n_identical=dd["n_identical"],
        diffs=dd["rows"], items=items,
        note="核对通过只说明这些共同日上的条件一致，不承诺未来逐日与全 CBOE 路径等价；精度差异按 DA-F1 接受（C3 第 3 节）")
