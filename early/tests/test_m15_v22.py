"""M15 V2.2 的基线反例与实现验收。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path
import stat
import subprocess

import pytest

from early import late, run, state
from early.tests._helpers import append_payload, make_env, make_lock_file, make_valid_compare_line


def _tree_bytes(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    return {str(p.relative_to(root)): p.read_bytes() for p in root.rglob("*") if p.is_file()}


def _run_web_fixture(
    tmp_path: Path,
    *,
    target_date: str = "2026-12-18",
    build_rc: int = 0,
    close_stdout: bool = False,
    advance_after_begin: bool = False,
    advance_after_locked: bool = False,
    fail_echo_index: int | None = None,
):
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    calls = tmp_path / "calls.log"
    date_state = tmp_path / "date_state"
    date_state.write_text(target_date, encoding="utf-8")
    date_calls = tmp_path / "date_calls"

    date_cmd = tmp_path / "date"
    date_cmd.write_text(
        "#!/usr/bin/env bash\n"
        "if [ \"${1:-}\" = \"-d\" ]; then\n"
        "  python3 -c 'import datetime,sys; print(datetime.date.fromisoformat(sys.argv[1]).isoformat())' \"$2\"\n"
        "  exit $?\n"
        "fi\n"
        f"n=0; [ ! -f '{date_calls}' ] || n=$(cat '{date_calls}')\n"
        f"n=$((n+1)); echo $n > '{date_calls}'\n"
        f"cat '{date_state}'\n"
        f"exit \"$(cat '{tmp_path / 'date_exit'}')\"\n",
        encoding="utf-8",
    )
    (tmp_path / "date_exit").write_text("0", encoding="utf-8")
    date_cmd.chmod(date_cmd.stat().st_mode | stat.S_IEXEC)

    venv = tmp_path / "venv-python"
    venv_body = f"#!/usr/bin/env bash\nprintf 'venv %s\\n' \"$*\" >> '{calls}'\n"
    if advance_after_locked:
        venv_body += f"case \"$*\" in *--locked*) echo 2026-12-19 > '{date_state}';; esac\n"
    venv.write_text(venv_body, encoding="utf-8")
    venv.chmod(venv.stat().st_mode | stat.S_IEXEC)
    base = tmp_path / "base-python"
    base.write_text(
        f"#!/usr/bin/env bash\nprintf 'build %s\\n' \"$*\" >> '{calls}'\nexit {build_rc}\n",
        encoding="utf-8",
    )
    base.chmod(base.stat().st_mode | stat.S_IEXEC)

    common = "APP='" + str(tmp_path) + "'\nVENV_PY='" + str(venv) + "'\n"
    if close_stdout:
        common += "mw_begin() { exec 1>&-; }\nmw_stamp() { :; }\n"
    else:
        common += "mw_begin() { :; }\nmw_stamp() { :; }\n"
    if advance_after_begin:
        common = common.replace("mw_begin() { :; }", f"mw_begin() {{ echo 2026-12-19 > '{date_state}'; }}")
    if fail_echo_index is not None:
        echo_count = tmp_path / "echo_count"
        common += (
            "echo() { local n=0; [ ! -f '" + str(echo_count) + "' ] || n=$(cat '" + str(echo_count) + "'); "
            "n=$((n+1)); printf '%s' \"$n\" > '" + str(echo_count) + "'; "
            f"[ \"$n\" -eq {fail_echo_index} ] && return 1; builtin echo \"$@\"; }}\n"
        )
    (scripts / "_common.sh").write_text(common, encoding="utf-8")
    script = Path(__file__).resolve().parents[2] / "scripts/linux/run_web.sh"
    body = script.read_text(encoding="utf-8")
    base_cfg = tmp_path / "base_python"
    base_cfg.write_text(f"{base}\n", encoding="utf-8")
    run_web = scripts / "run_web.sh"
    run_web.write_text(body, encoding="utf-8")
    run_web.chmod(run_web.stat().st_mode | stat.S_IEXEC)
    env = {**os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "EARLY_CFG": str(tmp_path / "early.json"),
           "BASE_PY_CFG": str(base_cfg)}
    proc = subprocess.run(["bash", str(run_web)], cwd=tmp_path, env=env, capture_output=True, text=True, check=False)
    return proc, calls, date_calls, date_state


def test_c1_run_web_freezes_one_target_date_across_both_early_steps(tmp_path):
    proc, calls, date_calls, date_state = _run_web_fixture(
        tmp_path, advance_after_begin=True, advance_after_locked=True
    )
    assert proc.returncode == 0
    lines = calls.read_text(encoding="utf-8").splitlines()
    early_lines = [line for line in lines if "early.late --locked" in line or "early.late --verify-web" in line]
    assert len(early_lines) == 2
    assert all("--date 2026-12-18" in line for line in early_lines)
    assert date_calls.read_text(encoding="utf-8").strip() == "1"


@pytest.mark.parametrize("bad_date,date_rc", [("", 0), ("garbage", 0), ("2026-12-18", 1)])
@pytest.mark.parametrize("build_rc", [0, 1, 3])
def test_c1_invalid_wrapper_date_skips_only_early_steps(tmp_path, bad_date, date_rc, build_rc):
    proc, calls, _date_calls, date_state = _run_web_fixture(tmp_path, build_rc=build_rc)
    date_state.write_text(bad_date, encoding="utf-8")
    (tmp_path / "date_exit").write_text(str(date_rc), encoding="utf-8")
    calls.write_text("", encoding="utf-8")
    # The fake date reads the state file at invocation time.
    proc = subprocess.run(proc.args, cwd=tmp_path, env=proc.env if hasattr(proc, "env") else {
        **os.environ, "PATH": f"{tmp_path}:{os.environ['PATH']}", "EARLY_CFG": str(tmp_path / "early.json"),
        "BASE_PY_CFG": str(tmp_path / "base_python")
    }, capture_output=True, text=True, check=False)
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert proc.returncode == build_rc
    assert sum("early.late --locked" in line for line in lines) == 0
    assert sum("early.late --verify-web" in line for line in lines) == 0
    assert sum("-m wprime daily" in line for line in lines) == 1
    assert sum("web_build/build.py" in line for line in lines) == 1
    assert sum("early.late --notify" in line for line in lines) == 1
    assert "skipped" in proc.stdout + proc.stderr


def test_c2_late_nontrading_day_does_not_touch_pending_web_marker(tmp_path):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    test_dir = shadow_dir / "shadow_test"
    marker_dir = test_dir / "pending_web_verify"
    marker_dir.mkdir(parents=True)
    marker = marker_dir / "2026-12-12.json"
    marker.write_text('{"date":"2026-12-12"}\n', encoding="utf-8")
    original_marker = marker.read_bytes()
    before = _tree_bytes(shadow_dir)
    result = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=1,
        target_date="2026-12-12", shadow_dir=shadow_dir,
        is_trading_day_fn=lambda _d: False, env=make_env(fwd_dir),
    )
    assert result["exit_code"] == 0 and result["status"] == "non_trading_day"
    assert marker.read_bytes() == original_marker
    assert not (test_dir / "research_inputs.jsonl").exists()
    queue = test_dir / "pending_events.jsonl"
    events = [json.loads(line) for line in queue.read_text(encoding="utf-8").splitlines()] if queue.exists() else []
    assert len(events) == 1 and events[0]["event_type"] == "ops_compute_failed"


def test_c3_compare_calendar_error_does_not_write_nontrading_row(tmp_path):
    test_dir = tmp_path / "shadow_test"
    test_dir.mkdir()
    before = _tree_bytes(test_dir)
    error = RuntimeError("calendar unavailable")
    result = late._compare_shadow_day(
        shadow_test_dir=test_dir, target_date="2026-12-07", formal_fields=None,
        b0_inputs=state.B0Inputs([], [], "2026-12-07", "0" * 64), b0_rows=[],
        now=dt.datetime(2026, 12, 7, tzinfo=dt.timezone.utc),
        is_trading_day_fn=lambda _d: (_ for _ in ()).throw(error),
    )
    assert result["reason"].startswith("calendar_error:")
    assert _tree_bytes(test_dir) == before


def test_c4_invalid_explicit_date_is_rejected_before_late_work(tmp_path, monkeypatch):
    monkeypatch.setattr(late.early_run, "load_config_or_off", lambda *_a, **_kw: ({"EARLY_MODE": "off"}, None))
    result = late.main(["--locked", "--config", str(tmp_path / "none.json"), "--date", "2026-13-01"])
    assert result == 2


def test_c5_failed_web_log_echo_does_not_stop_business_steps(tmp_path):
    proc, calls, _date_calls, _date_state = _run_web_fixture(tmp_path, build_rc=3, close_stdout=True)
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert proc.returncode == 3
    assert sum(line.startswith("venv ") for line in lines) == 4
    assert sum(line.startswith("build ") for line in lines) == 1


@pytest.mark.parametrize("echo_index", [1, 2, 3, 4, 5])
def test_c5_each_web_log_echo_failure_preserves_build_exit_code(tmp_path, echo_index):
    proc, calls, _date_calls, _date_state = _run_web_fixture(
        tmp_path, build_rc=3, fail_echo_index=echo_index
    )
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert proc.returncode == 3
    assert sum(line.startswith("venv ") for line in lines) == 4
    assert sum(line.startswith("build ") for line in lines) == 1


def test_c5_normal_web_log_text_and_order_stay_stable(tmp_path):
    proc, _calls, _date_calls, _date_state = _run_web_fixture(tmp_path)
    assert proc.returncode == 0
    assert proc.stdout.splitlines() == [
        "wprime exit 0",
        "early.late --locked exit 0",
        "build.py exit 0",
        "early.late --verify-web exit 0",
        "early.late --notify exit 0",
    ]


def test_c4_invalid_explicit_dates_leave_all_work_files_untouched(tmp_path, monkeypatch):
    touched = []

    def config_loader(*_a, **_kw):
        touched.append("config")
        return {"EARLY_MODE": "shadow"}, None

    monkeypatch.setattr(run, "load_config_or_off", config_loader)
    before = _tree_bytes(tmp_path)
    assert run.main(["--config", str(tmp_path / "missing.json"), "--date", "2026-13-01"]) == 2
    assert late.main(["--locked", "--config", str(tmp_path / "missing.json"), "--date", "2026-13-01"]) == 2
    assert late.main(["--verify-web", "--config", str(tmp_path / "missing.json"), "--date", "2026-13-01"]) == 2
    assert not touched
    assert _tree_bytes(tmp_path) == before


def test_c6_run_calendar_caches_success_and_failure(monkeypatch, tmp_path):
    assert hasattr(state, "RunCalendar")
    calls = []

    class Calendar:
        def is_session(self, _date):
            return True

        def sessions(self, start, end):
            return [type("Stamp", (), {"date": lambda self: dt.date.fromisoformat(start)})()]

    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (calls.append("load") or Calendar(), set(), []))
    cal = state.RunCalendar(tmp_path, env=object())
    assert cal.is_trading_day("2026-12-07")
    assert cal.is_trading_day("2026-12-08")
    assert len(calls) == 1


def test_r2_historical_invalid_closure_registration_does_not_reject_live(tmp_path, monkeypatch):
    invalid_day = "2026-11-25"
    _patch_registry(monkeypatch, tmp_path, [{"date": invalid_day}], valid_dates=())
    compare_dir = tmp_path / "shadow_test"
    compare_dir.mkdir()
    counted_days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
    compare_rows = [make_valid_compare_line(day) for day in counted_days]
    compare_rows.append({"date": invalid_day, "matched": True, "counted": False})
    (compare_dir / "compare.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in compare_rows), encoding="utf-8"
    )
    decision = state.resolve_effective_mode(
        {"EARLY_MODE": "live"}, compare_dir,
        fwd_data_dir=tmp_path / "forward", env=make_env(tmp_path / "forward"),
    )
    assert decision.effective_mode == "live" and decision.valid_days == 5


def test_n4_run_web_rejects_impossible_target_date(tmp_path):
    proc, calls, date_calls, _date_state = _run_web_fixture(tmp_path, target_date="2026-13-01")
    lines = calls.read_text(encoding="utf-8").splitlines()
    assert proc.returncode == 0
    assert not any("early.late --locked" in line or "early.late --verify-web" in line for line in lines)
    assert sum("-m wprime daily" in line for line in lines) == 1


@pytest.mark.parametrize("status", ["config_error", "formal_chain_corrupt", "formal_missing_target"])
def test_n3_late_locked_early_returns_always_include_closure_problems(tmp_path, monkeypatch, status):
    problems = ["2026-12-08：登记无效"]

    class Calendar:
        def is_session(self, _day):
            return True

        def sessions(self, start, end):
            return [dt.datetime.combine(dt.date.fromisoformat(start), dt.time())]

    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (Calendar(), set(), problems))
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: state.ModeDecision("shadow", "shadow", "test"))
    if status == "config_error":
        monkeypatch.setattr(state, "load_project_b0_inputs", lambda *_a, **_kw: (_ for _ in ()).throw(state.ConfigError("bad")))
    else:
        monkeypatch.setattr(
            state, "load_project_b0_inputs",
            lambda *_a, **_kw: state.B0Inputs([], [{"date": "2026-12-07"}], "2026-12-07", "a" * 64),
        )
        chain = state.WprimeChainStatus("corrupt", [], "bad") if status == "formal_chain_corrupt" else state.WprimeChainStatus("ok", [{"date": "2026-12-07"}])
        monkeypatch.setattr(state, "read_wprime_main_chain", lambda *_a, **_kw: chain)
        if status == "formal_missing_target":
            monkeypatch.setattr(late.early_run, "extract_compare_record", lambda *_a, **_kw: None)
    result = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=tmp_path / "forward", wprime_rc=0,
        target_date="2026-12-07", shadow_dir=tmp_path / "shadow", env=make_env(tmp_path / "forward"),
    )
    assert result["status"] == status and result["closure_problems"] == problems


def test_n3_late_verify_skipped_return_includes_closure_problems(tmp_path, monkeypatch):
    problems = ["other date invalid"]

    class Calendar:
        def is_session(self, _day):
            return True

    monkeypatch.setattr(state, "load_recorder_calendar_checked", lambda *_a, **_kw: (Calendar(), set(), problems))
    result = late.run_late_verify_web(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=tmp_path / "forward", wprime_rc=0,
        target_date="2026-12-07", shadow_dir=tmp_path / "shadow", env=make_env(tmp_path / "forward"),
    )
    assert result["status"] == "skipped" and result["closure_problems"] == problems


def test_m15_calendar_snapshot_tests_follow_valid_calendar_business_paths(tmp_path, monkeypatch):
    calls = []

    class Calendar:
        def is_session(self, day):
            return day == "2026-12-07"

        def sessions(self, start, end):
            return [dt.datetime.combine(dt.date.fromisoformat(start), dt.time())]

    def loader(*_args, **_kwargs):
        calls.append(1)
        return Calendar(), set(), []

    monkeypatch.setattr(state, "load_recorder_calendar_checked", loader)
    fwd_dir = tmp_path / "forward"
    env = make_env(fwd_dir)
    day = "2026-12-07"

    calls.clear()
    early_result = run.run_early(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, target_date=day,
        lock_path=make_lock_file(tmp_path / "lock"), shadow_dir=tmp_path / "shadow", env=env,
    )
    assert early_result["reason"] == "payload_empty" and len(calls) == 1

    calls.clear()
    late_result = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=1, target_date=day,
        shadow_dir=tmp_path / "shadow", env=env,
    )
    assert late_result["status"] == "wprime_failed_recorded" and len(calls) == 1

    calls.clear()
    verify_result = late.run_late_verify_web(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day,
        shadow_dir=tmp_path / "shadow", env=env,
    )
    assert verify_result["status"] == "skipped" and len(calls) == 1

    calls.clear()
    notify_result = late.run_late_notify(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, shadow_dir=tmp_path / "shadow", env=env,
    )
    assert notify_result["effective_mode"] == "shadow" and len(calls) == 1


def _patch_registry(monkeypatch, tmp_path, entries, *, valid_dates=(), problems=None, evidence=True, raw=None):
    from fwd import cal as fwd_cal
    from fwd import closures, daily, evaluate

    registry = tmp_path / "closures.json"
    evidence_dir = tmp_path / "closures_evidence"
    if evidence:
        evidence_dir.mkdir(exist_ok=True)
    registry.write_text(raw if raw is not None else json.dumps(entries), encoding="utf-8")
    monkeypatch.setattr(closures, "FILE", str(registry))
    monkeypatch.setattr(closures, "EVID", str(evidence_dir))
    monkeypatch.setattr(daily, "load_trust", lambda _env: ({}, {}))
    monkeypatch.setattr(evaluate, "load_compromised", lambda _params: ({}, []))
    monkeypatch.setattr(
        closures,
        "local_valid",
        lambda *_a, **_kw: (set(valid_dates), list(problems or [])),
    )

    class FakeCalendar:
        def __init__(self, shut):
            self.shut = set(shut)

        def is_session(self, date_str):
            return dt.date.fromisoformat(date_str).weekday() < 5 and date_str not in self.shut

        def sessions(self, start, end):
            current = dt.date.fromisoformat(start)
            finish = dt.date.fromisoformat(end)
            return [
                dt.datetime.combine(day, dt.time())
                for day in (current + dt.timedelta(days=i) for i in range((finish - current).days + 1))
                if day.weekday() < 5 and day.isoformat() not in self.shut
            ]

    monkeypatch.setattr(fwd_cal.Calendar, "load", classmethod(lambda _cls, shut=None: FakeCalendar(shut or set())))
    return registry, evidence_dir


@pytest.mark.parametrize("target_date", ["2026-12-12", "2026-12-25", "2026-12-07"])
def test_c2_locked_and_verify_holiday_paths_leave_shadow_tree_unchanged(tmp_path, monkeypatch, target_date):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    test_dir = shadow_dir / "shadow_test"
    marker_dir = test_dir / "pending_web_verify"
    marker_dir.mkdir(parents=True)
    (marker_dir / f"{target_date}.json").write_text(json.dumps({"date": target_date}), encoding="utf-8")
    (test_dir / "keep.json").write_text('{"keep":true}\n', encoding="utf-8")
    if target_date == "2026-12-07":
        _patch_registry(monkeypatch, tmp_path, [{"date": target_date}], valid_dates={target_date})
    before = _tree_bytes(shadow_dir)
    cfg = {"EARLY_MODE": "live", "shadow_dir": str(shadow_dir)}
    locked = late.run_late_locked(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=target_date,
        shadow_dir=shadow_dir, env=make_env(fwd_dir),
    )
    verify = late.run_late_verify_web(
        cfg, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=target_date,
        shadow_dir=shadow_dir, env=make_env(fwd_dir),
    )
    assert locked["status"] == "non_trading_day" and locked["exit_code"] == 0
    assert verify["status"] == "non_trading_day" and verify["exit_code"] == 0
    assert _tree_bytes(shadow_dir) == before


@pytest.mark.parametrize("failure", ["load", "query"])
def test_c3_late_calendar_failures_alert_once_without_compare_writes(tmp_path, monkeypatch, failure):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    test_dir = shadow_dir / "shadow_test"
    test_dir.mkdir(parents=True)
    (test_dir / "compare.jsonl").write_bytes(b"existing\n")
    if failure == "load":
        monkeypatch.setattr(
            state,
            "load_recorder_calendar_checked",
            lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("calendar_load_boom")),
        )
        checker = None
    else:
        checker = lambda _d: (_ for _ in ()).throw(RuntimeError("calendar_query_boom"))
    before_compare = (test_dir / "compare.jsonl").read_bytes()
    result = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0,
        target_date="2026-12-07", shadow_dir=shadow_dir,
        is_trading_day_fn=checker, env=make_env(fwd_dir),
    )
    assert result["exit_code"] == 1 and result["status"] == "calendar_error"
    assert result["reason"] == "RuntimeError"
    assert (test_dir / "compare.jsonl").read_bytes() == before_compare
    events = [json.loads(x) for x in (test_dir / "pending_events.jsonl").read_text(encoding="utf-8").splitlines()]
    assert len(events) == 1 and events[0]["event_type"] == "ops_compute_failed"


def test_c3_verify_calendar_error_returns_one_without_writing(tmp_path, monkeypatch):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    test_dir = shadow_dir / "shadow_test"
    test_dir.mkdir(parents=True)
    (test_dir / "keep.json").write_bytes(b"keep\n")
    before = _tree_bytes(shadow_dir)
    monkeypatch.setattr(
        state,
        "load_recorder_calendar_checked",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("calendar unavailable")),
    )
    result = late.run_late_verify_web(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0,
        target_date="2026-12-07", shadow_dir=shadow_dir, env=make_env(fwd_dir),
    )
    assert result["exit_code"] == 1 and result["status"] == "calendar_error"
    assert _tree_bytes(shadow_dir) == before


def test_c3_calendar_error_after_five_valid_days_keeps_admission_live(tmp_path, monkeypatch):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    test_dir = shadow_dir / "shadow_test"
    test_dir.mkdir(parents=True)
    days = ["2026-11-30", "2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04"]
    compare_path = test_dir / "compare.jsonl"
    compare_path.write_text(
        "".join(json.dumps(make_valid_compare_line(day)) + "\n" for day in days),
        encoding="utf-8",
    )
    before = compare_path.read_bytes()
    result = late.run_late_locked(
        {"EARLY_MODE": "live"}, fwd_data_dir=fwd_dir, wprime_rc=0,
        target_date="2026-12-07", shadow_dir=shadow_dir,
        is_trading_day_fn=lambda _d: (_ for _ in ()).throw(RuntimeError("calendar query")),
        env=make_env(fwd_dir),
    )
    assert result["status"] == "calendar_error" and compare_path.read_bytes() == before
    calendar = state.RunCalendar(fwd_dir, env=make_env(fwd_dir))
    restored = state.resolve_effective_mode(
        {"EARLY_MODE": "live"}, test_dir, fwd_data_dir=fwd_dir,
        env=make_env(fwd_dir), is_trading_day_fn=lambda _d: True, cal=calendar,
    )
    assert restored.effective_mode == "live" and restored.valid_days == 5


def test_c3_existing_nontrading_compare_row_still_rejects_live(tmp_path, monkeypatch):
    from fwd import cal as fwd_cal

    test_dir = tmp_path / "shadow_test"
    test_dir.mkdir()
    (test_dir / "compare.jsonl").write_text(
        json.dumps({"date": "2026-12-12", "matched": True, "counted": False}) + "\n",
        encoding="utf-8",
    )

    class Calendar:
        def is_session(self, date_str):
            return dt.date.fromisoformat(date_str).weekday() < 5

    monkeypatch.setattr(fwd_cal.Calendar, "load", classmethod(lambda _cls, shut=None: Calendar()))
    # A valid empty registry is required for this path and does not require an evidence directory.
    _patch_registry(monkeypatch, tmp_path, [], evidence=False)
    decision = state.resolve_effective_mode(
        {"EARLY_MODE": "live"}, test_dir, fwd_data_dir=tmp_path / "forward",
        env=make_env(tmp_path / "forward"),
    )
    assert decision.effective_mode == "shadow" and decision.reason == "compare_non_trading_day"


def test_c6_closure_evidence_directory_rules(tmp_path, monkeypatch):
    from fwd import closures

    day = "2026-12-07"
    registry, evidence_dir = _patch_registry(
        monkeypatch, tmp_path, [{"date": day}], valid_dates={day}, evidence=False
    )
    with pytest.raises(state.CalendarLoadError) as err:
        state.load_recorder_calendar_checked(tmp_path / "forward", env=make_env(tmp_path / "forward"))
    assert err.value.reason == "closures_evidence_missing"

    registry.write_text("[]", encoding="utf-8")
    monkeypatch.setattr(closures, "local_valid", lambda *_a, **_kw: (set(), []))
    calendar, invalid, problems = state.load_recorder_calendar_checked(
        tmp_path / "forward", env=make_env(tmp_path / "forward")
    )
    assert invalid == set() and problems == [] and calendar.is_session(day)

    registry.write_text(json.dumps([{"date": day}]), encoding="utf-8")
    evidence_dir.mkdir()
    monkeypatch.setattr(closures, "local_valid", lambda *_a, **_kw: ({day}, []))
    calendar, invalid, problems = state.load_recorder_calendar_checked(
        tmp_path / "forward", env=make_env(tmp_path / "forward")
    )
    assert day not in invalid and problems == [] and not calendar.is_session(day)

    registry.unlink()
    with pytest.raises(state.CalendarLoadError) as err:
        state.load_recorder_calendar_checked(tmp_path / "forward", env=make_env(tmp_path / "forward"))
    assert err.value.reason == "closures_file_invalid"


@pytest.mark.parametrize("document", ["null", "{}", '[{"date":null}]', '[{"date":"2026-13-01"}]'])
def test_c4_unreadable_or_unparseable_closure_registry_is_calendar_error(tmp_path, monkeypatch, document):
    _patch_registry(monkeypatch, tmp_path, [], raw=document)
    with pytest.raises(state.CalendarLoadError) as err:
        state.load_recorder_calendar_checked(tmp_path / "forward", env=make_env(tmp_path / "forward"))
    assert err.value.reason == "closures_file_invalid"


@pytest.mark.parametrize("duplicate", [False, True])
def test_c4_other_invalid_and_duplicate_dates_are_reported_without_blocking_target(tmp_path, monkeypatch, capsys, duplicate):
    day = "2026-12-07"
    other = "2026-12-08"
    entries = [{"date": other}, {"date": other}] if duplicate else [{"date": other}]
    problem = f"{other} 重复登记：该日登记无效" if duplicate else f"{other}：登记无效"
    _patch_registry(
        monkeypatch,
        tmp_path,
        entries,
        valid_dates=(),
        problems=[problem],
    )
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    env = make_env(fwd_dir)
    append_payload(fwd_dir, day)
    monkeypatch.setattr(
        state,
        "load_project_b0_inputs",
        lambda *_a, **_kw: state.B0Inputs([], [{"date": day}], day, "a" * 64),
    )
    monkeypatch.setattr(
        state,
        "read_wprime_main_chain",
        lambda *_a, **_kw: state.WprimeChainStatus("ok", [{"date": day}]),
    )
    early_result = run.run_early(
        {"EARLY_MODE": "shadow", "SHADOW_LOG_ENABLED": False},
        fwd_data_dir=fwd_dir, target_date=day, lock_path=make_lock_file(tmp_path / "lock"),
        shadow_dir=shadow_dir, is_trading_day_fn=lambda _d: True, env=env,
    )
    assert early_result["exit_code"] == 0 and early_result["status"] == "shadow_skipped_formal_exists"
    assert early_result["closure_problems"] == [problem]
    assert capsys.readouterr().err == problem + "\n"

    late_result = late.run_late_locked(
        {"EARLY_MODE": "shadow", "SHADOW_LOG_ENABLED": False},
        fwd_data_dir=fwd_dir, wprime_rc=1, target_date=day,
        shadow_dir=shadow_dir, is_trading_day_fn=lambda _d: True, env=env,
    )
    assert late_result["exit_code"] == 0 and late_result["status"] == "wprime_failed_recorded"
    assert late_result["closure_problems"] == [problem]
    assert capsys.readouterr().err == problem + "\n"


@pytest.mark.parametrize("duplicate", [False, True])
def test_c4_invalid_target_stops_early_and_late_but_invalid_weekend_is_closed(tmp_path, monkeypatch, duplicate):
    target = "2026-12-07"
    entries = [{"date": target}, {"date": target}] if duplicate else [{"date": target}]
    problems = [f"{target} 重复登记：该日登记无效"] if duplicate else [f"{target}：登记无效"]
    _patch_registry(monkeypatch, tmp_path, entries, valid_dates=(), problems=problems)
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    env = make_env(fwd_dir)
    early_result = run.run_early(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, target_date=target,
        lock_path=make_lock_file(tmp_path / "run.lock"), shadow_dir=shadow_dir, env=env,
    )
    late_result = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0,
        target_date=target, shadow_dir=shadow_dir, env=env,
    )
    assert early_result["exit_code"] == 1 and "closure_invalid_target" in early_result["reason"]
    assert late_result["exit_code"] == 1 and late_result["reason"] == "closure_invalid_target"

    weekend = "2026-12-12"
    _patch_registry(monkeypatch, tmp_path, [{"date": weekend}], valid_dates=(), problems=[f"{weekend}：登记无效"])
    closed = state.RunCalendar(fwd_dir, env=env).inspect(weekend)
    assert closed == ("non_trading_day", None)
    early_closed = run.run_early(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, target_date=weekend,
        lock_path=make_lock_file(tmp_path / "weekend.lock"), shadow_dir=shadow_dir, env=env,
    )
    late_closed = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0,
        target_date=weekend, shadow_dir=shadow_dir, env=env,
    )
    assert early_closed["exit_code"] == 0 and early_closed["reason"] == "non_trading_day"
    assert late_closed["exit_code"] == 0 and late_closed["status"] == "non_trading_day"


def test_c6_calendar_snapshot_is_shared_by_all_four_entry_points(tmp_path, monkeypatch):
    calls = []

    class FakeCalendar:
        def is_session(self, _date):
            return True

        def sessions(self, start, _end):
            return [dt.datetime.combine(dt.date.fromisoformat(start), dt.time())]

    def loader(*_a, **_kw):
        calls.append(1)
        return FakeCalendar(), set(), []

    monkeypatch.setattr(state, "load_recorder_calendar_checked", loader)
    fwd_dir = tmp_path / "forward"
    env = make_env(fwd_dir)
    shadow_dir = tmp_path / "shadow"
    day = "2026-12-12"

    calls.clear()
    early_result = run.run_early(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, target_date=day,
        shadow_dir=shadow_dir, lock_path=make_lock_file(tmp_path / "lock"),
        is_trading_day_fn=lambda _d: False, env=env,
    )
    assert early_result["status"] == "self_check_skip" and len(calls) == 1
    calls.clear()
    locked = late.run_late_locked(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day,
        shadow_dir=shadow_dir, is_trading_day_fn=lambda _d: False, env=env,
    )
    assert locked["status"] == "non_trading_day" and len(calls) == 1
    calls.clear()
    verify = late.run_late_verify_web(
        {"EARLY_MODE": "shadow"}, fwd_data_dir=fwd_dir, wprime_rc=0, target_date=day,
        shadow_dir=shadow_dir, is_trading_day_fn=lambda _d: False, env=env,
    )
    assert verify["status"] == "non_trading_day" and len(calls) == 1
    calls.clear()
    notify_result = late.run_late_notify(
        {"EARLY_MODE": "shadow"}, shadow_dir=shadow_dir, fwd_data_dir=fwd_dir, env=env,
    )
    assert notify_result["effective_mode"] == "shadow" and len(calls) == 1


def test_c6_live_admission_reads_six_compare_days_through_one_calendar_load(tmp_path, monkeypatch):
    calls = []

    class FakeCalendar:
        def is_session(self, _date):
            return True

    monkeypatch.setattr(
        state,
        "load_recorder_calendar_checked",
        lambda *_a, **_kw: (calls.append(1) or FakeCalendar(), set(), []),
    )
    test_dir = tmp_path / "shadow_test"
    test_dir.mkdir()
    days = ["2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04", "2026-12-07", "2026-12-08"]
    (test_dir / "compare.jsonl").write_text(
        "".join(json.dumps({"date": d, "matched": True, "counted": False}) + "\n" for d in days),
        encoding="utf-8",
    )
    cal = state.RunCalendar(tmp_path / "forward", env=make_env(tmp_path / "forward"))
    decision = state.resolve_effective_mode(
        {"EARLY_MODE": "live"}, test_dir, fwd_data_dir=tmp_path / "forward",
        env=make_env(tmp_path / "forward"), cal=cal,
    )
    assert decision.effective_mode == "shadow"
    assert len(calls) == 1


def test_c6_calendar_result_stays_frozen_after_registration_changes(tmp_path, monkeypatch):
    calls = []

    class Calendar:
        def __init__(self, open_day):
            self.open_day = open_day

        def is_session(self, date_str):
            return date_str == self.open_day

    def loader(*_a, **_kw):
        calls.append(1)
        return Calendar("2026-12-07" if len(calls) == 1 else "2026-12-08"), set(), []

    monkeypatch.setattr(state, "load_recorder_calendar_checked", loader)
    cal = state.RunCalendar(tmp_path, env=object())
    assert cal.is_trading_day("2026-12-07")
    assert not cal.is_trading_day("2026-12-08")
    assert len(calls) == 1

    calls.clear()
    def broken(*_a, **_kw):
        calls.append("load")
        raise RuntimeError("calendar load failed")
    monkeypatch.setattr(state, "load_recorder_calendar_checked", broken)
    cal = state.RunCalendar(tmp_path, env=object())
    for _ in range(2):
        with pytest.raises(RuntimeError, match="calendar load failed"):
            cal.is_trading_day("2026-12-07")
    assert len(calls) == 1
