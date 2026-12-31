"""按时承诺的判定（设计 4.3；评价时由文件推导，不写入载荷）。

某日载荷为按时承诺，当且仅当：
  1. is_backfill = false；
  2. 实际取得的每个取数输入 received_at ≤ ET 18:30（未取得的输入按缺失处理，不因此判为不按时）；
  3. 所用 market-risk 行 computed_at ≤ ET 18:00（mr 缺失时此项不适用；PU 随之缺失）；
  4. 链可信：该行及之前各行规范、prev 链接连续（链断裂处及其后全部不按时）；
  5. 日清单中该日首次出现的 attest_hash 与本地存证摘要一致，且该日在日清单上无冲突；
  6. 存在至少一张绑定该 attest_hash 的合格令牌：重新核验有效、证据充足、genTime + accuracy ≤ ET 19:00；
  7. 该日没有出现过第二个不同的 attest_hash（本地或日清单）。
"""
from __future__ import annotations
import datetime as dt
import json, os
from . import payload as PL, attest as AT, tsa as TS
from .config import sha256_bytes
from .timeutil import at_et, parse_iso


def input_times_ok(p: dict, P: dict) -> tuple[bool, list[str]]:
    why = []
    cut = at_et(p["date"], P["input_cutoff"])
    # 迟到启动（截止时刻或之后才开始取数）：无论是否取得输入都不按时（I2-B01）
    if p.get("late_start") or not p.get("run_started_at") or parse_iso(p["run_started_at"]) >= cut:
        why.append("记录器在输入截止之后才启动")
    for n, m in p["inputs"].items():
        if m.get("received_at") and parse_iso(m["received_at"]) > cut:
            why.append(f"{n} 取得晚于 {P['input_cutoff']}")
    mr = p.get("mr") or {}
    if any((mr.get(v) or {}).get("status") == "ok" for v in ("A", "B")):
        if not mr.get("read_at") or parse_iso(mr["read_at"]) > cut:      # 采用的 mr 版本须在截止前读取完成（I3-B01）
            why.append("market-risk 文件的读取在输入截止之后才完成")
    for ver in ("A", "B"):                       # 只核对被采用（status = ok）的行；迟到的行在载荷中已记为缺失
        v = mr.get(ver) or {}
        if v.get("status") == "ok" and v.get("computed_at"):
            if parse_iso(v["computed_at"]) > at_et(p["date"], P["mr_computed_cutoff"]):
                why.append(f"market-risk {ver} 行晚于 18:00")
    return (not why), why


def _read_tsq(path: str) -> tuple[bytes | None, int | None]:
    """保存的请求：返回 (hashedMessage, nonce)。到期核验以保存的 .tsq 为准，不读可改写的核验日志。"""
    from asn1crypto import tsp
    try:
        with open(path, "rb") as f:
            q = tsp.TimeStampReq.load(f.read())
        return q["message_imprint"]["hashed_message"].native, q["nonce"].native
    except Exception:
        return None, None


def load_dir(d: str) -> dict:
    out = {}
    if os.path.isdir(d):
        for fn in os.listdir(d):
            if fn.startswith("."):
                continue
            q = os.path.join(d, fn)
            if os.path.isfile(q):
                with open(q, "rb") as f:
                    out[fn] = f.read()
    return out


def token_qualified(data_dir: str, date: str, attest_hash: str, P: dict, roots_by: dict, inter_by: dict,
                    compromised: dict | None = None) -> tuple[bool, list[dict]]:
    """重新核验该日保存的全部令牌（与 C1 共用 tsa.evaluate_saved）；返回 (是否合格, 候选明细)。"""
    files = load_dir(os.path.join(data_dir, "tsa", date))
    if not files:
        return False, []
    cands = TS.evaluate_saved(files, attest_hash, at_et(date, P["attest_deadline"]), P, roots_by, inter_by, compromised)
    return any(c.get("ok") for c in cands), cands


def local_conflicts(data_dir: str, date: str, attest_hash: str | None, cands: list[dict]) -> list[str]:
    """本地已保存的承诺证据中出现第二个摘要（条件 7）：收据中该日的其他 attest_hash，或为其他摘要发出的
    请求取得了有效令牌。TA-1 只承认"从未出示、无法枚举"的私下候选，已留在本地的证据必须检出。"""
    from . import receipts as RC
    out = []
    others = {r["attest_hash"] for r in RC.load(data_dir) if r["date"] == date and r["attest_hash"] != attest_hash}
    if others:
        out.append(f"收据中出现该日的其他摘要 {sorted(x[:12] for x in others)}")
    if any(c.get("other_digest") and c.get("valid") for c in cands):
        out.append("为该日其他摘要取得了有效令牌")
    return out


def evaluate_on_time(data_dir: str, P: dict, day_list: dict | None, roots_by: dict, inter_by: dict,
                     compromised: dict | None = None) -> list[dict]:
    """逐日判定。day_list = publish.day_list_history(...) 的结果；None 表示不检查日清单（只在本地预判时使用）。"""
    lines = PL.read_lines(data_dir)
    chk = PL.verify(lines, P["chain_genesis"])
    fb = chk["first_break"]
    conflicts = {}
    if day_list:
        for c in day_list["conflicts"]:
            conflicts.setdefault(c["date"], []).append(c["kind"])
    out = []
    for i, l in enumerate(lines):
        p = json.loads(l)
        d = p["date"]
        ph = sha256_bytes(l)
        why = []
        if fb is not None and i >= fb:
            why.append(f"链不可信（第 {fb + 1} 行起：{chk['reason']}）")
        if p.get("is_backfill"):
            why.append("补写")
        ok, w = input_times_ok(p, P); why += w
        # 本机时钟须经时间戳校验（C2 第 1.1 版）：取数前与冻结后两张校时令牌，从保存文件复核
        from . import clockcheck as CK
        why += CK.verify_day(data_dir, p, P, roots_by, inter_by, compromised)
        got = AT.read(data_dir, d)
        ah = None
        if not got:
            why.append("没有存证摘要")
        else:
            ah = got[0]
            summ = json.loads(got[1])
            if summ.get("payload_hash") != ph:
                why.append("存证摘要中的 payload_hash 与载荷不符")
        if day_list is not None:
            f = day_list["first"].get(d)
            if f is None:
                why.append("日清单缺该日")
            else:
                if f["row"]["attest_hash"] != ah:
                    why.append("日清单首次出现的 attest_hash 与本地摘要不符")
                if f["row"]["payload_hash"] != ph:
                    why.append("日清单的 payload_hash 与载荷不符")
            if d in conflicts:
                why.append("日清单冲突：" + "、".join(sorted(set(conflicts[d]))))
        q, cands = (False, [])
        if ah:
            q, cands = token_qualified(data_dir, d, ah, P, roots_by, inter_by, compromised)
            if not q:
                mine = [c for c in cands if not c.get("other_digest")]
                why.append("没有合格令牌" if not any(c.get("valid") for c in mine) else "令牌证据不足或晚于期限")
            for w in local_conflicts(data_dir, d, ah, cands):
                why.append("冲突：" + w)
        out.append(dict(date=d, payload_hash=ph, attest_hash=ah, on_time=not why, reasons=why,
                        tokens=[{k: c.get(k) for k in ("tag", "ok", "valid", "evidence", "conservative_time")} for c in cands]))
    if day_list is not None:                 # 日清单上有、本地没有的日子（例如删尾）
        have = {r["date"] for r in out}
        for d in sorted(day_list["first"]):
            if d not in have:
                out.append(dict(date=d, payload_hash=day_list["first"][d]["row"]["payload_hash"], attest_hash=None,
                                on_time=False, reasons=["日清单有记录但本地载荷缺失"], tokens=[]))
    return out


def local_on_time(data_dir: str, P: dict, roots_by: dict, inter_by: dict, compromised: dict | None = None) -> dict:
    """每日派生台账用的本地预判（不读日清单；使用同一次日更读取的泄露登记，I5-I02）。评价时以 evaluate_on_time 为准。"""
    return {r["date"]: r["on_time"] for r in evaluate_on_time(data_dir, P, None, roots_by, inter_by, compromised)}
