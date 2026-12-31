"""P1/P3 全链路测试：入口自检、预建锁区分与异常释放、故障隔离、W′ NA 事件、中断补发、晚间真实补算与原始 run_web.sh 集成。"""
from __future__ import annotations

import csv
import datetime as dt
import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess

import pytest

from early import hy_prompt, late as early_late, notify, run as early_run, shadow, state
from early.tests._helpers import (
    append_payload,
    append_wprime_main_row,
    make_env,
    make_lock_file,
    make_valid_compare_line,
    write_b0_inputs_files,
    write_valid_research_init,
    write_topic_file,
)


def _setup_live_admitted(shadow_dir: Path) -> None:
    st_dir = shadow_dir / "shadow_test"
    st_dir.mkdir(parents=True, exist_ok=True)
    # 5 个合法 NYSE 交易日（2026-11-30 周一至 2026-12-04 周五）
    lines = [
        make_valid_compare_line("2026-11-30"),
        make_valid_compare_line("2026-12-01"),
        make_valid_compare_line("2026-12-02"),
        make_valid_compare_line("2026-12-03"),
        make_valid_compare_line("2026-12-04"),
    ]
    (st_dir / "compare.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")


def _base_live_fixture(tmp_path: Path, day: str = "2026-12-07"):
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    _setup_live_admitted(sdir)
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07")
    write_valid_research_init(sdir, warmup_end_date="2026-12-04")
    # 放一条前置日 2026-12-07 的历史，便于在 day=2026-12-08 触发状态变化
    cfg = {
        "EARLY_MODE": "live",
        "NOTIFY_ENABLED": True,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "TREND_DISPLAY_ENABLED": False,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "topic-live-test"),
        "site_url": "https://example.invalid",
        "project_b0_inputs": b0_cfg,
    }
    return fwd_dir, sdir, lock_file, env, cfg


def test_entry_self_checks_skip_cleanly(tmp_path):
    """前三种正常跳过，摘要清单哈希不符只告警，不计算。"""
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    cfg = {"EARLY_MODE": "shadow"}

    # 1. 休市日（周六 2026-12-12）
    r1 = early_run.run_early(cfg, fwd_data_dir=fwd_dir, target_date="2026-12-12", lock_path=lock_file, shadow_dir=sdir, env=env)
    assert r1["exit_code"] == 0 and r1["status"] == "self_check_skip" and r1["reason"] == "non_trading_day"

    # 2. 载荷日期不符
    append_payload(fwd_dir, "2026-12-07")
    r2 = early_run.run_early(cfg, fwd_data_dir=fwd_dir, target_date="2026-12-08", lock_path=lock_file, shadow_dir=sdir, env=env)
    assert r2["exit_code"] == 0 and r2["reason"].startswith("payload_date_mismatch")

    # 3. 快照未冻结
    fwd_dir2 = tmp_path / "forward2"
    append_payload(fwd_dir2, "2026-12-07", frozen_at=None)
    r3 = early_run.run_early(cfg, fwd_data_dir=fwd_dir2, target_date="2026-12-07", lock_path=lock_file, shadow_dir=sdir, env=make_env(fwd_dir2))
    assert r3["exit_code"] == 0 and r3["reason"] == "snapshot_not_frozen"

    assert not sdir.exists()

    # 4. 摘要清单哈希不符
    (fwd_dir / "attest" / "2026-12-07.attest.json").write_text('{"snapshot_manifest_hash": "bad"}', encoding="utf-8")
    r4 = early_run.run_early(cfg, fwd_data_dir=fwd_dir, target_date="2026-12-07", lock_path=lock_file, shadow_dir=sdir, env=env)
    assert r4["exit_code"] == 1 and r4["reason"] == "attest_manifest_mismatch"
    assert {p.name for p in sdir.rglob("*") if p.is_file() and p.name != ".notify.lock"} == {"pending_events.jsonl"}
    event, = notify.read_pending_events(sdir / "shadow_test/pending_events.jsonl")
    assert event["event_type"] == "ops_self_check_failed"


def test_lock_missing_vs_busy_and_exception_releases_lock(tmp_path, monkeypatch):
    """R12 & R7：区分预建锁不存在（lock_missing, exit 75）与锁忙（lock_busy, exit 0）；持锁区异常仍释放锁。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    append_payload(fwd_dir, "2026-12-07")

    # 1. 预建锁不存在 -> 不自建、返回 lock_missing（exit 75）
    missing_lock = tmp_path / "nonexistent" / "run.lock"
    r_miss = early_run.run_early(
        cfg, fwd_data_dir=fwd_dir, target_date="2026-12-07", lock_path=missing_lock, shadow_dir=sdir, env=env
    )
    assert r_miss["status"] == "lock_missing"
    assert r_miss["exit_code"] == 75
    assert not missing_lock.exists()

    # 2. 锁被占用 -> 返回 lock_busy（exit 0）
    fd = os.open(str(lock_file), os.O_RDONLY)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        r_busy = early_run.run_early(
            cfg, fwd_data_dir=fwd_dir, target_date="2026-12-07", lock_path=lock_file, shadow_dir=sdir, env=env
        )
        assert r_busy["status"] == "lock_busy" and r_busy["exit_code"] == 0
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)

    # 3. 持锁区入口（resolve_effective_mode）抛未预期异常 -> try/finally 仍必须释放锁！
    def boom(*_a, **_kw):
        raise RuntimeError("injected_mode_crash")

    monkeypatch.setattr(state, "resolve_effective_mode", boom)
    with pytest.raises(RuntimeError, match="injected_mode_crash"):
        early_run.run_early(
            cfg, fwd_data_dir=fwd_dir, target_date="2026-12-07", lock_path=lock_file, shadow_dir=sdir, env=env
        )

    # 验证锁已释放（可以立刻再次非阻塞获取）
    probe = early_run.NonBlockingLock(lock_file)
    st, _ = probe.acquire_status()
    assert st == "acquired"
    probe.release()


def test_wprime_unknown_status_empty_return_and_missing_target_row_rejected(tmp_path):
    """R8 & R3：未知状态、空返回、缺目标日主行、链损坏一律判失败并登记运维事件，不得记为成功。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    append_payload(fwd_dir, "2026-12-07")

    for bad_ret in ({}, None, {"status": "unknown_state"}, {"status": "ok", "incidents": ["err"]}):
        res = early_run.run_early(
            cfg,
            fwd_data_dir=fwd_dir,
            target_date="2026-12-07",
            lock_path=lock_file,
            shadow_dir=sdir,
            wprime_runner=lambda _wdir, _iso, _r=bad_ret: _r,
            poster=lambda *_a: (True, 200, "ok"),
            env=env,
        )
        assert res["status"] == "live_wprime_failed"

    # 返回 status="ok" 但未写入目标日主行 -> 仍必须判失败
    res_no_row = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-07",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda _wdir, _iso: {"status": "ok"},
        poster=lambda *_a: (True, 200, "ok"),
        env=env,
    )
    assert res_no_row["status"] == "live_wprime_failed"
    assert any("target_row_missing" in e or "wprime_chain_missing_file" in e for e in res_no_row["stage_errors"])

    # 链状态区分：missing_file / empty_chain / corrupt
    wdir = fwd_dir / "wprime"
    assert state.read_wprime_main_chain(wdir).state == "missing_file"
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "wprime_forward.jsonl").write_bytes(b"")
    assert state.read_wprime_main_chain(wdir).state == "empty_chain"
    (wdir / "wprime_forward.jsonl").write_bytes(b'{"corrupt": true}\n')
    assert state.read_wprime_main_chain(wdir).state == "corrupt"


def test_wprime_na_input_missing_emits_wprime_na_and_recovered_events(tmp_path):
    """第二节：输入缺失实际生成 W′ NA 并发出 wprime_na，次日恢复发出 wprime_recovered。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0, L1=0, L2=0, L3=0, G2=0)

    # 12-08 输入缺失 -> W_prime=None, A_prime=2
    append_payload(fwd_dir, "2026-12-08", spx_close=None, oas_avail=None, L1=None, L2=0, L3=0, L4=None, W=None)
    sent_bodies: list[str] = []

    res_na = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda wd, _iso: (
            append_wprime_main_row(wd, "2026-12-08", W_prime=None, L1=None, L2=0, L3=0, G2=None, A_prime=2, n_prime=None),
            {"status": "ok"},
        )[1],
        research_fetcher=lambda _d, _p: (None, None),
        poster=lambda _u, _t, body, _p, _to: (sent_bodies.append(body), (True, 200, "ok"))[1],
        env=env,
    )
    assert res_na["status"] == "live_ok"
    assert any("W′ 当日不可判（NA）" in b for b in sent_bodies)

    # 12-09 恢复并亮红灯 -> 同日合并发送 wprime_recovered + red_on
    append_payload(fwd_dir, "2026-12-09")
    sent_bodies.clear()
    res_rec = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-09",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda wd, _iso: (
            append_wprime_main_row(wd, "2026-12-09", W_prime=1, L1=1, L2=1, L3=0, G2=0),
            {"status": "ok"},
        )[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        poster=lambda _u, _t, body, _p, _to: (sent_bodies.append(body), (True, 200, "ok"))[1],
        env=env,
    )
    assert res_rec["status"] == "live_ok"
    assert len(sent_bodies) == 1
    assert "W′ 从不可判恢复" in sent_bodies[0] and "新亮红灯（B0）" in sent_bodies[0]


@pytest.mark.parametrize("fail_kind", ["r_calc", "hy_calc", "shadow_write", "missing_init"])
def test_separate_failures_r_hy_shadow_write_do_not_block_formal_events(tmp_path, monkeypatch, fail_kind):
    """第二节：R 计算、HY 计算、影子落盘、缺预热件分别失败时，正式事件照常登记并发送，研究记"研究功能异常"。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)
    append_payload(fwd_dir, "2026-12-08")

    if fail_kind == "r_calc":
        monkeypatch.setattr(state, "compute_trend_r", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("r_boom")))
    elif fail_kind == "hy_calc":
        monkeypatch.setattr(hy_prompt, "compute_hy_day_from_history", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("hy_boom")))
    elif fail_kind == "shadow_write":
        orig_append = shadow.append_shadow_log_once
        calls = {"n": 0}

        def fail_first_write(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise OSError("disk_full_shadow_log")
            return orig_append(*a, **kw)

        monkeypatch.setattr(shadow, "append_shadow_log_once", fail_first_write)
    elif fail_kind == "missing_init":
        (sdir / "research_init.json").unlink()

    sent = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda wd, _iso: (append_wprime_main_row(wd, "2026-12-08", W_prime=1, L1=1, L2=1), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        poster=lambda _u, title, body, _p, _to: (sent.append(title), (True, 200, "ok"))[1],
        env=env,
    )
    assert res["status"] == "live_ok"
    assert res["notify"]["sent"] == 1
    assert len(sent) == 1 and "新亮红灯（B0）" in sent[0]
    assert len(res["research_errors"]) >= 1

    # 非 shadow_write 场景下，shadow_log.csv 必须记录 "研究功能异常"，绝不是 "正常"
    if fail_kind != "shadow_write":
        rows = list(csv.DictReader((sdir / "shadow_log.csv").open(encoding="utf-8")))
        assert rows[-1]["record_status"] == "研究功能异常"
        assert (sdir / "research_incidents.jsonl").exists()


def test_crash_after_queue_before_send_replays_without_duplicate(tmp_path, monkeypatch):
    """第二节：sending 日志写失败时不调用发送器，之后 22:40 --notify 补发一次且不重复。"""
    from early import notify as early_notify

    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)
    append_payload(fwd_dir, "2026-12-08")

    # sending 未能落盘时必须在调用 poster 前停止，避免产生无法判断的投递结果。
    original_append = early_notify.append_notify_log
    failed_sending_write = {"done": False}

    def fail_sending_write(path, rows):
        if not failed_sending_write["done"] and any(row.get("result") == "sending" for row in rows):
            failed_sending_write["done"] = True
            raise OSError("notify_log_read_only")
        return original_append(path, rows)

    monkeypatch.setattr(early_notify, "append_notify_log", fail_sending_write)
    attempted = []

    res1 = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda wd, _iso: (append_wprime_main_row(wd, "2026-12-08", W_prime=1, L1=1, L2=1), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        poster=lambda *_a: (attempted.append("called"), (True, 200, "ok"))[1],
        env=env,
    )
    assert res1["notify"]["sent"] == 0 and res1["notify"]["failed"] == 1
    assert attempted == []
    assert (sdir / "pending_events.jsonl").exists()

    monkeypatch.setattr(early_notify, "append_notify_log", original_append)

    # 22:40 锁外补发成功
    delivered = []
    r_notify1 = early_late.run_late_notify(
        cfg,
        shadow_dir=sdir,
        poster=lambda _u, title, _b, _p, _to: (delivered.append(title), (True, 200, "ok"))[1],
        fwd_data_dir=fwd_dir,
        env=env,
    )
    assert r_notify1["notify"]["sent"] == 1
    assert len(delivered) == 1

    # 再次补发 -> 去重不重发
    r_notify2 = early_late.run_late_notify(
        cfg,
        shadow_dir=sdir,
        poster=lambda _u, title, _b, _p, _to: (delivered.append(title), (True, 200, "ok"))[1],
        fwd_data_dir=fwd_dir,
        env=env,
    )
    assert r_notify2["notify"]["sent"] == 0
    assert len(delivered) == 1


def test_late_backfill_seals_real_research_inputs_not_empty(tmp_path, monkeypatch):
    """R4/第二节：晚间首次补算必须读取目标日已核准载荷并封存真实非空研究输入。"""
    fwd_dir, sdir, _, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07", spx_close=5123.45, oas_avail=3.42)
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)

    calendar_loads = []

    class FakeCalendar:
        def is_session(self, day):
            return dt.date.fromisoformat(day).weekday() < 5

        def sessions(self, start, end):
            first = dt.date.fromisoformat(start)
            last = dt.date.fromisoformat(end)
            return [
                dt.datetime.combine(first + dt.timedelta(days=offset), dt.time())
                for offset in range((last - first).days + 1)
                if (first + dt.timedelta(days=offset)).weekday() < 5
            ]

    monkeypatch.setattr(
        state, "load_recorder_calendar_checked",
        lambda *_a, **_kw: (calendar_loads.append(1) or FakeCalendar(), set(), ["other invalid date"]),
    )

    captured_payloads = []

    def fetcher(day: str, payload: dict):
        captured_payloads.append(payload)
        assert payload is not None and payload.get("date") == day
        return float(payload["spx_close"]), float(payload["oas_avail"])

    res = early_late.run_late_locked(
        cfg,
        fwd_data_dir=fwd_dir,
        wprime_rc=0,
        target_date="2026-12-07",
        shadow_dir=sdir,
        research_fetcher=fetcher,
        env=env,
    )
    assert res["status"] == "ok"
    assert len(captured_payloads) == 1
    ri = shadow.load_research_inputs(sdir)
    assert ri["2026-12-07"]["spx_close"] == 5123.45
    assert ri["2026-12-07"]["hy_oas_aligned"] == 3.42
    assert ri["2026-12-07"]["status"] == "ok"
    rows = list(csv.DictReader((sdir / "shadow_log.csv").open(encoding="utf-8")))
    assert rows[-1]["source"] == "晚间补算"
    assert rows[-1]["spx_close"] == "5123.45"
    assert len(calendar_loads) == 1
    assert res["closure_problems"] == ["other invalid date"]


def test_r4_early_and_late_calendar_error_notes_are_identical(tmp_path, monkeypatch):
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    original_flush = notify.flush_all_queues
    flush_posters = []

    def require_mock_poster(*args, poster=None, **kwargs):
        flush_posters.append(poster)
        if poster is None:
            raise AssertionError("calendar error test must inject a mock poster")
        return original_flush(*args, poster=poster, **kwargs)

    monkeypatch.setattr(notify, "flush_all_queues", require_mock_poster)
    monkeypatch.setattr(
        state, "load_recorder_calendar_checked",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("calendar unavailable")),
    )
    early_result = early_run.run_early(
        cfg, fwd_data_dir=fwd_dir, target_date="2026-12-08", lock_path=lock_file,
        shadow_dir=sdir, poster=lambda *_a: (True, 200, "mocked"), env=env,
    )
    early_events = notify.read_pending_events(sdir / "shadow_test" / "pending_events.jsonl")

    late_shadow = tmp_path / "late_shadow"
    late_result = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date="2026-12-08",
        shadow_dir=late_shadow, env=env,
    )
    late_events = notify.read_pending_events(late_shadow / "shadow_test" / "pending_events.jsonl")
    assert early_result["status"] == late_result["status"] == "calendar_error"
    assert flush_posters and all(poster is not None for poster in flush_posters)
    assert early_events[0]["note"] == late_events[0]["note"]
    assert early_events[0]["date"] == late_events[0]["date"] == "2026-12-08"


def test_real_run_web_sh_integration_with_mocked_commands(tmp_path):
    """第二节：原始 scripts/linux/run_web.sh 集成执行（替换外部命令为模拟程序）：
    - wprime 失败（退出码 9）仍执行 early.late --locked（传入 --wprime-rc 9）；
    - 继续执行 build.py（退出码 3）；
    - exec 9<&- 释放锁后执行 early.late --notify（验证此时锁已释放！）；
    - 最终退出码严格等于 build_rc（3）。
    """
    repo_root = Path(__file__).resolve().parents[2]
    orig_run_web = (repo_root / "scripts" / "linux" / "run_web.sh").read_text(encoding="utf-8")

    # 搭建临时目录，放置模拟的 _common.sh、VENV_PY、PY 与原样 run_web.sh（用配置指定构建桩）
    sim_dir = tmp_path / "sim_linux"
    sim_dir.mkdir()
    trace_file = tmp_path / "trace.log"
    lock_file = make_lock_file(tmp_path / "run.lock")
    probe_dir = tmp_path / "lock_probes"
    probe_dir.mkdir()

    # 独立内核级锁探测脚本：返回 0 表示锁未持有（可立刻拿到），返回 42 表示锁正被其他进程持有
    lock_probe_py = tmp_path / "probe_lock.py"
    lock_probe_py.write_text(
        """import fcntl, os, sys
fd = os.open(sys.argv[1], os.O_RDONLY)
try:
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    fcntl.flock(fd, fcntl.LOCK_UN)
    sys.exit(0)
except BlockingIOError:
    sys.exit(42)
finally:
    os.close(fd)
""",
        encoding="utf-8",
    )

    mock_venv_py = tmp_path / "mock_venv_py.sh"
    mock_venv_py.write_text(
        f"""#!/usr/bin/env bash
echo "VENV_PY $*" >> "{trace_file}"
case "$*" in
  *"-m wprime daily"*)
    "{os.sys.executable}" "{lock_probe_py}" "{lock_file}" ; echo $? > "{probe_dir}/wprime.rc"
    exit 9
    ;;
  *"-m early.late --locked"*)
    "{os.sys.executable}" "{lock_probe_py}" "{lock_file}" ; echo $? > "{probe_dir}/locked.rc"
    exit 0
    ;;
  *"-m early.late --verify-web"*)
    "{os.sys.executable}" "{lock_probe_py}" "{lock_file}" ; echo $? > "{probe_dir}/verify_web.rc"
    exit 0
    ;;
  *"-m early.late --notify"*)
    "{os.sys.executable}" "{lock_probe_py}" "{lock_file}" ; echo $? > "{probe_dir}/notify.rc"
    exit 0
    ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    mock_venv_py.chmod(mock_venv_py.stat().st_mode | stat.S_IEXEC)

    mock_base_py = tmp_path / "mock_base_py.sh"
    mock_base_py.write_text(
        f"""#!/usr/bin/env bash
echo "BASE_PY $*" >> "{trace_file}"
"{os.sys.executable}" "{lock_probe_py}" "{lock_file}" ; echo $? > "{probe_dir}/build.rc"
exit 3
""",
        encoding="utf-8",
    )
    mock_base_py.chmod(mock_base_py.stat().st_mode | stat.S_IEXEC)

    # 模拟 _common.sh：在当前 bash 进程的 fd 9 上真实持有内核 flock（直到 run_web.sh 执行 exec 9<&-）
    (sim_dir / "_common.sh").write_text(
        f"""APP="{tmp_path}"
VENV_PY="{mock_venv_py}"
LOCK="{lock_file}"
mw_stamp() {{ echo "STAMP $*" >> "{trace_file}"; }}
mw_begin() {{
    exec 9<"$LOCK"
    "{os.sys.executable}" -c "import fcntl; fcntl.flock(9, fcntl.LOCK_EX | fcntl.LOCK_NB)"
    mw_stamp lock_acquired
}}
""",
        encoding="utf-8",
    )

    base_cfg = tmp_path / "base_python"
    base_cfg.write_text(f"{mock_base_py}\n", encoding="utf-8")
    sim_script = sim_dir / "run_web.sh"
    sim_script.write_text(orig_run_web, encoding="utf-8")
    sim_script.chmod(sim_script.stat().st_mode | stat.S_IEXEC)

    proc = subprocess.run(
        ["bash", str(sim_script), "--no-push"],
        env={**os.environ, "BASE_PY_CFG": str(base_cfg), "EARLY_CFG": str(tmp_path / "early_local.json")},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 3
    # 内核级 flock 探测断言（不依赖字符串匹配）：
    # wprime、--locked、build.py、--verify-web 期间锁均被持有（probe 返回 42），--notify 期间锁已释放（probe 返回 0）
    assert (probe_dir / "wprime.rc").read_text(encoding="utf-8").strip() == "42"
    assert (probe_dir / "locked.rc").read_text(encoding="utf-8").strip() == "42"
    assert (probe_dir / "build.rc").read_text(encoding="utf-8").strip() == "42"
    assert (probe_dir / "verify_web.rc").read_text(encoding="utf-8").strip() == "42"
    assert (probe_dir / "notify.rc").read_text(encoding="utf-8").strip() == "0"


def test_b04_research_incident_logging_failure_does_not_block_formal_notify(tmp_path, monkeypatch):
    """B04：研究失败且研究异常登记自身（seal_missing / append_research_incident / shadow_log）全部失败时，仍不阻断正式通知。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)
    append_payload(fwd_dir, "2026-12-08")

    # 注入四重失败：研究计算、封存缺失记录、事故日志追加、影子日志写入全部抛异常
    monkeypatch.setattr(shadow, "load_research_init", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("init_fail")))
    monkeypatch.setattr(shadow, "seal_research_missing_day", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("seal_ro")))
    monkeypatch.setattr(shadow, "append_research_incident", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("incident_ro")))
    monkeypatch.setattr(shadow, "append_shadow_log_once", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("log_ro")))

    sent = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda wd, _iso: (append_wprime_main_row(wd, "2026-12-08", W_prime=1, L1=1, L2=1), {"status": "ok"})[1],
        poster=lambda _u, title, _b, _p, _to: (sent.append(title), (True, 200, "ok"))[1],
        env=env,
    )
    assert res["status"] == "live_ok"
    assert res["notify"]["sent"] == 1
    assert len(sent) == 1 and "新亮红灯（B0）" in sent[0]
    assert any("incident_log_failed" in e for e in res["research_errors"])


def test_n02_calendar_load_error_reports_without_silent_fallback(tmp_path, monkeypatch):
    """N02：生产交易日历读取异常时报错并登记运维事件，禁止静默退回到不完整日期轴。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)
    append_payload(fwd_dir, "2026-12-08")

    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("cal_corrupt")))

    res_early = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        poster=lambda *_a: (True, 200, "ok"),
        env=env,
    )
    assert res_early["status"] == "calendar_error"
    assert res_early["exit_code"] == 1
    assert any("主交易日历加载失败" in e for e in res_early["stage_errors"])

    append_wprime_main_row(wdir, "2026-12-08", W_prime=0)
    res_late = early_late.run_late_locked(
        cfg,
        fwd_data_dir=fwd_dir,
        wprime_rc=0,
        target_date="2026-12-08",
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        env=env,
    )
    assert res_late["status"] == "calendar_error"
    assert res_late["exit_code"] == 1


def test_n02_production_entry_calendar_error_without_injected_checker_alerts_and_nonzero(tmp_path, monkeypatch):
    """N02：不注入 is_trading_day_fn 的生产入口路径，日历读取异常必须报错（exit_code!=0）并登记发送运维告警，不得返回 self_check_skip。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)
    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("cal_io_fail")))

    sent_ops = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        # 故意不传 is_trading_day_fn，走生产入口自检日历读取路径
        poster=lambda _u, title, _b, _p, _to: (sent_ops.append(title), (True, 200, "ok"))[1],
        env=env,
    )
    assert res["status"] == "calendar_error"
    assert res["exit_code"] == 1
    assert res["notify"]["sent"] == 1
    assert any("当日计算失败" in t for t in sent_ops)


def test_n02_calendar_is_session_query_exception_alerts_and_nonzero(tmp_path, monkeypatch):
    """N02：日历加载成功但 cal.is_session(target_date) 查询阶段抛异常，同样归 calendar_error 并登记发送运维告警。"""
    fwd_dir, sdir, lock_file, env, cfg = _base_live_fixture(tmp_path)

    class _BrokenQueryCal:
        def is_session(self, _d: str) -> bool:
            raise RuntimeError("is_session_query_boom")

    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (_BrokenQueryCal(), set(), []))

    sent_ops = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        poster=lambda _u, title, _b, _p, _to: (sent_ops.append(title), (True, 200, "ok"))[1],
        env=env,
    )
    assert res["status"] == "calendar_error"
    assert res["exit_code"] == 1
    assert res["notify"]["sent"] == 1
    assert any("当日计算失败" in t for t in sent_ops)



