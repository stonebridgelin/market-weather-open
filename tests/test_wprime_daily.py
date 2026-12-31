"""W′ 每日运行：前置令牌核验、单写锁、启动与两个分支、截止封存、暂存先行与恢复、半行修复、存证与收据、
按时判定（设计 §5.1、§5.2、§5.5、§7；补充登记 A §0）。全部合成数据，不联网。"""
import datetime as dt
import json, os
import pytest

from fwd.timeutil import at_et
from wprime import attest as AT, chain as CH, constants as K, daily as D, launch as LA, ontime as OT, \
    publish as PB, records as R, source as SRC
from wprime.lock import WLock
from wprime_synth import World, ensure_git

PRE = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]


@pytest.fixture
def w(tmp_path, monkeypatch):
    ensure_git(monkeypatch)
    w = World(tmp_path)
    for d in PRE:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp_path)
    return w


def rows(w):
    p = R.Paths(w.wdir)
    return [json.loads(l) for l in R.main_lines(p)]


def by_date(w):
    return {r["date"]: r for r in rows(w)}


def publish_all(w):
    """把白名单清单复制进合成公开仓库并提交（第二阶段由 build.py 做；此处只为按时判定的合成验收）。"""
    p = R.Paths(w.wdir)
    files = {}
    for rel, src in PB.manifest(p).items():
        with open(src, "rb") as f:
            files[rel] = f.read()
    w.site_commit(files, "publish")


def on_time(w, extra_rfwd=None):
    p = R.Paths(w.wdir)
    pays = SRC.load_payloads(w.fwd_dir)
    rf = [dict(date=d, payload_hash=x["hash"], on_time=True, reasons=[]) for d, x in pays.items()]
    rf += extra_rfwd or []
    hist = OT.public_history(w.site, "main")
    return {r["date"]: r for r in OT.evaluate(p, w.cal, w.P, w.roots, w.inter, hist, rf, {})}


# ------------------------------------------------------------------ 前置核验与锁
def test_token_missing_writes_nothing(w, tmp_path):
    w.token_dir = str(tmp_path / "empty")
    r = w.run(at_et("2026-11-12", "23:40:00"))
    assert r["status"] == "token_fail"
    assert not os.path.exists(w.wdir)


def test_token_for_other_digest_rejected(w, tmp_path):
    w.token_dir = str(tmp_path / "other")
    w.make_supplement_token(digest_hex="ab" * 32)
    r = w.run(at_et("2026-11-12", "23:40:00"))
    assert r["status"] == "token_fail" and not os.path.exists(w.wdir)


def test_token_check_ok_details(w):
    tok = LA.check_supplement_token(w.P, w.roots, w.inter, at_et("2026-11-12", "23:40:00"), w.token_dir, {})
    assert tok["ok"] and tok["gen_time"] and not tok["reasons"]


def test_lock_held_no_write_then_single_row(w):
    w.add_payload("2026-11-12")
    with WLock(os.path.join(w.wdir, K.LOCK)):
        r = w.run(at_et("2026-11-12", "23:40:00"))
        assert r["status"] == "locked"
        assert sorted(os.listdir(w.wdir)) == [K.LOCK]
    r = w.run(at_et("2026-11-12", "23:40:00"))
    r2 = w.run(at_et("2026-11-12", "23:45:00"))
    assert r["status"] == r2["status"] == "ok"
    p = R.Paths(w.wdir)
    assert len(rows(w)) == 1 and len(R.salts_by_date(p)) == 1
    assert len(os.listdir(p.attest)) == 1


# ------------------------------------------------------------------ 启动与两个分支
def test_first_launch_three_kinds_idempotent(w):
    w.add_payload("2026-11-12")             # 有源载荷的旧日
    #                                        11-13 无载荷的旧日
    w.add_payload("2026-11-16")             # 当天仍在截止前
    now = at_et("2026-11-16", "23:40:00")
    r = w.run(now)
    assert r["status"] == "ok"
    b = by_date(w)
    assert (b["2026-11-12"]["status"], b["2026-11-12"]["phase"]) == ("computed", "prelaunch_backfill")
    assert (b["2026-11-13"]["status"], b["2026-11-13"]["phase"]) == ("sealed_missing", "prelaunch_backfill")
    assert (b["2026-11-16"]["status"], b["2026-11-16"]["phase"]) == ("computed", "live")
    launch = LA.read_launch(R.Paths(w.wdir))
    assert launch["D_launch"] == "2026-11-16" and launch["L_prime"] == K.L_PRIME
    assert launch["supplement_a_token"]["ok"]
    w.run(at_et("2026-11-17", "00:10:00"))
    assert [x["date"] for x in rows(w)] == ["2026-11-12", "2026-11-13", "2026-11-16"]
    assert len(R.salts_by_date(R.Paths(w.wdir))) == 3
    # 只有 computed + live 申请存证
    assert os.listdir(os.path.join(w.wdir, K.TSA_DIR)) == ["2026-11-16"]
    # 版本绑定
    r16 = b["2026-11-16"]
    assert r16["design_sha256"] == K.DESIGN_SHA256 and r16["prereg_sha256s"] == K.PREREG_SHA256S
    assert r16["engine_sha256"] == w.P["engine_sha256"] and r16["wprime_code_sha256"] == K.code_sha256()
    assert r16["upto"] == json.loads(open(os.path.join(w.fwd_dir, "rwarn_forward_payloads.jsonl"), "rb")
                                     .read().split(b"\n")[-2])["snapshot_frozen_at"]


def test_launch_incomplete_then_next_day(w):
    site = w.site
    w.site = None
    for d in ["2026-11-12", "2026-11-13"]:
        w.add_payload(d)
    r = w.run(at_et("2026-11-12", "23:40:00"))
    assert r["status"] == "launch_incomplete"
    p = R.Paths(w.wdir)
    assert not os.path.exists(p.launch) and not os.path.exists(p.main) and not os.path.exists(p.warmup)
    w.site = site
    r = w.run(at_et("2026-11-13", "23:40:00"))
    assert r["status"] == "ok"
    assert LA.read_launch(p)["D_launch"] == "2026-11-13"
    b = by_date(w)
    assert b["2026-11-12"]["phase"] == "prelaunch_backfill" and b["2026-11-13"]["phase"] == "live"
    assert json.load(open(p.warmup, encoding="utf-8"))["L_prime"] == "2026-11-12"


def test_interrupt_after_warmup_before_flag(w, monkeypatch):
    w.add_payload("2026-11-12")
    real = LA._atomic_write

    def boom(path, b):
        if path.endswith(K.LAUNCH_FILE):
            raise KeyboardInterrupt("中断")
        real(path, b)
    monkeypatch.setattr(LA, "_atomic_write", boom)
    with pytest.raises(KeyboardInterrupt):
        w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    assert os.path.exists(p.warmup) and not os.path.exists(p.launch) and not os.path.exists(p.main)
    wsha = K.sha256_file(p.warmup)
    monkeypatch.setattr(LA, "_atomic_write", real)
    r = w.run(at_et("2026-11-12", "23:50:00"))
    assert r["status"] == "ok" and LA.read_launch(p)["D_launch"] == "2026-11-12"
    assert K.sha256_file(p.warmup) == wsha                     # 已冻结的 warmup.json 核验后沿用，不重算
    assert LA.read_launch(p)["warmup_sha256"] == wsha


def test_interrupt_after_flag_before_rows_cross_day(w, monkeypatch):
    w.add_payload("2026-11-12")
    real = D.write_row
    monkeypatch.setattr(D, "write_row", lambda *a: (_ for _ in ()).throw(KeyboardInterrupt("中断")))
    with pytest.raises(KeyboardInterrupt):
        w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    assert LA.read_launch(p)["D_launch"] == "2026-11-12" and not os.path.exists(p.main)
    monkeypatch.setattr(D, "write_row", real)
    w.add_payload("2026-11-13")
    r = w.run(at_et("2026-11-13", "23:40:00"))
    assert r["status"] == "ok" and LA.read_launch(p)["D_launch"] == "2026-11-12"   # 不改写
    b = by_date(w)
    assert (b["2026-11-12"]["status"], b["2026-11-12"]["phase"]) == ("sealed_missing", "live")  # 已过 C_d
    assert (b["2026-11-13"]["status"], b["2026-11-13"]["phase"]) == ("computed", "live")
    ev = [json.loads(l) for l in open(p.launch_log, "rb").read().split(b"\n")[:-1]]
    first = [e for e in ev if e["event"] == "first_row_written"]
    assert len(first) == 1 and first[0]["at"].startswith("2026-11-13")    # 登记事件 A：主行实际写入日


# ------------------------------------------------------------------ 上线后：补跑、封存、诊断
def test_missed_evening_run_rerun_before_cutoff_is_on_time(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    w.run(at_et("2026-11-16", "09:00:00"))           # 晚间任务漏跑，周一 09:30 前补跑
    b = by_date(w)
    assert (b["2026-11-13"]["status"], b["2026-11-13"]["phase"]) == ("computed", "live")
    publish_all(w)
    ot = on_time(w)
    assert ot["2026-11-12"]["on_time"] and ot["2026-11-13"]["on_time"], ot


def test_not_run_before_cutoff_seals_consecutive(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    w.run(at_et("2026-11-17", "23:40:00"))           # 11-13、11-16 截止均已过；11-17 无载荷且截止前
    b = by_date(w)
    assert b["2026-11-13"]["status"] == "sealed_missing" and "截止前未运行" in b["2026-11-13"]["reason"]
    assert b["2026-11-16"]["status"] == "sealed_missing"
    assert "2026-11-17" not in b
    diag = [json.loads(l) for l in open(R.Paths(w.wdir).diag, "rb").read().split(b"\n")[:-1]]
    assert [x["date"] for x in diag] == ["2026-11-13"]          # 截止后才处理的源载荷只进诊断档
    w.run(at_et("2026-11-17", "23:50:00"))
    assert len(open(R.Paths(w.wdir).diag, "rb").read().split(b"\n")[:-1]) == 1


def test_payload_after_cutoff_only_diagnostics(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.run(at_et("2026-11-13", "23:40:00"))            # 11-13 截止前无载荷：不写行
    assert "2026-11-13" not in by_date(w)
    # 记录器 11-16 补写 11-13（is_backfill），即源载荷在 C_d 之后才到
    w.add_payload("2026-11-13", is_backfill=True, frozen_at=at_et("2026-11-16", "18:05:30"))
    w.add_payload("2026-11-16")
    w.run(at_et("2026-11-16", "23:40:00"))
    b = by_date(w)
    assert b["2026-11-13"]["status"] == "sealed_missing" and b["2026-11-16"]["status"] == "computed"
    diag = [json.loads(l) for l in open(R.Paths(w.wdir).diag, "rb").read().split(b"\n")[:-1]]
    assert [x["date"] for x in diag] == ["2026-11-13"]


# ------------------------------------------------------------------ 暂存先行、恢复、半行修复
def _stage_for(w, d, when):
    """为 d 构造并写入暂存（模拟运行在暂存之后中断）。"""
    p = R.Paths(w.wdir)
    prev, _ = D._chain_tail(p)
    src = SRC.load_payloads(w.fwd_dir)[d]
    row, b = CH.seal_row(D.computed_row(w.ctx(), src, "live", prev, when))
    st = R.make_stage(b, R.new_salt())
    R.write_stage(p, st)
    return p, st, b


def test_half_line_repaired_from_staging(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    p, st, b = _stage_for(w, "2026-11-13", at_et("2026-11-13", "23:40:00"))
    with open(p.main, "ab") as f:
        f.write(b[:57])                                   # 真实半行：规范字节的前缀
    r = w.run(at_et("2026-11-13", "23:45:00"))
    assert r["status"] == "ok"
    assert R.rows_by_date(p)["2026-11-13"] == b
    assert R.read_summary(p, "2026-11-13")[0] == st["attest_hash"]
    assert not os.path.exists(p.staging_file("2026-11-13"))


def test_half_line_one_byte_mismatch_stops(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    p, st, b = _stage_for(w, "2026-11-13", at_et("2026-11-13", "23:40:00"))
    bad = bytearray(b[:57]); bad[30] ^= 1
    with open(p.main, "ab") as f:
        f.write(bytes(bad))
    before = open(p.main, "rb").read()
    r = w.run(at_et("2026-11-13", "23:45:00"))
    assert r["status"] == "incident"
    assert open(p.main, "rb").read() == before                   # 保留现场
    assert os.path.exists(p.incidents)


def test_salt_half_line_repaired(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    p, st, b = _stage_for(w, "2026-11-13", at_et("2026-11-13", "23:40:00"))
    CH.append_line(p.main, b)
    with open(p.salts, "ab") as f:
        f.write(st["salt"].encode()[:20])
    assert w.run(at_et("2026-11-13", "23:45:00"))["status"] == "ok"
    assert R.salts_by_date(p)["2026-11-13"] == st["salt"].encode()


def test_staging_inconsistent_incident(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    p, st, b = _stage_for(w, "2026-11-13", at_et("2026-11-13", "23:40:00"))
    st2 = dict(st, summary=st["summary"].replace(st["summary"][20:24], "0000"))
    os.remove(p.staging_file("2026-11-13"))
    R.write_stage(p, st2)
    r = w.run(at_et("2026-11-13", "23:45:00"))
    assert r["status"] == "incident" and r["incidents"]
    assert "2026-11-13" not in by_date(w)                       # 不重新计算、不生成新盐
    inc = open(p.incidents, "rb").read().decode()
    assert "暂存不一致" in inc
    assert os.path.exists(p.staging_file("2026-11-13"))


def test_row_written_summary_missing_resumes_same_summary(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    p, st, b = _stage_for(w, "2026-11-13", at_et("2026-11-13", "23:40:00"))
    CH.append_line(p.main, b)
    CH.append_line(p.salts, st["salt"].encode())                 # 主行、盐已提升，摘要未写出时中断
    w.run(at_et("2026-11-13", "23:45:00"))
    assert R.read_summary(p, "2026-11-13")[0] == st["attest_hash"]
    publish_all(w)
    assert on_time(w)["2026-11-13"]["on_time"]


def test_token_saved_receipt_missing_then_written(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    rec = open(p.receipts, "rb").read()
    os.remove(p.receipts)
    n_tsr = len([f for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr")])
    w.run(at_et("2026-11-12", "23:50:00"))
    assert open(p.receipts, "rb").read() == rec
    assert len([f for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr")]) == n_tsr   # 不再申请


def test_receipt_partial_line_repair_and_mismatch(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    full = open(p.receipts, "rb").read()
    with open(p.receipts, "wb") as f:
        f.write(full[:-30])                                       # 末行不完整（前缀）
    w.run(at_et("2026-11-12", "23:50:00"))
    assert open(p.receipts, "rb").read() == full
    bad = bytearray(full[:-30]); bad[-5] ^= 1
    with open(p.receipts, "wb") as f:
        f.write(bytes(bad))
    r = w.run(at_et("2026-11-12", "23:55:00"))
    assert open(p.receipts, "rb").read() == bytes(bad) and r["incidents"]
    assert r["status"] == "incident" and r["incidents"]


# ------------------------------------------------------------------ 存证判定
def test_token_after_cutoff_not_on_time(w):
    w.add_payload("2026-11-12")
    now = at_et("2026-11-12", "23:40:00")
    C = D.cutoff(w.cal, "2026-11-12")
    w.gen_shift = (C - now) + dt.timedelta(minutes=5)
    w.run(now)
    publish_all(w)
    ot = on_time(w)["2026-11-12"]
    assert not ot["on_time"] and any("晚于 C_d" in x for x in ot["reasons"])


def test_failed_rows_with_token_not_qualified(w):
    w.add_payload("2026-11-12")
    w.add_payload("2026-11-13", L4_override=1)                  # 自检失败
    w.run(at_et("2026-11-13", "23:40:00"))                       # D_launch = 11-13；11-12 为上线前
    p = R.Paths(w.wdir)
    b = by_date(w)
    assert b["2026-11-13"]["status"] == "selfcheck_fail"
    for d in ("2026-11-12", "2026-11-13"):                       # 人为为失败行与上线前行取得令牌
        ah = R.read_summary(p, d)[0]
        AT.acquire(p, d, ah, D.cutoff(w.cal, d), w.clock, w.P, w.roots, w.inter, w.post, lambda u, t: b"",
                   lambda m: None, {})
    publish_all(w)
    ot = on_time(w)
    for d in ("2026-11-12", "2026-11-13"):
        assert not ot[d]["on_time"] and "不适用存证" in ot[d]["reasons"][0]


def test_two_summaries_with_tokens_conflict(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    other = "cd" * 32
    AT.acquire(p, "2026-11-12", other, D.cutoff(w.cal, "2026-11-12"), w.clock, w.P, w.roots, w.inter, w.post,
               lambda u, t: b"", lambda m: None, {})
    publish_all(w)
    ot = on_time(w)["2026-11-12"]
    assert not ot["on_time"] and any("其他摘要" in x for x in ot["reasons"])


def test_chain_break_propagates(w):
    for d in ("2026-11-12",):
        w.add_payload(d)
    w.run(at_et("2026-11-12", "23:40:00"))
    w.add_payload("2026-11-13")
    w.run(at_et("2026-11-13", "23:40:00"))
    publish_all(w)
    p = R.Paths(w.wdir)
    lines = open(p.main, "rb").read().split(b"\n")[:-1]
    o = json.loads(lines[0]); o["G2"] = 1 - (o["G2"] or 0)
    from fwd import canon
    lines[0] = canon.line_bytes(o)
    with open(p.main, "wb") as f:
        f.write(b"\n".join(lines) + b"\n")
    ot = on_time(w)
    assert not ot["2026-11-12"]["on_time"] and not ot["2026-11-13"]["on_time"]
    assert any("链不可信" in x for x in ot["2026-11-13"]["reasons"])


def test_source_hash_mismatch_excluded(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    publish_all(w)
    p = R.Paths(w.wdir)
    pays = SRC.load_payloads(w.fwd_dir)
    rf = [dict(date="2026-11-12", payload_hash="ee" * 32, on_time=True, reasons=[])]   # 只有另一份载荷 B 按时
    hist = OT.public_history(w.site, "main")
    res = {r["date"]: r for r in OT.evaluate(p, w.cal, w.P, w.roots, w.inter, hist, rf, {})}
    assert res["2026-11-12"]["source_eligibility"] == SRC.SRC_INELIGIBLE
    assert res["2026-11-12"]["source_group"] == "源载荷哈希不符" and not res["2026-11-12"]["on_time"]


# ------------------------------------------------------------------ 公开历史唯一性（§5.5）
def test_public_history_replaced_and_unpublished(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    ot = on_time(w)["2026-11-12"]
    assert not ot["on_time"] and "未公开" in ot["reasons"]               # 待推未发
    rel = f"{K.PUBLIC_PREFIX}/attest/2026-11-12.json"
    w.site_commit({rel: b'{"fake":"A"}'}, "A")                           # 摘要 A 曾公开
    publish_all(w)                                                         # 之后公开仓库只剩本地 B
    hist = OT.public_history(w.site, "main")
    assert "2026-11-12" in hist["conflicts"]
    assert not on_time(w)["2026-11-12"]["on_time"]


def test_public_history_deleted_is_conflict(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    publish_all(w)
    assert on_time(w)["2026-11-12"]["on_time"]
    w.site_commit({}, "rm", remove=[f"{K.PUBLIC_PREFIX}/attest/2026-11-12.json"])
    hist = OT.public_history(w.site, "main")
    assert "已公开的摘要被删除" in hist["conflicts"]["2026-11-12"]


def test_no_public_history_no_eligibility(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    res = OT.evaluate(p, w.cal, w.P, w.roots, w.inter, None, None, {})
    assert not res[0]["on_time"] and res[0]["source_eligibility"] is None


# ------------------------------------------------------------------ 公开白名单
def test_publish_manifest_whitelist_and_scan(w):
    w.add_payload("2026-11-12")
    w.add_payload("2026-11-13")
    w.run(at_et("2026-11-13", "23:40:00"))
    p = R.Paths(w.wdir)
    files = PB.manifest(p)
    assert files and PB.scan(files, p) == []
    assert not any(k.endswith((K.MAIN_FILE, K.SALT_FILE, K.DIAG_FILE)) for k in files)
    for src in files.values():
        if src.endswith(".json") and os.sep + "attest" + os.sep in src:
            o = json.load(open(src, encoding="utf-8"))
            assert sorted(o) == sorted(K.SUMMARY_KEYS)
    bad = dict(files)
    bad[f"{K.PUBLIC_PREFIX}/{K.MAIN_FILE}"] = p.main
    assert any("不在公开白名单" in x for x in PB.scan(bad, p))
    leak = os.path.join(str(w.wdir), "leak.json")
    row = rows(w)[0]
    with open(leak, "w", encoding="utf-8") as f:
        json.dump(dict(date=row["date"], commit=row["row_hash"], G2=1), f)
    probs = PB.scan({f"{K.PUBLIC_PREFIX}/attest/2026-11-12.json": leak}, p)
    assert any("row_hash" in x for x in probs) and any("禁用字段" in x for x in probs)
