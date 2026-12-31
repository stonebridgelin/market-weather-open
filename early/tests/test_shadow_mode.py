"""影子期隔离、5 日独立比对准入、第三方 B0 核对、严格字段/类型/编码/交易日校验与首件不可覆盖测试。"""
from __future__ import annotations

from hashlib import sha256
import json
import os
from pathlib import Path
import stat
import subprocess
import sys

import pytest

from early import late as early_late
from early import run as early_run
from early import state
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


def _fake_ident(pid: int = 4242, start_time: str = "123456", boot_id: str = "boot-uuid-1"):
    return lambda: ({"pid": pid, "start_time": start_time, "boot_id": boot_id}, None)


def _dir_hashes(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not root.exists():
        return out
    for p in sorted(root.rglob("*")):
        if p.is_file():
            out[str(p.relative_to(root))] = sha256(p.read_bytes()).hexdigest()
    return out


def test_shadow_mode_isolates_formal_wprime_and_blocks_market_notify(tmp_path):
    """影子期完整 5 个合法 NYSE 交易日比对（周一至周五 2026-12-07..11）：
    - 正式目录前后哈希不变；
    - 影子期只发运维告警不发市场通知；
    - 同日重复运行不覆盖首件、不重复计数；
    - 5 日全部通过且含批次摘要后，run/late 同步准入 live。
    """
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)

    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    pub_v4_path = tmp_path / "b0_cfg" / "wprime_display.json"
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch="2026-12-07",
        published_v4={"schema": "mw-wprime-display/4", "rows": []},
    )
    write_valid_research_init(sdir / "shadow_test", warmup_end_date="2026-12-04")

    # 预先在正式 wprime 放一条上线前锚定文件和一条主行，验证影子运行不改任何正式字节
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "attest_anchor.json").write_text('{"anchor": "keep"}\n', encoding="utf-8")

    # 5 个真实 NYSE 交易日（2026-12-07 周一至 2026-12-11 周五）
    trading_days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]
    sent_messages: list[tuple[str, str]] = []

    def fake_post(url, title, body, priority, timeout):
        sent_messages.append((title, body))
        return True, 200, "ok"

    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": True,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "TREND_DISPLAY_ENABLED": False,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "topic-shadow-test"),
        "site_url": "https://example.invalid",
        "project_b0_inputs": b0_cfg,
    }

    for idx, day in enumerate(trading_days):
        append_payload(fwd_dir, day)
        before_hashes = _dir_hashes(wdir)

        wp_val = 1 if idx == 0 else 0

        def shadow_runner(tmp_wdir: Path, isolated: bool, _d=day, _w=wp_val):
            assert isolated is True
            assert tmp_wdir != wdir
            append_wprime_main_row(tmp_wdir, _d, W_prime=_w, L1=_w, L2=_w, L3=0, G2=0)
            return {"status": "ok"}

        res = early_run.run_early(
            cfg,
            fwd_data_dir=fwd_dir,
            target_date=day,
            lock_path=lock_file,
            shadow_dir=sdir,
            wprime_runner=shadow_runner,
            research_fetcher=lambda _d, _p: (5000.0, 3.5),
            poster=fake_post,
            env=env,
        )
        assert res["status"] == "shadow_ok"
        assert res["effective_mode"] == "shadow"
        # 正式目录前后哈希完全一致（零改动）
        assert _dir_hashes(wdir) == before_hashes
        # 影子期不发任何市场通知
        assert sent_messages == []

        # 22:40 正式运行产生相同结果（此时 build.py 尚未更新 /4 -> 暂不计数，不记比对不一致，B06）
        append_wprime_main_row(wdir, day, W_prime=wp_val, L1=wp_val, L2=wp_val, L3=0, G2=0)
        run_id = _fake_ident(pid=5000 + idx)
        late_res = early_late.run_late_locked(
            cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
        )
        assert late_res["compare"]["matched"] is True
        assert late_res["compare"]["counted"] is False
        assert late_res["compare"]["reason"] == "pending_published_v4_verify"
        assert not (sdir / "shadow_test" / "compare_failed.json").exists()

        # 模拟 build.py 生成覆盖当日的 /4 网页文件，再执行 --verify-web 完成三项核验并计入验收
        b0_inputs_now = state.load_project_b0_inputs(cfg, fwd_dir)
        b0_now = state.project_b0_from_main_rows(state.read_wprime_main_chain(wdir).rows, b0_inputs_now)
        pub_v4_path.write_text(
            json.dumps({
                "schema": "mw-wprime-display/4",
                "rows": [
                    {
                        "date": r["date"],
                        "w_prime": r["w_prime"],
                        "g2": r["g2"],
                        "red_display": r["b0_red"],
                        "red_off_streak": r["b0_off_streak"],
                    }
                    for r in b0_now
                ],
            }),
            encoding="utf-8",
        )
        ver_res = early_late.run_late_verify_web(
            cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
        )
        assert ver_res["compare"]["matched"] is True
        assert ver_res["compare"]["counted"] is True
        assert ver_res["compare"]["third_party_b0_matched"] is True
        assert ver_res["compare"]["published_v4_checked"] is True

        # 同日重复执行 --locked + --verify-web 不重复计数
        run_id_dup = _fake_ident(pid=6000 + idx)
        early_late.run_late_locked(
            cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id_dup
        )
        dup_res = early_late.run_late_verify_web(
            cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id_dup
        )
        assert dup_res["compare"]["matched"] is True
        assert dup_res["compare"]["counted"] is False
        assert dup_res["compare"]["reason"] == "duplicate_date"

    # 满 5 个合法交易日后配置切换为 live -> 准入通过
    live_cfg = dict(cfg, EARLY_MODE="live")
    dec = state.resolve_effective_mode(live_cfg, sdir / "shadow_test", fwd_data_dir=fwd_dir, env=env)
    assert dec.effective_mode == "live"
    assert dec.valid_days == 5


def test_shadow_formal_exists_skipped_and_mismatch_blocks_live(tmp_path):
    """正式主行已存在跳过独立验收；字段不一致写入 compare_failed.json 阻断 live 并告警。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    pub_v4_path = tmp_path / "b0_cfg" / "wprime_display.json"
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch="2026-12-07",
        published_v4={"schema": "mw-wprime-display/4", "rows": []},
    )
    write_valid_research_init(sdir / "shadow_test", warmup_end_date="2026-12-04")

    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic_ops", "topic-ops"),
        "project_b0_inputs": b0_cfg,
    }

    # 场景 A：正式主行已存在 -> 不计入独立验收
    day1 = "2026-12-07"
    append_payload(fwd_dir, day1)
    append_wprime_main_row(wdir, day1, W_prime=0)
    r_skip = early_run.run_early(
        cfg, fwd_data_dir=fwd_dir, target_date=day1, lock_path=lock_file, shadow_dir=sdir, env=env
    )
    assert r_skip["status"] == "shadow_skipped_formal_exists"
    cmp_skip = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day1, shadow_dir=sdir, env=env
    )
    assert cmp_skip["compare"]["counted"] is False
    assert cmp_skip["compare"]["reason"] == "formal_row_exists"

    # 场景 B：早晚字段不一致 -> 写失败标记、停累计、发运维告警、拒绝 live
    day2 = "2026-12-08"
    append_payload(fwd_dir, day2)

    def early_diff(tmp_wdir: Path, isolated: bool):
        append_wprime_main_row(tmp_wdir, day2, W_prime=1, L1=1, L2=1)
        return {"status": "ok"}

    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day2,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=early_diff,
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    append_wprime_main_row(wdir, day2, W_prime=0, L1=0, L2=0)
    cmp_mis = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day2, shadow_dir=sdir, env=env
    )
    assert cmp_mis["compare"]["matched"] is False
    assert cmp_mis["compare"]["counted"] is False
    assert (sdir / "shadow_test" / "compare_failed.json").exists()

    # 即使强行改为 live 也必须同步降级 shadow
    live_cfg = dict(cfg, EARLY_MODE="live")
    dec = state.resolve_effective_mode(live_cfg, sdir / "shadow_test", fwd_data_dir=fwd_dir, env=env)
    assert dec.effective_mode == "shadow"
    assert dec.reason == "compare_failed_flag"


def test_shadow_compare_strict_validation_missing_fields_types_bad_utf8_saturday_and_immutable_first_artifact(tmp_path):
    """R7：验收记录字段缺失、类型错误、非法编码、非交易日日期（周六不得计入）、首件不可覆盖、/4 不一致阻断。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07")
    write_valid_research_init(st_dir, warmup_end_date="2026-12-04")

    # 1. 字段校验：缺字段被拒，合法 NA 被接受，布尔/负数/字符串类型被拒
    incomplete = {"W_prime": 0, "L1": 0, "L2": 0, "L3": 0, "G2": 0, "b0_red": 0}  # 缺 b0_off_streak
    assert state.validate_compare_fields(incomplete)
    valid_na = {"W_prime": None, "L1": None, "L2": 0, "L3": 0, "G2": None, "b0_red": None, "b0_off_streak": 0}
    assert state.validate_compare_fields(valid_na) == []
    bad_types = {"W_prime": True, "L1": "0", "L2": 2, "L3": 0, "G2": 0, "b0_red": 0, "b0_off_streak": -1}
    assert len(state.validate_compare_fields(bad_types)) >= 4

    # 2. 周六（2026-12-12）绝不可计入验收（即使满 5 行也不得通过 live 准入）
    live_cfg = {"EARLY_MODE": "live"}
    sat_dir = tmp_path / "sat_test"
    sat_dir.mkdir()
    lines = [
        make_valid_compare_line("2026-12-08"),
        make_valid_compare_line("2026-12-09"),
        make_valid_compare_line("2026-12-10"),
        make_valid_compare_line("2026-12-11"),
        make_valid_compare_line("2026-12-12"),  # 周六！
    ]
    (sat_dir / "compare.jsonl").write_text("\n".join(json.dumps(x) for x in lines) + "\n", encoding="utf-8")
    dec_sat = state.resolve_effective_mode(live_cfg, sat_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec_sat.effective_mode == "shadow"
    assert dec_sat.reason == "compare_non_trading_day"

    # 3. 非法 UTF-8 字节 -> 拒绝 live，绝不抛未捕获异常
    bad_utf8_dir = tmp_path / "bad_utf8"
    bad_utf8_dir.mkdir()
    (bad_utf8_dir / "compare.jsonl").write_bytes(b"\xff\xfe\xfd\n")
    dec_utf8 = state.resolve_effective_mode(live_cfg, bad_utf8_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec_utf8.effective_mode == "shadow"
    assert dec_utf8.reason == "compare_file_unreadable"

    # 4. counted/matched 类型错误 -> 拒绝 live
    bad_type_dir = tmp_path / "bad_type"
    bad_type_dir.mkdir()
    bad_rec = make_valid_compare_line("2026-12-07")
    bad_rec["counted"] = "yes"
    (bad_type_dir / "compare.jsonl").write_text(json.dumps(bad_rec) + "\n", encoding="utf-8")
    dec_type = state.resolve_effective_mode(live_cfg, bad_type_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec_type.effective_mode == "shadow"
    assert dec_type.reason == "compare_type_error"

    # 5. 同日重跑不覆盖早间比对件首件（重跑另记 .reruns.jsonl）
    day = "2026-12-07"
    append_payload(fwd_dir, day)
    cfg = {
        "EARLY_MODE": "shadow",
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "project_b0_inputs": b0_cfg,
    }
    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda tw, _iso: (append_wprime_main_row(tw, day, W_prime=1, L1=1, L2=1), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    primary = st_dir / "shadow_runs" / f"{day}.json"
    first_bytes = primary.read_bytes()

    # 第二次同日运行产生不同结果，但首件不得被覆盖
    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda tw, _iso: (append_wprime_main_row(tw, day, W_prime=0, L1=0, L2=0), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    assert primary.read_bytes() == first_bytes
    assert (st_dir / "shadow_runs" / f"{day}.reruns.jsonl").exists()


def test_b02_missing_evidence_and_non_bool_and_digest_mismatch_rejected(tmp_path):
    """B02/N04：禁止用摘要代填缺失字段；验收证据缺字段、非真布尔、摘要不一致一律拒绝 live。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    env = make_env(fwd_dir)
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07")
    day = "2026-12-07"
    append_payload(fwd_dir, day)
    append_wprime_main_row(wdir, day, W_prime=0)

    # 1. 早间比对件缺少 input_digest -> _compare_shadow_day 禁止用 formal_input_digest 代填，counted=False
    run_dir = st_dir / "shadow_runs"
    run_dir.mkdir(parents=True, exist_ok=True)
    fields = {"W_prime": 0, "L1": 0, "L2": 0, "L3": 0, "G2": 0, "b0_red": 0, "b0_off_streak": 0}
    (run_dir / f"{day}.json").write_text(
        json.dumps({
            "date": day,
            "independent": True,
            "fields": fields,
            "code_version": state.early_code_version(),
            # 故意缺少 input_digest！
            "result_digest": state.canon_sha256(fields),
        }),
        encoding="utf-8",
    )
    cfg = {"EARLY_MODE": "shadow", "OPS_ALERT_ENABLED": True, "project_b0_inputs": b0_cfg}
    res = early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env)
    assert res["compare"]["counted"] is False
    assert res["compare"]["reason"] == "early_evidence_incomplete"

    # 2. compare.jsonl 中人造各类缺失/类型错误/摘要不一致 -> resolve_effective_mode 一律拒绝 live
    live_cfg = {"EARLY_MODE": "live"}
    base_days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"]

    mutations = [
        ("missing_fields", lambda r: r.pop("fields")),
        ("non_bool_counted_int", lambda r: r.__setitem__("counted", 1)),
        ("non_bool_matched_int", lambda r: r.__setitem__("matched", 1)),
        ("non_bool_third_party", lambda r: r.__setitem__("third_party_b0_matched", "true")),
        ("input_digest_mismatch", lambda r: r.__setitem__("early_input_digest", "f" * 64)),
        ("code_version_mismatch", lambda r: r.__setitem__("early_code_version", "e" * 64)),
        ("result_digest_tampered", lambda r: r["fields"].__setitem__("W_prime", 1)),
    ]
    for name, mutate in mutations:
        d_dir = tmp_path / f"case_{name}"
        d_dir.mkdir()
        recs = [make_valid_compare_line(d) for d in base_days]
        mutate(recs[-1])
        (d_dir / "compare.jsonl").write_text("\n".join(json.dumps(x) for x in recs) + "\n", encoding="utf-8")
        dec = state.resolve_effective_mode(live_cfg, d_dir, fwd_data_dir=fwd_dir, env=env)
        assert dec.effective_mode == "shadow", f"{name} 应被拒绝 live，实际 {dec}"

    # 3. B02：五天来自五个不同代码版本 -> 旧版本不计入当前版本验收，拒绝 live
    diff_ver_dir = tmp_path / "case_5_diff_versions"
    diff_ver_dir.mkdir()
    diff_recs = []
    for i, d in enumerate(base_days):
        r = make_valid_compare_line(d)
        v = f"{i+1:064x}"
        r["code_version"] = v
        r["early_code_version"] = v
        r["formal_code_version"] = v
        diff_recs.append(r)
    (diff_ver_dir / "compare.jsonl").write_text("\n".join(json.dumps(x) for x in diff_recs) + "\n", encoding="utf-8")
    dec_ver = state.resolve_effective_mode(live_cfg, diff_ver_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec_ver.effective_mode == "shadow"
    assert dec_ver.valid_days == 0

    # 4. B06：五天全部 published_v4_checked=False -> 拒绝 live
    unver_dir = tmp_path / "case_5_unverified_v4"
    unver_dir.mkdir()
    unver_recs = []
    for d in base_days:
        r = make_valid_compare_line(d)
        r["published_v4_checked"] = False
        r["published_v4_status"] = "unverified_target_not_in_published"
        unver_recs.append(r)
    (unver_dir / "compare.jsonl").write_text("\n".join(json.dumps(x) for x in unver_recs) + "\n", encoding="utf-8")
    dec_unver = state.resolve_effective_mode(live_cfg, unver_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec_unver.effective_mode == "shadow"
    assert dec_unver.reason == "compare_published_v4_unverified"

    # 5. B02：正式原始主行缺少 L1 或 status 键 -> extract_compare_record 直接返回 None（证据无效不计数）；合法 NA 照常通过
    b0_inputs = state.load_project_b0_inputs(cfg, fwd_dir)
    raw_missing_l1 = [{"date": day, "status": "computed", "W_prime": 0, "L2": 0, "L3": 0, "G2": 0}]  # 缺 L1
    assert early_run.extract_compare_record(state.project_b0_from_main_rows(raw_missing_l1, b0_inputs), day) is None

    raw_missing_status = [{"date": day, "W_prime": 0, "L1": 0, "L2": 0, "L3": 0, "G2": 0}]  # 缺 status
    assert early_run.extract_compare_record(state.project_b0_from_main_rows(raw_missing_status, b0_inputs), day) is None

    raw_valid_na = [{"date": day, "status": "computed", "W_prime": None, "L1": None, "L2": 0, "L3": 0, "G2": 0}]  # 合法 NA
    rec_na = early_run.extract_compare_record(state.project_b0_from_main_rows(raw_valid_na, b0_inputs), day)
    assert rec_na is not None and rec_na["L1"] is None and state.validate_compare_fields(rec_na) == []


def test_b06_day5_preexisting_v4_does_not_count_in_locked_and_verify_web_catches_build_mismatch(tmp_path):
    """B06：第 5 天构建前即使已有同日一致 /4 网页，--locked 也一律不计数；构建后产出不一致网页时 --verify-web 必执行并拒绝准入。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)

    # 已有 4 天合法验收记录（差第 5 天就满 5 天）
    st_dir.mkdir(parents=True, exist_ok=True)
    prior_days = ["2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10"]
    (st_dir / "compare.jsonl").write_text(
        "\n".join(json.dumps(make_valid_compare_line(d)) for d in prior_days) + "\n",
        encoding="utf-8",
    )

    day5 = "2026-12-11"
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    pub_v4_path = tmp_path / "b0_cfg" / "wprime_display.json"
    # 构建前网页里就已经有一份同日一致的 day5 记录！
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch=day5,
        published_v4={
            "schema": "mw-wprime-display/4",
            "rows": [{"date": day5, "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0}],
        },
    )
    write_valid_research_init(st_dir, warmup_end_date="2026-12-10")
    append_payload(fwd_dir, day5)

    # 配置为 live（目前仅 4 天有效，处于降级 shadow）
    cfg = {
        "EARLY_MODE": "live",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "project_b0_inputs": b0_cfg,
    }
    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day5,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda tw, _iso: (append_wprime_main_row(tw, day5, W_prime=0), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    append_wprime_main_row(wdir, day5, W_prime=0)

    # 1. --locked 阶段：即使构建前已有同日一致网页，也绝不得提前计数！
    run_id5 = _fake_ident(pid=7005)
    locked_res = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day5, shadow_dir=sdir, env=env, run_identity_fn=run_id5
    )
    assert locked_res["compare"]["counted"] is False
    assert (st_dir / "pending_web_verify" / f"{day5}.json").is_file()
    assert state.resolve_effective_mode(cfg, st_dir, fwd_data_dir=fwd_dir, env=env).valid_days == 4

    # 2. 模拟 build.py 构建产出不一致的 /4 网页（red_display=1 != 0）
    pub_v4_path.write_text(
        json.dumps({
            "schema": "mw-wprime-display/4",
            "rows": [{"date": day5, "w_prime": 0, "g2": 0, "red_display": 1, "red_off_streak": 0}],
        }),
        encoding="utf-8",
    )

    # 3. --verify-web 依据待核验记录必执行（绝不跳过），检出不一致并写入 compare_failed.json，拒绝 live！
    ver_res = early_late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day5, shadow_dir=sdir, env=env, run_identity_fn=run_id5
    )
    assert ver_res["status"] == "ok"
    assert ver_res["compare"]["matched"] is False
    assert ver_res["compare"]["counted"] is False
    assert (st_dir / "compare_failed.json").is_file()
    dec = state.resolve_effective_mode(cfg, st_dir, fwd_data_dir=fwd_dir, env=env)
    assert dec.effective_mode == "shadow"
    assert dec.reason == "compare_failed_flag"


def test_b06_pending_file_empty_tampered_stale_after_failed_locked_and_duplicate_v4_row(tmp_path):
    """B06 第 5 轮回归：待核验文件为空、摘要被改、遗留旧待核验文件而本次 --locked 失败、网页 /4 目标日重复行——均必须不计数。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)

    day = "2026-12-07"
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    pub_v4_path = tmp_path / "b0_cfg" / "wprime_display.json"
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch=day,
        published_v4={
            "schema": "mw-wprime-display/4",
            "rows": [{"date": day, "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0}],
        },
    )
    write_valid_research_init(st_dir, warmup_end_date="2026-12-04")
    append_payload(fwd_dir, day)
    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "project_b0_inputs": b0_cfg,
    }
    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda tw, _iso: (append_wprime_main_row(tw, day, W_prime=0), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    append_wprime_main_row(wdir, day, W_prime=0)

    pend_path = st_dir / "pending_web_verify" / f"{day}.json"
    audit_log = st_dir / "pending_web_verify_audit.jsonl"

    run_id = _fake_ident(pid=8001)

    # 1. 待核验文件为空 -> --verify-web 拒绝计数并移入审计
    pend_path.parent.mkdir(parents=True, exist_ok=True)
    pend_path.write_text("", encoding="utf-8")
    r_empty = early_late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert r_empty["status"] == "pending_web_verify_empty"
    assert r_empty["compare"]["counted"] is False
    assert not pend_path.exists() and audit_log.is_file()

    # 2. 先经正常 --locked 生成有效待核验文件，再篡改其中结果摘要 -> --verify-web 拒绝计数并移入审计
    early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert pend_path.is_file()
    tampered = json.loads(pend_path.read_text(encoding="utf-8"))
    tampered["formal_result_digest"] = "0" * 64
    tampered["early_result_digest"] = "0" * 64
    pend_path.write_text(json.dumps(tampered), encoding="utf-8")
    r_tamper = early_late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert r_tamper["status"] == "pending_web_verify_digest_mismatch"
    assert r_tamper["compare"]["counted"] is False
    assert not pend_path.exists()

    # 3. 遗留旧待核验文件，但本次 --locked 失败（wprime_rc=1）-> 旧文件移入审计归档（不删除），随后 --verify-web 跳过不计数
    early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert pend_path.is_file()
    r_locked_fail = early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=1, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert r_locked_fail["status"] == "wprime_failed_recorded"
    assert not pend_path.exists()
    archived_files = list((st_dir / "pending_web_verify" / "audit").glob(f"{day}.*.json"))
    assert len(archived_files) >= 3
    r_ver_after_fail = early_late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert r_ver_after_fail["status"] == "skipped"

    # 4. 网页 /4 目标日出现重复行 -> 判为不一致，不计数并写 compare_failed.json
    early_late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    pub_v4_path.write_text(
        json.dumps({
            "schema": "mw-wprime-display/4",
            "rows": [
                {"date": day, "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0},
                {"date": day, "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0},
            ],
        }),
        encoding="utf-8",
    )
    r_dup_v4 = early_late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id
    )
    assert r_dup_v4["compare"]["matched"] is False
    assert r_dup_v4["compare"]["counted"] is False
    assert r_dup_v4["compare"]["published_v4_diffs"][day]["reason"] == "published_v4_duplicate_date"
    assert (st_dir / "compare_failed.json").is_file()


def _setup_single_day_shadow_fixture(tmp_path: Path, day: str = "2026-12-07"):
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")
    env = make_env(fwd_dir)
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch=day,
        published_v4={
            "schema": "mw-wprime-display/4",
            "rows": [{"date": day, "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0}],
        },
    )
    write_valid_research_init(st_dir, warmup_end_date="2026-12-04")
    append_payload(fwd_dir, day)
    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "shadow_dir": str(sdir),
        "lock_file": str(lock_file),
        "project_b0_inputs": b0_cfg,
    }
    early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=day,
        lock_path=lock_file,
        shadow_dir=sdir,
        wprime_runner=lambda tw, _iso: (append_wprime_main_row(tw, day, W_prime=0), {"status": "ok"})[1],
        research_fetcher=lambda _d, _p: (5000.0, 3.5),
        env=env,
    )
    append_wprime_main_row(wdir, day, W_prime=0)
    return fwd_dir, sdir, st_dir, env, cfg


def test_b06_resolve_run_web_identity_proc_ancestor_chain_and_failures(tmp_path):
    """B06：模拟 Linux /proc 多层包装链（run_web.sh -> uv -> python），验证字段 22、boot_id 及缺失/失败情形。"""
    proc = tmp_path / "proc"
    boot_path = proc / "sys" / "kernel" / "random" / "boot_id"
    boot_path.parent.mkdir(parents=True)
    boot_path.write_text("11111111-2222-3333-4444-555555555555\n", encoding="utf-8")

    def _mk_proc(pid: int, comm: str, ppid: int, starttime: str, cmdline: list[str]):
        d = proc / str(pid)
        d.mkdir(parents=True, exist_ok=True)
        # /proc/<pid>/stat: 1=pid 2=(comm) 3=S 4=ppid 5..21=0 22=starttime
        mid = " ".join(["0"] * 17)
        (d / "stat").write_text(f"{pid} ({comm}) S {ppid} {mid} {starttime} 0\n", encoding="utf-8")
        (d / "cmdline").write_bytes(b"\x00".join(a.encode("utf-8") for a in cmdline) + b"\x00")

    _mk_proc(1, "systemd", 0, "10", ["/sbin/init"])
    # comm 故意含空格与右括号，验证 rfind(")") 安全解析
    _mk_proc(100, "bash (run web)", 1, "987654", ["/usr/bin/bash", "/srv/app/market_weather/scripts/linux/run_web.sh"])
    _mk_proc(200, "uv", 100, "987700", ["uv", "run", "python"])
    _mk_proc(300, "python3.12", 200, "987750", ["python3.12", "-m", "early.late", "--locked"])

    ident, err = early_late.resolve_run_web_identity(pid=300, proc_root=proc)
    assert err is None
    assert ident == {
        "pid": 100,
        "start_time": "987654",
        "boot_id": "11111111-2222-3333-4444-555555555555",
    }

    # 无 run_web.sh 祖先 -> 返回失败原因
    _mk_proc(400, "python3.12", 1, "999000", ["python3.12", "-m", "early.late", "--verify-web"])
    ident_none, err_none = early_late.resolve_run_web_identity(pid=400, proc_root=proc)
    assert ident_none is None and err_none == "run_web_ancestor_not_found"

    # boot_id 不可读 -> 返回失败原因
    boot_path.unlink()
    ident_bad, err_bad = early_late.resolve_run_web_identity(pid=300, proc_root=proc)
    assert ident_bad is None and err_bad.startswith("boot_id_read_failed:")


def test_b06_fault_rename_raises_in_locked_prevents_count_in_next_run(tmp_path, monkeypatch):
    """B06 单故障回归 1：--locked 归档旧标记时 rename() 抛异常，后续 --verify-web 因身份不符不得计数。"""
    day = "2026-12-07"
    fwd_dir, sdir, st_dir, env, cfg = _setup_single_day_shadow_fixture(tmp_path, day)

    # 运行 A 写下有效待核验记录
    run_a = _fake_ident(pid=9101, start_time="10001")
    early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_a)
    pend_path = st_dir / "pending_web_verify" / f"{day}.json"
    assert pend_path.is_file()

    # 运行 B 的 --locked 在归档旧标记 rename() 时抛异常 -> 旧文件残留
    run_b = _fake_ident(pid=9102, start_time="20002")
    orig_rename = Path.rename

    def broken_rename(self, target):
        if self == pend_path:
            raise OSError("simulated_rename_failure")
        return orig_rename(self, target)

    monkeypatch.setattr(Path, "rename", broken_rename)
    with pytest.raises(OSError, match="simulated_rename_failure"):
        early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_b)
    monkeypatch.setattr(Path, "rename", orig_rename)

    # 运行 B 的 --verify-web 执行：检出旧待核验记录身份属于运行 A 而非运行 B -> 拒绝计数
    r_ver = early_late.run_late_verify_web(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_b)
    assert r_ver["status"] == "pending_web_verify_run_identity_mismatch"
    assert r_ver["compare"]["counted"] is False


def test_b06_fault_cli_config_load_fails_before_invalidate_prevents_count(tmp_path):
    """B06 单故障回归 2：--locked 在读取 CLI 配置时出异常（尚未进入失效函数），后续 --verify-web 因身份不符不得计数。"""
    day = "2026-12-07"
    fwd_dir, sdir, st_dir, env, cfg = _setup_single_day_shadow_fixture(tmp_path, day)

    # 运行 A 写下有效待核验记录
    run_a = _fake_ident(pid=9201, start_time="10001")
    early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_a)
    pend_path = st_dir / "pending_web_verify" / f"{day}.json"
    assert pend_path.is_file()

    # 运行 B 的 --locked 在 CLI 读取损坏配置时直接抛错（尚未进入 _invalidate_pending_web_verify）
    bad_cfg = tmp_path / "broken_early.json"
    bad_cfg.write_text("{corrupt-json", encoding="utf-8")
    with pytest.raises(ValueError):
        early_late.main(["--locked", "--config", str(bad_cfg), "--fwd-data-dir", str(fwd_dir), "--date", day])
    assert pend_path.is_file()

    # 运行 B 的 --verify-web 执行：检出身份不符 -> 拒绝计数
    run_b = _fake_ident(pid=9202, start_time="20002")
    r_ver = early_late.run_late_verify_web(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_b)
    assert r_ver["status"] == "pending_web_verify_run_identity_mismatch"
    assert r_ver["compare"]["counted"] is False


def test_b06_real_run_web_sh_chain_identity_matches_and_counts(tmp_path):
    """B06 正常路径：按 scripts/linux/run_web.sh 真实调用链（含包装层），--locked 与 --verify-web 身份一致并正常计数。"""
    day = "2026-12-07"
    fwd_dir, sdir, st_dir, _env, cfg = _setup_single_day_shadow_fixture(tmp_path, day)
    cfg_path = tmp_path / "early_local.json"
    cfg_path.write_text(json.dumps(cfg), encoding="utf-8")

    # 让子进程中的 default_env() 指向临时 fwd_dir
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")

    repo_root = Path(__file__).resolve().parents[2]
    orig_run_web = (repo_root / "scripts" / "linux" / "run_web.sh").read_text(encoding="utf-8")

    sim_dir = tmp_path / "sim_linux"
    sim_dir.mkdir()
    lock_file = Path(cfg["lock_file"])

    # 包装层脚本（模拟 uv/venv 包装层）：透传给真实 Python 执行 early.late --locked / --verify-web
    wrapper_py = tmp_path / "mock_venv_wrapper.sh"
    wrapper_py.write_text(
        f"""#!/usr/bin/env bash
case "$*" in
  *"-m wprime daily"*) exit 0 ;;
  *"-m early.late --locked"*)
    exec "{sys.executable}" -c "import sys; from fwd import config as fc; fc.LOCAL_FILE={str(local_json)!r}; from early import late; sys.exit(late.main(['--locked', '--config', {str(cfg_path)!r}, '--fwd-data-dir', {str(fwd_dir)!r}, '--wprime-rc', '0', '--date', {day!r}]))"
    ;;
  *"-m early.late --verify-web"*)
    exec "{sys.executable}" -c "import sys; from fwd import config as fc; fc.LOCAL_FILE={str(local_json)!r}; from early import late; sys.exit(late.main(['--verify-web', '--config', {str(cfg_path)!r}, '--fwd-data-dir', {str(fwd_dir)!r}, '--wprime-rc', '0', '--date', {day!r}]))"
    ;;
  *"-m early.late --notify"*) exit 0 ;;
esac
exit 0
""",
        encoding="utf-8",
    )
    wrapper_py.chmod(wrapper_py.stat().st_mode | stat.S_IEXEC)

    mock_base_py = tmp_path / "mock_base_py.sh"
    mock_base_py.write_text(f'#!/usr/bin/env bash\necho "$*" > "{tmp_path}/build.args"\n', encoding="utf-8")
    mock_base_py.chmod(mock_base_py.stat().st_mode | stat.S_IEXEC)

    (sim_dir / "_common.sh").write_text(
        f"""APP="{repo_root}"
VENV_PY="{wrapper_py}"
LOCK="{lock_file}"
mw_stamp() {{ :; }}
mw_begin() {{ exec 9<"$LOCK"; }}
""",
        encoding="utf-8",
    )
    base_cfg = tmp_path / "base_python"
    base_cfg.write_text(f"{mock_base_py}\n", encoding="utf-8")
    sim_script = sim_dir / "run_web.sh"
    sim_script.write_text(orig_run_web, encoding="utf-8")
    sim_script.chmod(sim_script.stat().st_mode | stat.S_IEXEC)

    proc = subprocess.run(
        ["bash", str(sim_script)],
        env={**os.environ, "BASE_PY_CFG": str(base_cfg), "EARLY_CFG": str(cfg_path), "PYTHONPATH": str(repo_root)},
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "web_build/build.py" in (tmp_path / "build.args").read_text()
    compare_lines = [
        json.loads(line)
        for line in (st_dir / "compare.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert any(r["date"] == day and r["counted"] is True and r["published_v4_checked"] is True for r in compare_lines)


def _assert_tampered_version_field_rejected(tmp_path: Path, field_name: str):
    day = "2026-12-07"
    fwd_dir, sdir, st_dir, env, cfg = _setup_single_day_shadow_fixture(tmp_path, day)
    run_id = _fake_ident(pid=9300)
    early_late.run_late_locked(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id)
    pend_path = st_dir / "pending_web_verify" / f"{day}.json"
    obj = json.loads(pend_path.read_text(encoding="utf-8"))
    obj[field_name] = "f" * 64
    pend_path.write_text(json.dumps(obj), encoding="utf-8")

    r_ver = early_late.run_late_verify_web(cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day, shadow_dir=sdir, env=env, run_identity_fn=run_id)
    assert r_ver["status"] == "pending_web_verify_digest_mismatch"
    assert r_ver["compare"]["counted"] is False


def test_n06_tamper_code_version_rejected(tmp_path):
    """N06：单独篡改待核验记录中的 code_version -> 拒绝计数。"""
    _assert_tampered_version_field_rejected(tmp_path, "code_version")


def test_n06_tamper_early_code_version_rejected(tmp_path):
    """N06：单独篡改待核验记录中的 early_code_version -> 拒绝计数。"""
    _assert_tampered_version_field_rejected(tmp_path, "early_code_version")


def test_n06_tamper_formal_code_version_rejected(tmp_path):
    """N06：单独篡改待核验记录中的 formal_code_version -> 拒绝计数。"""
    _assert_tampered_version_field_rejected(tmp_path, "formal_code_version")



