"""早间发布门控，使用五个真实交易日的合成准入记录。"""
import datetime as dt
import json

import pytest

from early import state
from early.tests._helpers import append_wprime_main_row, make_valid_compare_line
from tools import early_web_gate as gate


def write_json(path, obj):
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")


def live_config(root):
    shadow = root / "shadow"
    tests = shadow / "shadow_test"
    tests.mkdir(parents=True)
    rows = [make_valid_compare_line(f"2026-11-{n}") for n in range(16, 21)]
    (tests / "compare.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows))
    return dict(EARLY_MODE="live", EARLY_WEB_ENABLED=True, shadow_dir=str(shadow))


def contents(root):
    return {p: p.read_bytes() if p.is_file() else None for p in root.rglob("*")}


@pytest.mark.parametrize("case,rc,reason", [
    ("18:04:59", 10, "outside_early_window"), ("18:50:00", 10, "outside_early_window"),
    ("19:00:00", 10, "outside_early_window"), ("18:05:00", 0, "ok"), ("18:49:59", 0, "ok"),
    ("absent", 10, "disabled"), ("false", 10, "disabled"), ("string", 10, "disabled"),
    ("holiday", 10, "non_trading_day"), ("inspect", 2, "calendar_error"),
    ("load", 2, "calendar_error"), ("compare", 2, "calendar_error"),
    ("short", 10, "not_live"), ("root", 2, "data_root_mismatch"),
    ("older", 10, "payload_not_target"), ("future", 10, "payload_not_target"),
    ("corrupt", 2, "wprime_chain_invalid"), ("tail", 2, "wprime_chain_invalid"),
    ("duplicate", 2, "wprime_chain_invalid"), ("selfcheck_fail", 10, "wprime_not_ready"),
    ("shadow", 10, "wprime_not_ready"), ("yesterday", 10, "wprime_not_ready"),
    ("non_object", 2, "wprime_chain_invalid"), ("missing_chain", 10, "wprime_not_ready"),
    ("bad_state", 2, "web_state_unreadable"), ("bad_number", 2, "gate_error"),
    ("partial_payload", 0, "ok"), ("incident", 0, "ok"), ("unreadable", 2, "web_state_unreadable"),
    ("invalid", 2, "gate_error"), ("bad_web", 2, "gate_error"),
    *((k, 10, "web_state_not_clean") for k in
      ("pending", "candidate", "pending_rebase", "first_unrecorded", "pending_switch")),
])
def test_gate(tmp_path, monkeypatch, capsys, case, rc, reason):
    clock = dt.time.fromisoformat(case) if ":" in case else dt.time(18, 6)
    monkeypatch.setattr(gate, "eastern_time", lambda: clock)
    root = tmp_path / "forward"
    monkeypatch.setattr("fwd.config.LOCAL_FILE", str(tmp_path / "local"))
    write_json(tmp_path / "local", dict(data_dir=str(root)))
    wd = root / "wprime"
    target = "2026-11-26" if case == "holiday" else "2026-11-24"
    cfg = live_config(tmp_path)
    if case == "absent":
        del cfg["EARLY_WEB_ENABLED"]
    elif case in ("false", "string"):
        cfg["EARLY_WEB_ENABLED"] = "true" if case == "string" else False
    elif case == "short":
        (tmp_path / "shadow/shadow_test/compare.jsonl").write_text("")
    elif case == "inspect":
        monkeypatch.setattr(state.RunCalendar, "inspect", lambda *_: ("calendar_error", "invalid"))
    elif case in ("load", "compare"):
        def fail(*args):
            raise state.CalendarLoadError("invalid")
        monkeypatch.setattr(state.RunCalendar, "load" if case == "load" else "is_effective_session", fail)
    write_json(tmp_path / "early", cfg)
    write_json(tmp_path / "web", dict(data_dir=str(tmp_path if case == "root" else root), work_dir=str(tmp_path)))
    if case in ("invalid", "bad_web"):
        (tmp_path / ("early" if case == "invalid" else "web")).write_text("{")
    if case == "bad_number":
        (tmp_path / "early").write_text(json.dumps(dict(cfg, bad=float("nan"))))
    append_wprime_main_row(wd, "2026-11-23" if case == "yesterday" else target,
                           status=case if case == "selfcheck_fail" else "computed",
                           phase="shadow" if case == "shadow" else "live", W_prime=None)
    chain = wd / "wprime_forward.jsonl"
    if case == "duplicate":
        append_wprime_main_row(wd, target)
    elif case in ("tail", "corrupt"):
        with chain.open("ab") as f:
            f.write(b"{" if case == "tail" else b"bad\n")
    elif case == "non_object":
        write_json(chain, [])
    elif case == "missing_chain":
        chain.unlink()
    elif case == "incident":
        write_json(wd / "wprime_incidents.jsonl", {"date": target, "reason": "receipt_failed"})
    elif case == "19:00:00":
        write_json(tmp_path / "stocks_latest.json", {"d_ref": target})
    day = {"older": "2026-11-23", "future": "2026-11-25"}.get(case, target)
    write_json(root / "rwarn_forward_payloads.jsonl", {"date": day})
    if case != "unreadable":
        write_json(tmp_path / "state.json", {case: "dirty"} if reason == "web_state_not_clean" else {})
    if case == "bad_state":
        write_json(tmp_path / "state.json", [])
    if case == "partial_payload":
        with (root / "rwarn_forward_payloads.jsonl").open("ab") as f:
            f.write(b'{"date":')
    before = contents(tmp_path)
    assert gate.main(["--config", str(tmp_path / "early"), "--web-config", str(tmp_path / "web"),
                      "--fwd-data-dir", str(root), "--date", target]) == rc
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"go": rc == 0, "reason": reason}
    assert contents(tmp_path) == before


@pytest.mark.parametrize("argv", [
    ["--date", "2026-11-24"],
    ["--config", "early", "--web-config", "web", "--fwd-data-dir", "forward",
     "--date", "2026-11-24", "--unknown"],
    ["--config", "early", "--web-config", "web", "--fwd-data-dir", "forward",
     "--date", "2026-11-31"],
], ids=["missing", "invalid", "invalid-date"])
def test_invalid_arguments(argv, capsys):
    assert gate.main(argv) == 2
    assert json.loads(capsys.readouterr().out.splitlines()[-1]) == {"go": False, "reason": "gate_error"}
