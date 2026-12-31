"""部署前修复：预热含锚点日（PM 裁定方案二）回归测试。

- init-warmup --init-date F：用 F 的冻结视图，预热覆盖到 F（含 F）；F 后首个交易日 W 的首次运行窗口无 None 缺口；
- 安全检查：F 非交易日、F 冻结视图不完整、目标目录已有 F 或之后的研究记录、未晚于 F 当晚 22:40 运行，一律拒绝且不写入。
"""
from __future__ import annotations

import datetime as dt
import json
from pathlib import Path

import pytest

from fwd import config as fwd_config
from fwd.cal import Calendar
from wprime import constants as wp_const

from early import run as early_run
from early import shadow, state, trend as trend_mod
from early.tests._helpers import write_b0_inputs_files, write_shadow_log_rows
from early.tests.test_e2e_offline import (
    _append_second_day_payload,
    _build_synthetic_seed_and_snapshots,
)


def _run_formal_wprime(fwd_dir: Path, day: str, monkeypatch, d_launch: str | None = None) -> None:
    from fwd.timeutil import FakeClock
    from wprime import daily as wp_daily
    from wprime import launch as wp_launch

    now_d = dt.datetime.fromisoformat(f"{day}T22:40:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_d.isoformat(), "tag": "t"})
    monkeypatch.setattr(wp_launch, "ensure_launch", lambda *_a, **_kw: {"D_launch": d_launch or day})
    res = wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )
    assert res["status"] == "ok", res


@pytest.fixture
def anchor_env(tmp_path, monkeypatch):
    """构造锚点日 F（已冻结载荷与存证）与 F 后首个交易日 W；配置以 F 为回测末日、W 为启用日。"""
    fwd_dir = tmp_path / "forward"
    P = fwd_config.load_params()
    cal = Calendar.load()
    sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    f_day = str(sessions[0].date())
    w_day = str(sessions[1].date())
    _build_synthetic_seed_and_snapshots(fwd_dir, P, f_day)
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))
    bt_end = str(cal.prev(f_day).date())
    bt_rows = [
        {"date": bt_end, "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5200.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=bt_rows, d_launch=f_day)
    cfg = {"EARLY_MODE": "shadow", "project_b0_inputs": b0_cfg}
    # 复审修复 C2：F 必须已有正式 W′ 主行——F 当晚 22:40 用真实 run_daily 生成
    _run_formal_wprime(fwd_dir, f_day, monkeypatch)
    return {
        "fwd_dir": fwd_dir,
        "P": P,
        "cal": cal,
        "F": f_day,
        "W": w_day,
        "cfg": cfg,
        "ok_now": dt.datetime.fromisoformat(f"{f_day}T23:50:00-05:00"),
    }


def _assert_nothing_written(target: Path, before: dict[str, bytes] | None = None) -> None:
    if before is None:
        assert not target.exists() or not any(target.iterdir())
        return
    after = {p.name: p.read_bytes() for p in target.iterdir()}
    assert after == before
    assert not (target / "research_init.json").exists() or "research_init.json" in before


# ---------------- ① 预热含 F，W 首次运行无缺口 ----------------


def test_warmup_includes_anchor_and_first_run_has_no_gap(anchor_env, tmp_path):
    env = anchor_env
    fwd_dir, F, W = env["fwd_dir"], env["F"], env["W"]
    st_dir = tmp_path / "shadow" / "shadow_test"

    res = shadow.generate_research_init(fwd_dir, st_dir, F, config=env["cfg"], now=env["ok_now"])
    assert res["init_date"] == F and res["warmup_end_date"] == F
    init = shadow.load_research_init(st_dir)
    assert init["schema"] == "mw-research-init/2"
    assert init["init_date"] == init["warmup_end_date"] == F
    # 预热最后一个 SPX 收盘就是 F 当日冻结视图的收盘，并与已核准载荷一致
    assert init["spx_warmup"][-1]["date"] == F
    pl_f = next(json.loads(x) for x in __import__("fwd.payload", fromlist=["read_lines"]).read_lines(str(fwd_dir))
                if json.loads(x)["date"] == F)
    assert init["spx_warmup"][-1]["close"] == pytest.approx(float(pl_f["spx_close"]))
    assert init["state_warmup_rows"][-1]["date"] == F
    assert init["oas_date_range"][1] == F

    # W 到来：首次运行的主日历窗口从 F 到 W，二者之间没有任何待补的缺行
    pl_w = _append_second_day_payload(fwd_dir, env["P"], W)
    master = early_run._master_dates_from_calendar(fwd_dir, F, W)
    assert master == [F, W]
    assert [d for d in master if F < d < W] == []

    spx_w, oas_w = shadow.extract_research_day_inputs(fwd_dir, W, pl_w)
    # 独立复算：预热收盘序列 + W 收盘，全部非 None，trend() 在 W 当天即可算出 R
    series = [item["close"] for item in init["spx_warmup"]] + [spx_w]
    assert None not in series
    from fractions import Fraction
    _, r_list = trend_mod.trend([Fraction(str(x)) for x in series])
    assert r_list[-1] in (0, 1)

    rec = shadow.seal_research_input_day(st_dir, W, spx_w, oas_w, master_dates=master)
    assert rec["status"] == "ok"
    assert rec["ma200"] is not None
    assert rec["r_trend"] == r_list[-1]

    # F 已含在预热内：任何路径都不能再向 F 写研究记录（防止晚间补记重复写入 F）
    with pytest.raises(ValueError, match="禁止向预热截止日"):
        shadow.seal_research_input_day(st_dir, F, spx_w, oas_w, master_dates=[F, W])


def test_verify_only_checks_anchor_coverage(anchor_env, tmp_path):
    env = anchor_env
    st_dir = tmp_path / "shadow" / "shadow_test"
    shadow.generate_research_init(env["fwd_dir"], st_dir, env["F"], config=env["cfg"], now=env["ok_now"])
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(env["cfg"]), encoding="utf-8")
    base = ["init-warmup", "--fwd-data-dir", str(env["fwd_dir"]), "--shadow-dir", str(st_dir), "--config", str(cfg_path), "--verify-only"]
    assert shadow.main(base + ["--init-date", env["F"]]) == 0
    with pytest.raises(RuntimeError, match="--init-date"):
        shadow.main(base + ["--init-date", env["W"]])


def test_old_semantics_research_init_rejected(tmp_path):
    """旧语义（schema /1、init_date 晚于 warmup_end_date）预热件一律拒绝，须按新语义重新生成。"""
    from early.tests._helpers import write_valid_research_init

    write_valid_research_init(tmp_path, warmup_end_date="2026-12-04")
    doc = shadow.load_research_init(tmp_path)
    old = dict(doc, schema="mw-research-init/1", init_date="2026-12-07")
    with pytest.raises(ValueError, match="schema"):
        shadow.validate_research_init_payload(old)
    with pytest.raises(ValueError, match="不等于 warmup_end_date"):
        shadow.validate_research_init_payload(dict(doc, init_date="2026-12-07"))


# ---------------- ② 安全检查：每项一个拒绝测试，且不写入 ----------------


def test_reject_anchor_not_trading_day(anchor_env, tmp_path):
    env = anchor_env
    cal = env["cal"]
    d = dt.date.fromisoformat(env["F"])
    while cal.is_session(d.isoformat()):
        d += dt.timedelta(days=1)
    target = tmp_path / "t_nontrading"
    with pytest.raises(ValueError, match="不是合法 NYSE 交易日"):
        shadow.generate_research_init(
            env["fwd_dir"], target, d.isoformat(), config=env["cfg"],
            now=dt.datetime.fromisoformat(f"{d.isoformat()}T23:59:00-05:00") + dt.timedelta(days=1),
        )
    _assert_nothing_written(target)


def test_reject_anchor_frozen_view_incomplete_attest_mismatch(anchor_env, tmp_path):
    env = anchor_env
    att = env["fwd_dir"] / "attest" / f"{env['F']}.attest.json"
    att.write_text(json.dumps({"date": env["F"], "snapshot_manifest_hash": "0" * 64}), encoding="utf-8")
    target = tmp_path / "t_attest"
    with pytest.raises(RuntimeError, match="冻结视图不完整"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    _assert_nothing_written(target)


def test_reject_anchor_frozen_view_incomplete_snapshot_missing(anchor_env, tmp_path, monkeypatch):
    env = anchor_env
    from fwd.store import SnapshotIndex

    real_records = SnapshotIndex.records

    def records_without_oas(self):
        return [r for r in real_records(self) if r["source"] != "oas"]

    monkeypatch.setattr(SnapshotIndex, "records", records_without_oas)
    target = tmp_path / "t_snap"
    with pytest.raises(RuntimeError, match="快照索引缺少 oas"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    _assert_nothing_written(target)


def test_reject_anchor_without_frozen_payload(anchor_env, tmp_path):
    """F 是交易日但没有已冻结载荷（例如选了尚未冻结的 W）：拒绝。"""
    env = anchor_env
    W = env["W"]
    target = tmp_path / "t_nopayload"
    with pytest.raises(RuntimeError, match="已冻结记录器载荷"):
        shadow.generate_research_init(
            env["fwd_dir"], target, W, config=env["cfg"],
            now=dt.datetime.fromisoformat(f"{W}T23:50:00-05:00"),
        )
    _assert_nothing_written(target)


@pytest.mark.parametrize("which", ["research_inputs_on_F", "research_inputs_after_F", "shadow_log_on_F"])
def test_reject_existing_research_records_from_anchor(anchor_env, tmp_path, which):
    env = anchor_env
    F, W = env["F"], env["W"]
    target = tmp_path / f"t_{which}"
    target.mkdir()
    if which == "research_inputs_on_F":
        (target / "research_inputs.jsonl").write_text(json.dumps({"date": F, "status": "missing"}) + "\n", encoding="utf-8")
    elif which == "research_inputs_after_F":
        (target / "research_inputs.jsonl").write_text(json.dumps({"date": W, "status": "missing"}) + "\n", encoding="utf-8")
    else:
        write_shadow_log_rows(target / "shadow_log.csv", [(F, "正常", "测试-提前")])
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    with pytest.raises(RuntimeError, match="或之后的"):
        shadow.generate_research_init(env["fwd_dir"], target, F, config=env["cfg"], now=env["ok_now"])
    _assert_nothing_written(target, before)


def test_existing_research_records_before_anchor_allowed(anchor_env, tmp_path):
    """F 之前的记录不阻止生成（只拒绝 F 及之后）。"""
    env = anchor_env
    target = tmp_path / "t_before"
    target.mkdir()
    prev = str(env["cal"].prev(env["F"]).date())
    write_shadow_log_rows(target / "shadow_log.csv", [(prev, "正常", "测试-提前")])
    res = shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert res["warmup_end_date"] == env["F"]


@pytest.mark.parametrize("hhmm", ["18:45", "22:40", "23:10", "23:40"])
def test_reject_before_anchor_late_run_finished(anchor_env, tmp_path, hhmm):
    """当前美东时间未晚于 F 当晚 22:40 运行的最晚结束时刻（22:40 + 1 小时）：拒绝。"""
    env = anchor_env
    F = env["F"]
    target = tmp_path / f"t_time_{hhmm.replace(':', '')}"
    now_et = dt.datetime.fromisoformat(f"{F}T{hhmm}:00").replace(tzinfo=__import__("fwd.timeutil", fromlist=["ET"]).ET)
    with pytest.raises(RuntimeError, match="22:40 运行的最晚结束时刻"):
        shadow.generate_research_init(env["fwd_dir"], target, F, config=env["cfg"], now=now_et)
    _assert_nothing_written(target)


def test_after_anchor_late_run_next_morning_allowed(anchor_env, tmp_path):
    """次日美东窗口（例如 09:00）生成：通过。"""
    env = anchor_env
    F = env["F"]
    next_morning = dt.datetime.fromisoformat(f"{F}T09:00:00-05:00") + dt.timedelta(days=1)
    res = shadow.generate_research_init(env["fwd_dir"], tmp_path / "t_ok", F, config=env["cfg"], now=next_morning)
    assert res["init_date"] == F
