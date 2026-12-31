"""M14 V2.3 的基线反例与实现验收。"""
from __future__ import annotations

import csv
import datetime as dt
import hashlib
import http.server
import json
import socket
import threading
import time
from types import SimpleNamespace
from pathlib import Path
from urllib.request import ProxyHandler, build_opener as urllib_build_opener

import pytest

from early import late, notify, run, state
from early.tests._helpers import make_env, write_topic_file


def _config(tmp_path: Path, **updates) -> dict:
    cfg = {
        "NOTIFY_ENABLED": False,
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.example.test",
        "ntfy_allowed_hosts": ["ntfy.example.test"],
        "ntfy_topic_file": write_topic_file(tmp_path / "topic", "unit-test-topic"),
        "site_url": "https://example.test",
    }
    cfg.update(updates)
    return cfg


def _event_file(path: Path, events: list[dict], now: dt.datetime) -> None:
    path.write_text("".join(json.dumps(dict(event, queued_at=now.isoformat())) + "\n" for event in events), encoding="utf-8")


def test_d1_queue_corruption_dates_use_eastern_day(tmp_path):
    now = dt.datetime.fromisoformat("2026-12-08T03:40:00+00:00")
    pending = tmp_path / "pending_events.jsonl"
    pending.write_bytes(b"truncated tail")
    notify.append_pending_events(
        pending, [notify.make_ops_event("2026-12-08", "ops_compute_failed", "failure")], now=now
    )
    valid, _ = notify.read_pending_events_tolerant(pending, now=now)
    assert any(e["event_type"] == "ops_queue_corrupt" and e["date"] == "2026-12-07" for e in valid)


@pytest.mark.parametrize(
    ("now", "expected"),
    [
        (dt.datetime.fromisoformat("2026-12-08T03:40:00+00:00"), "2026-12-07"),
        (dt.datetime.fromisoformat("2026-07-08T03:40:00+00:00"), "2026-07-07"),
    ],
)
def test_d1_flush_corrupt_queue_dates_generated_alert_in_eastern_time(tmp_path, now, expected):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    pending.write_bytes(b"bad queue row\n")
    sent = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), effective_mode="shadow",
        poster=lambda _u, _t, body, _p, _to: (sent.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert result["sent"] == 1 and sent
    rows = [r for r in csv.DictReader(log.open(encoding="utf-8", newline="")) if r["result"] != "sending"]
    assert rows[0]["date"] == expected and rows[0]["event_type"] == "ops_queue_corrupt"


def test_d1_unknown_event_alert_date_uses_eastern_day(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    pending.write_text(
        json.dumps({"date": "2026-12-07", "event_type": "not_a_known_event", "category": "ops"}) + "\n",
        encoding="utf-8",
    )
    now = dt.datetime.fromisoformat("2026-12-08T03:40:00+00:00")
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=lambda *_a: (True, 200, "ok"),
        now_fn=lambda: now,
    )
    rows = list(csv.DictReader(log.open(encoding="utf-8", newline="")))
    assert result["sent"] == 1
    assert any(row["event_type"] == "ops_unknown_event" and row["date"] == "2026-12-07" for row in rows)


def test_d2_same_day_same_ops_type_preserves_each_distinct_reason(tmp_path):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    notify.append_pending_events(
        pending,
        [
            notify.make_ops_event("2026-12-07", "ops_compute_failed", "configuration error"),
            notify.make_ops_event("2026-12-07", "ops_compute_failed", "W prime failed"),
        ],
        now=now,
    )
    bodies = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), effective_mode="shadow",
        poster=lambda _u, _t, body, _p, _to: (bodies.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert result["sent"] == 1
    assert len(bodies) == 1 and "configuration error" in bodies[0] and "W prime failed" in bodies[0]
    rows = [r for r in csv.DictReader(log.open(encoding="utf-8", newline="")) if r["result"] != "sending"]
    assert len(rows) == 2 and rows[0].get("event_key") != rows[1].get("event_key")


def test_d3_notify_log_append_fsyncs_before_return(tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(notify.os, "fsync", lambda fd: calls.append(fd))
    log = tmp_path / "notify_log.csv"
    notify.append_notify_log(
        log,
        [{"date": "2026-12-07", "event_type": "ops_compute_failed", "attempt": "1", "result": "ok"}],
    )
    assert calls
    assert log.read_bytes().endswith(b"\n")


def test_d4_calendar_error_waits_for_run_lock_before_queue_or_send(tmp_path, monkeypatch):
    fwd_dir = tmp_path / "forward"
    shadow_dir = tmp_path / "shadow"
    calls = {"lock": 0, "post": 0}

    class BusyLock:
        def __init__(self, _path):
            pass

        def acquire_status(self):
            calls["lock"] += 1
            return "busy", "held"

        def release(self):
            pass

    monkeypatch.setattr(run, "NonBlockingLock", BusyLock)
    monkeypatch.setattr(
        state,
        "load_recorder_calendar_checked",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("calendar failure")),
    )
    result = run.run_early(
        _config(tmp_path, EARLY_MODE="shadow"), fwd_data_dir=fwd_dir,
        target_date="2026-12-07", shadow_dir=shadow_dir,
        poster=lambda *_a: (calls.__setitem__("post", calls["post"] + 1) or (True, 200, "ok")),
        env=make_env(fwd_dir),
    )
    assert result["status"] == "calendar_error" and result["exit_code"] == 1
    assert calls == {"lock": 1, "post": 0}
    assert not (shadow_dir / "shadow_test" / "pending_events.jsonl").exists()


def test_d5_late_notify_reports_non_delivery_as_exit_one(tmp_path):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    shadow_dir = tmp_path / "shadow"
    pending = shadow_dir / "shadow_test" / "pending_events.jsonl"
    notify.append_pending_events(
        pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "still failed")], now=now
    )
    attempts = []
    result = late.run_late_notify(
        _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(shadow_dir)),
        shadow_dir=shadow_dir,
        poster=lambda *_a: (attempts.append(1), (False, 503, "http_503"))[1],
        now_fn=lambda: now,
    )
    assert result["exit_code"] == 1 and attempts


def test_d6_http_429_honors_cooldown_without_immediate_retry(tmp_path):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    notify.append_pending_events(
        pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "429 case")], now=now
    )
    attempts = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), effective_mode="shadow",
        poster=lambda *_a: (attempts.append(1), (False, 429, "retry-after=120"))[1],
        now_fn=lambda: now,
    )
    assert result["attempts"] == 1 and len(attempts) == 1


def test_d2_sequential_reason_and_duplicate_reason_use_event_key(tmp_path):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    calls = []
    poster = lambda _u, _t, body, _p, _to: (calls.append(body), (True, 200, "ok"))[1]
    first = notify.make_ops_event("2026-12-07", "ops_compute_failed", "configuration error")
    notify.append_pending_events(pending, [first], now=now)
    notify.flush_pending_notifications(pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now)
    second = notify.make_ops_event("2026-12-07", "ops_compute_failed", "W prime failed")
    notify.append_pending_events(pending, [second, second], now=now + dt.timedelta(minutes=1))
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=poster,
        now_fn=lambda: now + dt.timedelta(minutes=1),
    )
    assert result["sent"] == 1 and len(calls) == 2
    assert "W prime failed" in calls[-1]
    rows = [r for r in csv.DictReader(log.open(encoding="utf-8", newline="")) if r["result"] == "ok"]
    assert {r["event_key"] for r in rows} == {notify.event_key(first), notify.event_key(second)}


def test_d2_market_event_dedupes_across_morning_and_evening(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    event = {"date": "2026-12-07", "event_type": "red_on", "category": "market", "public_state": None}
    notify.append_pending_events(pending, [event], now=dt.datetime.fromisoformat("2026-12-07T13:00:00+00:00"))
    calls = []
    cfg = _config(tmp_path, NOTIFY_ENABLED=True)
    poster = lambda *_a: (calls.append(1), (True, 200, "ok"))[1]
    notify.flush_pending_notifications(pending, log, cfg, "live", poster=poster)
    notify.append_pending_events(pending, [event], now=dt.datetime.fromisoformat("2026-12-07T22:00:00+00:00"))
    notify.flush_pending_notifications(pending, log, cfg, "live", poster=poster)
    assert len(calls) == 1


def test_d2_legacy_eight_column_ok_confirms_only_prior_queue_rows(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    header = notify.LEGACY_NOTIFY_LOG_FIELDS
    old = ["2026-12-07", "ops_compute_failed", "1", "2026-12-07T22:00:00+00:00", "2026-12-07T22:00:00+00:00", "ok", "200", "ok"]
    with log.open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(header)
        writer.writerow(old)
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    old_event = notify.make_ops_event("2026-12-07", "ops_compute_failed", "old reason")
    notify.append_pending_events(pending, [old_event], now=dt.datetime.fromisoformat("2026-12-07T21:00:00+00:00"))
    calls = []
    poster = lambda *_a: (calls.append(1), (True, 200, "ok"))[1]
    notify.flush_pending_notifications(pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now)
    new_event = notify.make_ops_event("2026-12-07", "ops_compute_failed", "new reason")
    notify.append_pending_events(pending, [new_event], now=dt.datetime.fromisoformat("2026-12-07T23:01:00+00:00"))
    notify.flush_pending_notifications(pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now)
    assert len(calls) == 1
    assert log.read_text(encoding="utf-8").splitlines()[0].split(",") == header


def test_d3_mixed_log_columns_bad_middle_line_and_local_alert(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    old_header = ",".join(notify.LEGACY_NOTIFY_LOG_FIELDS)
    old_row = "2026-12-07,ops_compute_failed,1,2026-12-07T22:00:00+00:00,,failed,503,http_503"
    new_row = "2026-12-07,ops_compute_failed,2,2026-12-07T22:01:00+00:00,,failed,503,http_503,ops:2026-12-07:ops_compute_failed:1234567890abcdef"
    log.write_text(old_header + "\n" + old_row + "\na,b,c\n" + new_row + "\n", encoding="utf-8")
    notify.append_pending_events(
        pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "retry after bad row")],
        now=dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (True, 200, "ok"),
        now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    assert result["log_bad_lines"] == 1
    assert (tmp_path / "ops_alerts.jsonl").exists()
    rows, bad, tail = notify._decode_notify_log(log)
    assert bad == 1 and not tail
    assert rows[0]["result"] == "failed" and rows[1]["event_key"].startswith("ops:")


def test_d3_log_tail_is_quarantined_before_new_complete_row(tmp_path):
    log = tmp_path / "notify_log.csv"
    header = ",".join(notify.LEGACY_NOTIFY_LOG_FIELDS).encode()
    valid = b"2026-12-07,ops_compute_failed,1,2026-12-07T22:00:00+00:00,,failed,503,http_503\n"
    tail = b"2026-12-07,ops_compute_failed,2,partially-written,ok"
    log.write_bytes(header + b"\n" + valid + tail)
    notify.append_notify_log(log, [{"date": "2026-12-07", "event_type": "ops_compute_failed", "result": "failed", "event_key": "ops:k"}])
    corrupt = json.loads((tmp_path / "notify_log.corrupt.jsonl").read_text(encoding="utf-8").splitlines()[0])
    assert corrupt["raw_base64"] and corrupt["sha256"] == hashlib.sha256(tail).hexdigest()
    raw = log.read_bytes()
    assert raw.startswith(header + b"\n" + valid)
    assert raw.endswith(b"\r\n") and raw.count(b"\n") == 3


@pytest.mark.parametrize("mode, expected_dir", [("live", ""), ("shadow", "shadow_test")])
def test_d4_calendar_error_queues_under_lock_in_resolved_mode(tmp_path, monkeypatch, mode, expected_dir):
    root = tmp_path / "shadow"
    lock_state = {"held": False}

    class FakeLock:
        def __init__(self, _path):
            pass

        def acquire_status(self):
            lock_state["held"] = True
            return "acquired", "ok"

        def release(self):
            lock_state["held"] = False

    class FakeDecision:
        effective_mode = mode
        reason = "test"
        alert_message = None

    monkeypatch.setattr(run, "NonBlockingLock", FakeLock)
    monkeypatch.setattr(run, "entry_self_check", lambda *_a, **_kw: (False, "calendar_load_error:bad", None))
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: FakeDecision())
    def poster(*_args):
        assert lock_state["held"] is False
        return True, 200, "ok"

    result = run.run_early(
        _config(tmp_path), fwd_data_dir=tmp_path / "forward", target_date="2026-12-07",
        shadow_dir=root, env=make_env(tmp_path / "forward"),
        poster=poster,
    )
    expected = root / expected_dir / "pending_events.jsonl"
    other = root / ("shadow_test" if expected_dir == "" else "pending_events.jsonl")
    assert result["exit_code"] == 1 and expected.exists()
    assert lock_state["held"] is False
    assert len(notify.read_pending_events(expected)) == 1
    assert not other.exists()


@pytest.mark.parametrize("lock_result, expected_code", [("busy", 1), ("missing", 75), ("error", 1)])
def test_d4_calendar_error_lock_failure_never_queues_or_sends(tmp_path, monkeypatch, lock_result, expected_code):
    class FakeLock:
        def __init__(self, _path):
            pass

        def acquire_status(self):
            return lock_result, "lock failure"

    monkeypatch.setattr(run, "NonBlockingLock", FakeLock)
    monkeypatch.setattr(run, "entry_self_check", lambda *_a, **_kw: (False, "calendar_load_error:bad", None))
    calls = []
    result = run.run_early(
        _config(tmp_path), fwd_data_dir=tmp_path / "forward", target_date="2026-12-07",
        shadow_dir=tmp_path / "shadow", env=make_env(tmp_path / "forward"),
        poster=lambda *_a: (calls.append(1), (True, 200, "ok"))[1],
    )
    assert result["exit_code"] == expected_code and result["status"] == "calendar_error"
    assert not calls and not (tmp_path / "shadow").exists()


def test_d5_shadow_checks_formal_ops_but_blocks_formal_market(tmp_path):
    root = tmp_path / "shadow"
    pending = root / "pending_events.jsonl"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [
        notify.make_ops_event("2026-12-07", "ops_compute_failed", "formal pending"),
        {"date": "2026-12-07", "event_type": "red_on", "category": "market", "public_state": None},
    ], now=now)
    bodies = []
    result = notify.flush_all_queues(
        root, "shadow", _config(tmp_path, NOTIFY_ENABLED=True),
        poster=lambda _u, _t, body, _p, _to: (bodies.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert result["sent"] == 1 and len(bodies) == 1
    assert "formal pending" in bodies[0] and "red_on" not in bodies[0]


def test_d5_flush_all_skips_missing_other_directory_without_creating_it(tmp_path):
    root = tmp_path / "missing-shadow-root"
    result = notify.flush_all_queues(root, "live", _config(tmp_path))
    assert result["sent"] == 0 and not root.exists()


def test_d5_live_sends_live_market_and_shadow_ops_in_order(tmp_path):
    root = tmp_path / "shadow"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(
        root / "pending_events.jsonl",
        [{"date": "2026-12-07", "event_type": "red_on", "category": "market", "public_state": None}],
        now=now,
    )
    notify.append_pending_events(
        root / "shadow_test" / "pending_events.jsonl",
        [notify.make_ops_event("2026-12-07", "ops_compute_failed", "shadow ops")], now=now,
    )
    bodies = []
    result = notify.flush_all_queues(
        root, "live", _config(tmp_path, NOTIFY_ENABLED=True),
        poster=lambda _u, _t, body, _p, _to: (bodies.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert result["sent"] == 2 and len(bodies) == 2
    assert "red_on" not in bodies[1] and "shadow ops" in bodies[1]


@pytest.mark.parametrize("outcome, expected_code", [(200, 0), (503, 1), (None, 0)])
def test_d5_late_notify_exit_reflects_delivery_outcome(tmp_path, monkeypatch, outcome, expected_code):
    root = tmp_path / "shadow"

    class Calendar:
        def report_closure_problems(self):
            return []

    monkeypatch.setattr(state, "RunCalendar", lambda *_a, **_kw: Calendar())
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: SimpleNamespace(effective_mode="shadow"))
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    if outcome is not None:
        notify.append_pending_events(
            root / "shadow_test" / "pending_events.jsonl",
            [notify.make_ops_event("2026-12-07", "ops_compute_failed", "late result")], now=now,
        )
    calls = []

    def poster(*_args):
        calls.append(1)
        return True, 200, "ok" if outcome == 200 else (False, 503, "http_503")

    if outcome == 503:
        poster = lambda *_args: (calls.append(1), (False, 503, "http_503"))[1]
    result = late.run_late_notify(
        _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root)), shadow_dir=root,
        poster=poster, now_fn=lambda: now,
    )
    assert result["exit_code"] == expected_code
    assert bool(calls) is (outcome is not None)


def test_d5_late_notify_missing_endpoint_returns_one(tmp_path, monkeypatch):
    class Calendar:
        def report_closure_problems(self):
            return []

    monkeypatch.setattr(state, "RunCalendar", lambda *_a, **_kw: Calendar())
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: SimpleNamespace(effective_mode="shadow"))
    root = tmp_path / "shadow"
    notify.append_pending_events(
        root / "shadow_test" / "pending_events.jsonl",
        [notify.make_ops_event("2026-12-07", "ops_compute_failed", "no endpoint")],
        now=dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    cfg = _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root))
    cfg.pop("ntfy_url")
    result = late.run_late_notify(cfg, shadow_dir=root, now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"))
    assert result["exit_code"] == 1 and result["notify"]["skipped_no_endpoint"] == 1


@pytest.mark.parametrize(
    "retry_after, expected",
    [("120", 120), ("abc", 3600), (None, 3600), ("999999999", 86400),
     ("Wed, 07 Dec 2026 23:02:00 GMT", 120)],
)
def test_d6_retry_after_parsing_clamps_and_defaults(retry_after, expected):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    assert notify._retry_after_seconds(retry_after, now=now) == expected


def test_d6_cooldown_blocks_both_directories_until_expiry(tmp_path):
    root = tmp_path / "shadow"
    pending = root / "shadow_test" / "pending_events.jsonl"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "cooldown")], now=now)
    calls = []
    poster = lambda *_a: (calls.append(1), (False, 429, "retry_after_seconds=120"))[1]
    notify.flush_all_queues(root, "shadow", _config(tmp_path), poster=poster, now_fn=lambda: now)
    result_119 = notify.flush_all_queues(
        root, "shadow", _config(tmp_path), poster=poster, now_fn=lambda: now + dt.timedelta(seconds=119)
    )
    assert result_119["cooldown_active"] and len(calls) == 1
    result_121 = notify.flush_all_queues(
        root, "shadow", _config(tmp_path), poster=lambda *_a: (calls.append(1), (True, 200, "ok"))[1],
        now_fn=lambda: now + dt.timedelta(seconds=121),
    )
    assert result_121["sent"] == 1 and len(calls) == 2


def test_d6_invalid_cooldown_fails_closed_with_local_alert(tmp_path):
    root = tmp_path / "shadow"
    directory = root / "shadow_test"
    directory.mkdir(parents=True)
    log = directory / "notify_log.csv"
    log.write_text(
        ",".join(notify.NOTIFY_LOG_FIELDS) + "\n"
        "2026-12-07,ops_compute_failed,1,2026-12-07T23:00:00+00:00,,failed,429,http_429:cooldown_until=bad,ops:key\n",
        encoding="utf-8",
    )
    calls = []
    result = notify.flush_all_queues(
        root, "shadow", _config(tmp_path), poster=lambda *_a: calls.append(1),
        now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    assert result["cooldown_invalid"] and not calls
    assert (directory / "ops_alerts.jsonl").exists()


@pytest.mark.parametrize("mode, first_dir, second_dir", [
    ("live", "", "shadow_test"), ("shadow", "shadow_test", ""),
])
def test_d6_429_in_first_directory_stops_second_directory(tmp_path, mode, first_dir, second_dir):
    root = tmp_path / "shadow"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    first = root / first_dir / "pending_events.jsonl"
    second = root / second_dir / "pending_events.jsonl"
    for path, note in ((first, "first"), (second, "second")):
        notify.append_pending_events(path, [notify.make_ops_event("2026-12-07", "ops_compute_failed", note)], now=now)
    calls = []
    result = notify.flush_all_queues(
        root, mode, _config(tmp_path),
        poster=lambda *_a: (calls.append(1), (False, 429, "retry_after_seconds=120"))[1],
        now_fn=lambda: now,
    )
    assert result["cooldown_active"] and len(calls) == 1


def test_d6_sending_log_failure_prevents_request_and_is_not_unknown(tmp_path, monkeypatch):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "disk")], now=now)
    original = notify.append_notify_log

    def fail_sending(path, rows):
        if any(row.get("result") == "sending" for row in rows):
            raise OSError("synthetic")
        original(path, rows)

    monkeypatch.setattr(notify, "append_notify_log", fail_sending)
    calls = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=lambda *_a: (calls.append(1), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert result["log_write_failed"] and not calls
    assert (tmp_path / "ops_alerts.jsonl").exists()
    monkeypatch.setattr(notify, "append_notify_log", original)
    recovered = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=lambda *_a: (calls.append(1), (True, 200, "ok"))[1],
        now_fn=lambda: now,
    )
    assert recovered["sent"] == 1 and len(calls) == 1
    assert not any(r["event_type"] == "ops_delivery_unknown" for r in csv.DictReader(log.open(encoding="utf-8")))


def test_d6_sending_log_failure_makes_late_notify_exit_one(tmp_path, monkeypatch):
    class Calendar:
        def report_closure_problems(self):
            return []

    from types import SimpleNamespace
    monkeypatch.setattr(state, "RunCalendar", lambda *_a, **_kw: Calendar())
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: SimpleNamespace(effective_mode="shadow"))
    root = tmp_path / "shadow"
    pending = root / "shadow_test" / "pending_events.jsonl"
    notify.append_pending_events(
        pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "sending failure")],
        now=dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    monkeypatch.setattr(notify, "append_notify_log", lambda *_a, **_kw: (_ for _ in ()).throw(OSError("disk")))
    requests = []
    result = late.run_late_notify(
        _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root)), shadow_dir=root,
        poster=lambda *_a: (requests.append(1), (True, 200, "ok"))[1],
        now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    assert result["exit_code"] == 1 and result["notify"]["log_write_failed"] and not requests


@pytest.mark.parametrize("status", [200, 429])
def test_d6_result_log_failure_marks_unknown_once_and_never_resends_original(tmp_path, monkeypatch, status):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    original_event = notify.make_ops_event("2026-12-07", "ops_compute_failed", "result log failure")
    notify.append_pending_events(pending, [original_event], now=now)
    original = notify.append_notify_log

    def fail_result(path, rows):
        if rows and rows[0].get("result") in {"ok", "failed", "unknown"}:
            raise OSError("synthetic")
        original(path, rows)

    monkeypatch.setattr(notify, "append_notify_log", fail_result)
    calls = []
    notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (calls.append("original"), (status == 200, status, "ok" if status == 200 else "retry_after_seconds=120"))[1],
        now_fn=lambda: now,
    )
    assert calls == ["original"]
    monkeypatch.setattr(notify, "append_notify_log", original)
    second_calls = []
    second = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda _u, _t, body, _p, _to: (second_calls.append(body), (True, 200, "ok"))[1],
        now_fn=lambda: now + dt.timedelta(minutes=2),
    )
    assert second["unknown_new"] == 1 and len(second_calls) == 1
    assert "投递结果未知" in second_calls[0] and notify.event_key(original_event) in second_calls[0]
    third_calls = []
    third = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (third_calls.append(1), (True, 200, "ok"))[1],
        now_fn=lambda: now + dt.timedelta(minutes=3),
    )
    assert not third_calls and third["unknown_new"] == 0
    rows = list(csv.DictReader(log.open(encoding="utf-8")))
    assert sum(r["event_key"] == notify.event_key(original_event) and r["result"] == "ok" for r in rows) == 0


@pytest.mark.parametrize("kind", ["dns", "refused", "connect_timeout"])
def test_d6_not_sent_failures_retry_four_times_without_unknown(tmp_path, monkeypatch, kind):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", kind)], now=now)
    monkeypatch.setattr(notify.time, "sleep", lambda _seconds: None)
    calls = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (calls.append(1), (False, None, f"not_sent:{kind}"))[1],
        now_fn=lambda: now,
    )
    rows = list(csv.DictReader(log.open(encoding="utf-8")))
    assert result["attempts"] == 4 and len(calls) == 4
    assert [r["result"] for r in rows if r["result"] != "sending"] == ["failed"] * 4
    assert not any(r["event_type"] == "ops_delivery_unknown" for r in rows)
    assert (tmp_path / "ops_alerts.jsonl").exists()


def test_d6_not_sent_retry_delays_are_one_three_seven(tmp_path, monkeypatch):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "delay")], now=now)
    delays = []
    monkeypatch.setattr(notify.time, "sleep", delays.append)
    notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (False, None, "not_sent:ConnectionRefusedError"),
        now_fn=lambda: now,
    )
    assert delays == [1, 3, 7]


@pytest.mark.parametrize("failure", ["read_timeout", "disconnect", "killed_process"])
def test_d6_unknown_transport_restart_twice_sends_original_once_and_one_alert(tmp_path, failure):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    event = notify.make_ops_event("2026-12-07", "ops_compute_failed", f"unknown {failure}")
    notify.append_pending_events(pending, [event], now=now)
    originals = []
    alerts = []

    def post(_u, _title, body, _priority, _timeout):
        if "ops_delivery_unknown" in body or "投递结果未知" in body:
            alerts.append(body)
            return True, 200, "ok"
        originals.append(body)
        if failure == "killed_process":
            raise SystemExit(9)
        detail = "unknown:ReadTimeout" if failure == "read_timeout" else "unknown:RemoteDisconnected"
        return False, None, detail

    if failure == "killed_process":
        with pytest.raises(SystemExit):
            notify.flush_pending_notifications(pending, log, _config(tmp_path), "shadow", poster=post, now_fn=lambda: now)
    else:
        notify.flush_pending_notifications(pending, log, _config(tmp_path), "shadow", poster=post, now_fn=lambda: now)
    notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=post, now_fn=lambda: now + dt.timedelta(minutes=1),
    )
    notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=post, now_fn=lambda: now + dt.timedelta(minutes=2),
    )
    assert len(originals) == 1 and len(alerts) == 1
    assert notify.event_key(event) in alerts[0]
    local_records = [
        json.loads(line)
        for line in (tmp_path / "ops_alerts.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    local_alerts = [
        item for item in local_records
        if item.get("event_type") == "ops_delivery_unknown"
        and notify.event_key(event) in item.get("detail", "")
    ]
    assert len(local_alerts) == 1


def test_d6_cooldown_record_write_failure_stops_and_alerts(tmp_path, monkeypatch):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "429 disk")], now=now)
    original = notify.append_notify_log

    def fail_cooldown(path, rows):
        if rows and str(rows[0].get("detail", "")).startswith("http_429:cooldown_until="):
            raise OSError("cooldown record write failed")
        original(path, rows)

    monkeypatch.setattr(notify, "append_notify_log", fail_cooldown)
    calls = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (calls.append(1), (False, 429, "retry_after_seconds=120"))[1],
        now_fn=lambda: now,
    )
    assert result["log_write_failed"] and len(calls) == 1
    assert (tmp_path / "ops_alerts.jsonl").exists()


@pytest.mark.parametrize("status", [200, 429])
def test_d6_local_alert_write_failure_sets_log_failure_and_late_exit_one(tmp_path, monkeypatch, status):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "alert disk")], now=now)
    original_append = notify.append_notify_log
    def fail_result(path, rows):
        if rows and rows[0].get("result") in {"ok", "failed"}:
            raise OSError("result write failed")
        original_append(path, rows)

    monkeypatch.setattr(notify, "append_notify_log", fail_result)
    monkeypatch.setattr(notify, "_append_local_ops_alert", lambda *_a, **_kw: False)
    first = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (status == 200, status, "ok" if status == 200 else "retry_after_seconds=120"),
        now_fn=lambda: now,
    )
    assert first["log_write_failed"] and first["local_ops_alert_write_failed"]

    class Calendar:
        def report_closure_problems(self):
            return []

    from types import SimpleNamespace
    monkeypatch.setattr(state, "RunCalendar", lambda *_a, **_kw: Calendar())
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: SimpleNamespace(effective_mode="shadow"))
    result = late.run_late_notify(
        _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(tmp_path)),
        shadow_dir=tmp_path, poster=lambda *_a: (False, 503, "http_503"), now_fn=lambda: now,
    )
    assert result["exit_code"] == 1 and result["notify"]["log_write_failed"]


def test_d6_http_status_overrides_poster_boolean_and_missing_status_is_unknown(tmp_path):
    for status, boolean in ((500, True), (None, True)):
        case_dir = tmp_path / str(status)
        pending = case_dir / "pending_events.jsonl"
        log = case_dir / "notify_log.csv"
        notify.append_pending_events(
            pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", f"status {status}")],
            now=dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
        )
        calls = []
        notify.flush_pending_notifications(
            pending, log, _config(case_dir), "shadow",
            poster=lambda _u, _t, body, _p, _to: (calls.append(body), (boolean, status, "ok"))[1],
            now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
        )
        rows = list(csv.DictReader(log.open(encoding="utf-8")))
        original = [r for r in rows if r["event_type"] == "ops_compute_failed" and r["result"] != "sending"]
        assert original[0]["result"] == ("unknown" if status is None else "failed")
        assert original[0]["result"] != "ok"


def test_d6_third_not_sent_attempt_can_connect_and_succeed(tmp_path, monkeypatch):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "recover")], now=now)
    monkeypatch.setattr(notify.time, "sleep", lambda _seconds: None)
    outcomes = iter([(False, None, "not_sent:ConnectionRefusedError")] * 2 + [(True, 200, "ok")])
    calls = []
    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow",
        poster=lambda *_a: (calls.append(1), next(outcomes))[1], now_fn=lambda: now,
    )
    assert result["sent"] == 1 and result["attempts"] == 3 and len(calls) == 3
    assert not (tmp_path / "ops_alerts.jsonl").exists()


def test_d6_two_unknown_reasons_get_distinct_delivery_alerts(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    events = [
        notify.make_ops_event("2026-12-07", "ops_compute_failed", "first reason"),
        notify.make_ops_event("2026-12-07", "ops_compute_failed", "second reason"),
    ]
    notify.append_pending_events(pending, events, now=now)
    bodies = []

    def poster(_u, _t, body, _p, _to):
        bodies.append(body)
        if "first reason" in body or "second reason" in body:
            return False, None, "unknown:ReadTimeout"
        return True, 200, "ok"

    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now,
    )
    alerts = [body for body in bodies if "投递结果未知" in body]
    assert result["unknown_new"] == 2 and len(alerts) == 2
    assert all(event_key in "\n".join(alerts) for event_key in map(notify.event_key, events))


def test_d6_default_transport_marks_connect_failure_not_sent_and_read_timeout_unknown(monkeypatch):
    monkeypatch.setattr(
        notify, "build_opener",
        lambda *handlers: urllib_build_opener(ProxyHandler({}), *handlers),
    )
    sock = socket.socket()
    sock.bind(("localhost", 0))
    unused_port = sock.getsockname()[1]
    sock.close()
    refused = notify._default_ntfy_post(
        f"http://localhost:{unused_port}/topic", "title", "body", "default", timeout=0.1
    )
    assert refused[1] is None and refused[2].startswith("not_sent:")

    class SlowHandler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            time.sleep(0.1)
            try:
                self.send_response(200)
                self.end_headers()
            except OSError:
                pass

        def log_message(self, *_args):
            pass

    server = http.server.ThreadingHTTPServer(("localhost", 0), SlowHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        unknown = notify._default_ntfy_post(
            f"http://localhost:{server.server_port}/topic", "title", "body", "default", timeout=0.01
        )
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
    assert unknown[1] is None and unknown[2].startswith("unknown:")


def test_r1_mixed_unknown_group_checks_each_event_individually(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    unknown_alert = notify.make_ops_event("2026-12-07", "ops_delivery_unknown", "prior delivery unknown")
    compute_event = notify.make_ops_event("2026-12-07", "ops_compute_failed", "second group member")
    notify.append_pending_events(pending, [unknown_alert, compute_event], now=now)
    alert_bodies = []

    def poster(_u, _title, body, _priority, _timeout):
        if "当日计算失败" in body:
            return False, None, "unknown:ReadTimeout"
        alert_bodies.append(body)
        return True, 200, "ok"

    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now,
    )
    local = [json.loads(line) for line in (tmp_path / "ops_alerts.jsonl").read_text(encoding="utf-8").splitlines()]
    assert result["unknown_new"] == 2
    assert any(notify.event_key(compute_event) in body for body in alert_bodies)
    assert any(r["event_type"] == "ops_delivery_unknown" for r in local)


def test_r1_generated_unknown_event_with_unknown_result_is_not_resent(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    pending.write_text(
        json.dumps({"date": "2026-12-07", "event_type": "unrecognized", "category": "ops"}) + "\n",
        encoding="utf-8",
    )
    original_calls = []

    def poster(_u, _title, body, _priority, _timeout):
        if "检测到 1 条未知事件类型" in body:
            original_calls.append(body)
            return False, None, "unknown:ReadTimeout"
        return True, 200, "ok"

    first = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now,
    )
    calls_before_restart = len(original_calls)
    assert first["unknown_new"] == 1 and calls_before_restart == 1
    local_alerts = tmp_path / "ops_alerts.jsonl"
    original_alert_bytes = local_alerts.read_bytes()
    for minute in (1, 2):
        restarted = notify.flush_pending_notifications(
            pending, log, _config(tmp_path), "shadow", poster=poster,
            now_fn=lambda minute=minute: now + dt.timedelta(minutes=minute),
        )
        assert restarted["attempts"] == 0
        assert restarted["unknown_new"] == 0
        assert len(original_calls) == 1
        assert local_alerts.read_bytes() == original_alert_bytes


@pytest.mark.parametrize("later_failure", ["429", "log_write"])
def test_r1_unknown_is_counted_and_alerted_before_later_group_failure(tmp_path, monkeypatch, later_failure):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    first_event = notify.make_ops_event("2026-12-07", "ops_compute_failed", "first unknown")
    later_event = notify.make_ops_event("2026-12-08", "ops_compute_failed", "later event")
    notify.append_pending_events(pending, [first_event, later_event], now=now)
    original_append = notify.append_notify_log

    def append_with_later_failure(path, rows):
        if later_failure == "log_write" and rows and rows[0].get("date") == "2026-12-08" and rows[0].get("result") != "sending":
            raise OSError("result log failed")
        original_append(path, rows)

    monkeypatch.setattr(notify, "append_notify_log", append_with_later_failure)
    call_index = {"n": 0}

    def poster(*_args):
        call_index["n"] += 1
        if call_index["n"] == 1:
            return False, None, "unknown:ReadTimeout"
        if later_failure == "429":
            return False, 429, "retry_after_seconds=120"
        return True, 200, "ok"

    result = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=poster, now_fn=lambda: now,
    )
    local_path = tmp_path / "ops_alerts.jsonl"
    assert result["unknown_new"] == 1
    assert local_path.exists()
    assert any(notify.event_key(first_event) in local_path.read_text(encoding="utf-8") for _ in [0])


def test_b01_late_unknown_alert_failure_is_reported_until_recovery(tmp_path, monkeypatch):
    class Calendar:
        def report_closure_problems(self):
            return []

    monkeypatch.setattr(state, "RunCalendar", lambda *_a, **_kw: Calendar())
    monkeypatch.setattr(state, "resolve_effective_mode", lambda *_a, **_kw: SimpleNamespace(effective_mode="shadow"))
    root = tmp_path / "shadow"
    pending = root / "shadow_test" / "pending_events.jsonl"
    log = root / "shadow_test" / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    original = notify.make_ops_event("2026-12-07", "ops_compute_failed", "original event")
    notify.append_pending_events(
        pending, [original], now=now,
    )
    notify.append_notify_log(
        log,
        [{
            "date": original["date"], "event_type": original["event_type"], "attempt": "1",
            "attempted_at": now.isoformat(), "acked_at": "", "result": "unknown",
            "http_status": "", "detail": "unknown:ReadTimeout", "event_key": notify.event_key(original),
        }],
    )
    alert_attempts = []
    recovered = {"value": False}

    def poster(_url, _title, body, _priority, _timeout):
        if "通知投递结果未知" in body:
            alert_attempts.append(body)
            if recovered["value"]:
                return True, 200, "ok"
            return False, 503, "http_503"
        raise AssertionError("already unknown original event must not be resent")

    results = []
    for index in range(3):
        results.append(
            late.run_late_notify(
                _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root)),
                shadow_dir=root, poster=poster, now_fn=lambda index=index: now + dt.timedelta(minutes=index),
            )
        )
    recovered["value"] = True
    results.extend([
        late.run_late_notify(
            _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root)),
            shadow_dir=root, poster=poster, now_fn=lambda: now + dt.timedelta(minutes=3),
        ),
        late.run_late_notify(
            _config(tmp_path, EARLY_MODE="shadow", shadow_dir=str(root)),
            shadow_dir=root, poster=poster, now_fn=lambda: now + dt.timedelta(minutes=4),
        ),
    ])
    assert [result["exit_code"] for result in results] == [1, 1, 1, 0, 0]
    assert [result["notify"]["failed"] for result in results[:3]] == [1, 1, 1]
    assert results[3]["notify"]["sent"] == 1
    assert results[4]["notify"]["attempts"] == 0
    assert len(alert_attempts) == 13


def test_n05_dynamic_unknown_alert_is_deduplicated_after_two_restarts(tmp_path):
    pending = tmp_path / "pending_events.jsonl"
    log = tmp_path / "notify_log.csv"
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    original = notify.make_ops_event("2026-12-07", "ops_compute_failed", "unknown original")
    notify.append_pending_events(pending, [original], now=now)
    calls = []

    def unknown_poster(_url, _title, body, _priority, _timeout):
        calls.append(body)
        return False, None, "unknown:ReadTimeout"

    first = notify.flush_pending_notifications(
        pending, log, _config(tmp_path), "shadow", poster=unknown_poster, now_fn=lambda: now,
    )
    local_path = tmp_path / "ops_alerts.jsonl"
    before = local_path.read_bytes()
    for offset in (1, 2):
        result = notify.flush_pending_notifications(
            pending, log, _config(tmp_path), "shadow", poster=unknown_poster,
            now_fn=lambda offset=offset: now + dt.timedelta(minutes=offset),
        )
        assert result["attempts"] == 0 and result["unknown_new"] == 0
        assert len(calls) == 2
        assert local_path.read_bytes() == before
    assert first["unknown_new"] == 2


def test_r5_missing_response_status_is_unknown_not_success(monkeypatch):
    class Response:
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

    class Opener:
        def open(self, *_args, **_kwargs):
            return Response()

    monkeypatch.setattr(notify, "build_opener", lambda *_args: Opener())
    result = notify._default_ntfy_post("https://unit.test/topic", "title", "body", "default")
    assert result == (False, None, "unknown:missing_status")


def test_n1_empty_cooldown_is_invalid_and_returns_without_post(tmp_path):
    root = tmp_path / "shadow"
    directory = root / "shadow_test"
    directory.mkdir(parents=True)
    log = directory / "notify_log.csv"
    log.write_text(
        ",".join(notify.NOTIFY_LOG_FIELDS) + "\n"
        "2026-12-07,ops_compute_failed,1,2026-12-07T23:00:00+00:00,,failed,429,http_429:cooldown_until=,ops:key\n",
        encoding="utf-8",
    )
    calls = []
    result = notify.flush_all_queues(
        root, "shadow", _config(tmp_path), poster=lambda *_args: calls.append(1),
        now_fn=lambda: dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00"),
    )
    assert result["cooldown_invalid"] and not calls
    assert (directory / "ops_alerts.jsonl").exists()


@pytest.mark.parametrize("value", ["-1", "-120"])
def test_n2_negative_retry_after_uses_default(value):
    now = dt.datetime.fromisoformat("2026-12-07T23:00:00+00:00")
    assert notify._retry_after_seconds(value, now=now) == 3600
