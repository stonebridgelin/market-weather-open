"""R 上网站试运行：一次性冻结回算工具 early/trend_backfill.py 测试（V2.2 任务卡第七节、复审 B03/N01）。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from fwd import config as fwd_config
from fwd.cal import Calendar
from wprime import constants as wp_const

from early import TREND_PY_SHA256, shadow, trend_backfill
from early.tests.test_e2e_offline import _append_second_day_payload, _build_synthetic_seed_and_snapshots


def _setup_env(tmp_path: Path, monkeypatch):
    fwd_dir = tmp_path / "data" / "forward"
    sdir = tmp_path / "data" / "shadow"
    sdir.mkdir(parents=True)
    P = fwd_config.load_params()
    cal = Calendar.load()
    live_sessions = cal.sessions(wp_const.L_PRIME, "2026-12-31")
    d0 = str(live_sessions[0].date())
    d1 = str(live_sessions[1].date())
    _build_synthetic_seed_and_snapshots(fwd_dir, P, d0)
    _append_second_day_payload(fwd_dir, P, d1, include_spx_on_day=True)
    local_json = tmp_path / "local.json"
    local_json.write_text(json.dumps({"data_dir": str(fwd_dir)}), encoding="utf-8")
    monkeypatch.setattr(fwd_config, "LOCAL_FILE", str(local_json))
    return fwd_dir, sdir, d0, d1


def test_trend_backfill_requires_confirmed_effective_date_handles_shift_and_forbids_shadow_test(tmp_path, monkeypatch):
    """生效日确认前拒绝生成；首次正式计算失败导致生效日顺延时覆盖至新生效日前一交易日；严禁读取 shadow_test。"""
    fwd_dir, sdir, d0, d1 = _setup_env(tmp_path, monkeypatch)
    ri_path = sdir / "research_inputs.jsonl"
    out_path = sdir / "trend_r_backfill.json"

    # 1. 生效日确认前（正式 research_inputs.jsonl 尚不存在）尝试生成 -> 拒绝
    with pytest.raises(RuntimeError, match="生效日未确认"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=ri_path,
            output_path=out_path,
            effective_date=d0,
            shadow_root=sdir,
        )

    # 2. 严禁使用 shadow_test 目录
    st_dir = sdir / "shadow_test"
    st_dir.mkdir(parents=True)
    with pytest.raises(ValueError, match="shadow_test"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=st_dir / "research_inputs.jsonl",
            output_path=out_path,
            effective_date=d0,
            shadow_root=sdir,
        )

    # 3. 首次正式计算失败（d0 为 missing），生效日顺延至 d1（d1 为首条有效正式记录）
    shadow.seal_research_missing_day(sdir, d0, "first_day_failed")
    with pytest.raises(RuntimeError, match="尚无有效正式记录"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=ri_path,
            output_path=out_path,
            effective_date=d0,
            shadow_root=sdir,
        )

    with ri_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps({"date": d1, "status": "ok", "r_trend": 0, "spx_close": 5201.0}) + "\n")

    res = trend_backfill.generate_trend_r_backfill(
        fwd_data_dir=fwd_dir,
        research_inputs_path=ri_path,
        output_path=out_path,
        effective_date=d1,
        shadow_root=sdir,
    )
    assert res["effective_date"] == d1
    assert res["backfill_end"] == d0
    assert out_path.is_file()
    assert (sdir / "trend_r_backfill.json.sha256").is_file()

    doc = json.loads(out_path.read_text(encoding="utf-8"))
    assert doc["schema"] == "mw-trend-r-backfill/1"
    assert doc["formula_sha256"] == TREND_PY_SHA256
    assert doc["effective_date"] == d1
    assert doc["backfill_end"] == d0
    assert doc["rows"][-1]["date"] == d0
    assert all(r["source"] == "backfill" and r["r"] in (0, 1, None) for r in doc["rows"])
    assert doc["review_date"] >= "2027-11-12"

    # 4. 重复以相同冻结内容调用 -> 通过不覆盖
    res2 = trend_backfill.generate_trend_r_backfill(
        fwd_data_dir=fwd_dir,
        research_inputs_path=ri_path,
        output_path=out_path,
        effective_date=d1,
        shadow_root=sdir,
    )
    assert res2["sha256"] == res["sha256"]


def test_b03_rejects_symlink_out_of_bounds_output_existing_sha256_and_reads_exact_input_file(tmp_path, monkeypatch):
    """B03 回归：拒绝符号链接越界（含指向 shadow_test）、拒绝越界输出、拒绝覆盖已有 .sha256，且核验与实际读取同一文件。"""
    fwd_dir, sdir, d0, d1 = _setup_env(tmp_path, monkeypatch)
    ri_path = sdir / "research_inputs.jsonl"
    out_path = sdir / "trend_r_backfill.json"
    ri_path.write_text(json.dumps({"date": d1, "status": "ok", "r_trend": 0}) + "\n", encoding="utf-8")

    # 1. 符号链接指向 shadow_test -> 必须拒绝
    st_dir = tmp_path / "shadow_test"
    st_dir.mkdir(parents=True)
    st_ri = st_dir / "research_inputs.jsonl"
    st_ri.write_text(json.dumps({"date": d1, "status": "ok", "r_trend": 0}) + "\n", encoding="utf-8")
    link_ri = sdir / "alias_inputs.jsonl"
    link_ri.symlink_to(st_ri)
    with pytest.raises(ValueError, match="影子期测试|shadow_test|符号链接"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=link_ri,
            output_path=out_path,
            effective_date=d1,
            shadow_root=sdir,
        )

    # 2. 越界输出（不在 data/shadow/ 内） -> 必须拒绝
    outside_out = tmp_path / "outside" / "trend_r_backfill.json"
    with pytest.raises(ValueError, match="data/shadow"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=ri_path,
            output_path=outside_out,
            effective_date=d1,
            shadow_root=sdir,
        )

    # 3. 摘要文件已存在（即使主输出文件不存在） -> 必须拒绝覆盖
    sha_path = sdir / "trend_r_backfill.json.sha256"
    sha_path.write_text("0" * 64 + "  trend_r_backfill.json\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="摘要文件.*已存在"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=ri_path,
            output_path=out_path,
            effective_date=d1,
            shadow_root=sdir,
        )
    sha_path.unlink()

    # 5. data/shadow 根目录本身是符号链接指向别处 -> 必须拒绝
    other_shadow = tmp_path / "other" / "data" / "shadow"
    other_shadow.mkdir(parents=True)
    link_root = tmp_path / "linked" / "data" / "shadow"
    link_root.parent.mkdir(parents=True)
    link_root.symlink_to(other_shadow)
    with pytest.raises(ValueError, match="符号链接"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=link_root / "research_inputs.jsonl",
            output_path=link_root / "trend_r_backfill.json",
            effective_date=d1,
            shadow_root=link_root,
        )

    # 4. 传入另一份同目录文件，必须读取该文件本身而非静默读取同目录 research_inputs.jsonl
    other_ri = sdir / "other_inputs.jsonl"
    other_ri.write_text(json.dumps({"date": d0, "status": "ok", "r_trend": 1}) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=f"首条有效记录日 \\({d0}\\)"):
        trend_backfill.generate_trend_r_backfill(
            fwd_data_dir=fwd_dir,
            research_inputs_path=other_ri,
            output_path=out_path,
            effective_date=d1,
            shadow_root=sdir,
        )


@pytest.mark.parametrize(
    "bad_record",
    [
        {"date": "2026-11-02", "status": "bogus", "r_trend": 1},
        {"date": "2026-11-02", "r_trend": 1},
        {"date": "2026-11-02", "status": "ok"},
        {"date": "2026-11-02", "status": "ok", "r_trend": True},
        {"date": "2026-11-02", "status": "ok", "r_trend": False},
        {"date": "2026-11-02", "status": "missing"},
        {"date": "2026-11-02", "status": "missing", "r_trend": True},
        {"date": "2026-11-02", "status": "missing", "r_trend": "none"},
        {"date": "2026-11-02", "status": "missing", "r_trend": 0},
    ],
    ids=[
        "unknown_status", "missing_status", "missing_r_trend", "bool_true", "bool_false",
        "missing_no_key", "missing_bool", "missing_str", "missing_int",
    ],
)
def test_n01_rejects_malformed_formal_inputs(tmp_path, bad_record):
    """N01 回归：未知 status、缺 status、ok 缺 r_trend/布尔值、missing 缺键/布尔/字符串/非空数值一律拒绝。"""
    sdir = tmp_path / "data" / "shadow"
    sdir.mkdir(parents=True)
    ri_path = sdir / "research_inputs.jsonl"
    ri_path.write_text(json.dumps(bad_record) + "\n", encoding="utf-8")
    with pytest.raises(RuntimeError):
        trend_backfill.confirm_effective_date_from_formal_inputs(
            ri_path,
            bad_record["date"],
            shadow_root=sdir,
        )
