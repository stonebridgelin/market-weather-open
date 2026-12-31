"""公司行动的纯函数（规格 v5.5）：2.2a 区间合成、D8 影响上界、2.2b 五步去重、H9 覆盖率。"""
import math
from dataclasses import dataclass, field

# 同一日内的处理顺序：先现金，再实物分配（含 value_preserving），最后拆股/合股；Z 自身拆股在其后
ORDER = {"cash": 0, "inkind": 1, "value_preserving": 1, "split": 2, "z_split": 3}


@dataclass
class Action:
    kind: str                 # split / cash / inkind / z_split / value_preserving
    date: str                 # 执行日（除权日）
    s: float = 1.0            # 拆股比例 split_to / split_from（z_split 为 Z 的比例）
    d: float = 0.0            # 现金（源参数）
    z: float = 0.0            # 每股分得 Z 的股数（源参数）
    Z: str = ""
    basis: str = "unstated"   # pre_split / post_split / unstated
    src: str = ""


@dataclass
class Composition:
    q: float = 1.0
    D: float = 0.0
    m: float = 0.0
    G: float = float("nan")
    T: float = float("nan")
    status: str = "ok"
    assumptions: list = field(default_factory=list)


def compose(acts, c_prev, c_t, z_t=None):
    """2.2a：把 (p(t), t] 内的行动合成为 t 日的归一参数 q、D、m，并给出 G_t 与总回报倍数。
    z_t：被派发证券 Z 在 t 日的原始收盘；一个数（区间只有一种 Z）或 {Z: 收盘}（同日派发多种证券，如 TYC、ITT、HLT，
    按 2.2a 的同一更新规则对每种 Z 分别记 H_Z，G_t = q·(C_t + Σ m_Z·Z_t)/C_{p(t)}）。"""
    zs = sorted({a.Z for a in acts if a.kind in ("inkind", "z_split") and a.Z})
    if len(zs) > 1 or isinstance(z_t, dict):
        return _compose_multi(acts, c_prev, c_t, z_t if isinstance(z_t, dict) else {zs[0]: z_t} if zs else {}, zs)
    ass = []
    N, K, H = 1.0, 0.0, 0.0
    vp = False
    for dt in sorted({a.date for a in acts}):
        day = sorted([a for a in acts if a.date == dt], key=lambda a: ORDER[a.kind])
        splits = [a for a in day if a.kind == "split"]
        s_day = math.prod(a.s for a in splits) if splits else 1.0
        for a in day:
            if a.kind in ("cash", "inkind"):
                v = a.d if a.kind == "cash" else a.z
                if a.basis == "post_split":
                    if len(splits) > 1:
                        return Composition(status="unsupported_compound", assumptions=["同日多次拆股，单位无法换算"])
                    v = v * s_day
                elif a.basis == "unstated" and splits:
                    if "DA-2" not in ass:
                        ass.append("DA-2")
                if a.kind == "cash":
                    K += N * v
                else:
                    H += N * v
            elif a.kind == "value_preserving":
                vp = True
        N *= s_day
        for a in day:
            if a.kind == "z_split":
                H *= a.s
    q, D, m = N, K / N, H / N
    r = Composition(q=q, D=D, m=m, assumptions=ass)
    if vp or (m > 0 and (z_t is None or not math.isfinite(z_t))):
        if "value_preserving" not in ass:
            ass.append("value_preserving")
        r.G = 1.0
        r.T = 1.0 + q * D / c_prev
        return r
    r.G = q * (c_t + m * (z_t or 0.0)) / c_prev
    r.T = q * (c_t + D + m * (z_t or 0.0)) / c_prev
    return r


def _compose_multi(acts, c_prev, c_t, z_t, zs):
    """compose 的多种被派发证券版本：每种 Z 分别记持有股数 H_Z（与单一 Z 时的更新规则相同）。"""
    ass = []
    N, K = 1.0, 0.0
    H = {z: 0.0 for z in zs}
    vp = False
    for dt in sorted({a.date for a in acts}):
        day = sorted([a for a in acts if a.date == dt], key=lambda a: ORDER[a.kind])
        splits = [a for a in day if a.kind == "split"]
        s_day = math.prod(a.s for a in splits) if splits else 1.0
        for a in day:
            if a.kind in ("cash", "inkind"):
                v = a.d if a.kind == "cash" else a.z
                if a.basis == "post_split":
                    if len(splits) > 1:
                        return Composition(status="unsupported_compound", assumptions=["同日多次拆股，单位无法换算"])
                    v = v * s_day
                elif a.basis == "unstated" and splits:
                    if "DA-2" not in ass:
                        ass.append("DA-2")
                if a.kind == "cash":
                    K += N * v
                else:
                    H[a.Z] += N * v
            elif a.kind == "value_preserving":
                vp = True
        N *= s_day
        for a in day:
            if a.kind == "z_split":
                H[a.Z] *= a.s
    q, D = N, K / N
    m = {z: h / N for z, h in H.items()}
    r = Composition(q=q, D=D, m=sum(m.values()), assumptions=ass)
    missing = [z for z, mz in m.items() if mz > 0 and not (z_t.get(z) is not None and math.isfinite(z_t.get(z)))]
    if vp or missing:
        ass.append("value_preserving")
        r.G = 1.0
        r.T = 1.0 + q * D / c_prev
        return r
    val = sum(m[z] * z_t[z] for z in m if m[z] > 0)
    r.G = q * (c_t + val) / c_prev
    r.T = q * (c_t + D + val) / c_prev
    return r


def d8_bound(acts, c_prev):
    """D8：现金基准误判的影响上界 b = Σ_j N_before,j · d_j · |s_j − 1| / C_prev，只计按 DA-2 处理的同日现金。"""
    N, b = 1.0, 0.0
    for dt in sorted({a.date for a in acts}):
        day = [a for a in acts if a.date == dt]
        splits = [a for a in day if a.kind == "split"]
        s_day = math.prod(a.s for a in splits) if splits else 1.0
        if splits:
            for a in day:
                if a.kind == "cash" and a.basis == "unstated":
                    b += N * a.d * abs(s_day - 1) / c_prev
        N *= s_day
    return b


@dataclass
class DedupResult:
    total: float = 0.0
    used_ids: list = field(default_factory=list)
    dropped: dict = field(default_factory=dict)
    blocked: bool = False
    assumption: str = ""
    steps: dict = field(default_factory=dict)
    subgroups: dict = field(default_factory=dict)


def dedup_cash_key(recs, in_scope, marks=None):
    """2.2b 五步（现金）：recs 为同一键（身份段、现金、执行日）下的源记录，按输入顺序（后出现者为较新版本）。
    marks：人工清单的标注 {源记录 ID: "independent" 或 "supersedes:<被取代 ID>"}。"""
    marks = marks or {}
    out = DedupResult()
    # 1 按源记录 ID 合并：保留最新版本
    latest, versions = {}, {}
    for r in recs:
        versions.setdefault(r["id"], []).append(r)
    for i, vs in versions.items():
        latest[i] = vs[-1]
        for k in range(len(vs) - 1):
            out.dropped[f"{i}#{k}"] = "同 ID 旧版本"
    # 人工 supersedes：被取代的记录不再使用
    for i, mk in marks.items():
        if str(mk).startswith("supersedes:"):
            for old in str(mk).split(":", 1)[1].split("|"):
                if old in latest:
                    del latest[old]
                    out.dropped[old] = "官方证据取代"
    # 2 划分同值子组
    groups = {}
    for i, r in latest.items():
        groups.setdefault((float(r["amount"]), str(r["right"]), str(r["freq"])), []).append(i)
    keep = []
    da4b = False
    for g, ids in groups.items():
        ids = sorted(ids)
        out.subgroups[g] = ids
        if len(ids) < 2:
            keep += ids
            continue
        handled = all(marks.get(i) == "independent" or str(marks.get(i, "")).startswith("supersedes:") for i in ids)
        if handled:
            keep += ids
            continue
        # 3 同值子组未处理
        if in_scope:
            out.blocked = True
        else:
            keep.append(ids[0])
            da4b = True
            for i in ids[1:]:
                out.dropped[i] = "DA-4b 舍弃"
    if out.blocked:
        out.total, out.used_ids = 0.0, []
        out.steps = {i: "3:范围内同值子组未处理，整键暂不使用" for i in latest}
        return out
    # 4 相加（DA-4）
    out.used_ids = sorted(keep)
    out.total = sum(float(latest[i]["amount"]) for i in keep)
    a = []
    if da4b:
        a.append("DA-4b")
    if len(keep) >= 2:
        a.append("DA-4")
    out.assumption = "+".join(a)
    return out


@dataclass
class SplitDedup:
    used: dict = None
    step: str = ""


def dedup_split_key(recs):
    """2.2b 第 1 步与第 5 步（拆股）：同 ID 合并保留最新；不同 ID 同键一律交人工、暂不使用。"""
    ids = []
    last = {}
    for r in recs:
        if r["id"] not in last:
            ids.append(r["id"])
        last[r["id"]] = r
    if len(ids) == 1:
        return SplitDedup(used=last[ids[0]], step="1")
    return SplitDedup(used=None, step="5")


@dataclass
class Coverage:
    n_A: int = 0
    n_covered: int = 0
    uncovered: list = field(default_factory=list)
    status: str = ""


def h9_coverage(members, recs, scope_rank):
    """H9：集合 A = 池成员且 (p(t), t] 内有 ≥ 1 条合并后源记录的 (证券, t)，按 (证券, t) 去重；
    覆盖 = p(t) 名次 ≤ scope_rank；无名次计为未覆盖；没有 p(t) 的记录不进 A；A 为空记为"不适用"。"""
    r = recs[recs["has_p"].astype(bool)]
    a = {}
    for sec, t, rk in zip(r["sec"], r["t"], r["rank_p"]):
        if (sec, t) in members:
            ok = rk == rk and rk <= scope_rank
            a[(sec, t)] = a.get((sec, t), False) or ok
    cov = Coverage(n_A=len(a), n_covered=sum(a.values()), uncovered=sorted(k for k, v in a.items() if not v))
    cov.status = "不适用" if not a else ("通过" if cov.n_covered == cov.n_A else "未通过")
    return cov
