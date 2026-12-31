"""预热含锚点日 复审修复第 2 轮（ChatGPT B04、B05、N03、N04）。"""
from __future__ import annotations

from hashlib import sha256
import json
from pathlib import Path

import pytest

from early import run as early_run, shadow
from early.tests._helpers import SHADOW_LOG_HEADER, write_shadow_log_rows, write_valid_research_init
from early.tests.test_warmup_includes_anchor import anchor_env  # noqa: F401

F = "2026-12-04"  # 周五，预热截止日
W1 = "2026-12-07"  # F 后首个交易日
W2 = "2026-12-08"


def _incident_reasons(d: Path, day: str) -> list[str]:
    p = d / "research_incidents.jsonl"
    if not p.exists():
        return []
    return [json.loads(x)["reason"] for x in p.read_text(encoding="utf-8").splitlines() if x.strip() and json.loads(x)["date"] == day]


def _snapshot(d: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(d.iterdir()) if p.is_file()}


def _full_row(day: str, status: str = "正常", source: str = "测试-提前") -> str:
    n = SHADOW_LOG_HEADER.count(",") + 1
    return ",".join([day, "2026-01-01T00:00:00+00:00", status, source] + [""] * (n - 4))


# ---------------- B04：末尾缺换行 ----------------


def test_b04_generate_rejects_research_inputs_without_trailing_newline(anchor_env, tmp_path):
    env = anchor_env
    target = tmp_path / "t_ri"
    target.mkdir()
    prev = str(env["cal"].prev(env["F"]).date())
    (target / "research_inputs.jsonl").write_bytes(json.dumps({"date": prev, "status": "missing"}).encode("utf-8"))
    before = _snapshot(target)
    with pytest.raises(RuntimeError, match="末尾缺少换行符"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert _snapshot(target) == before


def test_b04_generate_rejects_shadow_log_without_trailing_newline(anchor_env, tmp_path):
    env = anchor_env
    target = tmp_path / "t_log"
    target.mkdir()
    prev = str(env["cal"].prev(env["F"]).date())
    (target / "shadow_log.csv").write_bytes((SHADOW_LOG_HEADER + "\r\n" + _full_row(prev)).encode("utf-8"))
    before = _snapshot(target)
    with pytest.raises(RuntimeError, match="末尾缺少换行符"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert _snapshot(target) == before


def _dir_with_ri_no_newline(tmp_path: Path) -> Path:
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    (d / "research_inputs.jsonl").write_bytes(json.dumps({"date": W1, "status": "missing"}).encode("utf-8"))
    return d


def test_b04_normal_seal_stops_and_logs_incident_when_research_inputs_lacks_newline(tmp_path):
    d = _dir_with_ri_no_newline(tmp_path)
    before = (d / "research_inputs.jsonl").read_bytes()
    with pytest.raises(shadow.RecordFileIntegrityError, match="末尾缺少换行符"):
        shadow.seal_research_input_day(d, W2, 5000.0, 3.5, master_dates=[F, W1, W2])
    assert (d / "research_inputs.jsonl").read_bytes() == before
    assert any("正常封存前文件完整性不合规" in r for r in _incident_reasons(d, W2))


def test_b04_missing_seal_stops_and_logs_incident_when_research_inputs_lacks_newline(tmp_path):
    d = _dir_with_ri_no_newline(tmp_path)
    before = (d / "research_inputs.jsonl").read_bytes()
    res = shadow.seal_research_missing_day(d, W2, "injected")
    assert res["status"] == "blocked_by_file_integrity"
    assert (d / "research_inputs.jsonl").read_bytes() == before
    assert any("缺失封存" in r and "停止追加" in r for r in _incident_reasons(d, W2))


def test_b04_shadow_row_append_stops_and_logs_incident_when_log_lacks_newline(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    log = d / "shadow_log.csv"
    log.write_bytes((SHADOW_LOG_HEADER + "\r\n" + _full_row(W1)).encode("utf-8"))
    before = log.read_bytes()
    assert shadow.append_shadow_log_once(log, shadow.make_failed_shadow_row(W2), source="t") is False
    assert log.read_bytes() == before
    assert any("影子行追加前文件完整性不合规" in r for r in _incident_reasons(d, W2))


def test_b04_full_research_path_with_corrupt_files_writes_nothing(tmp_path):
    """完整研究隔离路径：两个文件末尾都缺换行时，正常封存、缺失封存、异常影子行均不追加，只登记事故。"""
    d = _dir_with_ri_no_newline(tmp_path)
    log = d / "shadow_log.csv"
    log.write_bytes((SHADOW_LOG_HEADER + "\r\n" + _full_row(W1)).encode("utf-8"))
    ri_before, log_before = (d / "research_inputs.jsonl").read_bytes(), log.read_bytes()
    errors: list[str] = []
    early_run._run_research_isolated(
        fwd_data_dir=tmp_path / "unused_fwd",
        storage_dir=d,
        shadow_log_path=log,
        b0_rows=[],
        target_date=W2,
        payload={},
        master_dates=None,
        research_fetcher=lambda day, pl: (5000.0, 3.5),
        source="测试-提前",
        now=None,
        errors=errors,
    )
    assert errors
    assert (d / "research_inputs.jsonl").read_bytes() == ri_before
    assert log.read_bytes() == log_before
    assert _incident_reasons(d, W2)


# ---------------- B05：CSV 表头严格一致 ----------------

_BAD_LOGS = {
    "duplicate_column": "date,date,record_status\r\n2026-12-07,2026-12-07,正常\r\n",
    "missing_column": SHADOW_LOG_HEADER.rsplit(",", 1)[0] + "\r\n",
    "extra_column": SHADOW_LOG_HEADER + ",extra\r\n",
    "reordered": ",".join(reversed(SHADOW_LOG_HEADER.split(","))) + "\r\n",
    "row_too_short": SHADOW_LOG_HEADER + "\r\n2026-12-07,x,正常\r\n",
    "row_too_long": SHADOW_LOG_HEADER + "\r\n" + _full_row(W1) + ",extra\r\n",
    "legacy_short_header": "date,record_status\r\n2026-12-03,正常\r\n",
}


@pytest.mark.parametrize("kind", sorted(_BAD_LOGS))
def test_b05_shadow_row_append_rejects_non_strict_csv(tmp_path, kind):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    log = d / "shadow_log.csv"
    log.write_bytes(_BAD_LOGS[kind].encode("utf-8"))
    before = log.read_bytes()
    assert shadow.append_shadow_log_once(log, shadow.make_failed_shadow_row(W2), source="t") is False
    assert log.read_bytes() == before
    assert any("停止追加" in r for r in _incident_reasons(d, W2))


@pytest.mark.parametrize("kind", ["duplicate_column", "missing_column", "extra_column", "row_too_short"])
def test_b05_generate_rejects_non_strict_csv(anchor_env, tmp_path, kind):
    env = anchor_env
    target = tmp_path / f"t_{kind}"
    target.mkdir()
    (target / "shadow_log.csv").write_bytes(_BAD_LOGS[kind].encode("utf-8"))
    before = _snapshot(target)
    with pytest.raises(RuntimeError, match="shadow_log.csv"):
        shadow.generate_research_init(env["fwd_dir"], target, env["F"], config=env["cfg"], now=env["ok_now"])
    assert _snapshot(target) == before


def test_b05_strict_csv_accepts_real_header_and_appends(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    log = d / "shadow_log.csv"
    write_shadow_log_rows(log, [(W1, "正常", "测试-提前")])
    before = log.read_bytes()
    assert shadow.append_shadow_log_once(log, shadow.make_failed_shadow_row(W2), source="测试-提前") is True
    after = log.read_bytes()
    assert after.startswith(before) and after.endswith(b"\n")
    last = after.decode("utf-8").splitlines()[-1].split(",")
    assert last[0] == W2 and last[2] == "任务失败" and last[3] == "测试-提前"


# ---------------- N03：幂等返回在边界检查之后 ----------------


def test_n03_existing_f_and_w_rejects_instead_of_idempotent_return(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    lines = [json.dumps({"date": F, "status": "missing"}), json.dumps({"date": W1, "status": "missing"})]
    (d / "research_inputs.jsonl").write_text("\n".join(lines) + "\n", encoding="utf-8")
    before = (d / "research_inputs.jsonl").read_bytes()
    with pytest.raises(RuntimeError, match="与预热段重叠"):
        shadow.seal_research_input_day(d, W1, 5000.0, 3.5, master_dates=[F, W1])
    assert (d / "research_inputs.jsonl").read_bytes() == before


def test_n03_legit_w_repeat_is_idempotent(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    first = shadow.seal_research_input_day(d, W1, 5000.0, 3.5, master_dates=[F, W1])
    after_first = (d / "research_inputs.jsonl").read_bytes()
    second = shadow.seal_research_input_day(d, W1, 9999.0, 9.9, master_dates=[F, W1])
    assert second == first
    assert (d / "research_inputs.jsonl").read_bytes() == after_first


# ---------------- N04：首日所需收盘完整性纳入公共校验 ----------------


def _rewrite_init_with_missing_close(d: Path, index_from_end: int) -> dict:
    """在哈希正确的前提下，把 spx_warmup 倒数第 index_from_end 个收盘改为缺失并重登 SHA-256。"""
    obj = json.loads((d / "research_init.json").read_text(encoding="utf-8"))
    obj["spx_warmup"][-index_from_end]["close"] = None
    raw = (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    (d / "research_init.json").write_bytes(raw)
    (d / "research_init.sha256").write_text(f"{sha256(raw).hexdigest()}  research_init.json\n", encoding="utf-8")
    return obj


def test_n04_hash_valid_v2_init_with_missing_first_day_close_rejected_everywhere(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    obj = _rewrite_init_with_missing_close(d, 100)  # 位于末 219 个之内
    missing_date = obj["spx_warmup"][-100]["date"]
    # 加载
    with pytest.raises(ValueError, match=missing_date):
        shadow.load_research_init(d)
    # 公共校验
    with pytest.raises(ValueError, match="缺失日期"):
        shadow.validate_research_init_payload(obj)
    # 重放
    with pytest.raises(ValueError, match="缺失日期"):
        shadow.replay_shadow_rows(
            [{"date": W1, "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0}], {}, master_dates=[F, W1], init_data=obj
        )
    # 封存路径同样拒绝（经 load_research_init）
    with pytest.raises(ValueError):
        shadow.seal_research_input_day(d, W1, 5000.0, 3.5, master_dates=[F, W1])
    assert not (d / "research_inputs.jsonl").exists()


def test_n04_verify_only_rejects_hash_valid_init_with_missing_first_day_close(anchor_env, tmp_path):
    env = anchor_env
    d = tmp_path / "sd_cli"
    shadow.generate_research_init(env["fwd_dir"], d, env["F"], config=env["cfg"], now=env["ok_now"])
    _rewrite_init_with_missing_close(d, 1)  # F 当日收盘缺失
    cfg_path = tmp_path / "cfg.json"
    cfg_path.write_text(json.dumps(env["cfg"]), encoding="utf-8")
    with pytest.raises(ValueError, match="缺失日期"):
        shadow.main([
            "init-warmup", "--fwd-data-dir", str(env["fwd_dir"]), "--shadow-dir", str(d),
            "--init-date", env["F"], "--config", str(cfg_path), "--verify-only",
        ])


def test_n04_missing_close_outside_first_day_window_still_accepted(tmp_path):
    d = tmp_path / "sd"
    write_valid_research_init(d, warmup_end_date=F)
    obj = _rewrite_init_with_missing_close(d, 220)  # 倒数第 220 个，不在首日所需范围内
    assert shadow.load_research_init(d)["spx_warmup"][-220]["close"] is None
    shadow.validate_research_init_payload(obj)
