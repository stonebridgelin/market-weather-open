"""W′ 独立核对脚本（CLAUDE.md 第 7 条：不导入 `wprime`，独立重算）。

对主记录 wprime_forward.jsonl 的每一行：
- 链与哈希：规范 JSON、row_hash = SHA-256(去掉 row_hash 的规范字节)、prev_hash 链接（首行 64 个 0）；
- 盐与承诺：commit = SHA-256(盐 ‖ row_hash 32 字节) 与摘要一致；
- 计算（computed / selfcheck_fail 行）：按绑定的源载荷重新取 OAS 视图（观测首次取得时刻 ≤ snapshot_frozen_at），
  独立实现主日历映射（滞后 1、龄 ≤ 3）、L4（60 日差 round 9 ≥ 1.0）、G2（预登记 §2，三值 AND）与 W′（A ≥ 4 时 n ≥ 2），
  逐字段比较；
- 上线文件（审查修复 R1 B03）：launch.json 的 schema、固定日期、warmup.json 的 SHA-256、证据 bundle 的 SHA-256 与头提交。

数据加载只读使用记录器（fwd）的存储与日历；被核对的计算全部在本文件内重写。
日历（审查修复 R1 S01）：与正式 W′ 相同，按冻结证据加载有效的非计划休市登记（只读调用 fwd.closures.local_valid，
信任根与泄露登记同记录器），再构造主日历；无效登记只报告、不采用。
输入完整性（审查修复 R1 M02）：主行、盐、源载荷任一文件末尾有非空残尾（没有换行结尾）→ 报告文件与字节位置，
非零退出；核对器只读，不修复。
用法：python tools/wprime_check.py --fwd-dir <data/forward 或副本> [--wdir <wprime 目录>]
"""
from __future__ import annotations
import argparse, bisect, hashlib, json, math, os, sys

GENESIS = "0" * 64
LAG, MAX_AGE = 1, 3


def canon_bytes(o) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def h(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def r9(x):
    return None if x is None else round(x, 9)


def is_num(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))


def mapped(obs: dict, master: list) -> list:
    """obs：{date(str): value}；master：升序日期字符串。第 i 日值 = 观测日 ≤ master[i−1] 的最近观测，龄 ≤ 3。"""
    od = sorted(d for d, v in obs.items() if is_num(v))
    out = []
    for i in range(len(master)):
        ci = i - LAG
        if ci < 0:
            out.append(None); continue
        cut = master[ci]
        k = bisect.bisect_right(od, cut) - 1
        if k < 0:
            out.append(None); continue
        o = od[k]
        pos = bisect.bisect_right(master, o) - 1
        out.append(float(obs[o]) if ci - pos <= MAX_AGE else None)
    return out, od


def obs_date_used(od: list, master: list, i: int):
    ci = i - LAG
    if ci < 0:
        return None
    k = bisect.bisect_right(od, master[ci]) - 1
    if k < 0:
        return None
    pos = bisect.bisect_right(master, od[k]) - 1
    return od[k] if ci - pos <= MAX_AGE else None


def g2_at(H: list, i: int) -> dict:
    w60 = H[i - 59:i + 1] if i >= 59 else []
    reb = None
    if len(w60) == 60 and all(v is not None for v in w60):
        m = min(w60)
        if m > 0:
            reb = r9((H[i] - m) / m)
    mom = None
    if i >= 20 and H[i] is not None and H[i - 20] is not None and H[i - 20] > 0:
        mom = r9((H[i] - H[i - 20]) / H[i - 20])
    w10 = H[i - 9:i + 1] if i >= 9 else []
    pull = None
    if len(w10) == 10 and all(v is not None for v in w10):
        pull = r9(max(w10) - H[i])
    c = [None if reb is None else (1 if reb >= 0.15 else 0),
         None if mom is None else (1 if mom >= 0.075 else 0),
         None if pull is None else (1 if pull <= 0.15 else 0)]
    g = 0 if 0 in c else (None if None in c else 1)
    return dict(reb60=reb, mom20=mom, pull10=pull, G2=g)


def l4_at(H: list, i: int):
    if i < 60 or H[i] is None or H[i - 60] is None:
        return None
    return 1 if round(H[i] - H[i - 60], 9) >= 1.0 else 0


def w_prime(L1, L2, L3, G2, L5) -> dict:
    ls = [L1, L2, L3, G2, L5]
    A = sum(v is not None for v in ls)
    n = sum(v == 1 for v in ls if v is not None)
    if A >= 4:
        return dict(A_prime=A, n_prime=n, W_prime=1 if n >= 2 else 0)
    return dict(A_prime=A, n_prime=None, W_prime=None)


def recompute(payload: dict, oas_obs: dict, master: list) -> dict:
    H, od = mapped(oas_obs, master)
    i = master.index(payload["date"])
    g = g2_at(H, i)
    out = dict(hy_obs_date=obs_date_used(od, master, i), L4_recomputed=l4_at(H, i), **g)
    if out["L4_recomputed"] == payload.get("L4"):
        out.update(status="computed", **w_prime(payload.get("L1"), payload.get("L2"), payload.get("L3"), g["G2"],
                                                payload.get("L5")))
    else:
        out.update(status="selfcheck_fail", A_prime=None, n_prime=None, W_prime=None)
    return out


def check(lines: list[bytes], salts: dict, summaries: dict, payloads: dict, oas_view, master_of) -> list[str]:
    """lines：主记录行；salts：{date: 盐记录}；summaries：{date: 摘要字节}；payloads：{date: (hash, payload)}；
    oas_view(upto_iso) → {date: value}；master_of(date) → 主日历日期字符串列表（含 date）。返回问题列表。"""
    probs, prev, last = [], GENESIS, None
    for l in lines:
        o = json.loads(l)
        d = o["date"]
        if canon_bytes(o) != l:
            probs.append(f"{d} 非规范编码")
        body = {k: v for k, v in o.items() if k != "row_hash"}
        if h(canon_bytes(body)) != o["row_hash"]:
            probs.append(f"{d} row_hash 不符")
        if o["prev_hash"] != prev:
            probs.append(f"{d} prev_hash 不符")
        if last is not None and not d > last:
            probs.append(f"{d} 日期非递增")
        prev, last = o["row_hash"], d
        s = salts.get(d)
        if s is None or d not in summaries:
            probs.append(f"{d} 缺盐或摘要")
        else:
            c = h(bytes.fromhex(s["salt_hex"]) + bytes.fromhex(o["row_hash"]))
            if json.loads(summaries[d]).get("commit") != c:
                probs.append(f"{d} 承诺不符")
        if o["status"] == "sealed_missing":
            continue
        ph, p = payloads.get(d, (None, None))
        if ph != o["source_payload_hash"]:
            probs.append(f"{d} 源载荷哈希不符"); continue
        if o["upto"] != p["snapshot_frozen_at"]:
            probs.append(f"{d} upto 与源载荷 snapshot_frozen_at 不符")
        exp = recompute(p, oas_view(p["snapshot_frozen_at"]), master_of(d))
        for k in ("L1", "L2", "L3", "L5", "W"):
            exp[k] = p.get(k)
        exp["L4_payload"] = p.get("L4")
        for k, v in exp.items():
            if o.get(k) != v:
                probs.append(f"{d} {k}：记录 {o.get(k)!r} ≠ 独立重算 {v!r}")
    return probs


# ---------------------------------------------------------------- 上线文件绑定（R1 B03，独立实现）
LAUNCH_SCHEMA, WARMUP_SCHEMA, L_PRIME = "mw-wprime-launch/1", "mw-wprime-warmup/1", "2026-11-12"


def _file_sha(p):
    with open(p, "rb") as f:
        return h(f.read())


def check_launch_files(wdir) -> list[str]:
    """launch.json、warmup.json 与证据 bundle 的绑定。没有 launch.json 且上线日志未记载写出（尚未上线或 dryrun 产物）
    → 无问题。"""
    import re, subprocess
    lp, wp = os.path.join(wdir, "launch.json"), os.path.join(wdir, "warmup.json")
    log_p = os.path.join(wdir, "launch_log.jsonl")
    written = []
    if os.path.exists(log_p):
        with open(log_p, "rb") as f:
            for l in f.read().split(b"\n"):
                try:
                    o = json.loads(l)
                except ValueError:
                    continue
                if isinstance(o, dict) and o.get("event") == "launch_written":
                    written.append(o)
    if not os.path.exists(lp):
        return ["launch.json 缺失（上线日志记载已写出）"] if written else []
    with open(lp, "rb") as f:
        lb = f.read()
    try:
        L = json.loads(lb)
    except ValueError:
        return ["launch.json 无法解析"]
    if not isinstance(L, dict) or canon_bytes(L) != lb:
        return ["launch.json 不是规范 JSON 对象"]
    probs = []
    d = L.get("D_launch")
    if L.get("schema") != LAUNCH_SCHEMA:
        probs.append("launch.json schema 不符")
    if not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or d < L_PRIME or L.get("L_prime") != L_PRIME:
        probs.append("launch.json 上线日或 L′ 不合规")
    if written and written[0].get("D_launch") != d:
        probs.append("launch.json 上线日与上线日志不符")
    if not os.path.exists(wp):
        return probs + ["warmup.json 缺失"]
    if _file_sha(wp) != L.get("warmup_sha256"):
        probs.append("warmup.json 的 SHA-256 与 launch.json 不符")
    with open(wp, "rb") as f:
        wb = f.read()
    try:
        W = json.loads(wb)
    except ValueError:
        return probs + ["warmup.json 无法解析"]
    if not isinstance(W, dict) or canon_bytes(W) != wb or W.get("schema") != WARMUP_SCHEMA or W.get("L_prime") != L_PRIME:
        return probs + ["warmup.json schema 或 L′ 不符"]
    ev = W.get("evidence") or {}
    head = L.get("evidence_head_sha")
    if ev.get("bundle_sha256") != L.get("evidence_bundle_sha256") or ev.get("head_sha") != head:
        probs.append("warmup.json 的证据与 launch.json 不符")
    bp = os.path.join(wdir, "warmup_evidence", f"site_{head}.bundle")
    if ev.get("bundle_file") != f"warmup_evidence/site_{head}.bundle":
        probs.append("证据 bundle 路径不符")
    elif not os.path.isfile(bp):
        probs.append("证据 bundle 缺失")
    elif _file_sha(bp) != L.get("evidence_bundle_sha256"):
        probs.append("证据 bundle 的 SHA-256 与 launch.json 不符")
    else:
        r = subprocess.run(["git", "bundle", "list-heads", os.path.abspath(bp)], capture_output=True)
        if r.returncode != 0 or not isinstance(head, str) or head.encode() not in r.stdout.split():
            probs.append("证据 bundle 不含记录的头提交")
    return probs


# ---------------------------------------------------------------- 真实数据（只读）
class TailError(ValueError):
    """只追加档末尾有非空残尾（输入不完整）。"""


def read_lines(p) -> list[bytes]:
    """完整行列表；文件不存在 → []；末尾残尾非空 → TailError（报告文件与字节位置，不修复）。"""
    if not os.path.exists(p):
        return []
    with open(p, "rb") as f:
        b = f.read()
    parts = b.split(b"\n")
    if parts[-1]:
        raise TailError(f"{p}：第 {len(b) - len(parts[-1])} 字节起有 {len(parts[-1])} 字节不完整残尾（没有换行结尾）")
    return parts[:-1]


def load_payloads(fwd_dir) -> dict:
    pays = {}
    for l in read_lines(os.path.join(fwd_dir, "rwarn_forward_payloads.jsonl")):
        pays.setdefault(json.loads(l)["date"], (h(l), json.loads(l)))
    return pays


def load_dir_records(wdir):
    lines = read_lines
    main = lines(os.path.join(wdir, "wprime_forward.jsonl"))
    salts = {json.loads(l)["date"]: json.loads(l) for l in lines(os.path.join(wdir, "wprime_salts.jsonl"))}
    summ = {}
    ad = os.path.join(wdir, "attest")
    if os.path.isdir(ad):
        for fn in os.listdir(ad):
            with open(os.path.join(ad, fn), "rb") as f:
                summ[fn[:-5]] = f.read()
    return main, salts, summ


def load_calendar(P: dict, fwd_dir: str):
    """返回 (日历, 采用的休市日期, 无效登记说明)。只读使用 fwd 的登记、证据与信任根。"""
    from fwd.config import Env
    from fwd.daily import load_trust
    from fwd.evaluate import load_compromised
    from fwd import closures as CL
    from fwd.cal import Calendar
    roots, inter = load_trust(Env(params=P, data_dir=fwd_dir))
    comp, _ = load_compromised(P)
    shut, bad = CL.local_valid(P, roots, inter, compromised=comp)
    return Calendar.load(shut=shut), sorted(shut), list(bad)


def make_master_of(seed_days: list, cal, seed_end: str):
    def master_of(d):
        return seed_days + [str(x.date()) for x in cal.sessions(seed_end, d) if str(x.date()) > seed_end]
    return master_of


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fwd-dir", required=True)
    ap.add_argument("--wdir")
    a = ap.parse_args(argv)
    wdir = a.wdir or os.path.join(a.fwd_dir, "wprime")
    try:                                                   # 先读输入：残尾即报告并非零退出（M02）
        pays = load_payloads(a.fwd_dir)
        main_, salts, summ = load_dir_records(wdir)
    except TailError as e:
        print(json.dumps(dict(rows=None, problems=[f"输入不完整：{e}"]), ensure_ascii=False, indent=1))
        return 1
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    from fwd.config import load_params
    from fwd.store import Store, SnapshotIndex, load_seed
    from fwd.timeutil import parse_iso
    P = load_params()
    store = Store(load_seed(a.fwd_dir, P["seed_end"]), SnapshotIndex(a.fwd_dir), P["seed_end"])
    cal, shut, bad_closures = load_calendar(P, a.fwd_dir)
    seed_days = [str(x.date()) for x in store.seed["spx"].index if str(x.date()) <= P["seed_end"]]
    master_of = make_master_of(seed_days, cal, P["seed_end"])

    def oas_view(upto):
        s = store.obs("oas", parse_iso(upto))
        return {str(k.date()): float(v) for k, v in s.items()}

    probs = check(main_, salts, summ, pays, oas_view, master_of) + check_launch_files(wdir)
    print(json.dumps(dict(rows=len(main_), problems=probs, closures=shut, closures_invalid=bad_closures),
                     ensure_ascii=False, indent=1))
    return 0 if not probs else 1


if __name__ == "__main__":
    sys.exit(main())
