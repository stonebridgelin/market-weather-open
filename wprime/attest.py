"""W′ 存证：RFC 3161 令牌申请与核验（只读调用 `fwd.tsa`，服务与信任根同记录器）、收据（设计 §5.2）。

- 只对 status = computed 且 phase = live 的主行申请；对同一份已写出的摘要（同一 attest_hash）续申请，不重算。
- 停止申请时刻 = C_d；保守时间（genTime + accuracy）≤ C_d 的有效令牌为合格。
- 收据 wprime_receipts.csv：{date, commit, attest_hash, tsa, gen_time, tsr_sha256}；令牌经核验后写入；
  同一 (date, attest_hash, tsr_sha256) 只记一次。
- 完成边界（审查修复 R1 PM 裁定第 2 项）：fwd.tsa.acquire 最后写 <tag>.verify.json。只有越过完成边界的 tag
  （.verify.json 可完整解析且属于该 tag、.tsq 在、记录的 tsr_sha256 与 .tsr 一致、记录为已保存 CRL 时 CRL 在；
  与生成器 web_build/build.py 的公开判定同一规则）才计入合格、才写收据，保证公开收据引用的材料都已公开。
  .tsr 已写而 .verify.json 未写（或不完整）的 tag 不计入合格、不写收据：截止 C_d 前重跑按正常流程申请新令牌，
  截止后该日按无合格令牌处理。不改 fwd/tsa.py，W′ 不补写 .verify.json。冲突检测（为其他摘要取得的有效令牌）
  仍计入全部已保存令牌。
"""
from __future__ import annotations
import hashlib, json, os, re
from fwd import tsa as TS
from fwd.ontime import load_dir
from . import records as R
from .chain import repair_tail


def tag_incomplete(files: dict, tag: str) -> str | None:
    """该 tag 的保存材料是否越过完成边界；完成 → None，否则返回原因。files：{文件名: 字节}（同一日目录）。"""
    vb = files.get(tag + ".verify.json")
    if vb is None:
        return "核验记录（.verify.json）尚未写出"
    try:
        rec = json.loads(vb.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "核验记录不完整或无法解析"
    if not isinstance(rec, dict) or rec.get("tag") != tag:
        return "核验记录不属于该 tag"
    if tag + ".tsq" not in files:
        return "缺请求（.tsq）"
    tsr = files.get(tag + ".tsr")
    if "tsr_sha256" in rec:
        if tsr is None:
            return "缺令牌（.tsr）"
        if hashlib.sha256(tsr).hexdigest() != rec["tsr_sha256"]:
            return "令牌字节与核验记录的 tsr_sha256 不符"
    elif tsr is not None:
        return "核验记录没有 tsr_sha256 而令牌存在"
    if rec.get("revocation") == "crl_saved" and not any(re.fullmatch(re.escape(tag) + r"_crl\d+\.crl", n) for n in files):
        return "核验记录称已保存 CRL 但没有 CRL 文件"
    return None


def saved_candidates(paths: R.Paths, date: str, attest_hash: str, deadline, P: dict, roots: dict, inter: dict,
                     compromised: dict | None = None) -> list[dict]:
    """全部已保存令牌的复核结果；未越过完成边界的 tag：ok = False、incomplete = 原因（不计入合格、不写收据）。"""
    files = load_dir(paths.tsa_dir(date))
    if not files:
        return []
    out = TS.evaluate_saved(files, attest_hash, deadline, P, roots, inter, compromised)
    for c in out:
        b = files.get(c["tag"] + ".tsr")
        c["tsr_sha256"] = hashlib.sha256(b).hexdigest() if b is not None else None
        why = tag_incomplete(files, c["tag"])
        if why:
            c["incomplete"] = why
            c["ok"] = False
    return out


def qualified(paths: R.Paths, date: str, attest_hash: str, deadline, P, roots, inter, compromised=None) -> bool:
    return any(c.get("ok") for c in saved_candidates(paths, date, attest_hash, deadline, P, roots, inter, compromised))


def expected_receipts(paths: R.Paths, date: str, commit: str, attest_hash: str, deadline, P, roots, inter,
                      compromised=None) -> list[dict]:
    """由已保存并核验的令牌构造的收据行（有效且绑定该 attest_hash 的每张令牌一行）。"""
    out = []
    for c in saved_candidates(paths, date, attest_hash, deadline, P, roots, inter, compromised):
        if c.get("valid") and not c.get("other_digest") and c.get("tsr_sha256") and not c.get("incomplete"):
            out.append(dict(date=date, commit=commit, attest_hash=attest_hash, tsa=c["tsa"], gen_time=c["gen_time"],
                            tsr_sha256=c["tsr_sha256"]))
    return out


def repair_receipts(paths: R.Paths, expected_rows: list[dict]) -> str:
    """收据末行不完整时按唯一规则修复：候选 = 列名行 + 已核验令牌应有的收据行。"""
    cands = [R.receipt_header()] + [R.receipt_line(r) for r in expected_rows]
    return repair_tail(paths.receipts, cands)


def sync_receipts(paths: R.Paths, rows: list[dict]) -> int:
    n = 0
    for r in rows:
        n += bool(R.append_receipt(paths, r))
    return n


def acquire(paths: R.Paths, date: str, attest_hash: str, deadline, clock, P: dict, roots: dict, inter: dict,
            post, fetch, log, compromised: dict | None = None) -> list[dict]:
    """申请令牌（期限 = C_d；期限已过不申请）。返回 fwd.tsa.acquire 的尝试记录。"""
    if clock.now() >= deadline:
        log(f"{date} 已过承诺截止 C_d，不再申请令牌")
        return []
    now = clock.now()
    from fwd.timeutil import parse_iso
    svcs = [s for s in P["tsa"] if not (compromised and s["name"] in compromised
                                       and parse_iso(compromised[s["name"]]) <= now)]
    return TS.acquire(bytes.fromhex(attest_hash), svcs, roots, inter, deadline, paths.tsa_dir(date), clock,
                      post=post, fetch=fetch, timeout=P["tsa_timeout_seconds"], attempts=P["tsa_attempts"], log=log,
                      compromised=compromised)
