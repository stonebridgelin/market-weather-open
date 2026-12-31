"""无外网端到端测试（R1–R8、第二节第 2 条）：
- 临时目录 + 生产序列化格式（seed_manifest.json、snapshots/index.jsonl、rwarn_forward_payloads.jsonl、wprime_forward.jsonl、display_backtest.json）；
- 真实默认入口：fwd.config.default_env()（含数据根一致性校验）、wprime.daily.run_daily（带禁网桩 tsa_post/crl_fetch/fetch_site=False）；
- 真实一次性预热生成 shadow.generate_research_init() + 真实研究输入提取 shadow.extract_research_day_inputs()（经 hy_prompt.align_oas_series 对齐并交叉校验载荷）；
- 真实 early.run.run_early()（不注入 wprime_runner / research_fetcher / env）与 early.late.run_late_locked()（含独立核验器 rebuild_b0 第三方核对）。
"""
from __future__ import annotations

import csv
import datetime as dt
import json
from pathlib import Path

import pandas as pd

from fwd import attest as fwd_attest
from fwd import canon
from fwd import config as fwd_config
from fwd import daily as fwd_daily
from fwd import payload as fwd_payload
from fwd.cal import Calendar
from fwd.store import SEED_FILES, SnapshotIndex, Store, load_seed
from fwd.timeutil import ET, FakeClock
from wprime import constants as wp_const
from wprime import daily as wp_daily
from wprime import launch as wp_launch

from early import late as early_late
from early import run as early_run
from early import shadow, state
from early.tests._helpers import (
    make_lock_file,
    make_valid_compare_line,
    write_b0_inputs_files,
    write_topic_file,
)


def _build_synthetic_seed_and_snapshots(fwd_dir: Path, P: dict, target_date: str) -> tuple[str, dict]:
    """在临时目录构造与 fwd.store.load_seed 完全兼容的种子存档、快照与目标日已核准载荷。"""
    seed_end = P["seed_end"]
    cal = Calendar.load()
    # 取 seed_end 前 320 个 NYSE 交易日作为种子历史（足以覆盖 MA200 与 252 个 20 日 OAS 变化量）
    seed_end_ts = pd.Timestamp(seed_end)
    all_sess = cal.idx[cal.idx <= seed_end_ts]
    seed_dates = all_sess[-320:]

    seed_dir = fwd_dir / "seed"
    seed_dir.mkdir(parents=True, exist_ok=True)

    # 1. SPX / VIX / OAS TradingView CSV
    spx_rows = [f"{d.strftime('%Y-%m-%d')},{5000.0 + i * 0.5:.2f}" for i, d in enumerate(seed_dates)]
    vix_rows = [f"{d.strftime('%Y-%m-%d')},{18.0 + (i % 5) * 0.2:.2f}" for i, d in enumerate(seed_dates)]
    oas_rows = [f"{d.strftime('%Y-%m-%d')},{3.50 + (i % 10) * 0.05:.4f}" for i, d in enumerate(seed_dates)]

    (seed_dir / SEED_FILES["spx_tv"]).write_text("time,close\n" + "\n".join(spx_rows) + "\n", encoding="utf-8")
    (seed_dir / SEED_FILES["vix_tv"]).write_text("time,close\n" + "\n".join(vix_rows) + "\n", encoding="utf-8")
    (seed_dir / SEED_FILES["oas_tv"]).write_text("time,close\n" + "\n".join(oas_rows) + "\n", encoding="utf-8")

    # 2. fred_VIXCLS.json（截至 seed_dates[100]）
    vix_obs = [{"date": d.strftime("%Y-%m-%d"), "value": f"{18.0 + (i % 5) * 0.2:.2f}"} for i, d in enumerate(seed_dates[:100])]
    (seed_dir / SEED_FILES["vix_fred"]).write_text(json.dumps({"observations": vix_obs}), encoding="utf-8")

    # 3. market-risk signals CSV
    mr_lines = ["date,system_level"] + [f"{d.strftime('%Y-%m-%d')},0" for d in seed_dates]
    (seed_dir / SEED_FILES["mr_1"]).write_text("\n".join(mr_lines[:150]) + "\n", encoding="utf-8")
    (seed_dir / SEED_FILES["mr_2"]).write_text("\n".join(["date,system_level"] + mr_lines[150:]) + "\n", encoding="utf-8")

    # 4. seed_manifest.json（真实 SHA-256）
    manifest = {}
    for k, fn in SEED_FILES.items():
        fp = seed_dir / fn
        manifest[k] = {
            "file": fn,
            "source": str(fp),
            "sha256": fwd_config.sha256_file(str(fp)),
            "bytes": fp.stat().st_size,
        }
    (seed_dir / "seed_manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1), encoding="utf-8")

    # 5. 构造 seed_end 之后到 target_date 的快照（使用 fred_csv / yahoo_chart 生产格式）
    post_sess = cal.sessions(str((seed_end_ts + pd.Timedelta(days=1)).date()), target_date)
    post_dates = [str(d.date()) for d in post_sess]
    idx = SnapshotIndex(str(fwd_dir))

    # 构造覆盖所有 post_dates 的 OAS CSV、SPX/VIX Yahoo Chart JSON
    oas_csv_lines = ["observation_date,BAMLH0A0HYM2"] + [
        f"{d},{3.60 + (i % 7) * 0.03:.4f}" for i, d in enumerate(post_dates)
    ]
    oas_body = ("\n".join(oas_csv_lines) + "\n").encode("utf-8")

    def _yahoo_chart_bytes(symbol: str, base_val: float) -> bytes:
        # 美东 16:00 收盘时间戳（EDT UTC-4 -> 20:00 UTC）
        ts_list = [int(pd.Timestamp(f"{d} 20:00:00", tz="UTC").timestamp()) for d in post_dates]
        closes = [round(base_val + i * 1.0, 2) for i in range(len(post_dates))]
        obj = {
            "chart": {
                "result": [{
                    "meta": {
                        "symbol": symbol,
                        "exchangeTimezoneName": "America/New_York",
                        "regularMarketTime": ts_list[-1] + 3600,
                    },
                    "timestamp": ts_list,
                    "indicators": {"quote": [{"close": closes}]},
                }],
                "error": None,
            }
        }
        return json.dumps(obj).encode("utf-8")

    spx_body = _yahoo_chart_bytes("^GSPC", 5200.0)
    vix_body = _yahoo_chart_bytes("^VIX", 19.0)

    frozen_dt = dt.datetime.fromisoformat(f"{target_date}T18:30:00-05:00")
    frozen_iso = frozen_dt.isoformat()
    rec_spx = idx.save(target_date, "spx", "yahoo_chart", spx_body, frozen_iso, None, used=True)
    rec_vix = idx.save(target_date, "vix", "yahoo_chart", vix_body, frozen_iso, None, used=True)
    rec_oas = idx.save(target_date, "oas", "fred_csv", oas_body, frozen_iso, None, used=True)

    # 6. 用生产 fwd.daily.build_payload 计算并写入 target_date 载荷与存证摘要
    engine, run_mod = fwd_config.import_engine(P)
    store = Store(load_seed(str(fwd_dir), seed_end), SnapshotIndex(str(fwd_dir)), seed_end)
    env = fwd_config.Env(params=P, data_dir=str(fwd_dir))
    mr_info = {
        "status": "missing",
        "file_lines": 0,
        "last_line_hash": None,
        "chain_first_break": None,
        "A": {"status": "missing", "level": None},
        "B": {"status": "missing", "level": None},
    }
    pl = fwd_daily.build_payload(
        env,
        engine,
        run_mod.PARAMS,
        store,
        cal,
        target_date,
        frozen_dt,
        [rec_spx, rec_vix, rec_oas],
        mr_info,
        is_backfill=False,
        prev_hash=P["chain_genesis"],
        computed_at=frozen_dt,
        frozen_at=frozen_dt,
        code=fwd_config.code_hashes(),
    )
    pl_hash, _ = fwd_payload.append(str(fwd_dir), pl, P["chain_genesis"])
    att_dir = fwd_dir / "attest"
    att_dir.mkdir(parents=True, exist_ok=True)
    (att_dir / f"{target_date}.attest.json").write_text(
        json.dumps({"date": target_date, "snapshot_manifest_hash": fwd_attest.snapshot_manifest_from_payload(pl)}),
        encoding="utf-8",
    )
    return pl_hash, pl


def test_offline_e2e_default_env_real_wprime_run_daily_and_warmup_init(tmp_path, monkeypatch):
    """完整无外网端到端测试：default_env + 真实 wprime.daily.run_daily（禁网桩）+ 预热生成 + OAS 对齐 + 影子比对。"""
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")

    P = fwd_config.load_params()
    # 选取 L_PRIME（2026-11-12）起第 2 个 NYSE 交易日作为目标交易日
    cal = Calendar.load()
    live_sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    target_date = str(live_sessions[1].date())
    prev_date = str(live_sessions[0].date())

    # 部署前修复（预热含锚点日）：锚点日 F=prev_date 先冻结，预热覆盖到 F；target_date 为 F 后首个交易日
    _build_synthetic_seed_and_snapshots(fwd_dir, P, prev_date)

    # 配置 fwd/local.json 临时文件，让真实 fwd.config.default_env() 解析到临时 fwd_dir
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))

    # 校验数据根不一致时 resolve_default_env 必须报错（R2）
    wrong_dir = tmp_path / "wrong_forward"
    wrong_dir.mkdir()
    try:
        state.resolve_default_env(wrong_dir)
        assert False, "应拒绝不一致的 fwd_data_dir"
    except state.ConfigError:
        pass

    # 构造正式 display_backtest.json（回测至 prev_date 前一交易日，D_launch = prev_date）及构建前旧 /4 网页文件
    # （复审修复 C2：锚点日 F=prev_date 必须已有正式 W′ 主行，故 F 改为前瞻首日并先跑真实 run_daily）
    bt_end = str(cal.prev(prev_date).date())
    bt_rows = [
        {"date": bt_end, "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5200.0},
    ]
    pub_v4_path = tmp_path / "b0_cfg" / "wprime_display.json"
    b0_cfg = write_b0_inputs_files(
        tmp_path / "b0_cfg",
        backtest_rows=bt_rows,
        d_launch=prev_date,
        published_v4={"schema": "mw-wprime-display/4", "rows": []},
    )
    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "TREND_DISPLAY_ENABLED": False,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "e2e-topic"),
        "site_url": "https://example.invalid",
        "project_b0_inputs": b0_cfg,
    }

    # 0. F=prev_date 当晚 22:40 正式运行：真实 run_daily 生成 F 的正式 W′ 主行
    now_f = dt.datetime.fromisoformat(f"{prev_date}T22:40:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_f))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_f.isoformat(), "tag": "t"})
    monkeypatch.setattr(wp_launch, "ensure_launch", lambda *_a, **_kw: {"D_launch": prev_date})
    r_f = wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )
    assert r_f["status"] == "ok"
    main_bytes_before = (fwd_dir / wp_const.SUBDIR / wp_const.MAIN_FILE).read_bytes()

    # 1. 真实一次性预热生成（用锚点日 F=prev_date 的冻结视图，预热含 F，含 SHA-256 登记；在 F 当晚 22:40 运行结束后执行）
    init_now = dt.datetime.fromisoformat(f"{prev_date}T23:50:00-05:00")
    init_res = shadow.generate_research_init(fwd_dir, st_dir, prev_date, config=cfg, now=init_now)
    assert init_res["init_date"] == prev_date
    assert init_res["warmup_end_date"] == prev_date
    assert (st_dir / "research_init.json").is_file()
    assert (st_dir / "research_init.sha256").is_file()
    # F 后首个交易日 target_date 的冻结载荷到来
    _append_second_day_payload(fwd_dir, P, target_date)

    # 2. 只替换时钟与离线令牌/上线桩（不替换 run_daily 本体，并验证禁网桩被原样传入）
    fixed_now = dt.datetime.fromisoformat(f"{target_date}T19:00:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(fixed_now))
    monkeypatch.setattr(
        wp_launch,
        "check_supplement_token",
        lambda *_a, **_kw: {"ok": True, "gen_time": fixed_now.isoformat(), "tag": "offline-test"},
    )
    monkeypatch.setattr(
        wp_launch,
        "ensure_launch",
        lambda *_a, **_kw: {"D_launch": prev_date},
    )

    # 3. 拦截真实 run_daily 参数以确认影子期必传禁网桩与 fetch_site=False，然后原样执行真实 run_daily
    captured_kwargs = []
    orig_run_daily = wp_daily.run_daily

    def spy_run_daily(*args, **kwargs):
        captured_kwargs.append(kwargs)
        return orig_run_daily(*args, **kwargs)

    monkeypatch.setattr(wp_daily, "run_daily", spy_run_daily)

    # 执行真实 early.run.run_early（不传 wprime_runner、不传 research_fetcher、不传 env！）
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=target_date,
        lock_path=lock_file,
        shadow_dir=sdir,
        now_fn=lambda: fixed_now,
    )
    assert res["status"] == "shadow_ok", res
    assert res["research_errors"] == []
    assert len(captured_kwargs) == 1
    assert captured_kwargs[0]["tsa_post"] is early_run._deny_network
    assert captured_kwargs[0]["crl_fetch"] is early_run._deny_network
    assert captured_kwargs[0]["fetch_site"] is False
    # 正式主链未被提前计算改动（完全隔离；复审修复 C2 后正式主链已含 F 主行，故改为逐字节不变）
    assert (fwd_dir / wp_const.SUBDIR / wp_const.MAIN_FILE).read_bytes() == main_bytes_before
    # 研究输入已通过真实 align_oas_series + 载荷交叉校验封存
    ri = shadow.load_research_inputs(st_dir)
    assert target_date in ri
    assert ri[target_date]["spx_close"] is not None
    assert ri[target_date]["hy_oas_aligned"] is not None
    # 影子日志已写入且状态正常
    log_rows = list(csv.DictReader((st_dir / "shadow_log.csv").open(encoding="utf-8")))
    assert len(log_rows) == 1 and log_rows[0]["record_status"] == "正常"

    # 4. 22:40 正式运行真实 run_daily 生成正式 wprime_forward.jsonl，并执行 late.run_late_locked 比对 + 第三方 B0 核对
    formal_env = fwd_config.default_env()
    wp_res = orig_run_daily(
        formal_env,
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )
    assert wp_res["status"] == "ok"
    assert (fwd_dir / wp_const.SUBDIR / wp_const.MAIN_FILE).is_file()

    e2e_ident = lambda: ({"pid": 54321, "start_time": "777777", "boot_id": "e2e-boot-id"}, None)
    late_res = early_late.run_late_locked(
        cfg,
        fwd_data_dir=fwd_dir,
        wprime_rc=0,
        target_date=target_date,
        shadow_dir=sdir,
        now_fn=lambda: fixed_now,
        run_identity_fn=e2e_ident,
    )
    assert late_res["status"] == "ok"
    assert late_res["compare"]["matched"] is True
    assert late_res["compare"]["counted"] is False
    assert late_res["compare"]["reason"] == "pending_published_v4_verify"

    # build.py 更新 /4 网页文件覆盖 target_date 后，--verify-web 完成三项核验并计入验收
    b0_now = state.project_b0_from_main_rows(
        state.read_wprime_main_chain(fwd_dir / wp_const.SUBDIR).rows,
        state.load_project_b0_inputs(cfg, fwd_dir),
    )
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
        cfg,
        fwd_data_dir=fwd_dir,
        wprime_rc=0,
        target_date=target_date,
        shadow_dir=sdir,
        now_fn=lambda: fixed_now,
        run_identity_fn=e2e_ident,
    )
    assert ver_res["status"] == "ok"
    assert ver_res["compare"]["matched"] is True
    assert ver_res["compare"]["counted"] is True
    assert ver_res["compare"]["third_party_b0_matched"] is True
    assert ver_res["compare"]["published_v4_checked"] is True

    # N03：正式主链损坏时 generate_research_init 必须停止初始化；缺 project_b0_inputs 也必须拒绝
    late_now = dt.datetime.fromisoformat(f"{target_date}T23:50:00-05:00")
    try:
        shadow.generate_research_init(fwd_dir, tmp_path / "no_b0_init", target_date, config={}, now=late_now)
        assert False, "缺 project_b0_inputs 时必须拒绝初始化"
    except state.ConfigError:
        pass
    (fwd_dir / wp_const.SUBDIR / wp_const.MAIN_FILE).write_bytes(b'{"corrupt": true}\n')
    try:
        shadow.generate_research_init(fwd_dir, tmp_path / "corrupt_init", target_date, config=cfg, now=late_now)
        assert False, "主链损坏时必须停止初始化"
    except RuntimeError as exc:
        assert "正式主记录链损坏" in str(exc)


def _append_second_day_payload(
    fwd_dir: Path,
    P: dict,
    day: str,
    *,
    include_spx_on_day: bool = True,
) -> dict:
    """在已有前一日载荷的 fwd_dir 上，追加下一交易日的真实快照与记录器载荷（可选省略当日 SPX 模拟真实输入缺失）。"""
    cal = Calendar.load()
    seed_end = P["seed_end"]
    idx = SnapshotIndex(str(fwd_dir))
    frozen_dt = dt.datetime.fromisoformat(f"{day}T18:30:00-05:00")
    frozen_iso = frozen_dt.isoformat()

    post_sess = cal.sessions(str((pd.Timestamp(seed_end) + pd.Timedelta(days=1)).date()), day)
    post_dates = [str(d.date()) for d in post_sess]
    spx_dates = post_dates if include_spx_on_day else post_dates[:-1]

    def _yahoo(symbol: str, dates: list[str], base_val: float) -> bytes:
        ts_list = [int(pd.Timestamp(f"{d} 20:00:00", tz="UTC").timestamp()) for d in dates]
        closes = [round(base_val + i * 1.0, 2) for i in range(len(dates))]
        return json.dumps({
            "chart": {
                "result": [{
                    "meta": {
                        "symbol": symbol,
                        "exchangeTimezoneName": "America/New_York",
                        "regularMarketTime": ts_list[-1] + 3600,
                    },
                    "timestamp": ts_list,
                    "indicators": {"quote": [{"close": closes}]},
                }],
                "error": None,
            }
        }).encode("utf-8")

    oas_csv = "\n".join(
        ["observation_date,BAMLH0A0HYM2"] + [f"{d},{3.60 + (i % 7) * 0.03:.4f}" for i, d in enumerate(post_dates)]
    ) + "\n"
    rec_spx = idx.save(day, "spx", "yahoo_chart", _yahoo("^GSPC", spx_dates, 5200.0), frozen_iso, None, used=True)
    rec_vix = idx.save(day, "vix", "yahoo_chart", _yahoo("^VIX", post_dates, 19.0), frozen_iso, None, used=True)
    rec_oas = idx.save(day, "oas", "fred_csv", oas_csv.encode("utf-8"), frozen_iso, None, used=True)

    engine, run_mod = fwd_config.import_engine(P)
    store = Store(load_seed(str(fwd_dir), seed_end), SnapshotIndex(str(fwd_dir)), seed_end)
    env = fwd_config.Env(params=P, data_dir=str(fwd_dir))
    mr_info = {
        "status": "missing",
        "file_lines": 0,
        "last_line_hash": None,
        "chain_first_break": None,
        "A": {"status": "missing", "level": None},
        "B": {"status": "missing", "level": None},
    }
    prev_hash, _, _ = fwd_payload.tail(str(fwd_dir), P["chain_genesis"])
    pl = fwd_daily.build_payload(
        env,
        engine,
        run_mod.PARAMS,
        store,
        cal,
        day,
        frozen_dt,
        [rec_spx, rec_vix, rec_oas],
        mr_info,
        is_backfill=False,
        prev_hash=prev_hash,
        computed_at=frozen_dt,
        frozen_at=frozen_dt,
        code=fwd_config.code_hashes(),
    )
    fwd_payload.append(str(fwd_dir), pl, P["chain_genesis"])
    (fwd_dir / "attest" / f"{day}.attest.json").write_text(
        json.dumps({"date": day, "snapshot_manifest_hash": fwd_attest.snapshot_manifest_from_payload(pl)}),
        encoding="utf-8",
    )
    return pl


def _admit_live(shadow_dir: Path) -> None:
    st = shadow_dir / "shadow_test"
    st.mkdir(parents=True, exist_ok=True)
    days = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06"]
    (st / "compare.jsonl").write_text(
        "\n".join(json.dumps(make_valid_compare_line(d)) for d in days) + "\n",
        encoding="utf-8",
    )


def test_e2e_launch_with_existing_formal_history_and_strict_boundary(tmp_path, monkeypatch):
    """B01/N04：已有正式历史（d0 已在 wprime_forward.jsonl）时在 d1 启动初始化预热并重放，不出现日期重叠报错。"""
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    st_dir = sdir / "shadow_test"
    lock_file = make_lock_file(tmp_path / "run.lock")

    P = fwd_config.load_params()
    cal = Calendar.load()
    live_sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    d0 = str(live_sessions[0].date())
    d1 = str(live_sessions[1].date())
    bt_end = str(cal.prev(d0).date())

    _build_synthetic_seed_and_snapshots(fwd_dir, P, d0)
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))

    bt_rows = [
        {"date": bt_end, "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5200.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=bt_rows, d_launch=d0)
    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "project_b0_inputs": b0_cfg,
    }

    # 先产生 d0 正式主行（模拟上线已有历史）
    now_d0 = dt.datetime.fromisoformat(f"{d0}T19:00:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d0))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_d0.isoformat(), "tag": "t"})
    monkeypatch.setattr(wp_launch, "ensure_launch", lambda *_a, **_kw: {"D_launch": d0})
    r0 = wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )
    assert r0["status"] == "ok"

    # d0 当晚 22:40 运行结束后：以 d0 为锚点日生成预热件（新语义：init_date = warmup_end_date = d0，含 d0）
    init_now = dt.datetime.fromisoformat(f"{d0}T23:50:00-05:00")
    init_res = shadow.generate_research_init(fwd_dir, st_dir, d0, config=cfg, now=init_now)
    assert init_res["init_date"] == d0
    assert init_res["warmup_end_date"] == d0
    init_doc = shadow.load_research_init(st_dir)
    assert init_doc["state_warmup_rows"][-1]["date"] == d0
    # d1 到来
    _append_second_day_payload(fwd_dir, P, d1, include_spx_on_day=True)

    # 在 d1 上执行真实 run_early：B01 严格按 warmup_end_date 划分两段，绝不报日期重叠错
    now_d1 = dt.datetime.fromisoformat(f"{d1}T19:00:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d1))
    res = early_run.run_early(
        cfg, fwd_data_dir=fwd_dir, target_date=d1, lock_path=lock_file, shadow_dir=sdir, now_fn=lambda: now_d1
    )
    assert res["status"] == "shadow_ok", res
    assert res["research_errors"] == []
    log_rows = list(csv.DictReader((st_dir / "shadow_log.csv").open(encoding="utf-8")))
    assert log_rows[-1]["date"] == d1 and log_rows[-1]["record_status"] == "正常"


def test_e2e_real_wprime_input_missing_generates_na_and_event(tmp_path, monkeypatch):
    """N04：真实 W′ 输入缺失（当日 SPX 快照缺当日观测）经真实 run_daily 生成 W_prime=None 并发出 wprime_na 事件。"""
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    lock_file = make_lock_file(tmp_path / "run.lock")
    _admit_live(sdir)

    P = fwd_config.load_params()
    cal = Calendar.load()
    live_sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    d0 = str(live_sessions[0].date())
    d1 = str(live_sessions[1].date())
    bt_end = str(cal.prev(d0).date())

    _build_synthetic_seed_and_snapshots(fwd_dir, P, d0)
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))

    bt_rows = [
        {"date": bt_end, "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5200.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=bt_rows, d_launch=d0)
    cfg = {
        "EARLY_MODE": "live",
        "NOTIFY_ENABLED": True,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic_na", "e2e-na-topic"),
        "site_url": "https://example.invalid",
        "project_b0_inputs": b0_cfg,
    }

    now_d0 = dt.datetime.fromisoformat(f"{d0}T19:00:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d0))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_d0.isoformat(), "tag": "t"})
    monkeypatch.setattr(wp_launch, "ensure_launch", lambda *_a, **_kw: {"D_launch": d0})
    wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )

    # d1 缺少当日 SPX 观测 -> 真实 run_daily 计算 L1=None, A_prime=3 < 4 -> W_prime=None
    # 新语义：d0 当晚 22:40 运行结束后以 d0 为锚点日预热，再迎来 d1
    shadow.generate_research_init(
        fwd_dir, sdir, d0, config=cfg, now=dt.datetime.fromisoformat(f"{d0}T23:50:00-05:00")
    )
    _append_second_day_payload(fwd_dir, P, d1, include_spx_on_day=False)

    now_d1 = dt.datetime.fromisoformat(f"{d1}T19:00:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d1))
    # 拦截 live 模式 run_daily 的网络参数（保证离线不发 TSA）
    orig_rd = wp_daily.run_daily
    monkeypatch.setattr(
        wp_daily,
        "run_daily",
        lambda env, **kw: orig_rd(env, **{**kw, "tsa_post": early_run._deny_network, "crl_fetch": early_run._deny_network, "fetch_site": False}),
    )

    sent_bodies: list[str] = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date=d1,
        lock_path=lock_file,
        shadow_dir=sdir,
        poster=lambda _u, _t, body, _p, _to: (sent_bodies.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now_d1,
    )
    assert res["status"] == "live_ok", res
    chain = state.read_wprime_main_chain(fwd_dir / wp_const.SUBDIR)
    row_d1 = next(r for r in chain.rows if r["date"] == d1)
    assert row_d1["W_prime"] is None
    assert any("W′ 当日不可判（NA）" in b for b in sent_bodies)


def test_e2e_real_late_backfill_without_fetcher_seals_real_inputs(tmp_path, monkeypatch):
    """N04：真实晚间补算（不注入 research_fetcher）经已核准载荷 + Store + align_oas_series 封存真实非空研究输入。"""
    fwd_dir = tmp_path / "forward"
    sdir = tmp_path / "shadow"
    _admit_live(sdir)

    P = fwd_config.load_params()
    cal = Calendar.load()
    live_sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    d0 = str(live_sessions[0].date())
    d1 = str(live_sessions[1].date())
    bt_end = str(cal.prev(d0).date())

    _build_synthetic_seed_and_snapshots(fwd_dir, P, d0)
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))

    bt_rows = [
        {"date": bt_end, "w_prime": 0, "g2": 0, "a_prime": 4, "n_prime": 0, "tier": "none", "source": "backtest", "spx_close": 5200.0},
    ]
    b0_cfg = write_b0_inputs_files(tmp_path / "b0_cfg", backtest_rows=bt_rows, d_launch=d0)
    cfg = {
        "EARLY_MODE": "live",
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "SHADOW_LOG_ENABLED": True,
        "project_b0_inputs": b0_cfg,
    }
    now_d0 = dt.datetime.fromisoformat(f"{d0}T22:40:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d0))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_d0.isoformat(), "tag": "t"})
    monkeypatch.setattr(wp_launch, "ensure_launch", lambda *_a, **_kw: {"D_launch": d0})
    wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )
    # 新语义：d0 当晚 22:40 运行结束后以 d0 为锚点日预热（含 d0），晚间补算对象改为 F 后首个交易日 d1
    shadow.generate_research_init(
        fwd_dir, sdir, d0, config=cfg, now=dt.datetime.fromisoformat(f"{d0}T23:50:00-05:00")
    )
    _append_second_day_payload(fwd_dir, P, d1, include_spx_on_day=True)
    now_d1 = dt.datetime.fromisoformat(f"{d1}T22:40:00-05:00")
    monkeypatch.setattr(wp_daily, "Clock", lambda: FakeClock(now_d1))
    monkeypatch.setattr(wp_launch, "check_supplement_token", lambda *_a, **_kw: {"ok": True, "gen_time": now_d1.isoformat(), "tag": "t"})
    wp_daily.run_daily(
        fwd_config.default_env(),
        wdir=str(fwd_dir / wp_const.SUBDIR),
        tsa_post=early_run._deny_network,
        crl_fetch=early_run._deny_network,
        fetch_site=False,
        echo=False,
    )

    # 不注入 research_fetcher，真实走晚间补算路径
    late_res = early_late.run_late_locked(
        cfg,
        fwd_data_dir=fwd_dir,
        wprime_rc=0,
        target_date=d1,
        shadow_dir=sdir,
        now_fn=lambda: now_d1,
    )
    assert late_res["status"] == "ok", late_res
    assert late_res["research_errors"] == []
    ri = shadow.load_research_inputs(sdir)
    assert d0 not in ri
    assert d1 in ri
    assert ri[d1]["status"] == "ok"
    assert ri[d1]["spx_close"] is not None
    assert ri[d1]["hy_oas_aligned"] is not None
    rows = list(csv.DictReader((sdir / "shadow_log.csv").open(encoding="utf-8")))
    assert rows[-1]["date"] == d1 and rows[-1]["source"] == "晚间补算" and rows[-1]["record_status"] == "正常"

