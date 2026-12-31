"""T01 v1.2 面板构建（规格 docs/design/T01-v1.2_设计_v5.9.md；身份规则见规格 2.7）。

build(px, refs, dates) 输入已按 2.1 过滤的基础有效行（列 tk, di, open, high, low, close, volume），返回：
- panel：每个基础有效行一行，另加 4.4 的缺失日记录（valid_row = False，身份段号为空）；两个分支（rebuild = 重建分支 RA-T，主面板；strict = 严格分支，诊断）的类型与池成员分列；
- events：公司行动记录与跳变事件的账本；bindings：拆股记录的绑定结果；daily_quality：4.4 每日质量记录；
- identity_stats：身份段来源统计（C1 报告要求）。
"""
import math
import time
from fractions import Fraction

import numpy as np
import pandas as pd

from . import actions as A

P = dict(
    gap_days=20,          # C1：缺失 > 20 个交易日后重新出现 → 新身份段
    join_days=5, join_r=0.40,   # C1：换代码拼接
    bind_tol=0.25,        # 3.2 自动绑定：原始价格比与 1/q 的误差
    figi_cand_tol=0.05,   # 3.2 FIGI 候选（只供人工核实）
    jump=math.log(1.8),   # 3.4
    cooling=200,          # 3.4
    win=60, min_days=200, min_px=5.0, min_dv=5e6,   # 4.1（与 v1.1 相同）
    large_n=500,          # 4.1
    scope_rank=800, rank_min_rows=20,   # 2.2b 核查范围
    evidence_days=14,     # 方案 A：时点详情 as_of、退市日与段末相差的天数
    mas=(20, 50, 200),
    near_rank=600,        # 4.3 "今日缺失、昨日排名在前 600"
)
MANUAL_COLUMNS = ["ticker", "exec_date", "mode", "kind", "s", "d", "z", "Z", "basis", "public_date", "doc_url",
                  "supersedes", "independent", "verified", "exec_date_basis"]
# 澄清 C2 Q2：已实现的人工 mode。区间覆盖等未实现的 mode 首次需要时先补实现；在此之前直接停止，不得当作逐行动处理（处置 A1 I04）
MANUAL_MODES = {"per_action"}
# 执行日证据类型（处置 A1 S02；只作记录，不参与计算）
EXEC_DATE_BASIS = ("官方明确交易日", "发放后首交易日推定且与数据相符", "完成稿事后确认")
BRANCHES = ("rebuild", "strict")
R_TYPE, R_TEST, R_PRICE, R_LIQ, R_HIST, R_COOL, R_MISS, R_END = 1, 2, 4, 8, 16, 32, 64, 128
# 4.4 主要原因的优先级：缺失 > 段结束 > 类型 > 冷却 > 历史长度 > 流动性 > 价格（"测试代码"不在规格的序列中，暂放在类型之后，
# 见 reviews/T01-v1.2/实现核对_v5.9.md Q1）
PRIMARY = [(R_MISS, "缺失"), (R_END, "段结束"), (R_TYPE, "类型"), (R_TEST, "测试代码"), (R_COOL, "冷却"), (R_HIST, "历史长度"),
           (R_LIQ, "流动性"), (R_PRICE, "价格")]
REASON_BITS = {nm: bit for bit, nm in PRIMARY}


def reason_set(bits):
    """原因位 → 原因名称集合（4.4）。"""
    return {nm for nm, bit in REASON_BITS.items() if int(bits) & bit}


class RowIndex:
    """(代码, 日序号) → 行号（行可按任意顺序排列）。"""

    def __init__(self, tc, di, nd):
        self.nd = nd
        k = tc.astype(np.int64) * nd + di
        self.order = np.argsort(k, kind="stable")
        self.key = k[self.order]
        self.tc_sorted = tc[self.order]

    def first_ge(self, t, d):
        k = np.asarray(t, np.int64) * self.nd + np.asarray(d, np.int64)
        pos = np.searchsorted(self.key, k)
        ok = (np.asarray(t) >= 0) & (pos < len(self.key))
        pc = np.clip(pos, 0, max(len(self.key) - 1, 0))
        ok &= self.tc_sorted[pc] == np.asarray(t)
        return np.where(ok, self.order[pc], -1)

    def last_le(self, t, d):
        k = np.asarray(t, np.int64) * self.nd + np.asarray(d, np.int64)
        pos = np.searchsorted(self.key, k, side="right") - 1
        ok = (np.asarray(t) >= 0) & (pos >= 0)
        pc = np.clip(pos, 0, max(len(self.key) - 1, 0))
        ok &= self.tc_sorted[pc] == np.asarray(t)
        return np.where(ok, self.order[pc], -1)

    def exact(self, t, d):
        r = self.first_ge(t, d)
        rc = np.clip(r, 0, None)
        return np.where((r >= 0) & (self._di[rc] == np.asarray(d)), r, -1)


def _num(x, default=np.nan):
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


def _date_idx(dates, s):
    """日期 → 第一个 ≥ 该日的交易日序号（超出则为 len(dates)）。"""
    return np.searchsorted(dates, np.asarray(s, dtype=object).astype(str))


def _identity_ends(idn, cats, dates):
    """人工身份清单中结束身份段的记录（action = identity_end）：(代码编码, 登记末日 e 的下标, 公开日下标)。
    e 取 ≤ 登记日期的最后一个市场交易日；公开日缺失时按 DA-3 取 e；公开日下标取 ≥ 公开日的第一个市场交易日。"""
    z = np.zeros(0, np.int64)
    if idn is None or not len(idn) or "action" not in idn:
        return z, z, z
    en = idn[idn.action.astype(str) == "identity_end"]
    t_ = cats.get_indexer(en.ticker.astype(str))
    ok = t_ >= 0
    en, t_ = en[ok], t_[ok]
    e = en.date.astype(str).to_numpy()
    pub = en.public_date.fillna("").astype(str).to_numpy() if "public_date" in en else np.full(len(en), "")
    pub = np.where(pub != "", pub, e)
    e_di = np.searchsorted(dates, e, side="right") - 1
    return t_.astype(np.int64), e_di.astype(np.int64), _date_idx(dates, pub).astype(np.int64)


def _identity_links(idn, cats, dates):
    """人工身份清单中的改名连接（action = identity_link，澄清 C2 Q7）：旧代码（ticker）在 date（旧代码末日）的证券，
    自 new_date 起以 new_ticker 继续，连成同一身份段。公开日须 ≤ new_date，否则不采用。返回 (采用的列表, 不采用的列表)。"""
    if idn is None or not len(idn) or "action" not in idn:
        return [], []
    ok, bad = [], []
    for r in idn[idn.action.astype(str) == "identity_link"].itertuples(index=False):
        rec = dict(old=str(r.ticker), old_last=str(r.date), new=str(getattr(r, "new_ticker", "")), new_date=str(getattr(r, "new_date", "")),
                   public_date=str(getattr(r, "public_date", "") or ""))
        rec["old_t"], rec["new_t"] = cats.get_indexer([rec["old"]])[0], cats.get_indexer([rec["new"]])[0]
        rec["old_last_di"] = int(np.searchsorted(dates, rec["old_last"], side="right") - 1)
        nd_ = int(np.searchsorted(dates, rec["new_date"]))
        rec["new_di"] = nd_ if nd_ < len(dates) and dates[nd_] == rec["new_date"] else -1
        why = ("代码不在日线" if rec["old_t"] < 0 or rec["new_t"] < 0 else
               "新代码首日不是市场交易日" if rec["new_di"] < 0 else
               "公开日缺失或晚于新代码首日" if not rec["public_date"] or rec["public_date"] > rec["new_date"] else "")
        (bad if why else ok).append(dict(rec, why=why))
    return ok, bad


def _missing_records(tc, di, id_seg, id_last, ix, nd, bounds, ends, gap_days):
    """4.4 缺失日记录的生命周期（v5.9 ①–⑦）。输入为按身份段排列的基础有效行。返回 (代码编码, 日下标, 是否段结束, 冲突数)。
    ② 缺失日：k = 自本段截至该日最近一个有效日之后连续缺失的市场交易日数，k ≤ 20 记 {缺失}；
    ③ 首个结束日：k = 21 与人工结束记录（e < m 且公开日 ≤ m）中最早的一天，记 {缺失, 段结束}，之后不再为本段生成记录；
    ⑦ 同一代码进入后继身份段的段界日 B0 起不再为本段生成记录（不记"段结束"）；段界至后继段首个有效日之间不生成记录。"""
    BIG = np.int64(nd + 10**7)
    bkey = np.sort(bounds[0] * BIG + bounds[1]) if len(bounds[0]) else np.zeros(0, np.int64)
    INF = np.int64(2**62)

    def next_bound(t, v):        # 代码 t 在 v 之后的第一个段界
        if not len(bkey):
            return np.full(len(t), INF)
        k = t.astype(np.int64) * BIG + v
        pos = np.searchsorted(bkey, k, side="right")
        val = bkey[np.clip(pos, 0, len(bkey) - 1)]
        same = (pos < len(bkey)) & (val // BIG == t)
        return np.where(same, val % BIG, INF)
    out_t, out_d, out_e = [], [], []

    def emit(tt, start, cnt, end_flag_k):
        cnt = np.clip(cnt, 0, None).astype(np.int64)
        tot = int(cnt.sum())
        if not tot:
            return
        off = np.arange(tot) - np.repeat(np.cumsum(cnt) - cnt, cnt)
        out_t.append(np.repeat(tt, cnt)); out_d.append(np.repeat(start, cnt) + off)
        out_e.append(off + 1 == np.repeat(end_flag_k, cnt))
    n = len(tc)
    # 段内缺口（本段之后仍有有效行）：都记 {缺失}；段界（拼接段中旧代码被重用时）起截停
    if n > 1:
        same = id_seg[1:] == id_seg[:-1]
        g = (di[1:] - di[:-1] - 1).astype(np.int64)
        i = np.flatnonzero(same & (g > 0))
        cap = np.minimum(next_bound(tc[i], di[i]), di[i + 1])
        cnt = np.minimum(np.minimum(cap - di[i] - 1, g[i]), gap_days + 1)
        emit(tc[i], di[i] + 1, cnt, np.where(g[i] > gap_days, gap_days + 1, -1))
    # 段尾
    if n:
        L = id_last
        v = di[L].astype(np.int64); X = tc[L].astype(np.int64)
        nx = ix.first_ge(X, np.minimum(v + 1, nd))
        r_next = np.where(nx >= 0, di[np.clip(nx, 0, None)], nd).astype(np.int64)
        r_next = np.where((nx >= 0) & (v + 1 < nd), r_next, nd)
        m_end = np.full(len(L), INF)
        if len(ends[0]):
            o = np.lexsort((ends[1], ends[0]))
            ek = ends[0][o] * BIG + ends[1][o]
            pos = np.searchsorted(ek, X * BIG + v, side="left")
            pc = np.clip(pos, 0, len(ek) - 1)
            hit = (pos < len(ek)) & (ek[pc] // BIG == X) & (ek[pc] % BIG < r_next)
            m_end = np.where(hit, np.maximum(ends[1][o][pc] + 1, ends[2][o][pc]), INF)
        end_day = np.minimum(v + gap_days + 1, m_end)
        cap = np.minimum(np.minimum(next_bound(X, v), r_next), nd)       # 不含
        last = np.minimum(end_day, cap - 1)
        emit(X, v + 1, last - v, np.where(end_day < cap, end_day - v, -1))
    if not out_t:
        z = np.zeros(0, np.int64)
        return z, z, np.zeros(0, bool), 0
    mt, md, me = np.concatenate(out_t), np.concatenate(out_d), np.concatenate(out_e)
    clash = ix.exact(mt, md) >= 0           # 同一代码同一日已有有效行：不生成（守护，正常不应出现）
    o = np.lexsort((md[~clash], mt[~clash]))
    return mt[~clash][o], md[~clash][o], me[~clash][o], int(clash.sum())


# ====================================================================== 主函数
def build(px, refs, dates, p=P, log=print, ref_date=None, rat_fixed=None, id_fixed=None):
    t0 = time.time()
    nd = len(dates)
    ref = ref_date or dates[-1]
    stats = {}
    px = px[px.di < nd]
    cats = pd.Index(sorted(px.tk.astype(str).unique()), dtype=object)
    tc0 = cats.get_indexer(px.tk.astype(str)).astype(np.int32)
    o0 = np.lexsort((px.di.to_numpy(), tc0))
    tc = tc0[o0]; di = px.di.to_numpy()[o0].astype(np.int32)
    op = px.open.to_numpy(np.float32)[o0]; hi = px.high.to_numpy(np.float32)[o0]; lo = px.low.to_numpy(np.float32)[o0]
    c = px.close.to_numpy(float)[o0]; v = px.volume.to_numpy(float)[o0]
    del px, o0, tc0
    n = len(tc)
    log(f"  build: {n:,} 行，{len(cats):,} 个代码")

    # ------------------------------------------------------------------ 身份段（2.7；截断运行以全量导出的 id_fixed 为固定输入 RA-ID）
    first_tk = np.r_[True, tc[1:] != tc[:-1]] if n else np.zeros(0, bool)
    cut = first_tk.copy()
    why = np.full(n, "", dtype=object)
    why[first_tk] = "代码首次出现"
    b0 = np.full(n, -1, np.int64)          # 段界日 B0（FIGI 切换、人工身份清单）的市场日历下标，供 4.4 第⑦条
    ix0 = RowIndex(tc, di, nd)
    ix0._di = di
    ends = _identity_ends(refs.get("identity"), cats, dates)
    links, links_bad = _identity_links(refs.get("identity"), cats, dates) if id_fixed is None else ([], [])
    link_rows = []
    joins = []
    stats["figi_next_month_fill"] = 0
    stats["figi_change_DA3"] = 0

    def mark(rows, reason, bdays):
        for r_, b_ in zip(rows, bdays):
            if first_tk[r_]:
                continue
            if not cut[r_]:
                why[r_] = reason
                cut[r_] = True
            if b_ >= 0:
                b0[r_] = b_ if b0[r_] < 0 else min(b0[r_], b_)
    pit = refs["pit"]
    if id_fixed is None:
        gap = np.r_[0, di[1:] - di[:-1] - 1] if n else np.zeros(0, int)
        g_cut = ~first_tk & (gap > p["gap_days"])
        why[g_cut] = "缺口>20日"; cut |= g_cut
        # 代码重用：月度快照中同一代码 composite_figi 变化；段界 = 首次出现新 FIGI 的月份第一个市场交易日
        pf = pit[pit.composite_figi.astype(str) != ""].sort_values(["ticker", "snap"], kind="mergesort")
        prevf = pf.groupby("ticker").composite_figi.shift()
        ch = pf[prevf.notna() & (prevf != pf.composite_figi)]
        # Q7：人工 identity_link 涉及的代码，同一变化由快照在新代码首日所在月或下月检出的 FIGI 自动切段（月初段界）让位于人工段界
        if links:
            yield_ = set()
            for lk in links:
                m0 = lk["new_date"][:7]
                y_, mo = int(m0[:4]), int(m0[5:7])
                m1 = f"{y_ + (mo == 12):04d}-{mo % 12 + 1:02d}"
                for tk_ in (lk["old"], lk["new"]):
                    yield_ |= {(tk_, m0), (tk_, m1)}
            drop = np.array([(a_, b_[:7]) in yield_ for a_, b_ in zip(ch.ticker.astype(str), ch.snap.astype(str))], bool)
            stats["figi_cut_yield_to_link"] = ch[drop][["ticker", "snap"]].astype(str).to_dict("records")
            ch = ch[~drop]
        ms = _date_idx(dates, ch.snap.astype(str).str[:7] + "-01")
        rows_f = ix0.first_ge(cats.get_indexer(ch.ticker.astype(str)), np.minimum(ms, nd))
        okf = rows_f >= 0
        before = int(cut.sum())
        mark(rows_f[okf], "代码重用（FIGI 变化）", ms[okf])
        stats["figi_change_DA3"] = int(cut.sum()) - before
        # 人工身份清单：identity_start（段界 = 登记日期）；identity_end（e 之后再出现即为新身份段，段界 = 再出现的日子）
        idn = refs.get("identity")
        if idn is not None and len(idn):
            act = idn.action.astype(str) if "action" in idn else pd.Series("identity_start", index=idn.index)
            st = idn[act.isin(["identity_start", "", "nan"])]
            dd = _date_idx(dates, st.date.astype(str))
            rows_i = ix0.first_ge(cats.get_indexer(st.ticker.astype(str)), np.minimum(dd, nd))
            mark(rows_i[rows_i >= 0], "人工 identity_start", dd[rows_i >= 0])
        if len(ends[0]):
            rows_e = ix0.first_ge(ends[0], np.minimum(ends[1] + 1, nd))
            ok_e = rows_e >= 0
            mark(rows_e[ok_e], "人工 identity_end", di[rows_e[ok_e]])
        # Q7 identity_link：新代码首日为人工段界；旧代码末日所在的段之后与之连接（连接在拼接一节执行）
        for lk in links:
            r_n = ix0.exact([lk["new_t"]], [lk["new_di"]])[0]
            r_o = ix0.last_le([lk["old_t"]], [lk["old_last_di"]])[0]
            if r_n < 0 or r_o < 0 or di[r_o] >= di[r_n]:
                links_bad.append(dict(lk, why="新代码首日无基础有效行，或旧代码末日之前无行，或顺序不符")); continue
            mark([r_n], "人工 identity_link", [lk["new_di"]])
            link_rows.append((int(r_o), int(r_n), lk))
    else:
        fx = id_fixed
        t_f = cats.get_indexer(fx.ticker.astype(str))
        fdi = np.searchsorted(dates, fx.first_date.astype(str).to_numpy())
        okd = (fdi < nd) & (dates[np.minimum(fdi, nd - 1)] == fx.first_date.astype(str).to_numpy()) & (t_f >= 0)
        rows = np.where(okd, ix0.exact(np.where(okd, t_f, -1), np.minimum(fdi, nd - 1)), -1)
        ok = rows >= 0
        cut[rows[ok]] = True
        why[rows[ok]] = fx.reason.astype(str).to_numpy()[ok]
        bd = fx.b0_date.fillna("").astype(str).to_numpy()
        hasb = ok & (bd != "")
        b0[rows[hasb]] = np.searchsorted(dates, bd[hasb])
    seg0 = np.cumsum(cut) - 1
    nseg0 = int(seg0[-1] + 1) if n else 0
    sf0 = np.flatnonzero(cut); sl0 = np.r_[sf0[1:] - 1, n - 1] if n else np.zeros(0, int)
    stats["identity_cuts"] = pd.Series(why[cut]).value_counts().to_dict()
    # 4.4 第⑦条用的段界（同一代码进入后继身份段的市场交易日）：全量取自本次切段；截断取自固定输入（含截断日之后才有首行的段）
    if id_fixed is None:
        hb = np.flatnonzero(b0 >= 0)
        bounds = (tc[hb].astype(np.int64), b0[hb])
    else:
        bd_all = id_fixed.b0_date.fillna("").astype(str).to_numpy()
        tb = cats.get_indexer(id_fixed.ticker.astype(str))
        mb = (bd_all != "") & (tb >= 0)
        bounds = (tb[mb].astype(np.int64), np.searchsorted(dates, bd_all[mb]).astype(np.int64))

    # 换代码拼接（2.7）：同一 FIGI 在相邻快照换代码；旧段末日 < 新段首日、市场日历下标差 ≤ 5；衔接简单收益按精确有理数
    # 5·|C_新首 − C_旧末| < 2·C_旧末；配对双向唯一
    parent = np.arange(nseg0)

    def find(a):
        while parent[a] != a:
            parent[a] = parent[parent[a]]; a = parent[a]
        return a
    piece_key = [f"{cats[tc[sf0[k]]]}|{dates[di[sf0[k]]]}" for k in range(nseg0)]
    man_pairs = [(int(seg0[r_o]), int(seg0[r_n]), lk) for r_o, r_n, lk in link_rows]
    man_pieces = {x for a_, b_, _ in man_pairs for x in (a_, b_)}
    if id_fixed is None and len(pit):
        snaps = np.array(sorted(pit.snap.astype(str).unique()))
        q = pit[pit.composite_figi.astype(str) != ""]
        q = q[~q.duplicated(["composite_figi", "snap"], keep=False)]
        q = q.assign(k=np.searchsorted(snaps, q.snap.astype(str).to_numpy())).sort_values(["composite_figi", "k"], kind="mergesort")
        pt = q.groupby("composite_figi").ticker.shift(); pk = q.groupby("composite_figi").k.shift()
        ren = q[pt.notna() & (pt != q.ticker) & (q.k - pk == 1)].assign(old=pt, kold=pk)
        cand = {}
        for r in ren.itertuples(index=False):
            a, b = cats.get_indexer([str(r.old)])[0], cats.get_indexer([str(r.ticker)])[0]
            rec = dict(figi=r.composite_figi, old=r.old, new=r.ticker, snap=r.snap, public_date_basis="inferred_DA3")
            if a < 0 or b < 0:
                continue
            ra = ix0.last_le([a], [np.searchsorted(dates, snaps[int(r.kold)], side="right") - 1])[0]
            rb = ix0.first_ge([b], [np.searchsorted(dates, str(r.snap))])[0]
            if ra < 0 or rb < 0:
                continue
            so, sn = int(seg0[ra]), int(seg0[rb])
            if so == sn or (so, sn) in cand:
                continue
            if so in man_pieces or sn in man_pieces:      # Q7：人工 identity_link 涉及的证券，FIGI 自动拼接一律让位
                joins.append({**rec, "status": "人工身份清单优先（identity_link），不自动拼接"}); continue
            lo_, fn = sl0[so], sf0[sn]
            g = int(di[fn] - di[lo_])
            if g < 1 or g > p["join_days"]:
                joins.append({**rec, "status": "相隔不符（须旧段末日 < 新段首日且相隔 ≤ 5）", "gap": g}); continue
            co, cn = Fraction(float(c[lo_])), Fraction(float(c[fn]))
            rj = float(c[fn] / c[lo_] - 1)
            if not (5 * abs(cn - co) < 2 * co):
                joins.append({**rec, "status": "衔接收益≥40%", "gap": g, "r": rj}); continue
            cand[(so, sn)] = dict(rec, gap=g, r=rj, date=dates[di[fn]],
                                  next_month_fill=bool(str(dates[di[fn]])[:7] < str(r.snap)[:7]))
        n_old = pd.Series([k[0] for k in cand]).value_counts().to_dict() if cand else {}
        n_new = pd.Series([k[1] for k in cand]).value_counts().to_dict() if cand else {}
        for (so, sn), rec in cand.items():
            if n_old[so] > 1 or n_new[sn] > 1:
                joins.append({**rec, "status": "配对不唯一"}); continue
            parent[sn] = find(so)
            joins.append({**rec, "status": "拼接"})
            stats["figi_next_month_fill"] += int(rec["next_month_fill"])
    for so, sn, lk in man_pairs:       # Q7：人工改名连接（优先于自动拼接）
        parent[find(sn)] = find(so)
        joins.append(dict(figi="", old=lk["old"], new=lk["new"], snap="", public_date_basis="official_doc",
                          status="人工 identity_link", gap=int(di[sf0[sn]] - di[sl0[so]]), date=lk["new_date"],
                          public_date=lk["public_date"]))
    stats["identity_link_used"] = len(man_pairs)
    stats["identity_link_rejected"] = [{k: v for k, v in x.items() if k in ("old", "old_last", "new", "new_date", "public_date", "why")}
                                       for x in links_bad]
    if id_fixed is not None and nseg0:
        kpos = {k: i for i, k in enumerate(piece_key)}
        for k_, r_ in zip(id_fixed.ticker.astype(str) + "|" + id_fixed.first_date.astype(str), id_fixed.root.astype(str)):
            if k_ in kpos and r_ in kpos and k_ != r_:
                parent[kpos[k_]] = kpos[r_]
    root = np.array([find(x) for x in range(nseg0)], dtype=np.int64)
    if id_fixed is None:
        id_fixed_out = pd.DataFrame({"ticker": [cats[tc[sf0[k]]] for k in range(nseg0)],
                                     "first_date": [dates[di[sf0[k]]] for k in range(nseg0)],
                                     "reason": why[sf0] if nseg0 else [],
                                     "b0_date": [dates[b0[sf0[k]]] if 0 <= b0[sf0[k]] < nd else "" for k in range(nseg0)],
                                     "root": [piece_key[root[k]] for k in range(nseg0)]})
    else:
        id_fixed_out = id_fixed
    rid = root[seg0] if n else np.zeros(0, np.int64)
    # 重叠日（拼接当天两个代码都有行）：保留成交额较大的一行（2.1 同一证券同一日只有一行）
    dv = c * v
    ordr = np.lexsort((tc, -v, -dv, di, rid))
    rr, dd = rid[ordr], di[ordr]
    dup = np.r_[False, (rr[1:] == rr[:-1]) & (dd[1:] == dd[:-1])] if n else np.zeros(0, bool)
    keep = np.sort(ordr[~dup]) if n else ordr
    dup_rows = pd.DataFrame({"ticker": cats.to_numpy()[tc[ordr[dup]]], "date": dates[di[ordr[dup]]], "reason": "拼接重叠日"})
    # 按身份段重排
    keep = keep[np.lexsort((di[keep], rid[keep]))]
    tc, di, op, hi, lo, c, v, dv, rid, why_k, cutk = tc[keep], di[keep], op[keep], hi[keep], lo[keep], c[keep], v[keep], \
        dv[keep], rid[keep], why[keep], cut[keep]
    # 重排前的数组之后不再使用：释放（全量约 4,100 万行，内存）
    del ix0, why, cut, b0, seg0, first_tk, keep, ordr, rr, dd
    if id_fixed is None:
        del gap, g_cut
    n = len(tc)
    idf = np.r_[True, rid[1:] != rid[:-1]] if n else np.zeros(0, bool)
    id_seg = np.cumsum(idf) - 1
    nid = int(id_seg[-1] + 1) if n else 0
    id_first = np.flatnonzero(idf); id_last = np.r_[id_first[1:] - 1, n - 1] if n else np.zeros(0, int)
    pos_in_id = np.arange(n) - id_first[id_seg] if n else np.zeros(0, int)
    id_reason = why_k[id_first]                       # 身份段起点的原因（拼接后保留首段原因）
    ix = RowIndex(tc, di, nd)
    ix._di = di
    stats["identity_segments"] = int(nid)
    stats["joins"] = pd.Series([j["status"] for j in joins]).value_counts().to_dict() if joins else {}
    stats["joins_DA3"] = int(sum(j["status"] == "拼接" for j in joins))
    stats["duplicate_rows_on_join"] = int(dup.sum()) if n else 0
    tick = cats.to_numpy()
    log(f"  身份段 {nid:,}（拼接 {stats['joins_DA3']}）{time.time() - t0:.0f}s")

    # ------------------------------------------------------------------ 类型证据（2.6）
    tall = refs["tall"]
    tf = tall[tall.composite_figi.astype(str) != ""]
    figi_type = {}
    for f, t in zip(tf.composite_figi, tf.type):
        if t not in ("CS", "") and f not in figi_type:
            figi_type[f] = t
    ev_rows = []
    seg_last_dt = pd.to_datetime(dates[di[id_last]]) if nid else pd.DatetimeIndex([])
    # 月度快照：类型 = 按 FIGI 查 tickers_all（方案 A）；无 FIGI 的出现不作为证据；属于含快照日的身份段，
    # 或快照日后 23 个交易日内开始的身份段（月中新上市）
    if len(pit):
        q = pit[pit.composite_figi.astype(str) != ""]
        t_ = cats.get_indexer(q.ticker.astype(str)); od = _date_idx(dates, q.snap.astype(str))
        r1 = ix.last_le(t_, np.minimum(od, nd - 1))
        r1c = np.clip(r1, 0, None)
        inside = (r1 >= 0) & (od < nd) & (di[id_last[id_seg[r1c]]] >= od)
        r2 = ix.first_ge(t_, od)
        r2c = np.clip(r2, 0, None)
        soon = ~inside & (r2 >= 0) & (di[r2c] - od <= 23)
        seg = np.where(inside, id_seg[r1c], np.where(soon, id_seg[r2c], -1))
        ty = np.array([figi_type.get(f, "CS") for f in q.composite_figi])
        for sg, o_, t2 in zip(seg[seg >= 0], od[seg >= 0], ty[seg >= 0]):
            ev_rows.append((sg, o_, t2, 0, "月度快照", len(ev_rows)))
    # 时点详情：段末与 as_of 相差 ≤ 14 天的身份段（最近者），否则含 as_of 的身份段
    dp = refs["dpit"]
    dp = dp[dp.type.notna() & (dp.type.astype(str) != "") & dp.as_of.notna()]
    if len(dp) and nid:
        tq = cats.get_indexer(dp.ticker_query.astype(str))
        ao = pd.to_datetime(dp.as_of.astype(str), errors="coerce")
        segdf = pd.DataFrame({"sg": np.arange(nid), "tc": tc[id_first], "last": seg_last_dt,
                              "first": pd.to_datetime(dates[di[id_first]])})
        m = pd.DataFrame({"i": np.arange(len(dp)), "tc": tq, "ao": ao.to_numpy(), "ty": dp.type.astype(str).to_numpy()})
        m = m[(m.tc >= 0) & m.ao.notna()].merge(segdf, on="tc")
        m["dist"] = (m["last"] - m.ao).abs().dt.days
        near = m[m.dist <= p["evidence_days"]].sort_values(["i", "dist"]).drop_duplicates("i")
        rest = m[~m.i.isin(near.i) & (m["first"] <= m.ao) & (m.ao <= m["last"])].drop_duplicates("i")
        for t_ in pd.concat([near, rest]).sort_values("i", kind="mergesort").itertuples(index=False):   # 按输入顺序
            ev_rows.append((t_.sg, int(np.searchsorted(dates, t_.ao.strftime("%Y-%m-%d"))), t_.ty, 1, "时点详情", len(ev_rows)))
    # 今日清单（方案 A，同一实体）：该代码最后一段，段延续到参考日，或退市日与段末相差 ≤ 14 天
    if nid and len(tall):
        st = pd.Series(tall.type.astype(str).to_numpy(), index=tall.ticker.astype(str))
        dl = pd.Series(pd.to_datetime(tall.delisted_utc.astype(str).str[:10], errors="coerce").to_numpy(),
                       index=tall.ticker.astype(str))
        last_tk = tc[id_last]
        is_last = id_last == pd.Series(id_last).groupby(last_tk).transform("max").to_numpy()
        ref_di = int(np.searchsorted(dates, ref))
        for sg in np.flatnonzero(is_last):
            tk_ = tick[last_tk[sg]]
            if tk_ not in st.index:
                continue
            to_end = dates[di[id_last[sg]]] >= ref
            dlv = dl.get(tk_)
            match = pd.notna(dlv) and abs((dlv - seg_last_dt[sg]).days) <= p["evidence_days"]
            if to_end or match:
                ty_ = st[tk_] if st[tk_] != "" else "CS"
                ev_rows.append((sg, max(ref_di, nd), ty_, 2, "今日清单", len(ev_rows)))
    tev = pd.DataFrame(ev_rows, columns=["seg", "obs_di", "type", "prio", "src", "seq"]).astype(
        {"seg": np.int64, "obs_di": np.int64, "prio": np.int64, "type": object, "src": object, "seq": np.int64})
    # 同一身份段、同一观察日：月度快照（0）> 时点详情（1）> 今日清单（2）；同一来源内最后出现者优先（2.6，v5.6 Gemini I1）
    tev = tev.sort_values(["seg", "obs_di", "prio", "seq"], ascending=[True, True, False, True], kind="mergesort")
    tev = tev.drop_duplicates(["seg", "obs_di"], keep="last").drop(columns=["seq"])
    # 严格分支：观察日 ≤ 当日的最新证据；重建分支：此前无观察的日子用最早一条证据回填（RA-T）
    # 按身份段分块计算（每块约 400 万行，块界都在身份段起点），减少内存峰值
    chunks = _chunks(id_first, n)
    vocab = ["未知"] + sorted(set(tev.type.astype(str)) - {"未知"})
    vmap = {t: i for i, t in enumerate(vocab)}
    tv = tev.assign(code=tev.type.astype(str).map(vmap).astype(np.int16))[["seg", "obs_di", "code", "src"]]
    first_ev = tv.sort_values(["seg", "obs_di"]).drop_duplicates("seg").set_index("seg")
    seg_key = pd.Series([f"{tick[tc[i]]}|{dates[di[i]]}" for i in id_first])
    rat_out = pd.DataFrame({"seg_key": seg_key.reindex(first_ev.index).to_numpy(),
                            "type": [vocab[x] for x in first_ev.code.to_numpy()],
                            "obs_date": [dates[x] if x < nd else "参考日" for x in first_ev.obs_di.to_numpy()],
                            "src": first_ev.src.to_numpy()})
    if rat_fixed is not None:   # RA-T 固定输入（H2）：每个身份段最早一条证据，键 = 段首代码 + 段首日期
        fx = rat_fixed.set_index("seg_key")
        for t_ in fx.type.unique():
            if t_ not in vmap:
                vmap[t_] = len(vocab); vocab.append(t_)
        k_ = seg_key[seg_key.isin(fx.index)]
        first_ev = pd.DataFrame({"code": fx.type.reindex(k_).map(vmap).astype(np.int16).to_numpy(),
                                 "obs_di": [int(np.searchsorted(dates, o)) if o != "参考日" else nd + 10**6
                                            for o in fx.obs_date.reindex(k_)]}, index=k_.index)
    ty_s = np.zeros(n, np.int16); obs_s = np.full(n, -1, np.int32)
    tvs = tv.sort_values("obs_di")
    for a0, a1 in chunks:
        rows = pd.DataFrame({"seg": id_seg[a0:a1].astype(np.int64), "di": di[a0:a1].astype(np.int64), "row": np.arange(a0, a1)})
        ev_c = tvs[(tvs.seg >= id_seg[a0]) & (tvs.seg <= id_seg[a1 - 1])].rename(columns={"obs_di": "di"})
        ev_c = ev_c.assign(obs=ev_c["di"], di=ev_c["di"].astype(np.int64))
        mm = pd.merge_asof(rows.sort_values("di"), ev_c[["seg", "di", "code", "obs"]], on="di", by="seg",
                           direction="backward").sort_values("row")
        ty_s[a0:a1] = mm.code.fillna(0).astype(np.int16).to_numpy()
        obs_s[a0:a1] = mm.obs.fillna(-1).astype(np.int32).to_numpy()
    del tvs
    has_ev = np.zeros(nid, bool); has_ev[first_ev.index.to_numpy()] = True
    fe_code = np.zeros(nid, np.int16); fe_code[first_ev.index.to_numpy()] = first_ev.code.to_numpy()
    fe_obs = np.full(nid, -1, np.int64); fe_obs[first_ev.index.to_numpy()] = first_ev.obs_di.to_numpy()
    back = (ty_s == 0) & has_ev[id_seg]
    ty_r = ty_s.copy(); ty_r[back] = fe_code[id_seg[back]]
    obs_r = obs_s.astype(np.int64); obs_r[back] = fe_obs[id_seg[back]]
    basis_vocab = ["observed", "backfill_RA-T", "no_evidence", "unknown"]
    basis_r = np.where(back, 1, np.where(ty_s == 0, 2, 0)).astype(np.int8)
    basis_s = np.where(ty_s == 0, 3, 0).astype(np.int8)
    stats["type_evidence"] = tev.src.value_counts().to_dict()
    eligible_codes = np.array([vmap.get("CS", -9), 0])
    log(f"  类型 {time.time() - t0:.0f}s")

    # ------------------------------------------------------------------ 核查范围排名（2.2b）：已观察类型，身份段窗口
    pop = np.isin(ty_s, eligible_codes)
    med_dv_scope = np.full(n, np.nan)
    for a0, a1 in chunks:
        x = pd.Series(dv[a0:a1]).rolling(p["win"], min_periods=p["win"]).median().to_numpy()
        pi = pos_in_id[a0:a1]
        sm = pi < p["win"] - 1
        if sm.any():
            e_ = pd.Series(dv[a0:a1][sm]).groupby(id_seg[a0:a1][sm]).expanding(min_periods=p["rank_min_rows"]).median()
            x = x.copy(); x[sm] = e_.reset_index(level=0, drop=True).sort_index().to_numpy()
        x = np.where(pi < p["rank_min_rows"] - 1, np.nan, x)
        med_dv_scope[a0:a1] = x
    scope_rank = _daily_rank(di, med_dv_scope, tc, pop & np.isfinite(med_dv_scope)).astype(np.float32)
    del med_dv_scope, pop
    log(f"  核查范围排名 {time.time() - t0:.0f}s")

    # ------------------------------------------------------------------ 公司行动账本（3.2、2.2b、3.3、2.2a）
    prev = np.arange(n, dtype=np.int64) - 1
    if n:
        prev[idf] = -1
    type_strict_str = _Lazy(ty_s, vocab)
    led, bind_rows = _ledger(refs, dates, tick, tc, di, c, cats, ix, id_seg, idf, prev, scope_rank, type_strict_str,
                             obs_s, p)
    nt = len(led.intervals)
    has_p = prev >= 0
    mult_P = np.full(n, np.nan)
    mult_P[has_p] = c[has_p] / c[prev[has_p]]
    mult_T = mult_P.copy()
    adopted = np.zeros(n, bool)
    restart = np.zeros(n, bool)
    comp_rows = []
    inkind_missing = []     # 被派发证券在生效日没有收盘（任务卡：停下列出，不估值）
    for t_row, acts in led.intervals.items():
        pr_ = prev[t_row]
        z_t = None
        zs = sorted({a.Z for a in acts if a.kind in ("inkind", "z_split") and a.Z})
        if zs:     # 被派发证券在 t 日的原始收盘（按当日行情行上的代码）；找不到的登记，按 2.3 value_preserving 处理
            zr = ix.exact(cats.get_indexer(zs), np.full(len(zs), di[t_row]))
            z_t = {z: (float(c[r_]) if r_ >= 0 else None) for z, r_ in zip(zs, zr)}
            for z, r_ in zip(zs, zr):
                if r_ < 0:
                    inkind_missing.append(dict(ticker=tick[tc[t_row]], t=dates[di[t_row]], Z=z))
        r = A.compose(acts, c[pr_], c[t_row], z_t)
        adopted[t_row] = True
        if r.status != "ok":
            restart[t_row] = True
        else:
            mult_P[t_row] = r.G; mult_T[t_row] = r.T
        comp_rows.append(dict(row=t_row, q=r.q, D=r.D, m=r.m, G=r.G, T=r.T, status=r.status,
                              assumptions="+".join(r.assumptions), n_actions=len(acts),
                              b=A.d8_bound(acts, c[pr_]) if any(a.kind == "split" for a in acts) else 0.0))
    comp = pd.DataFrame(comp_rows)
    log(f"  账本：{nt:,} 个区间 {time.time() - t0:.0f}s")

    # ------------------------------------------------------------------ 3.4 未解释大跳变与冷却
    ok_j = has_p & ~adopted & ~restart
    lg = np.full(n, np.nan)
    lg[ok_j] = np.log(mult_P[ok_j])
    up = ok_j & (lg > p["jump"]); down = ok_j & (lg < -p["jump"])
    del lg, ok_j, adopted, has_p
    jump_code = np.where(up, 1, np.where(down, 2, 0)).astype(np.int8)          # 0 无、1 up、2 down
    jump_id = np.where(up | down, np.cumsum(up | down), 0).astype(np.int32)
    cooling = np.zeros(n, np.int16)
    for a0, a1 in chunks:
        last_up = np.where(up[a0:a1], np.arange(a0, a1), np.nan)
        s_last = pd.Series(last_up).groupby(id_seg[a0:a1]).ffill().to_numpy()
        cc = np.where(np.isfinite(s_last), np.arange(a0, a1) - np.nan_to_num(s_last, nan=0) + 1, 0)
        cooling[a0:a1] = np.where((cc >= 1) & (cc <= p["cooling"]), cc, 0)

    # ------------------------------------------------------------------ 计算段与坐标（2.3，前向，每段第一天为 1）与均线
    compf = idf | restart
    comp_seg = (np.cumsum(compf) - 1).astype(np.int32)
    cf = np.flatnonzero(compf)
    n_comp = (np.arange(n) - cf[comp_seg] + 1).astype(np.int32) if n else np.zeros(0, np.int32)
    del cf
    coord_P = np.empty(n); coord_T = np.empty(n)
    above = {(nm, w): np.zeros(n, bool) for nm in ("T", "P") for w in p["mas"]}
    ma_ok = {(nm, w): np.zeros(n, bool) for nm in ("T", "P") for w in p["mas"]}
    for a0, a1 in chunks:
        cs = comp_seg[a0:a1]; cfl = compf[a0:a1]
        for nm, mult, coord in (("P", mult_P, coord_P), ("T", mult_T, coord_T)):
            lx = np.where(cfl, 0.0, np.log(mult[a0:a1]))
            coord[a0:a1] = np.exp(pd.Series(lx).groupby(cs).cumsum().to_numpy())
            s_ = pd.Series(coord[a0:a1])
            for w in p["mas"]:
                ma = s_.groupby(cs).rolling(w, min_periods=w).mean().reset_index(level=0, drop=True).sort_index().to_numpy()
                above[(nm, w)][a0:a1] = np.where(np.isfinite(ma), coord[a0:a1] > ma, False)
                ma_ok[(nm, w)][a0:a1] = np.isfinite(ma)
    log(f"  坐标与均线 {time.time() - t0:.0f}s")

    # ------------------------------------------------------------------ 4.1 资格与池
    med_c = np.full(n, np.nan); med_dv = np.full(n, np.nan)
    for a0, a1 in chunks:
        msk = pos_in_id[a0:a1] < p["win"] - 1
        med_c[a0:a1] = np.where(msk, np.nan, pd.Series(c[a0:a1]).rolling(p["win"], min_periods=p["win"]).median().to_numpy())
        med_dv[a0:a1] = np.where(msk, np.nan, pd.Series(dv[a0:a1]).rolling(p["win"], min_periods=p["win"]).median().to_numpy())
    test_mask = _test_codes(refs.get("excluded"), tick, tc, dates, di)
    base_fail = np.zeros(n, np.int16)
    base_fail |= np.where(test_mask, R_TEST, 0).astype(np.int16)
    base_fail |= np.where(~(med_c >= p["min_px"]), R_PRICE, 0).astype(np.int16)
    base_fail |= np.where(~(med_dv >= p["min_dv"]), R_LIQ, 0).astype(np.int16)
    base_fail |= np.where(n_comp < p["min_days"], R_HIST, 0).astype(np.int16)
    cool_fail = np.where(cooling > 0, R_COOL, 0).astype(np.int16)
    cols = dict(ticker=tc, di=di, id_seg=id_seg.astype(np.int32), comp_seg=comp_seg, n_comp=n_comp,
                open=op, high=hi, low=lo, close=c, volume=v, valid_row=np.ones(n, bool), mult_P=mult_P, mult_T=mult_T,
                coord_P=coord_P, coord_T=coord_T, jump_class=jump_code, jump_event_id=jump_id, cooling_count=cooling,
                scope_rank=scope_rank, med60_close=med_c, med60_dv=med_dv)
    for nm in ("T", "P"):
        for w in p["mas"]:
            cols[f"above{w}_{nm}"] = above[(nm, w)]
            cols[f"ma{w}_ok_{nm}"] = ma_ok[(nm, w)]
    del above, ma_ok
    near_rank = {}
    for br, ty, basis, obs in (("rebuild", ty_r, basis_r, obs_r), ("strict", ty_s, basis_s, obs_s)):
        type_fail = np.where(np.isin(ty, eligible_codes), 0, R_TYPE).astype(np.int16)
        fail_pol = base_fail | type_fail | cool_fail
        ctl = (base_fail | type_fail) == 0; pol = fail_pol == 0
        cols[f"type_{br}"] = ty; cols[f"type_basis_{br}"] = basis
        cols[f"type_obs_{br}"] = np.where((obs >= 0) & (obs < nd), obs, -1).astype(np.int32)
        cols[f"ctl_{br}"] = ctl; cols[f"pol_{br}"] = pol
        rk_ctl = _daily_rank(di, med_dv, tc, ctl)          # 满足 4.1 第 1–4 项者按 60 日成交额中位数的名次
        cols[f"ctl_large_{br}"] = np.where(np.isfinite(rk_ctl), rk_ctl <= p["large_n"], False)
        near_rank[br] = np.where(np.isfinite(rk_ctl), rk_ctl <= p["near_rank"], False)    # 4.3 名次 ≤ 600
        del rk_ctl
        cols[f"pol_large_{br}"] = _top_n(di, med_dv, tc, pol, p["large_n"])
        cols[f"reasons_{br}"] = fail_pol
        prim = np.zeros(n, np.int8)
        for k_, (bit, name) in reversed(list(enumerate(PRIMARY))):
            prim[(fail_pol & bit) > 0] = k_ + 1
        cols[f"reason_main_{br}"] = prim
    cats_vocab = dict(ticker=list(cats), date=list(dates), jump_class=["", "up", "down"], type_rebuild=vocab, type_strict=vocab,
                      type_basis_rebuild=basis_vocab, type_basis_strict=basis_vocab,
                      reason_main_rebuild=[""] + [nm_ for _, nm_ in PRIMARY], reason_main_strict=[""] + [nm_ for _, nm_ in PRIMARY])
    dq = _daily_quality(cols, nd, p, near_rank)
    del near_rank
    # 4.4 缺失日记录（v5.9 生命周期 ①–⑦）：追加到面板末尾，valid_row = False，身份段号与计算字段为空
    m_tc, m_di, m_end, n_clash = _missing_records(tc, di, id_seg, id_last, ix, nd, bounds, ends, p["gap_days"])
    stats["inkind_missing_close"] = inkind_missing
    stats["missing_records"] = int(len(m_tc)); stats["missing_end_markers"] = int(m_end.sum())
    stats["missing_clash_dropped"] = n_clash
    # 追加前释放已写入 cols、之后不再使用的局部数组，原地追加时旧数组才能逐列释放（全量约 4,100 万行，内存）
    del op, hi, lo, c, v, dv, coord_P, coord_T, cooling, med_c, med_dv, n_comp, comp_seg, mult_T, scope_rank, \
        ty_r, ty_s, obs_r, obs_s, basis_r, basis_s, base_fail, cool_fail, pos_in_id, ty, basis, obs, type_fail, fail_pol, \
        ctl, pol, prim
    cols = _append_missing(cols, m_tc, m_di, m_end, cats_vocab)
    panel = to_frame(cols, cats_vocab) if len(cols["di"]) <= 5_000_000 else None

    # ------------------------------------------------------------------ 事件表
    events = led.events
    if len(comp):
        comp["ticker"] = tick[tc[comp.row]]; comp["t"] = dates[di[comp.row]]; comp["id_seg"] = id_seg[comp.row]
        events = events.merge(comp.drop(columns=["row"]).rename(columns={"status": "interval_status"}),
                              on=["id_seg", "t"], how="left", suffixes=("", "_interval"))
        if "interval_status" in events:
            us = events.interval_status == "unsupported_compound"
            events.loc[us & (events.status == "采用"), "status"] = "unsupported_compound"
    jm = up | down
    jumps = pd.DataFrame({"ticker": tick[tc[jm]], "date": dates[di[jm]], "kind": np.where(up[jm], "jump_up", "jump_down"),
                          "id": ["J" + str(x) for x in jump_id[jm]], "G": mult_P[jm], "id_seg": id_seg[jm],
                          "status": "未解释大跳变"})
    events = pd.concat([events, jumps], ignore_index=True)
    gap_segs = np.flatnonzero(id_reason == "缺口>20日")
    stats["gap_segments"] = int(len(gap_segs))
    in_large = (cols["pol_large_rebuild"] | cols["ctl_large_rebuild"])[:n]
    stats["gap_segments_in_large"] = int(len(np.unique(id_seg[np.isin(id_seg, gap_segs) & in_large])))
    stats["identity_by_reason"] = pd.Series(id_reason).value_counts().to_dict()
    stats["seconds"] = time.time() - t0
    return dict(panel=panel, cols=cols, vocab=cats_vocab, events=events, bindings=bind_rows, daily_quality=dq,
                joins=pd.DataFrame(joins), rat_fixed=rat_out, type_evidence=tev, duplicate_rows=dup_rows, stats=stats,
                comp=comp, h4=led.h4, id_fixed=id_fixed_out)


class _Lazy:
    """按需把类型编码转成字符串（避免建 4,000 万个字符串）。"""

    def __init__(self, codes, vocab):
        self.codes, self.vocab = codes, np.asarray(vocab, dtype=object)

    def __getitem__(self, idx):
        return self.vocab[self.codes[idx]]


def _chunks(id_first, n, size=4_000_000):
    if n == 0:
        return []
    targets = np.arange(size, n, size)
    cuts = np.unique(np.r_[0, id_first[np.minimum(np.searchsorted(id_first, targets), len(id_first) - 1)], n])
    return [(int(a), int(b)) for a, b in zip(cuts[:-1], cuts[1:]) if b > a]


def _append_missing(cols, m_tc, m_di, m_end, vocab):
    """把 4.4 缺失日记录追加到列数组末尾：原因集合 {缺失} 或 {缺失, 段结束}，主要原因"缺失"；
    布尔列为假，数值列为 NaN，整数列与分类编码为 −1（写 parquet 时转为空值）。"""
    k = len(m_tc)
    if not k:
        return cols
    out = cols                       # 原地逐列替换，避免同时持有两份全部列（内存）
    for key in list(cols):
        v = cols[key]
        v = np.asarray(v)
        if key == "ticker":
            add = m_tc.astype(v.dtype)
        elif key == "di":
            add = m_di.astype(v.dtype)
        elif key.startswith("reasons_"):
            add = (R_MISS | np.where(m_end, R_END, 0)).astype(v.dtype)
        elif key.startswith("reason_main_"):
            add = np.full(k, vocab[key].index("缺失"), v.dtype)
        elif v.dtype == bool:
            add = np.zeros(k, bool)
        elif np.issubdtype(v.dtype, np.floating):
            add = np.full(k, np.nan, v.dtype)
        else:
            add = np.full(k, -1, v.dtype)
        out[key] = np.concatenate([v, add])
    return out


def to_frame(cols, vocab):
    """数组 → DataFrame（分类列转为 pandas Categorical）。"""
    d = {}
    for k, v in cols.items():
        if k in vocab:
            d[k] = pd.Categorical.from_codes(np.asarray(v, dtype=np.int64), categories=pd.Index(vocab[k], dtype=object))
        else:
            d[k] = v
    d["date"] = pd.Categorical.from_codes(np.asarray(cols["di"], dtype=np.int64), categories=pd.Index(vocab["date"], dtype=object),
                                          ordered=True)
    df = pd.DataFrame(d)
    return df[["ticker", "di", "date"] + [c for c in df.columns if c not in ("ticker", "di", "date")]]


# ====================================================================== 账本
class Ledger:
    pass


def _ledger(refs, dates, tick, tc, di, c, cats, ix, id_seg, idf, prev, scope_rank, type_strict, obs_strict, p):
    nd = len(dates)
    lo, hi = dates[0], dates[-1]
    sp = refs["splits"]
    sp = sp[(sp.execution_date.astype(str) >= lo) & (sp.execution_date.astype(str) <= hi)]
    n_not_in = {"split": int((cats.get_indexer(sp.ticker.astype(str)) < 0).sum())}
    sp = sp[cats.get_indexer(sp.ticker.astype(str)) >= 0]
    # 拆股源记录目前没有公告日：按 DA-3 取执行日；有 declaration_date 列且非空时按公告日（2.5）
    if "declaration_date" in sp:
        sdecl = sp.declaration_date.fillna("").astype(str).replace({"nan": "", "None": ""}).to_numpy()
    else:
        sdecl = np.full(len(sp), "")
    srec = pd.DataFrame({"src": "source", "kind": "split", "ticker": sp.ticker.astype(str).to_numpy(),
                         "date": sp.execution_date.astype(str).to_numpy(), "id": sp.id.astype(str).to_numpy(),
                         "s": pd.to_numeric(sp.split_to, errors="coerce").to_numpy() / pd.to_numeric(sp.split_from, errors="coerce").to_numpy(),
                         "s_from": pd.to_numeric(sp.split_from, errors="coerce").to_numpy(),
                         "s_to": pd.to_numeric(sp.split_to, errors="coerce").to_numpy(),
                         "amount": np.nan, "right": "拆股/合股", "freq": "",
                         "public_date": np.where(sdecl != "", sdecl, sp.execution_date.astype(str).to_numpy()),
                         "public_date_basis": np.where(sdecl != "", "source_field", "inferred_DA3")})
    dv_ = refs["divs"]
    dv_ = dv_[(dv_.currency.astype(str) == "USD") & (dv_.ex_dividend_date.astype(str) >= lo) & (dv_.ex_dividend_date.astype(str) <= hi)]
    n_not_in["cash"] = int((cats.get_indexer(dv_.ticker.astype(str)) < 0).sum())
    dv_ = dv_[cats.get_indexer(dv_.ticker.astype(str)) >= 0]
    decl = dv_.declaration_date.astype(str).replace({"nan": "", "None": ""}) if "declaration_date" in dv_ else pd.Series("", index=dv_.index)
    crec = pd.DataFrame({"src": "source", "kind": "cash", "ticker": dv_.ticker.astype(str).to_numpy(),
                         "date": dv_.ex_dividend_date.astype(str).to_numpy(), "id": dv_.id.astype(str).to_numpy(), "s": np.nan,
                         "amount": pd.to_numeric(dv_.cash_amount, errors="coerce").to_numpy(),
                         "right": dv_.dividend_type.astype(str).to_numpy(), "freq": dv_.frequency.astype(str).to_numpy(),
                         "public_date": np.where(decl.to_numpy() != "", decl.to_numpy(), dv_.ex_dividend_date.astype(str).to_numpy()),
                         "public_date_basis": np.where(decl.to_numpy() != "", "source_field", "inferred_DA3")})
    man = refs.get("manual")
    marks = {}
    man_recs = []
    if man is not None and len(man):
        bad_mode = sorted(set(man["mode"].astype(str)) - MANUAL_MODES) if "mode" in man else ["（缺 mode 列）"]
        if bad_mode:
            raise ValueError(f"人工清单含未实现或未知的 mode：{bad_mode}；已实现：{sorted(MANUAL_MODES)}（澄清 C2 Q2）")
        for k, r in enumerate(man.itertuples(index=False)):
            ok = str(r.verified) == "1" and str(r.doc_url).startswith("http") and str(r.public_date) <= str(r.exec_date)
            mid = f"M{k}"
            rec = dict(src="manual", kind=str(r.kind), ticker=str(r.ticker), date=str(r.exec_date), id=mid,
                       s=_num(r.s, 1.0), amount=_num(r.d, 0.0), z=_num(r.z, 0.0), Z=str(r.Z or ""),
                       basis=str(r.basis) if str(r.basis) in ("pre_split", "post_split") else "unstated",
                       right="人工", freq="", public_date=str(r.public_date), public_date_basis="official_doc",
                       manual_ok=ok, supersedes=str(r.supersedes or ""), independent=str(r.independent or ""))
            man_recs.append(rec)
            if ok and rec["kind"] != "mark":
                for old in [x for x in rec["supersedes"].split("|") if x]:
                    marks[old] = f"superseded_by:{mid}"
    # 人工标注：kind = mark、independent = 1 的已核实条目，把 supersedes 列中的源记录标为独立权利（2.2b 第 3 步现金同值子组、第 5 步拆股）
    man_marks = {}
    for r in man_recs:
        if r.get("manual_ok") and r["kind"] == "mark" and r.get("independent") == "1":
            for old in [x for x in r["supersedes"].split("|") if x]:
                man_marks[old] = "independent"
    allr = pd.concat([srec, crec, pd.DataFrame(man_recs)], ignore_index=True)
    t_ = cats.get_indexer(allr.ticker.astype(str))
    d0 = _date_idx(dates, allr.date.astype(str))
    tr = ix.first_ge(t_, np.minimum(d0, nd))
    tr = np.where(d0 >= nd, -1, tr)
    trc = np.clip(tr, 0, None)
    pr = np.where(tr >= 0, prev[trc], -1)
    on_day = (tr >= 0) & (dates[di[trc]] == allr.date.astype(str).to_numpy())
    bind = np.select([t_ < 0, tr < 0, (pr < 0) & on_day, pr < 0],
                     ["代码不在日线", "段末之后", "未绑定（身份首日）", "未绑定（段首之前）"], "")
    allr["t_row"] = tr; allr["p_row"] = pr
    allr["t"] = np.where(tr >= 0, dates[di[trc]], "")
    allr["p_t"] = np.where(pr >= 0, dates[di[np.clip(pr, 0, None)]], "")
    allr["id_seg"] = np.where(tr >= 0, id_seg[trc], -1)
    allr["on_day"] = on_day
    prc = np.clip(pr, 0, None)
    allr["scope_rank_p"] = np.where(pr >= 0, scope_rank[prc], np.nan)
    allr["in_scope"] = allr.scope_rank_p <= p["scope_rank"]
    allr["scope_type_p"] = np.where(pr >= 0, type_strict[prc], "")
    allr["scope_type_obs_p"] = np.where(pr >= 0, np.where(obs_strict[prc] >= 0, dates[np.clip(obs_strict[prc], 0, nd - 1)], ""), "")
    allr["binding"] = bind
    allr["status"] = np.where(bind != "", "不使用", "")
    allr["assumption"] = ""
    allr["verified"] = False
    allr["step"] = ""
    # 公开日：须 ≤ 生效日
    late = (allr.status == "") & (allr.public_date.astype(str) > allr.t.astype(str))
    allr.loc[late, "status"] = "未公开（公开日晚于生效日）"
    # 人工条目：未核实的不写入
    if "manual_ok" in allr:
        bad = (allr.src == "manual") & ~allr.manual_ok.fillna(False).astype(bool)
        allr.loc[bad & (allr.status == ""), "status"] = "人工未核实（不采用）"
    # 被人工取代的源记录
    sup = allr.id.isin(list(marks)) & (allr.src == "source")
    allr.loc[sup & (allr.status == ""), "status"] = "官方证据取代"
    # 2.7：拼接段内，挂在新代码下、执行日早于换代码日的源记录（p(t) 是另一个代码的行）不自动绑定，交 3.3 人工确认
    src_m = (allr.src == "source") & (allr.status == "")
    pre_ren = src_m & (pr >= 0) & (tc[prc] != tc[trc])
    allr.loc[pre_ren, ["binding", "status"]] = ["未绑定（换代码之前）", "不使用"]
    # 3.2：现金自动绑定须 d_src > 0
    nonpos = (allr.src == "source") & (allr.kind == "cash") & (allr.status == "") & ~(allr.amount.to_numpy(float) > 0)
    allr.loc[nonpos, ["binding", "status"]] = ["未绑定（金额非正）", "不使用"]
    # 3.2 拆股的规范化顺序（v5.7）：① 区间归属（上面的 t_row、p_row）→ ② 公开日 > t 已剔除 → ③ 同 ID 版本、2.2b 第 5 步、
    # 人工取代 → ④ 用区间内全部可用拆股合成 q_区间，做 |R·q − 1| ≤ 0.25 的精确有理数核对（区间内一并通过或一并不绑定）
    sp_m = (allr.src == "source") & (allr.kind == "split") & (allr.status == "")
    spi = allr.index[sp_m]
    old_ver = allr.loc[spi].duplicated("id", keep="last")       # 第 1 步：同 ID 保留最后出现者
    allr.loc[spi[old_ver.to_numpy()], ["binding", "status", "step"]] = ["同 ID 旧版本", "同 ID 旧版本", "1"]
    sp_m = (allr.src == "source") & (allr.kind == "split") & (allr.status == "")
    sk = allr[sp_m]
    nk = sk.groupby(["id_seg", "date"]).id.transform("nunique").to_numpy(np.int64)
    indep = sk.assign(ind=sk.id.map(lambda x: man_marks.get(x) == "independent").astype(np.int64))
    blk_ok = indep.groupby(["id_seg", "date"]).ind.transform("min").to_numpy(np.int64) == 1   # 键内全部标为 independent
    allr.loc[sk.index[(nk >= 2) & ~blk_ok], ["binding", "status", "step"]] = ["未绑定（疑似重复未处理）", "疑似重复未处理（交人工）", "5"]
    allr.loc[sk.index[(nk >= 2) & blk_ok], "step"] = "5:人工标 independent"
    del indep
    sp_m = (allr.src == "source") & (allr.kind == "split") & (allr.status == "") & (allr.t_row >= 0) & (allr.p_row >= 0)
    if "manual_ok" in allr:       # 已核实的人工逐行动拆股也计入 q_区间（核对只决定源记录是否自动绑定；Q5）
        man_sp = (allr.src == "manual") & (allr.kind == "split") & (allr.status == "") & (allr.t_row >= 0) & \
            allr.manual_ok.fillna(False).astype(bool)
    else:
        man_sp = pd.Series(False, index=allr.index)
    usable = allr[sp_m | man_sp]
    for t_row, g in usable.groupby("t_row"):
        src_i = g.index[g.src == "source"]
        if not len(src_i):
            continue
        q = Fraction(1)
        for r in g.itertuples():
            if r.src == "source":
                ok_num = r.s_to == r.s_to and r.s_from == r.s_from and r.s_from > 0 and r.s_to > 0
                q *= Fraction(float(r.s_to)) / Fraction(float(r.s_from)) if ok_num else Fraction(0)
            else:
                q *= Fraction(float(r.s))
        cp, ct = Fraction(float(c[int(g.p_row.iloc[0])])), Fraction(float(c[int(t_row)]))
        ok_ = q > 0 and abs(ct * q - cp) <= Fraction(1, 4) * cp
        if ok_:
            allr.loc[src_i, ["binding", "assumption"]] = ["自动绑定", "DA-1"]
        else:
            allr.loc[src_i, ["binding", "status"]] = ["未绑定（价格不符）", "不使用"]
    # 2.2b：现金五步
    cm = (allr.src == "source") & (allr.kind == "cash") & (allr.status == "")
    cmi = allr.index[cm]
    nkey = allr.loc[cmi].groupby(["id_seg", "date"]).id.transform("size")
    allr.loc[nkey.index[nkey.to_numpy() == 1], "step"] = "单记录"
    multi = allr.loc[nkey.index[nkey.to_numpy() >= 2]]
    for (sg, dt), g in multi.groupby(["id_seg", "date"]):
        res = A.dedup_cash_key([dict(id=i, amount=a, right=rt, freq=f) for i, a, rt, f in
                                zip(g.id, g.amount, g.right, g.freq)], in_scope=bool(g.in_scope.iloc[0]), marks=man_marks)
        if res.blocked:
            allr.loc[g.index, ["status", "step"]] = ["疑似重复未处理（范围内整键暂不使用）", "3"]
            continue
        for ix_, i in zip(g.index, g.id):
            if i in res.dropped:
                allr.loc[ix_, ["status", "step"]] = [res.dropped[i], "3"]
            elif i in res.used_ids:
                allr.loc[ix_, ["step", "assumption"]] = ["4" if len(res.used_ids) >= 2 else "单记录", res.assumption]
    # H4：同段同类型、执行日相差 ≤ 5 个交易日的源记录与人工条目，未被 supersedes 列出也未标 independent
    h4 = []
    mr = allr[(allr.src == "manual") & (allr.status == "")]
    for r in mr.itertuples():
        near = allr[(allr.src == "source") & (allr.id_seg == r.id_seg) & (allr.kind == r.kind)]
        dist = np.abs(_date_idx(dates, near.date.astype(str)) - _date_idx(dates, [r.date])[0])
        cand = near[dist <= 5]
        sup_ids = set(x for x in str(r.supersedes).split("|") if x)
        bad = cand[~cand.id.isin(sup_ids)]
        if len(bad) and str(r.independent) != "1":
            h4.append(dict(manual_id=r.id, ticker=r.ticker, date=r.date, conflicts="|".join(bad.id)))
    # 采用的行动按区间归组
    use = allr[(allr.status == "") & (allr.t_row >= 0)]
    intervals = {}
    for r in use.itertuples(index=False):
        if r.kind == "split":
            a_ = A.Action(kind="split", date=r.date, s=float(r.s), src=r.id)
        elif r.kind == "cash":
            a_ = A.Action(kind="cash", date=r.date, d=float(r.amount),
                          basis=getattr(r, "basis", "unstated") if isinstance(getattr(r, "basis", None), str) else "unstated",
                          src=r.id)
        elif r.kind in ("inkind", "value_preserving", "z_split"):
            a_ = A.Action(kind=r.kind, date=r.date, s=float(r.s) if r.s == r.s else 1.0, z=float(getattr(r, "z", 0) or 0),
                          Z=str(getattr(r, "Z", "") or ""),
                          basis=getattr(r, "basis", "unstated") if isinstance(getattr(r, "basis", None), str) else "unstated",
                          src=r.id)
        else:
            continue
        intervals.setdefault(int(r.t_row), []).append(a_)
    allr.loc[(allr.status == "") & (allr.t_row >= 0), "status"] = "采用"
    allr["verified"] = allr.src == "manual"
    led = Ledger()
    led.events = allr.drop(columns=[x for x in ["t_row", "p_row", "manual_ok"] if x in allr])
    led.intervals = intervals
    led.h4 = pd.DataFrame(h4)
    led.not_in_data = n_not_in
    binds = allr[(allr.kind == "split") & (allr.src == "source")][["ticker", "date", "id", "s", "binding", "assumption",
                                                                    "status", "t", "p_t", "id_seg", "verified"]].copy()
    binds["verified"] = pd.Series([False] * len(binds), index=binds.index, dtype=object)
    return led, binds


# ====================================================================== 截面工具
def _daily_rank(di, value, ticker, mask):
    """每日按 value 降序、代码字典序排名（1 起）；mask 外为 NaN。"""
    n = len(di)
    out = np.full(n, np.nan)
    idx = np.flatnonzero(mask)
    if not len(idx):
        return out
    # ticker 为代码整数编码：编码按代码字典序分配，所以并列按代码字典序
    o = np.lexsort((ticker[idx], -value[idx], di[idx]))
    d_ = di[idx][o]
    start = np.r_[True, d_[1:] != d_[:-1]]
    grp_start = np.maximum.accumulate(np.where(start, np.arange(len(d_)), 0))
    out[idx[o]] = np.arange(len(d_)) - grp_start + 1
    return out


def _top_n(di, value, ticker, mask, k):
    r = _daily_rank(di, value, ticker, mask)
    return np.where(np.isfinite(r), r <= k, False)


def _test_codes(ex, tick, tc, dates, di):
    """3.6：官方测试代码清单（代码、起止日期）内的行。"""
    m = np.zeros(len(tc), bool)
    if ex is None or not len(ex):
        return m
    for r in ex.itertuples(index=False):
        k = np.flatnonzero(tick == str(r.ticker))
        if not len(k):
            continue
        st, en = str(r.start or "0000-00-00"), str(r.end or "9999-99-99")
        dd = dates[di]
        m |= (tc == k[0]) & (dd >= st) & (dd <= en)
    return m


def _daily_quality(cols, nd, p, near_rank=None):
    """4.4：每个分支 × 池（全市场、大盘）每日一行；按日 bincount 累加。"""
    di = np.asarray(cols["di"], np.int64)
    seg = np.asarray(cols["id_seg"])
    nxt_same = np.r_[seg[1:] == seg[:-1], False]
    nxt_di = np.r_[di[1:], -1]
    # 4.3：今日（市场日历上的次日）无基础有效行；只看今日是否有行，不看以后是否回到同一身份段
    missing_next = ~(nxt_same & (nxt_di == di + 1)) & (di + 1 < nd)
    out = []

    def bc(mask, shift=0):
        return np.bincount(di[mask] + shift, minlength=nd + 1)[:nd]
    for br in BRANCHES:
        for pool, pc, cc in (("market", f"pol_{br}", f"ctl_{br}"), ("large", f"pol_large_{br}", f"ctl_large_{br}")):
            P_ = cols[pc]; C_ = cols[cc]
            Rm = C_ & ~P_; Am = P_ & ~C_
            g = {"di": np.arange(nd), "n_policy": bc(P_), "n_control": bc(C_), "n_cooled_out": bc(Rm), "n_backfill": bc(Am)}
            for w in p["mas"]:
                ab = cols[f"above{w}_T"]
                g[f"above_ma{w}_policy"] = bc(P_ & ab); g[f"above_ma{w}_control"] = bc(C_ & ab)
                g[f"above_ma{w}_cooled_out"] = bc(Rm & ab); g[f"above_ma{w}_backfill"] = bc(Am & ab)
            g["n_missing_prev_member"] = bc(P_ & missing_next, 1)       # 昨日在池、今日缺失：计到今日
            # 昨日满足 4.1 第 1–4 项（即对照池资格）、60 日成交额中位数排名 ≤ 600、今日无基础有效行
            if near_rank is not None:
                near = near_rank[br]
            else:
                near = _daily_rank(di, cols["med60_dv"], cols["ticker"], cols[f"ctl_{br}"]) <= p["near_rank"]
            g["n_missing_near_rank"] = bc(near & missing_next, 1)
            g = pd.DataFrame(g)
            g["branch"] = br; g["pool"] = pool
            for w in p["mas"]:
                g[f"width_ma{w}_policy"] = g[f"above_ma{w}_policy"] / g.n_policy.replace(0, np.nan)
                g[f"width_ma{w}_control"] = g[f"above_ma{w}_control"] / g.n_control.replace(0, np.nan)
            out.append(g)
    return pd.concat(out, ignore_index=True)


def h8_check(q):
    """H8：每个大盘池每日 n_P = n_C − n_R + n_A，各均线站上数同样守恒。"""
    q = q[q.pool == "large"]
    ok = q.n_policy == q.n_control - q.n_cooled_out + q.n_backfill
    for w in (20, 50, 200):
        ok &= q[f"above_ma{w}_policy"] == q[f"above_ma{w}_control"] - q[f"above_ma{w}_cooled_out"] + q[f"above_ma{w}_backfill"]
    return ok
