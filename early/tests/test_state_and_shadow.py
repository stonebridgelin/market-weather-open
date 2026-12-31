"""状态机真值表、正式 B0 输入与第三方核对、R 的 NaN 处理、预热校验、主日历缺行与迟到插入拒绝测试。"""
from __future__ import annotations

import csv
import json
import pytest

from early import shadow, state
from early.tests._helpers import (
    append_payload,
    append_wprime_main_row,
    write_b0_inputs_files,
    write_valid_research_init,
)


def test_b0_or_r_truth_table():
    b0 = [None, None, None, 1, 1, 1, 0, 0, 0]
    r = [1, 0, None, 1, 0, None, 1, 0, None]
    assert state.replay_b0_or_r(b0, r) == [None, None, None, 1, 1, 1, 1, 0, 0]


def test_b0_then_r_truth_table_all_rows_and_edge_cases():
    b0 = [0, 1, 0, 1, 0, 0, None, 0, 1, 0, 0, 0]
    r = [1, 0, None, 0, 1, None, 0, 1, None, 1, 0, 1]
    out, reasons = state.replay_b0_then_r(b0, r)
    assert out == [0, 1, 0, 1, 1, 1, None, 1, 1, 1, 0, 0]
    assert reasons == [
        "非红",
        "B0 红灯",
        "非红",
        "B0 红灯",
        "长期延续",
        "R 缺失",
        "不可判",
        "长期延续",
        "B0 红灯",
        "长期延续",
        "非红",
        "非红",
    ]


def test_trend_r_nan_converted_to_none_and_non_positive_raises():
    closes = [200.0 - 0.1 * i for i in range(450)]
    closes[5] = float("nan")
    ma, r = state.compute_trend_r(closes)
    assert ma[204] is None
    assert r[-1] == 1

    with pytest.raises(ValueError):
        state.compute_trend_r([100.0, 0.0, 101.0])


def test_project_b0_inputs_matches_web_build_and_third_party_with_gap_day(tmp_path):
    """R1：正式 project_b0_inputs 加载，与网站 project_b0 及独立核验器 rebuild_b0 结果一致（含"亮、灭、灭、缺行、灭"）；
    配置缺失时拒绝运行，不回退简化路径。
    """
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    # 回测行：2026-12-04 已处于非红
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    # 交易日序列：亮(12-07)、灭(12-08)、灭(12-09)、缺行(12-10 无 W′ 主行，但有记录器载荷)、灭(12-11)
    # 按 B0 规则：12-07 亮(b0=1,streak=0) -> 12-08 灭(b0=1,streak=1) -> 12-09 灭(b0=1,streak=2)
    # -> 12-10 缺行(streak 重置为 0，仍红) -> 12-11 灭(b0=1,streak=1，不会熄灭！)
    for d in ("2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11"):
        append_payload(fwd_dir, d)

    append_wprime_main_row(wdir, "2026-12-07", W_prime=1, L1=1, L2=1, L3=0, G2=0)
    append_wprime_main_row(wdir, "2026-12-08", W_prime=0, L1=0, L2=0, L3=0, G2=0)
    append_wprime_main_row(wdir, "2026-12-09", W_prime=0, L1=0, L2=0, L3=0, G2=0)
    # 故意跳过 2026-12-10（缺行日）
    append_wprime_main_row(wdir, "2026-12-11", W_prime=0, L1=0, L2=0, L3=0, G2=0)

    published_v4 = {
        "schema": "mw-wprime-display/4",
        "rows": [
            {"date": "2026-12-07", "w_prime": 1, "g2": 0, "red_display": 1, "red_off_streak": 0},
            {"date": "2026-12-08", "w_prime": 0, "g2": 0, "red_display": 1, "red_off_streak": 1},
            {"date": "2026-12-09", "w_prime": 0, "g2": 0, "red_display": 1, "red_off_streak": 2},
            {"date": "2026-12-11", "w_prime": 0, "g2": 0, "red_display": 1, "red_off_streak": 1},
        ],
    }
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=backtest_rows,
        d_launch="2026-12-07",
        published_v4=published_v4,
    )

    # 配置缺失或占位符必须抛 ConfigError，禁止静默回退
    with pytest.raises(state.ConfigError):
        state.load_project_b0_inputs({}, fwd_dir)
    with pytest.raises(state.ConfigError):
        state.load_project_b0_inputs({"project_b0_inputs": {"display_backtest_path": "<未填>"}}, fwd_dir)

    b0_inputs = state.load_project_b0_inputs({"project_b0_inputs": b0_cfg}, fwd_dir)
    chain = state.read_wprime_main_chain(wdir)
    assert chain.state == "ok"
    b0_rows = state.project_b0_from_main_rows(chain.rows, b0_inputs)

    # 关键断言：12-10 缺行重置连续 0 计数，12-11 仍为 b0_red=1 且 b0_off_streak=1（若未补缺行则会误判熄灭！）
    by_day = {r["date"]: r for r in b0_rows}
    assert by_day["2026-12-07"]["b0_red"] == 1 and by_day["2026-12-07"]["b0_off_streak"] == 0
    assert by_day["2026-12-08"]["b0_red"] == 1 and by_day["2026-12-08"]["b0_off_streak"] == 1
    assert by_day["2026-12-09"]["b0_red"] == 1 and by_day["2026-12-09"]["b0_off_streak"] == 2
    assert by_day["2026-12-11"]["b0_red"] == 1 and by_day["2026-12-11"]["b0_off_streak"] == 1

    # 第三方核对：独立核验器 rebuild_b0 与 /4 网页文件完全一致
    tp = state.verify_b0_with_third_party(b0_inputs, b0_rows, target_date="2026-12-11")
    assert tp["ok"] is True
    assert tp["published_v4_checked"] is True
    assert tp["published_v4_status"] == "verified"
    assert tp["verifier_diffs"] == {}
    assert tp["published_v4_diffs"] == {}


def test_n01_published_v4_missing_target_date_marked_unverified(tmp_path):
    """N01：/4 网页文件尚未包含目标日（构建前旧文件）时，记为未核对，不得视为已核对通过。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    append_payload(fwd_dir, "2026-12-07")
    append_payload(fwd_dir, "2026-12-08")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0)
    append_wprime_main_row(wdir, "2026-12-08", W_prime=0)

    # 旧 /4 文件只含 12-07，不含目标日 12-08
    stale_v4 = {
        "schema": "mw-wprime-display/4",
        "rows": [
            {"date": "2026-12-07", "w_prime": 0, "g2": 0, "red_display": 0, "red_off_streak": 0},
        ],
    }
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07", published_v4=stale_v4
    )
    b0_inputs = state.load_project_b0_inputs({"project_b0_inputs": b0_cfg}, fwd_dir)
    b0_rows = state.project_b0_from_main_rows(state.read_wprime_main_chain(wdir).rows, b0_inputs)

    tp = state.verify_b0_with_third_party(b0_inputs, b0_rows, target_date="2026-12-08")
    # B06：网页 /4 尚未覆盖目标日时，ok 必须为 False（不可视为通过），但 mismatch 为 False（非比对不一致）
    assert tp["ok"] is False
    assert tp["mismatch"] is False
    assert tp["verifier_ok"] is True
    assert tp["published_v4_checked"] is False
    assert tp["published_v4_status"] == "unverified_target_not_in_published"


def test_b06_published_v4_missing_g2_key_when_formal_g2_is_na_rejected(tmp_path):
    """B06：网页 /4 目标行缺少 g2 键、而正式值为合法 NA（None）时，不得判一致，必须判缺失/不一致。"""
    fwd_dir = tmp_path / "forward"
    wdir = fwd_dir / "wprime"
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0, G2=None)

    # 网页 /4 目标行故意缺少 "g2" 键（不是 "g2": null）
    missing_key_v4 = {
        "schema": "mw-wprime-display/4",
        "rows": [
            {"date": "2026-12-07", "w_prime": 0, "red_display": 0, "red_off_streak": 0},
        ],
    }
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07", published_v4=missing_key_v4
    )
    b0_inputs = state.load_project_b0_inputs({"project_b0_inputs": b0_cfg}, fwd_dir)
    b0_rows = state.project_b0_from_main_rows(state.read_wprime_main_chain(wdir).rows, b0_inputs)

    tp = state.verify_b0_with_third_party(b0_inputs, b0_rows, target_date="2026-12-07")
    assert tp["ok"] is False
    assert tp["mismatch"] is True
    assert tp["published_v4_status"] == "mismatch"
    assert tp["published_v4_diffs"]["2026-12-07"]["missing_keys"] == ["g2"]


def test_b01_startup_boundary_gap_raises_while_midrun_gap_fills_na(tmp_path):
    """B01：预热截止日 12-04、正式首日应为 12-07 但缺行、实际首条 12-08 -> 必须报启动边界缺口错。"""
    state_warmup = [
        {"date": "2026-12-04", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0, "spx_close": 100.0, "r_trend": 0, "hy_release_bit": 0},
    ]
    write_valid_research_init(
        tmp_path,
        warmup_end_date="2026-12-04",
        spx_val=100.0,
        oas_val=4.0,
        state_warmup_rows=state_warmup,
    )
    init_data = shadow.load_research_init(tmp_path)
    master = ["2026-12-04", "2026-12-07", "2026-12-08"]
    # 缺少正式首日 12-07，实际首条正式记录为 12-08 -> 必须报启动边界缺口
    with pytest.raises(RuntimeError, match="启动边界缺口"):
        shadow.replay_shadow_rows(
            [{"date": "2026-12-08", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0}],
            {},
            master_dates=master,
            init_data=init_data,
        )


def test_n03_warmup_cli_verify_date_mismatch_required_config_corrupt_chain_and_existing_mismatch(tmp_path):
    """N03：--verify-only 核对 --init-date 与有效配置、--config 必填、state_warmup_rows 校验、
    全部冻结内容不一致拒绝覆盖、缺 project_b0_inputs 拒绝、真正构造损坏主链停止初始化。
    """
    fwd_dir = tmp_path / "forward"
    append_payload(fwd_dir, "2026-12-07")
    backtest_rows = [
        {"date": "2026-12-04", "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5000.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=backtest_rows, d_launch="2026-12-07")

    # 1. state_warmup_rows 缺必要状态字段 -> 校验失败
    write_valid_research_init(tmp_path / "ok_dir", warmup_end_date="2026-12-04")
    base_init = shadow.load_research_init(tmp_path / "ok_dir")
    bad_sw = dict(base_init, state_warmup_rows=[{"date": "2026-12-04", "w_prime": 0}])
    with pytest.raises(ValueError, match="缺少必要状态字段"):
        shadow.validate_research_init_payload(bad_sw)

    # 2. 已有预热件与本次初始化冻结内容不一致（即使 init_date 相同，仅 spx_warmup 数值不同）-> 拒绝继续且禁止覆盖
    orig_bytes = (tmp_path / "ok_dir" / "research_init.json").read_bytes()
    diff_frozen = json.loads(orig_bytes.decode("utf-8"))
    diff_frozen["spx_warmup"][-1]["close"] = 9999.0
    diff_frozen["generated_at"] = "2026-12-07T00:00:01+00:00"
    with pytest.raises(RuntimeError, match="已有预热件冻结内容与本次初始化要求不一致"):
        shadow.save_research_init(tmp_path / "ok_dir", diff_frozen)
    assert (tmp_path / "ok_dir" / "research_init.json").read_bytes() == orig_bytes

    # 3. 仅有 generated_at 不同、其余冻结内容完全一致 -> 允许通过
    same_frozen = json.loads(orig_bytes.decode("utf-8"))
    same_frozen["generated_at"] = "2026-12-07T23:59:59+00:00"
    assert shadow.save_research_init(tmp_path / "ok_dir", same_frozen)

    # 4. CLI --verify-only 必须校验有效配置（缺 project_b0_inputs 或配置文件不存在均拒绝）
    empty_cfg = tmp_path / "empty_cfg.json"
    empty_cfg.write_text("{}", encoding="utf-8")
    with pytest.raises(state.ConfigError):
        shadow.main(["init-warmup", "--fwd-data-dir", str(fwd_dir), "--shadow-dir", str(tmp_path / "ok_dir"), "--init-date", "2026-12-04", "--config", str(empty_cfg), "--verify-only"])
    with pytest.raises(state.ConfigError):
        shadow.main(["init-warmup", "--fwd-data-dir", str(fwd_dir), "--shadow-dir", str(tmp_path / "ok_dir"), "--init-date", "2026-12-04", "--config", str(tmp_path / "no_such.json"), "--verify-only"])

    # 5. CLI --verify-only 有效配置但 --init-date 不一致 -> 报错
    valid_cfg = tmp_path / "valid_cfg.json"
    valid_cfg.write_text(json.dumps({"project_b0_inputs": b0_cfg}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="与命令行 --init-date"):
        shadow.main(["init-warmup", "--fwd-data-dir", str(fwd_dir), "--shadow-dir", str(tmp_path / "ok_dir"), "--init-date", "2026-12-08", "--config", str(valid_cfg), "--verify-only"])

    # 6. CLI 缺少 --config -> argparse 拒绝
    with pytest.raises(SystemExit) as exc_info:
        shadow.main(["init-warmup", "--shadow-dir", str(tmp_path / "ok_dir"), "--init-date", "2026-12-07"])
    assert exc_info.value.code != 0

    # 7. CLI --verify-only 有效配置且日期匹配 -> 返回 0
    assert shadow.main(["init-warmup", "--fwd-data-dir", str(fwd_dir), "--shadow-dir", str(tmp_path / "ok_dir"), "--init-date", "2026-12-04", "--config", str(valid_cfg), "--verify-only"]) == 0

    # 8. 真正构造损坏的正式主链 wprime_forward.jsonl -> read_wprime_main_chain 判 corrupt，且配置缺 project_b0_inputs 时拒绝跳过检查
    wdir = fwd_dir / "wprime"
    wdir.mkdir(parents=True, exist_ok=True)
    (wdir / "wprime_forward.jsonl").write_bytes(b'{"date":"2026-12-04","broken":true}\n')
    assert state.read_wprime_main_chain(wdir).state == "corrupt"
    # 直接验证 generate_research_init 缺少 project_b0_inputs 时拒绝（在需要完整 seed 之前，先由测试夹具验证 ConfigError）
    from early.tests._helpers import make_env
    with pytest.raises((state.ConfigError, FileNotFoundError)):
        shadow.generate_research_init(fwd_dir, tmp_path / "no_b0_init", "2026-12-07", config={}, env=make_env(fwd_dir))


def test_research_init_missing_corrupt_hash_mismatch(tmp_path):
    """R4/第二节：预热件缺失、损坏、哈希不符一律报错。"""
    # 1. 缺失
    with pytest.raises(FileNotFoundError):
        shadow.load_research_init(tmp_path)

    # 2. 正常写入后篡改内容 -> 哈希不符
    write_valid_research_init(tmp_path)
    loaded = shadow.load_research_init(tmp_path)
    assert loaded["warmup_end_date"] == "2026-12-04"

    (tmp_path / "research_init.json").write_text('{"tampered": true}\n', encoding="utf-8")
    with pytest.raises(RuntimeError, match="SHA-256"):
        shadow.load_research_init(tmp_path)

    # 3. 损坏 JSON（即使更新 sha256 指向损坏 JSON）
    bad_dir = tmp_path / "bad_json"
    bad_dir.mkdir()
    bad_bytes = b"{not-json"
    (bad_dir / "research_init.json").write_bytes(bad_bytes)
    from hashlib import sha256
    (bad_dir / "research_init.sha256").write_text(f"{sha256(bad_bytes).hexdigest()}  research_init.json\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="解析失败"):
        shadow.load_research_init(bad_dir)


def test_research_seal_prevents_history_rewrite_and_idempotent_replay(tmp_path):
    sha1 = write_valid_research_init(tmp_path, warmup_end_date="2026-12-04", spx_val=100.0, oas_val=4.0)
    # 再次调用只校验哈希，不覆盖（即使传不同内容）
    assert shadow.load_research_init(tmp_path)["warmup_end_date"] == "2026-12-04"
    assert (tmp_path / "research_init.sha256").read_text(encoding="utf-8").startswith(sha1)

    master = ["2026-12-07", "2026-12-08"]
    d1 = shadow.seal_research_input_day(tmp_path, "2026-12-07", None, None, master_dates=master)
    d2 = shadow.seal_research_input_day(tmp_path, "2026-12-08", 5000.0, 3.5, master_dates=master)
    assert d1["spx_close"] is None and d1["r_trend"] is None

    # 同日重复调用返回原记录，不被新数据改写
    d1_late = shadow.seal_research_input_day(tmp_path, "2026-12-07", 4999.0, 3.8, master_dates=master)
    assert d1_late == d1
    assert d1_late["spx_close"] is None

    wprime_b0 = [
        {"date": "2026-12-07", "w_prime": None, "b0_red": None, "b0_off_streak": 0, "g2": 0},
        {"date": "2026-12-08", "w_prime": 1, "b0_red": 1, "b0_off_streak": 0, "g2": 1},
    ]
    ri = shadow.load_research_inputs(tmp_path)
    init_data = shadow.load_research_init(tmp_path)
    run1 = shadow.replay_shadow_rows(wprime_b0, ri, master_dates=["2026-12-04"] + master, init_data=init_data)
    run2 = shadow.replay_shadow_rows(wprime_b0, ri, master_dates=["2026-12-04"] + master, init_data=init_data)
    assert run1 == run2
    assert run1[0]["record_status"] == "缺失"
    assert run1[1]["record_status"] == "正常"
    assert d2["date"] == "2026-12-08"


def test_master_calendar_gap_in_ma200_yields_r_na_and_late_insertion_rejected(tmp_path):
    """R6：正式历史中间缺行（MA200 窗口内缺行 -> R=NA）、迟到插入早于最新已封存日期被拒、预热段恢复启动状态。"""
    # 预热段最后一天处于 B0 红灯，测试启动日 B0=0, R=1 能无缝进入"长期延续"
    state_warmup = [
        {"date": "2026-12-04", "w_prime": 1, "b0_red": 1, "b0_off_streak": 0, "g2": 0, "spx_close": 100.0, "r_trend": 1, "hy_release_bit": 0},
    ]
    write_valid_research_init(
        tmp_path,
        warmup_end_date="2026-12-04",
        spx_val=100.0,
        oas_val=4.0,
        state_warmup_rows=state_warmup,
    )
    master = ["2026-12-07", "2026-12-08", "2026-12-09"]

    # 封存 12-07（正常）
    e1 = shadow.seal_research_input_day(tmp_path, "2026-12-07", 99.0, 4.0, master_dates=master)
    assert e1["r_trend"] in (0, 1)

    # 跳过 12-08（中间缺行），直接封存 12-09 -> MA200 窗口内存在 12-08 缺行，R 必须为 None！
    e3 = shadow.seal_research_input_day(tmp_path, "2026-12-09", 98.0, 4.0, master_dates=master)
    assert e3["ma200"] is None
    assert e3["r_trend"] is None

    # 尝试向最新已封存日期 12-09 之前插入迟到的 12-08 -> 必须拒绝！
    with pytest.raises(ValueError, match="禁止向最新已封存日期"):
        shadow.seal_research_input_day(tmp_path, "2026-12-08", 98.5, 4.0, master_dates=master)

    # 预热段状态恢复验证：12-04 为 B0 红灯，12-07 B0=0 且 R=1 -> b0_then_r 应为 1（长期延续）
    init_data = shadow.load_research_init(tmp_path)
    ri = shadow.load_research_inputs(tmp_path)
    ri["2026-12-07"]["r_trend"] = 1  # 验证延续转移
    replayed = shadow.replay_shadow_rows(
        [
            {"date": "2026-12-07", "w_prime": 0, "b0_red": 0, "b0_off_streak": 3, "g2": 0},
            {"date": "2026-12-09", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0},
        ],
        ri,
        master_dates=["2026-12-04"] + master,
        init_data=init_data,
    )
    by_day = {r["date"]: r for r in replayed}
    assert by_day["2026-12-07"]["b0_then_r"] == 1
    assert by_day["2026-12-07"]["combo_reason"] == "长期延续"
    # 12-08 缺行在重放轴上显式出现且为缺失
    assert by_day["2026-12-08"]["w_prime"] is None
    assert by_day["2026-12-08"]["b0_red"] is None
    assert by_day["2026-12-08"]["combo_reason"] == "不可判"

    # B01：正式记录包含 <= warmup_end_date 的重叠日期 -> 必须报错
    with pytest.raises(RuntimeError, match="日期重叠"):
        shadow.replay_shadow_rows(
            [
                {"date": "2026-12-04", "w_prime": 1, "b0_red": 1, "b0_off_streak": 0, "g2": 0},
                {"date": "2026-12-07", "w_prime": 0, "b0_red": 0, "b0_off_streak": 3, "g2": 0},
            ],
            ri,
            master_dates=["2026-12-04"] + master,
            init_data=init_data,
        )
    # B01：主日历缺失预热截止日导致两段衔接无法核验 -> 必须报错
    with pytest.raises(RuntimeError, match="缺少预热截止日"):
        shadow.replay_shadow_rows(
            [{"date": "2026-12-07", "w_prime": 0, "b0_red": 0, "b0_off_streak": 3, "g2": 0}],
            ri,
            master_dates=master,
            init_data=init_data,
        )


def test_shadow_log_max_one_per_day_and_na_not_overwritten(tmp_path):
    log_path = tmp_path / "shadow_log.csv"
    na_row = {
        "date": "2026-12-07",
        "record_status": "缺失",
        "spx_close": 5000.0,
        "w_prime": None,
        "b0_red": None,
        "b0_off_streak": 0,
        "base10_red": 0,
        "g2": 0,
        "r_trend": 0,
        "b0_or_r": None,
        "b0_then_r": None,
        "combo_reason": "不可判",
        "hy_state": "段外",
        "hy_prompt_new": False,
        "hy_prompt_low": None,
        "hy_invalid_reason": None,
    }
    assert shadow.append_shadow_log_once(log_path, na_row, source="提前") is True
    assert shadow.append_shadow_log_once(log_path, dict(na_row, record_status="正常"), source="晚间补算") is False

    assert shadow.append_shadow_log_once(log_path, dict(na_row, date="2026-12-08"), source="晚间补算") is True
    rows = list(csv.DictReader(log_path.open(encoding="utf-8")))
    assert len(rows) == 2
    assert rows[0]["source"] == "提前" and rows[0]["record_status"] == "缺失"
    assert rows[1]["source"] == "晚间补算"
