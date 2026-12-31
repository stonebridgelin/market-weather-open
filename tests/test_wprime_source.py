"""源资格（设计 §4）与暖机前态（§7）：唯一正向入口、哈希绑定、原因归组；warmup.json 的逐日来源与前态。"""
import json, os
import pytest

from fwd.timeutil import at_et
from wprime import launch as LA, records as R, source as SRC
from wprime_synth import World, ensure_git

PRE = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]
H = "aa" * 32


def res(reasons, h=H, d="2026-11-12", on_time=None):
    return [dict(date=d, payload_hash=h, on_time=(not reasons) if on_time is None else on_time, reasons=reasons)]


@pytest.mark.parametrize("reasons,group", [
    (["补写", "记录器在输入截止之后才启动"], "补写"),
    (["spx 取得晚于 18:30:00"], "输入迟到"),
    (["没有合格令牌"], "无合格令牌"),
    (["校时（start）未通过：timeout"], "校时失败"),              # 令牌合格但校时失败
    (["日清单缺该日"], "日清单缺失"),                              # 有本地令牌但公开日清单无该日
    (["链不可信（第 3 行起：prev_payload_hash 不匹配）"], "链断"),
    (["日清单冲突：已公开的行被删除"], "冲突"),
    (["某种新原因"], "其他"),
])
def test_ineligible_groups_keep_rfwd_reasons(reasons, group):
    c = SRC.classify(res(reasons), "2026-11-12", H)
    assert c["eligibility"] == SRC.SRC_INELIGIBLE and c["group"] == group
    assert c["rfwd_reasons"] == reasons and c["reasons"] == reasons


def test_only_positive_entry():
    assert SRC.classify(res([]), "2026-11-12", H)["eligibility"] == SRC.SRC_ONTIME
    # 同日载荷 A、B：只有 B 通过核验，W′ 绑定 A → 不合格
    c = SRC.classify(res([], h="bb" * 32), "2026-11-12", H)
    assert c["eligibility"] == SRC.SRC_INELIGIBLE and c["group"] == "源载荷哈希不符"
    assert SRC.classify(res([]), "2026-11-12", None)["group"] == "无载荷"
    assert SRC.classify(res(["x"], on_time=True), "2026-11-12", H)["eligibility"] == SRC.SRC_INELIGIBLE
    assert SRC.classify(None, "2026-11-12", H)["eligibility"] is None           # 无公开历史 → 不产出评价资格


@pytest.fixture
def w(tmp_path, monkeypatch):
    ensure_git(monkeypatch)
    w = World(tmp_path)
    w.make_supplement_token()
    w.make_site(tmp_path)
    return w


def test_real_rfwd_entry_on_synthetic_recorder(w):
    """只读调用冻结版 fwd.ontime.evaluate_on_time：合成载荷无存证 → 不合格，原样保留原因。"""
    for d in PRE[:2]:
        w.add_payload(d)
    rf = SRC.rfwd_results(w.fwd_dir, w.P, dict(first={}, conflicts=[]), w.roots, w.inter, {})
    pays = SRC.load_payloads(w.fwd_dir)
    c = SRC.classify(rf, "2026-11-02", pays["2026-11-02"]["hash"])
    assert c["eligibility"] == SRC.SRC_INELIGIBLE and "没有存证摘要" in c["reasons"]
    assert SRC.rfwd_results(w.fwd_dir, w.P, None, w.roots, w.inter, {}) is None


def _launch(w, monkeypatch, rf_fn, when=("2026-11-12", "23:40:00")):
    monkeypatch.setattr(SRC, "rfwd_results", lambda *a, **k: rf_fn(SRC.load_payloads(w.fwd_dir)))
    w.add_payload(when[0])
    r = w.run(at_et(*when))
    assert r["status"] == "ok", r
    return json.load(open(R.Paths(w.wdir).warmup, encoding="utf-8"))


def all_on_time(pays, bad=None):
    bad = bad or {}
    return [dict(date=d, payload_hash=x["hash"], on_time=d not in bad, reasons=bad.get(d, [])) for d, x in pays.items()]


def test_warmup_1111_missing(w, monkeypatch):
    for d in PRE[:-1]:
        w.add_payload(d)
    wu = _launch(w, monkeypatch, all_on_time)
    days = {x["date"]: x for x in wu["days"]}
    assert days["2026-11-11"]["eligibility"] == SRC.SRC_INELIGIBLE and days["2026-11-11"]["group"] == "无载荷"
    assert wu["prestate"]["W_prime"]["date"] == "2026-11-10" and wu["prestate"]["W"]["date"] == "2026-11-10"
    assert days["2026-11-10"]["eligibility"] == SRC.SRC_ONTIME and days["2026-11-10"]["L4_selfcheck"] is True
    assert wu["evidence"]["head_sha"] and wu["evidence"]["bundle_sha256"]


def test_warmup_1111_backfilled(w, monkeypatch):
    for d in PRE[:-1]:
        w.add_payload(d)
    w.add_payload("2026-11-11", is_backfill=True, frozen_at=at_et("2026-11-12", "18:05:30"))
    wu = _launch(w, monkeypatch, lambda p: all_on_time(p, {"2026-11-11": ["补写", "记录器在输入截止之后才启动"]}))
    days = {x["date"]: x for x in wu["days"]}
    assert days["2026-11-11"]["eligibility"] == SRC.SRC_INELIGIBLE and days["2026-11-11"]["group"] == "补写"
    assert days["2026-11-11"]["W_prime"] is None and days["2026-11-11"]["W"] is None
    assert wu["prestate"]["W_prime"]["date"] == "2026-11-10"


def test_warmup_hash_binding(w, monkeypatch):
    for d in PRE:
        w.add_payload(d)

    def rf(p):
        out = all_on_time(p)
        for x in out:
            if x["date"] in ("2026-11-10", "2026-11-11"):
                x["payload_hash"] = "ee" * 32                  # R-fwd 判按时的是另一份载荷
        return out
    wu = _launch(w, monkeypatch, rf)
    days = {x["date"]: x for x in wu["days"]}
    assert days["2026-11-11"]["group"] == "源载荷哈希不符"
    assert wu["prestate"]["W_prime"]["date"] == "2026-11-09"


def test_warmup_all_ineligible_falls_back_to_pre_t0(w, monkeypatch):
    for d in PRE:
        w.add_payload(d)
    wu = _launch(w, monkeypatch, lambda p: all_on_time(p, {d: ["没有合格令牌"] for d in p}))
    assert wu["prestate"]["W_prime"]["date"] == wu["pre_t0"]["W_prime_last"]["date"] == "2026-10-30"


def test_warmup_prestates_differ(w, monkeypatch):
    for d in PRE[:-1]:
        w.add_payload(d)
    w.add_payload("2026-11-11", override=dict(L1=1, L2=1))       # W′ 亮（n′ = 2），载荷 W 仍为 0
    wu = _launch(w, monkeypatch, all_on_time)
    assert wu["prestate"]["W_prime"] == dict(value=1, date="2026-11-11")
    assert wu["prestate"]["W"] == dict(value=0, date="2026-11-11")
