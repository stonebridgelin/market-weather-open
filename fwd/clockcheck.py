"""本机时钟的时间戳校验（设计补充 C2 第 2 条，第 1.2 版；回应 ChatGPT C2-B01、C2-R2-B01）。

1. 校时令牌：取数前（start）与冻结后（freeze）各申请一张；请求摘要绑定 {日期, 阶段, 本机发出时刻}。设真实发出、签发、
   收到为 s ≤ g ≤ r，令牌给 g ∈ [G − a, G + a]；若该次请求中本机偏差为常数 δ（本机读数 S = s + δ、R = r + δ），则
       S − (G + a) ≤ δ ≤ R − (G − a)。
   通过条件为完整约束 −max ≤ lo ≤ hi ≤ max，并且 R ≥ S、单调收到 ≥ 单调发出（否则区间无意义）。
   只采用按服务顺序的**第一张**有效带精度令牌，不向下一家寻找"更一致"的结果。
2. 取数阶段的连续性：墙上时钟可能在两次校时之间跳变后又恢复。每个被采用的输入取得、market-risk 读取完成、快照冻结、
   freeze 校时的发出与收到，都同时记录墙上时刻与单调经过时间（time.monotonic，不受墙上时钟调整影响）。
   以 start 校时的发出为基准，事件 e 的跳变量 d_e = (墙上_e − 墙上_s) − (单调_e − 单调_s)，事件时刻的本机偏差落在
   [lo + d_e, hi + d_e] 之内（假设单调计时速率正确）；要求每个事件都满足 −max ≤ lo + d_e 且 hi + d_e ≤ max，
   单调时间按事件顺序不减，且载荷中实际使用的每个时刻都能在记录中找到。
   单调计时必须**包含系统休眠**（C2 第 1.3 版，回应 C2-R3-B01）：漏计休眠的时长 H 会使 d_e = δ_e − δ_s + H，
   可与慢钟偏差抵消，不是保守方向。因此载荷记录计时实现名，只有登记在 `monotonic_allowed` 的实现
   （Windows GetTickCount64、Linux CLOCK_BOOTTIME）才可能判按时。
3. 校时未通过或取不到时不拒绝运行：照常记录观测，该日按时判定不成立。到期评价从保存的请求与令牌重新核验，不采信日志。
剩余信任假设：被采用的那一家时间戳服务的时钟与 accuracy 声明真实（同 v5 对 TSA 的信任边界）；单调计时速率正确。"""
from __future__ import annotations
from .fsio import write_new
import datetime as dt, hashlib, os
from . import canon, tsa as TS
from .timeutil import iso, parse_iso

SCHEMA = "rfwd-clock-1"
DIR = "clock"


def probe_digest(date: str, phase: str, local_sent: str) -> bytes:
    return hashlib.sha256(canon.dumps(dict(schema=SCHEMA, date=date, phase=phase, local_sent=local_sent)).encode("utf-8")).digest()


def _bounds(local_sent: str, local_recv: str, gen_time: str, acc: float):
    g = parse_iso(gen_time)
    lo = (parse_iso(local_sent) - (g + dt.timedelta(seconds=acc))).total_seconds()
    hi = (parse_iso(local_recv) - (g - dt.timedelta(seconds=acc))).total_seconds()
    return lo, hi


def interval_ok(lo: float, hi: float, sent: str, recv: str, m_sent, m_recv, mx: float) -> str | None:
    """完整约束；返回 None 表示通过，否则返回原因。"""
    if parse_iso(recv) < parse_iso(sent):
        return "本机收到时刻早于发出时刻"
    if m_sent is None or m_recv is None or m_recv < m_sent:
        return "单调经过时间缺失或倒退"
    if lo > hi:
        return f"偏差区间倒置 [{lo:+.1f}, {hi:+.1f}]"
    if lo < -mx or hi > mx:
        return f"本机偏差区间 [{lo:+.1f}, {hi:+.1f}] 秒超出 ±{mx} 秒"
    return None


def probe(data_dir: str, P: dict, clock, date: str, phase: str, post, roots_by: dict, inter_by: dict,
          compromised: dict | None, log) -> dict:
    """申请一张校时令牌。返回记录（写入载荷 clock_check）：status = ok / bad / unavailable。"""
    comp = {k: parse_iso(v) for k, v in (compromised or {}).items()}
    out_dir = os.path.join(data_dir, DIR, date)
    os.makedirs(out_dir, exist_ok=True)
    mx = P["max_clock_skew_seconds"]
    tried = []
    for svc in P["tsa"]:
        name = svc["name"]
        if name in comp and comp[name] <= clock.now():
            tried.append(f"{name}：已登记泄露，跳过"); continue
        sent = iso(clock.now()); m_sent = clock.monotonic()
        dg = probe_digest(date, phase, sent)
        req, nonce = TS.make_request(dg)
        tag = f"{phase}_{name}_{TS._next_index(out_dir)}"
        write_new(os.path.join(out_dir, tag + ".tsq"), req)
        try:
            st, hd, body = post(svc["url"], req, P["tsa_timeout_seconds"])
        except Exception as e:
            tried.append(f"{name}：请求失败 {type(e).__name__}"); continue
        recv = iso(clock.now()); m_recv = clock.monotonic()
        write_new(os.path.join(out_dir, tag + ".tsr"), body)
        v = TS.verify_response(body, dg, nonce, roots_by.get(name, []), inter_by.get(name, []), None,
                               svc.get("policy_accuracy_seconds"))
        if not v["valid"] or v["accuracy_s"] is None or not v["gen_time"]:
            tried.append(f"{name}：令牌无效或无精度"); continue
        if name in comp and comp[name] <= parse_iso(v["gen_time"]):
            tried.append(f"{name}：签发时已登记泄露"); continue
        lo, hi = _bounds(sent, recv, v["gen_time"], v["accuracy_s"])
        why = interval_ok(lo, hi, sent, recv, m_sent, m_recv, mx)
        rec = dict(phase=phase, status="ok" if why is None else "bad", why=why, tsa=name, tag=tag,
                   local_sent=sent, local_recv=recv, mono_sent=m_sent, mono_recv=m_recv,
                   gen_time=v["gen_time"], accuracy_s=v["accuracy_s"], offset_lo_s=round(lo, 3), offset_hi_s=round(hi, 3),
                   tried=tried)
        log(f"校时（{phase}）：{name} 本机偏差区间 [{lo:+.1f}, {hi:+.1f}] 秒 → {'通过' if why is None else why}")
        return rec
    log(f"校时（{phase}）：没有取得可用的校时令牌（{'；'.join(tried)}）")
    return dict(phase=phase, status="unavailable", tried=tried)


def _reverify_full(data_dir: str, date: str, rec: dict | None, P: dict, roots_by: dict, inter_by: dict,
                   compromised: dict | None):
    """从保存文件复核一张校时令牌（_reverify 与 trusted_lower_bound 共用）；
    返回 ((lo, hi, 复核得到的 genTime, accuracy 秒) 或 None, 原因)。"""
    ph = (rec or {}).get("phase", "?")
    if not rec or rec.get("status") != "ok":
        return None, f"校时（{ph}）未通过：{(rec or {}).get('status', '缺失')}"
    from .ontime import _read_tsq
    d = os.path.join(data_dir, DIR, date)
    tsq, tsr = os.path.join(d, rec["tag"] + ".tsq"), os.path.join(d, rec["tag"] + ".tsr")
    if not (os.path.exists(tsq) and os.path.exists(tsr)):
        return None, f"校时（{ph}）令牌文件缺失"
    qd, nonce = _read_tsq(tsq)
    if qd != probe_digest(date, rec["phase"], rec["local_sent"]):
        return None, f"校时（{ph}）请求摘要与记录的本机发出时刻不符"
    svc = {s["name"]: s for s in P["tsa"]}.get(rec["tsa"])
    if svc is None:
        return None, "校时服务不在登记名单"
    with open(tsr, "rb") as f:
        v = TS.verify_response(f.read(), qd, nonce, roots_by.get(rec["tsa"], []), inter_by.get(rec["tsa"], []), None,
                               svc.get("policy_accuracy_seconds"))
    if not v["valid"] or v["accuracy_s"] is None:
        return None, f"校时（{ph}）令牌复核无效或无精度"
    if compromised and rec["tsa"] in compromised and parse_iso(compromised[rec["tsa"]]) <= parse_iso(v["gen_time"]):
        return None, f"校时（{ph}）令牌签发时该服务已登记泄露"
    lo, hi = _bounds(rec["local_sent"], rec["local_recv"], v["gen_time"], v["accuracy_s"])
    why = interval_ok(lo, hi, rec["local_sent"], rec["local_recv"], rec.get("mono_sent"), rec.get("mono_recv"),
                      P["max_clock_skew_seconds"])
    if why:
        return None, f"校时（{ph}）{why}"
    return (lo, hi, v["gen_time"], v["accuracy_s"]), None


def _reverify(data_dir: str, date: str, rec: dict | None, P: dict, roots_by: dict, inter_by: dict,
              compromised: dict | None):
    """从保存文件重算一张校时令牌的偏差区间；返回 ((lo, hi) 或 None, 原因)。"""
    r, why = _reverify_full(data_dir, date, rec, P, roots_by, inter_by, compromised)
    return (r[:2] if r else None), why


def trusted_lower_bound(data_dir: str, date: str, rec: dict | None, P: dict, roots_by: dict, inter_by: dict,
                        compromised: dict | None = None) -> dt.datetime | None:
    """校时令牌签发时真实时刻的可信下界（回应 Gemini-B4 复核：日期更晚的载荷不足以证明已过期限）。
    只用保存文件，复核路径与 _reverify 完全相同（请求摘要绑定、登记服务、令牌有效且带精度、泄露登记、偏差区间）；
    任一项不通过返回 None（不提供证据）。通过时返回 genTime − accuracy（带时区）：真实签发时刻不早于此。
    载荷的日期标签来自本机时钟、载荷里记录的字段未经复核，都不作为时间证据。"""
    r, _ = _reverify_full(data_dir, date, rec, P, roots_by, inter_by, compromised)
    if r is None or not r[2]:
        return None
    return parse_iso(r[2]) - dt.timedelta(seconds=r[3])


def verify_saved(data_dir: str, date: str, rec: dict | None, P: dict, roots_by: dict, inter_by: dict,
                 compromised: dict | None = None) -> tuple[bool, str | None]:
    b, why = _reverify(data_dir, date, rec, P, roots_by, inter_by, compromised)
    return b is not None, why


def verify_day(data_dir: str, p: dict, P: dict, roots_by: dict, inter_by: dict,
               compromised: dict | None = None) -> list[str]:
    """按时判定用：两张校时令牌复核 + 取数阶段墙上时钟连续性。返回不按时原因（空 = 通过）。"""
    d = p["date"]
    cc = p.get("clock_check") or {}
    why = []
    st, w1 = _reverify(data_dir, d, cc.get("start") or dict(phase="start", status="缺失"), P, roots_by, inter_by, compromised)
    fz, w2 = _reverify(data_dir, d, cc.get("freeze") or dict(phase="freeze", status="缺失"), P, roots_by, inter_by, compromised)
    why += [w for w in (w1, w2) if w]
    if st is None:
        return why
    s = cc["start"]
    lo, hi = st
    mx = P["max_clock_skew_seconds"]
    if cc.get("monotonic_impl") not in P.get("monotonic_allowed", []):
        why.append(f"单调计时实现 {cc.get('monotonic_impl')!r} 未登记为包含系统休眠的实现")
    trace = list(cc.get("trace") or [])
    keys = {}
    for e in trace:                                        # 同一事件同一时刻只能有一个单调值
        k = (e["event"], e["wall"])
        if k in keys and keys[k] != e["mono"]:
            why.append(f"校时记录中 {e['event']} 重复且单调时间不同")
        keys[k] = e["mono"]
    f = cc.get("freeze") or {}
    if f.get("mono_sent") is not None:
        trace += [dict(event="freeze_sent", wall=f["local_sent"], mono=f["mono_sent"]),
                  dict(event="freeze_recv", wall=f["local_recv"], mono=f["mono_recv"])]
    # 载荷实际使用的时刻都必须在记录中
    walls = {(e["event"], e["wall"]) for e in trace}
    for n, m in (p.get("inputs") or {}).items():
        if m.get("received_at") and ("input:" + n, m["received_at"]) not in walls:
            why.append(f"校时记录缺少输入 {n} 的取得时刻")
    if (p.get("mr") or {}).get("read_at") and ("mr_read", p["mr"]["read_at"]) not in walls:
        why.append("校时记录缺少 market-risk 读取时刻")
    if p.get("snapshot_frozen_at") and ("frozen", p["snapshot_frozen_at"]) not in walls:
        why.append("校时记录缺少快照冻结时刻")
    # 按生成顺序（seq）检验单调时间不减：start 收到 ≤ 各事件 ≤ freeze 发出 ≤ freeze 收到
    seqd = sorted([e for e in trace if "seq" in e], key=lambda e: e["seq"])
    body = [e for e in trace if not e["event"].startswith("freeze_")]
    if len(seqd) != len(body):
        why.append("校时记录缺少事件顺序号")
    sq = [e.get("seq") for e in body]
    if any(not isinstance(x, int) or isinstance(x, bool) or x <= 0 for x in sq if x is not None) or len(set(sq)) != len(sq):
        why.append("校时记录的事件顺序号不是唯一正整数")            # C2-R4-S01：完全相同的重复项也因 seq 重复被拒绝
    chain = [("start_recv", s["mono_recv"])] + [(e["event"], e["mono"]) for e in seqd]
    if f.get("mono_sent") is not None:
        chain += [("freeze_sent", f["mono_sent"]), ("freeze_recv", f["mono_recv"])]
    for (a, ma), (b, mb) in zip(chain, chain[1:]):
        if mb < ma:
            why.append(f"单调经过时间倒序：{b} 早于 {a}"); break
    ws, ms = parse_iso(s["local_sent"]), s["mono_sent"]
    for e in trace:
        de = (parse_iso(e["wall"]) - ws).total_seconds() - (e["mono"] - ms)
        if lo + de < -mx or hi + de > mx:
            why.append(f"取数阶段墙上时钟跳变：{e['event']} 处本机偏差区间 [{lo + de:+.1f}, {hi + de:+.1f}] 秒超出 ±{mx} 秒")
    return why
