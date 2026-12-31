"""预热含锚点日 复审修复第 1 轮（ChatGPT B01–B03、N01–N02，Antigravity A1，审卡前置条件 C2）及部署卡场景 ⑤C 专项测试。"""
from __future__ import annotations

import csv
import datetime as dt
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from fwd.cal import Calendar
from fwd.timeutil import ET
from wprime import constants as wp_const

from early import late as early_late, run as early_run, shadow, state
from early.tests._helpers import (
    append_payload,
    append_wprime_main_row,
    make_lock_file,
)
from early.tests._helpers import SHADOW_LOG_HEADER, write_shadow_log_rows
from early.tests.test_early_pipeline import _base_live_fixture
from early.tests.test_e2e_offline import _append_second_day_payload
from early.tests.test_warmup_includes_anchor import _run_formal_wprime, anchor_env  # noqa: F401

F_LIVE = "2026-12-04"  # _base_live_fixture 的预热截止日


def _ri_dates(d: Path) -> set[str]:
    return set(shadow.load_research_inputs(d))


def _log_dates(p: Path) -> set[str]:
    return shadow.shadow_log_dates(p) if p.exists() else set()


def _incidents(d: Path) -> list[dict]:
    p = d / "research_incidents.jsonl"
    if not p.exists():
        return []
    return [json.loads(x) for x in p.read_text(encoding="utf-8").splitlines() if x.strip()]


# ---------------- B01：已预热日期不得再写研究输入与影子行 ----------------


def test_b01_late_wprime_nonzero_on_warmed_anchor_writes_nothing_for_f(tmp_path):
    """① F 已预热、晚间 W′ 返回非零：完整 run_late_locked 路径不得写入 F 的研究输入与影子行，只登记事故。"""
    fwd_dir, sdir, _, env, cfg = _base_live_fixture(tmp_path)
    append_payload(fwd_dir, F_LIVE)
    res = early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=1, target_date=F_LIVE, shadow_dir=sdir, env=env)
    assert res["exit_code"] == 0
    assert F_LIVE not in _ri_dates(sdir)
    assert F_LIVE not in _log_dates(sdir / "shadow_log.csv")
    inc = _incidents(sdir)
    assert any(r["date"] == F_LIVE and "预热截止日" in r["reason"] for r in inc)


def test_b01_normal_seal_rejected_by_overlap_then_error_path_writes_nothing_for_f(tmp_path):
    """② F 已预热、正常封存因日期重叠被拒后进入异常处理：完整 run_late_locked → _run_research_isolated 路径不得写入 F。"""
    from early.tests._helpers import write_valid_research_init

    fwd_dir, sdir, _, env, cfg = _base_live_fixture(tmp_path)
    F = "2026-12-07"  # 前瞻首日（D_launch）已有正式主行，预热截止日设为 F
    (sdir / "research_init.json").unlink()
    (sdir / "research_init.sha256").unlink()
    write_valid_research_init(sdir, warmup_end_date=F)
    append_payload(fwd_dir, F, spx_close=5000.0, oas_avail=3.5)
    append_wprime_main_row(fwd_dir / "wprime", F, W_prime=0)
    calls: list[str] = []

    def fetcher(day, payload):
        calls.append(day)
        return float(payload["spx_close"]), float(payload["oas_avail"])

    res = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=F, shadow_dir=sdir, research_fetcher=fetcher, env=env
    )
    assert res["exit_code"] == 0, res
    assert calls == [F]  # 确实进入了研究封存路径
    assert any("禁止向预热截止日" in e for e in res["research_errors"]), res
    assert F not in _ri_dates(sdir)
    assert F not in _log_dates(sdir / "shadow_log.csv")
    reasons = [r["reason"] for r in _incidents(sdir) if r["date"] == F]
    assert any("禁止写入研究缺失记录" in r for r in reasons)
    assert any("禁止写入影子行" in r for r in reasons)


def test_b01_missing_or_corrupt_warmup_keeps_original_fault_isolation(tmp_path):
    """预热件缺失或损坏时原有故障隔离不变：照常封存缺失记录与失败影子行。"""
    d_missing = tmp_path / "no_init"
    shadow.seal_research_missing_day(d_missing, F_LIVE, "x")
    assert shadow.load_research_inputs(d_missing)[F_LIVE]["status"] == "missing"
    assert shadow.append_shadow_log_once(d_missing / "shadow_log.csv", shadow.make_failed_shadow_row(F_LIVE), source="t")

    from early.tests._helpers import write_valid_research_init

    d_bad = tmp_path / "bad_init"
    write_valid_research_init(d_bad, warmup_end_date=F_LIVE)
    (d_bad / "research_init.json").write_text("{}", encoding="utf-8")  # 哈希不符 -> 损坏
    shadow.seal_research_missing_day(d_bad, F_LIVE, "x")
    assert shadow.load_research_inputs(d_bad)[F_LIVE]["status"] == "missing"
    assert shadow.append_shadow_log_once(d_bad / "shadow_log.csv", shadow.make_failed_shadow_row(F_LIVE), source="t")


# ---------------- B02：允许 F 之前的研究记录 ----------------


def test_b02_pre_anchor_records_then_warmup_then_first_seal_and_full_replay(anchor_env, tmp_path, monkeypatch):
    env = anchor_env
    fwd_dir, F, W, cal = env["fwd_dir"], env["F"], env["W"], env["cal"]
    st_dir = tmp_path / "shadow" / "shadow_test"
    st_dir.mkdir(parents=True)
    p1, p2 = str(cal.prev(F, 2).date()), str(cal.prev(F).date())
    pre_ri = [
        {"date": p1, "status": "missing", "spx_close": None},
        {"date": p2, "status": "ok", "spx_close": 1.0, "hy_oas_aligned": 9.9, "hy_delta20": 99.0},
    ]
    (st_dir / "research_inputs.jsonl").write_text("".join(json.dumps(r) + "\n" for r in pre_ri), encoding="utf-8")
    from early.tests._helpers import write_shadow_log_rows

    write_shadow_log_rows(st_dir / "shadow_log.csv", [(p2, "正常", "测试-提前")])
    pre_bytes = (st_dir / "research_inputs.jsonl").read_bytes()
    pre_log_bytes = (st_dir / "shadow_log.csv").read_bytes()

    shadow.generate_research_init(fwd_dir, st_dir, F, config=env["cfg"], now=env["ok_now"])
    init = shadow.load_research_init(st_dir)

    pl_w = _append_second_day_payload(fwd_dir, env["P"], W)
    _run_formal_wprime(fwd_dir, W, monkeypatch, d_launch=F)
    master = early_run._master_dates_from_calendar(fwd_dir, F, W)
    spx_w, oas_w = shadow.extract_research_day_inputs(fwd_dir, W, pl_w)
    rec = shadow.seal_research_input_day(st_dir, W, spx_w, oas_w, master_dates=master)
    assert rec["status"] == "ok" and rec["ma200"] is not None
    # 既有 F 前记录字节前缀不变，且不参与计算：用不含它们的独立复算核对
    assert (st_dir / "research_inputs.jsonl").read_bytes().startswith(pre_bytes)
    from fractions import Fraction
    from early import trend as trend_mod

    series = [Fraction(str(x["close"])) for x in init["spx_warmup"]] + [Fraction(str(spx_w))]
    _, r_list = trend_mod.trend(series)
    assert rec["r_trend"] == r_list[-1]

    # 完整重放：含 F 前记录的研究输入映射 + 正式 W′/B0
    b0_inputs = state.load_project_b0_inputs(env["cfg"], fwd_dir)
    chain = state.read_wprime_main_chain(fwd_dir / wp_const.SUBDIR)
    b0_rows = state.project_b0_from_main_rows(chain.rows, b0_inputs)
    ri_map = shadow.load_research_inputs(st_dir)
    assert {p1, p2, W} <= set(ri_map)
    replayed = shadow.replay_shadow_rows(
        [r for r in b0_rows if r["date"] > F], ri_map, master_dates=master, init_data=init
    )
    assert [r["date"] for r in replayed if r["date"] > F] == [W]
    row_w = next(r for r in replayed if r["date"] == W)
    assert row_w["r_trend"] == r_list[-1]
    assert shadow.append_shadow_log_once(st_dir / "shadow_log.csv", row_w, source="测试-提前")
    # B05：追加后独立读回 CSV（不经被测读取函数），核对旧字节前缀不变及 W 行各字段
    log_bytes = (st_dir / "shadow_log.csv").read_bytes()
    assert log_bytes.startswith(pre_log_bytes) and log_bytes.endswith(b"\n")
    parsed = list(csv.reader(log_bytes.decode("utf-8").splitlines()))
    header = parsed[0]
    assert header == SHADOW_LOG_HEADER.split(",")
    assert all(len(r) == len(header) for r in parsed[1:])
    rows_by_date = {r[0]: dict(zip(header, r)) for r in parsed[1:]}
    assert list(rows_by_date) == [p2, W]
    got = rows_by_date[W]
    assert got["date"] == W
    assert row_w["record_status"] == "正常"
    assert got["record_status"] == "正常"
    assert got["source"] == "测试-提前"
    expected_r = "" if r_list[-1] is None else str(r_list[-1])
    assert got["r_trend"] == expected_r
    assert got["spx_close"] == str(spx_w)


def test_b02_anchor_day_overlap_still_rejected(tmp_path):
    from early.tests._helpers import write_valid_research_init

    write_valid_research_init(tmp_path, warmup_end_date=F_LIVE)
    (tmp_path / "research_inputs.jsonl").write_text(json.dumps({"date": F_LIVE, "status": "missing"}) + "\n", encoding="utf-8")
    before = (tmp_path / "research_inputs.jsonl").read_bytes()
    with pytest.raises(RuntimeError, match="与预热段重叠"):
        shadow.seal_research_input_day(tmp_path, "2026-12-07", 100.0, 3.0, master_dates=[F_LIVE, "2026-12-07"])
    assert (tmp_path / "research_inputs.jsonl").read_bytes() == before


# ---------------- B03：F 的 SPX 与首日所需预热收盘 ----------------


@pytest.mark.parametrize("bad", [None, float("nan"), float("inf"), 0.0, -1.0])
def test_b03_anchor_spx_must_exist_finite_positive(bad):
    import pandas as pd

    ts = pd.Timestamp(F_LIVE)
    spx = pd.Series([bad], index=[ts])
    oas = pd.Series([3.5], index=[ts])
    with pytest.raises(RuntimeError, match="SPX 收盘缺失或非法"):
        shadow._cross_check_anchor_inputs(F_LIVE, {"spx_close": bad, "oas_avail": 3.5}, spx, oas)


def test_b03_anchor_spx_must_match_payload():
    import pandas as pd

    ts = pd.Timestamp(F_LIVE)
    with pytest.raises(RuntimeError, match="不一致"):
        shadow._cross_check_anchor_inputs(
            F_LIVE, {"spx_close": 5001.0, "oas_avail": 3.5}, pd.Series([5000.0], index=[ts]), pd.Series([3.5], index=[ts])
        )
    with pytest.raises(RuntimeError, match="不一致"):
        shadow._cross_check_anchor_inputs(
            F_LIVE, {"spx_close": None, "oas_avail": 3.5}, pd.Series([5000.0], index=[ts]), pd.Series([3.5], index=[ts])
        )
    # OAS 两侧同缺失按原规则允许
    shadow._cross_check_anchor_inputs(
        F_LIVE, {"spx_close": 5000.0, "oas_avail": None}, pd.Series([5000.0], index=[ts]), pd.Series([float("nan")], index=[ts])
    )


def test_b03_first_day_required_warmup_closes_complete():
    days = [f"d{i:03d}" for i in range(220)]
    ok = [{"date": d, "close": 100.0} for d in days]
    ok[0]["close"] = None  # 第一个（W-220）不在首日所需范围内
    shadow._check_first_day_closes_complete(F_LIVE, ok)
    bad = [{"date": d, "close": 100.0} for d in days]
    bad[1]["close"] = None
    bad[150]["close"] = None
    with pytest.raises(RuntimeError, match=r"缺失日期 \['d001', 'd150'\]"):
        shadow._check_first_day_closes_complete(F_LIVE, bad)


def test_b03_generate_stops_when_warmup_close_missing(anchor_env, tmp_path, monkeypatch):
    """集成：冻结视图中预热段某日 SPX 缺失 -> 停止，报告日期，不写入。"""
    env = anchor_env
    from fwd import store as fwd_store

    real_obs = fwd_store.Store.obs
    miss_day = str(env["cal"].prev(env["F"], 5).date())

    def obs_drop(self, series, upto):
        s = real_obs(self, series, upto)
        if series == "spx":
            import pandas as pd

            s = s.drop(index=[pd.Timestamp(miss_day)], errors="ignore")
        return s

    monkeypatch.setattr(fwd_store.Store, "obs", obs_drop)
    target = tmp_path / "t_b03"
    with pytest.raises(RuntimeError, match=miss_day):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert not target.exists()


# ---------------- N01：已有记录无法确认即拒绝 ----------------


@pytest.mark.parametrize(
    "content",
    [
        "day,record_status\n2026-01-02,正常\n",  # 表头损坏（无 date 列）
        "date,record_status\n,正常\n",  # 日期为空
        "date,record_status\n2026/01/02,正常\n",  # 日期格式错误
        "date,record_status\nnot-a-date,正常\n",
    ],
)
def test_n01_unconfirmable_shadow_log_rejected(anchor_env, tmp_path, content):
    env = anchor_env
    target = tmp_path / "t_n01"
    target.mkdir()
    (target / "shadow_log.csv").write_text(content, encoding="utf-8")
    before = {p.name: p.read_bytes() for p in target.iterdir()}
    with pytest.raises(RuntimeError, match="shadow_log.csv"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert {p.name: p.read_bytes() for p in target.iterdir()} == before


def test_n01_corrupt_research_inputs_rejected(anchor_env, tmp_path):
    env = anchor_env
    target = tmp_path / "t_n01_ri"
    target.mkdir()
    (target / "research_inputs.jsonl").write_text('{"date": ""}\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="无法确认"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert not (target / "research_init.json").exists()


# ---------------- N02：生成时间窗口 ----------------


def _et(s: str) -> dt.datetime:
    return dt.datetime.fromisoformat(s).replace(tzinfo=ET)


def test_n02_window_across_weekend():
    cal = Calendar.load()
    F = "2026-12-04"  # 周五，W = 2026-12-07 周一
    assert shadow._check_generation_window(F, _et("2026-12-04T23:41:00"), cal) == "2026-12-07"
    shadow._check_generation_window(F, _et("2026-12-05T12:00:00"), cal)
    shadow._check_generation_window(F, _et("2026-12-07T18:04:00"), cal)
    with pytest.raises(RuntimeError, match="超出生成窗口"):
        shadow._check_generation_window(F, _et("2026-12-07T18:05:00"), cal)
    with pytest.raises(RuntimeError, match="最晚结束时刻"):
        shadow._check_generation_window(F, _et("2026-12-04T23:40:00"), cal)


def test_n02_window_across_holiday():
    cal = Calendar.load()
    F = "2026-11-25"  # 周三；11-26 感恩节休市，W = 2026-11-27
    assert not cal.is_session("2026-11-26")
    assert shadow._check_generation_window(F, _et("2026-11-26T12:00:00"), cal) == "2026-11-27"
    shadow._check_generation_window(F, _et("2026-11-27T18:04:59"), cal)
    with pytest.raises(RuntimeError, match="超出生成窗口"):
        shadow._check_generation_window(F, _et("2026-11-27T18:05:00"), cal)


def test_n02_generate_beyond_upper_bound_rejected_and_verify_only_unrestricted(anchor_env, tmp_path):
    env = anchor_env
    late_now = _et(f"{env['W']}T18:30:00")
    target = tmp_path / "t_n02"
    with pytest.raises(RuntimeError, match="超出生成窗口"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=late_now)
    assert not target.exists()
    # 窗口内生成后，--verify-only 不受时间窗口限制（真实时钟早已超出窗口）
    ok_dir = tmp_path / "t_ok"
    shadow.generate_research_init(env["fwd_dir"], ok_dir, env["F"], config=env["cfg"], now=env["ok_now"])
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(env["cfg"]), encoding="utf-8")
    assert dt.datetime.now(dt.timezone.utc) > late_now
    assert shadow.main([
        "init-warmup", "--fwd-data-dir", str(env["fwd_dir"]), "--shadow-dir", str(ok_dir),
        "--init-date", env["F"], "--config", str(cfg_path), "--verify-only",
    ]) == 0


# ---------------- A1：存证缺失即拒 ----------------


def test_a1_anchor_attest_missing_rejected(anchor_env, tmp_path):
    env = anchor_env
    (env["fwd_dir"] / "attest" / f"{env['F']}.attest.json").unlink()
    target = tmp_path / "t_a1"
    with pytest.raises(RuntimeError, match="缺少存证文件"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert not target.exists()


# ---------------- C2：F 必须已有正式 W′ 主行 ----------------


def test_c2_anchor_without_formal_main_row_rejected(anchor_env, tmp_path):
    env = anchor_env
    main = env["fwd_dir"] / wp_const.SUBDIR / wp_const.MAIN_FILE
    main.rename(tmp_path / "moved_main.jsonl")
    target = tmp_path / "t_c2"
    with pytest.raises(RuntimeError, match="尚无正式 W′ 主行"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert not target.exists()


# ---------------- 部署卡场景 ⑤C 离线专项 ----------------


def test_s5c_real_run_web_sh_live_research_write_failure_isolated(tmp_path):
    """场景 ⑤C：真实 run_web.sh 包装；同日已有有效正式主行、已通过模拟准入的 live 副本；注入研究写入失败。

    断言：
    - 目标研究写入确实执行且确实失败（研究错误可追溯）；
    - 必然触发的市场事件 g2_on（前一日 G2=0、当日 G2=1）在研究失败后仍恰好一条留在 pending_events.jsonl；
    - 模拟 mw_begin 用 flock 真正取得模拟全局锁；--locked、构建、--verify-web 期间锁确实被持有；
      --notify 桩确认 fd 9 已关闭，且能用独立文件描述符非阻塞取得同一把锁；
    - 执行顺序：研究写入失败 → 构建 → --verify-web → 释放锁 → --notify；
    - 正式 W′ 主链逐字节不变；最终退出码为 build_rc；不出现虚假的研究成功记录。

    覆盖边界：run_web.sh 原样（用配置指定基础解释器）、`early.late --locked` 为真实入口（子进程内仅替换研究输入提取
    与研究写入）；`wprime daily`、`web_build/build.py`、`early.late --verify-web`、`early.late --notify` 均为桩。
    """
    prev_day, day = "2026-12-07", "2026-12-08"
    fwd_dir, sdir, _lock, _env, cfg = _base_live_fixture(tmp_path)
    append_payload(fwd_dir, prev_day, spx_close=5050.0, oas_avail=3.3)
    append_payload(fwd_dir, day, spx_close=5100.0, oas_avail=3.4)
    # 前一前瞻日正式主行 G2=0，当日正式主行 G2=1 -> 必然触发 g2_on
    append_wprime_main_row(fwd_dir / "wprime", prev_day, W_prime=0, G2=0)
    append_wprime_main_row(fwd_dir / "wprime", day, W_prime=0, G2=1)
    main_path = fwd_dir / "wprime" / "wprime_forward.jsonl"
    main_before = main_path.read_bytes()
    cfg = dict(cfg, shadow_dir=str(sdir))
    cfg_path = tmp_path / "early_local.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    trace = tmp_path / "trace.log"
    locked_out = tmp_path / "locked_result.json"
    lock_file = make_lock_file(tmp_path / "run.lock")
    repo_root = Path(__file__).resolve().parents[2]
    py = sys.executable

    # 独立锁探测：用新文件描述符非阻塞尝试取锁；能取得输出 free，否则输出 held
    probe_py = tmp_path / "probe_lock.py"
    probe_py.write_text(
        "import fcntl, os, sys\n"
        "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
        "try:\n"
        "    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "    fcntl.flock(fd, fcntl.LOCK_UN)\n"
        "    print('free')\n"
        "except BlockingIOError:\n"
        "    print('held')\n"
        "finally:\n"
        "    os.close(fd)\n",
        encoding="utf-8",
    )
    # mw_begin 用：对继承的 fd 9 真正加 flock（锁属于打开的文件描述，父 shell 持有 fd 9 期间一直有效）
    take_lock_py = tmp_path / "take_lock.py"
    take_lock_py.write_text(
        "import fcntl, sys\n"
        "fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)\n",
        encoding="utf-8",
    )

    inject = (
        "import json, subprocess, sys\n"
        "from fwd import config as fc\n"
        f"fc.LOCAL_FILE = {str(local_json)!r}\n"
        "from early import late, shadow\n"
        f"TRACE = {str(trace)!r}\n"
        f"held = subprocess.run([{py!r}, {str(probe_py)!r}, {str(lock_file)!r}], capture_output=True, text=True).stdout.strip()\n"
        "open(TRACE, 'a').write(f'locked_probe {held}\\n')\n"
        "def _fetch(fwd_dir, day, payload, env=None, cal=None):\n"
        "    return float(payload['spx_close']), float(payload['oas_avail'])\n"
        "shadow.extract_research_day_inputs = _fetch\n"
        "def _boom(shadow_dir, date, *a, **k):\n"
        "    open(TRACE, 'a').write(f'research_write_failed {date}\\n')\n"
        "    raise OSError(28, 'injected_research_write_failure')\n"
        "shadow.seal_research_input_day = _boom\n"
        "import io, contextlib\n"
        "buf = io.StringIO()\n"
        "with contextlib.redirect_stdout(buf):\n"
        f"    rc = late.main(['--locked', '--config', {str(cfg_path)!r}, '--fwd-data-dir', {str(fwd_dir)!r}, '--wprime-rc', '0', '--date', {day!r}])\n"
        f"open({str(locked_out)!r}, 'w').write(buf.getvalue())\n"
        "sys.exit(rc)\n"
    )
    inject_py = tmp_path / "inject_locked.py"
    inject_py.write_text(inject, encoding="utf-8")

    # --notify 桩：fd 9 必须已关闭；独立文件描述符能非阻塞取得同一把锁
    notify_py = tmp_path / "notify_stub.py"
    notify_py.write_text(
        "import os, subprocess, sys\n"
        f"TRACE = {str(trace)!r}\n"
        "try:\n"
        "    os.fstat(9)\n"
        "    fd9 = 'open'\n"
        "except OSError:\n"
        "    fd9 = 'closed'\n"
        f"probe = subprocess.run([{py!r}, {str(probe_py)!r}, {str(lock_file)!r}], capture_output=True, text=True).stdout.strip()\n"
        "open(TRACE, 'a').write(f'lock_released fd9={fd9} probe={probe}\\n')\n"
        "open(TRACE, 'a').write('notify\\n')\n",
        encoding="utf-8",
    )

    wrapper = tmp_path / "mock_venv.sh"
    wrapper.write_text(
        f"""#!/usr/bin/env bash
case "$*" in
  *"-m wprime daily"*) echo "wprime" >> "{trace}"; exit 0 ;;
  *"-m early.late --locked"*) exec "{py}" "{inject_py}" ;;
  *"-m early.late --verify-web"*) echo "verify probe=$("{py}" "{probe_py}" "{lock_file}")" >> "{trace}"; exit 0 ;;
  *"-m early.late --notify"*) exec "{py}" "{notify_py}" ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    wrapper.chmod(wrapper.stat().st_mode | stat.S_IEXEC)
    build = tmp_path / "mock_build.sh"
    # 构建桩：用独立文件描述符探测模拟全局锁，构建期间必须仍被持有（N05）
    build.write_text(
        f'#!/usr/bin/env bash\necho "build probe=$("{py}" "{probe_py}" "{lock_file}")" >> "{trace}"\nexit 3\n',
        encoding="utf-8",
    )
    build.chmod(build.stat().st_mode | stat.S_IEXEC)

    sim = tmp_path / "sim_linux"
    sim.mkdir()
    (sim / "_common.sh").write_text(
        f'APP="{repo_root}"\nVENV_PY="{wrapper}"\nLOCK="{lock_file}"\nmw_stamp() {{ :; }}\n'
        f'mw_begin() {{ exec 9<"$LOCK"; "{py}" "{take_lock_py}" || exit 75; echo "lock_taken" >> "{trace}"; }}\n',
        encoding="utf-8",
    )
    orig = (repo_root / "scripts" / "linux" / "run_web.sh").read_text(encoding="utf-8")
    base_cfg = tmp_path / "base_python"
    base_cfg.write_text(f"{build}\n", encoding="utf-8")
    (sim / "run_web.sh").write_text(orig, encoding="utf-8")
    date_stub = tmp_path / "date"
    date_stub.write_text("#!/usr/bin/env bash\nprintf '2026-12-08\\n'\n", encoding="utf-8")
    date_stub.chmod(date_stub.stat().st_mode | stat.S_IEXEC)
    proc = subprocess.run(
        ["bash", str(sim / "run_web.sh")],
        env={**os.environ, "BASE_PY_CFG": str(base_cfg), "EARLY_CFG": str(cfg_path), "PYTHONPATH": str(repo_root), "PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=False,
    )
    # 最终退出码为 build_rc
    assert proc.returncode == 3, proc.stdout + proc.stderr
    assert "early.late --locked exit 0" in proc.stdout
    steps = trace.read_text(encoding="utf-8").splitlines()

    # ② 模拟全局锁：mw_begin 真正取得；--locked、构建、--verify-web 期间均被持有（N05：识别提前释放锁）；
    #    --notify 时 fd 9 已关闭且独立 fd 可取得
    assert steps[0] == "lock_taken"
    assert "locked_probe held" in steps
    assert "build probe=held" in steps, steps
    assert "verify probe=held" in steps, steps
    assert "lock_released fd9=closed probe=free" in steps

    # ③ 执行顺序：研究写入失败 → 构建 → --verify-web → 释放锁 → --notify
    order = [
        f"research_write_failed {day}",
        "build probe=held",
        "verify probe=held",
        "lock_released fd9=closed probe=free",
        "notify",
    ]
    idx = [steps.index(x) for x in order]
    assert idx == sorted(idx) and len(set(idx)) == len(idx), steps
    assert steps.index("locked_probe held") < steps.index(f"research_write_failed {day}")

    # 研究写入确实失败且可追溯
    locked_res = json.loads(locked_out.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert locked_res["effective_mode"] == "live", locked_res
    assert any("injected_research_write_failure" in e for e in locked_res["research_errors"]), locked_res

    # ① 必然触发的市场事件在研究失败后仍恰好一条留在待发队列（--notify 为桩，不会确认）
    pend = [
        json.loads(x)
        for x in (sdir / "pending_events.jsonl").read_text(encoding="utf-8").splitlines()
        if x.strip()
    ]
    g2_events = [e for e in pend if e.get("event_type") == "g2_on"]
    assert len(g2_events) == 1, pend
    assert g2_events[0]["date"] == day
    assert g2_events[0]["category"] == "market"

    # 正式 W′ 不受影响
    assert main_path.read_bytes() == main_before
    # 不出现虚假的研究成功记录
    ri = shadow.load_research_inputs(sdir)
    assert ri.get(day, {}).get("status") != "ok"
    if (sdir / "shadow_log.csv").exists():
        rows = [r for r in csv.DictReader((sdir / "shadow_log.csv").open(encoding="utf-8")) if r["date"] == day]
        assert all(r["record_status"] != "正常" for r in rows)
