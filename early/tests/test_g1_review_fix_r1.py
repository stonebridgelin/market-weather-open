"""G1 复审修复第 1 轮（ChatGPT 复审 B01、N01、N02、N03）回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import traceback

import pytest

from early import notify, run as early_run
from early.tests._helpers import (
    append_payload,
    append_wprime_main_row,
    write_topic_file,
)
from early.tests.test_g1_g2_deploy_gaps import _setup_live_env

SECRET = "CANARY_FULL_TOPIC_7788"
ERR = "主题文件不合规"


def _cfg(topic_file: str, **extra) -> dict:
    cfg = {
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": topic_file,
        "site_url": "https://example.invalid",
    }
    cfg.update(extra)
    return cfg


def _write_market_queue(path: Path, date: str = "2026-12-08") -> None:
    ev = {"date": date, "event_type": "red_on", "category": "market", "detail": "x"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8")


def _patch_topic_fd(monkeypatch, topic_path: str) -> dict:
    """只对主题文件的 fd 做打桩：记录 os.open 打开主题文件得到的 fd。"""
    real_open = os.open
    box: dict = {"fd": None}

    def fake_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(path) == topic_path:
            box["fd"] = fd
        return fd

    monkeypatch.setattr(notify.os, "open", fake_open)
    return box


def _assert_clean_exception(exc: BaseException, *forbidden: str) -> None:
    assert str(exc) == ERR
    assert exc.__cause__ is None
    assert exc.__context__ is None
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    for item in forbidden:
        assert item not in tb_text


# ---------------- B01：循环读取、长度核对 ----------------


def test_b01_short_reads_loop_to_eof_and_get_full_topic(tmp_path, monkeypatch):
    """每次 os.read 只返回 3 字节时，必须循环读到 EOF，得到完整主题与正确端点。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_read = os.read

    def short_read(fd, n):
        if fd == box["fd"]:
            return real_read(fd, min(n, 3))
        return real_read(fd, n)

    monkeypatch.setattr(notify.os, "read", short_read)
    endpoint, topic, _ = notify.validate_ntfy_endpoint(_cfg(topic_file))
    assert topic == SECRET
    assert endpoint == f"https://ntfy.sh/{SECRET}"


def test_b01_premature_eof_short_read_rejected_and_not_sent(tmp_path, monkeypatch):
    """读取提前结束（读到 3 字节后返回 EOF）：按主题文件不合规处理，不发送、不确认成功。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_read = os.read
    calls = {"n": 0}

    def early_eof_read(fd, n):
        if fd == box["fd"]:
            calls["n"] += 1
            return real_read(fd, 3) if calls["n"] == 1 else b""
        return real_read(fd, n)

    monkeypatch.setattr(notify.os, "read", early_eof_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    _assert_clean_exception(ei.value, SECRET, topic_file)

    sdir = tmp_path / "s"
    _write_market_queue(sdir / "pending_events.jsonl")
    calls["n"] = 0
    posted: list[str] = []
    res = notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=_cfg(topic_file, NOTIFY_ENABLED=True),
        effective_mode="live",
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
    )
    assert posted == []
    assert res["sent"] == 0
    assert res["endpoint_error"] == ERR
    assert notify.confirmed_event_keys(sdir / "notify_log.csv") == set()
    assert SECRET[:3] not in (sdir / "ops_alerts.jsonl").read_text(encoding="utf-8")


def test_b01_file_truncated_during_read_rejected_and_not_sent(tmp_path, monkeypatch):
    """读取过程中文件被截断：长度与 fstat 不一致，按不合规处理，不发送、不确认成功。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_read = os.read
    state = {"first": True}

    def truncating_read(fd, n):
        if fd == box["fd"]:
            chunk = real_read(fd, min(n, 3))
            if state["first"]:
                state["first"] = False
                os.truncate(topic_file, 3)
            return chunk
        return real_read(fd, n)

    monkeypatch.setattr(notify.os, "read", truncating_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    _assert_clean_exception(ei.value, SECRET, topic_file)

    # 重新写回完整内容，经完整发送流程再次截断
    write_topic_file(Path(topic_file), SECRET, mode=0o600)
    state["first"] = True
    sdir = tmp_path / "s"
    _write_market_queue(sdir / "pending_events.jsonl")
    posted: list[str] = []
    res = notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=_cfg(topic_file, NOTIFY_ENABLED=True),
        effective_mode="live",
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
    )
    assert posted == []
    assert res["sent"] == 0 and res["attempts"] == 0
    assert res["endpoint_error"] == ERR
    assert notify.confirmed_event_keys(sdir / "notify_log.csv") == set()


def test_b01_file_size_changed_after_read_rejected(tmp_path, monkeypatch):
    """读完后再次 fstat 发现文件大小变化（读取期间被追加）：按不合规处理。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_read = os.read

    def growing_read(fd, n):
        data = real_read(fd, n)
        if fd == box["fd"] and data == b"":
            with open(topic_file, "ab") as fh:
                fh.write(b"X")
        return data

    monkeypatch.setattr(notify.os, "read", growing_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    _assert_clean_exception(ei.value, SECRET, topic_file)


def test_b01_read_oserror_rejected(tmp_path, monkeypatch):
    """读取异常一律按不合规处理。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_read = os.read

    def bad_read(fd, n):
        if fd == box["fd"]:
            raise OSError(5, f"io error {topic_file} {SECRET}")
        return real_read(fd, n)

    monkeypatch.setattr(notify.os, "read", bad_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    _assert_clean_exception(ei.value, SECRET, topic_file)


# ---------------- N01：不保留异常链 ----------------


def test_n01_missing_file_traceback_has_no_path_and_no_chain(tmp_path):
    missing = str(tmp_path / "secret_dir_marker" / "topic_missing")
    with pytest.raises(notify.EndpointError) as ei:
        notify.validate_ntfy_endpoint(_cfg(missing))
    _assert_clean_exception(ei.value, missing, "secret_dir_marker", "FileNotFoundError")


def test_n01_invalid_utf8_traceback_has_no_content_and_no_chain(tmp_path):
    p = tmp_path / "topic_bad_utf8"
    p.write_bytes(SECRET.encode("ascii") + b"\xff\xfe\n")
    os.chmod(p, 0o600)
    with pytest.raises(notify.EndpointError) as ei:
        notify.validate_ntfy_endpoint(_cfg(str(p)))
    _assert_clean_exception(ei.value, SECRET, str(p), "UnicodeDecodeError")


# ---------------- N02：shadow + 通知开启 + 队列为空 ----------------


def test_n02_shadow_notify_enabled_missing_file_empty_queue_alerts_locally(tmp_path, capsys):
    sdir = tmp_path / "s"
    sdir.mkdir()
    missing = str(tmp_path / "missing_topic")
    posted: list[str] = []
    res = notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=_cfg(missing, NOTIFY_ENABLED=True),
        effective_mode="shadow",
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
    )
    err = capsys.readouterr().err
    assert posted == []
    assert res["groups"] == 0
    assert res["endpoint_error"] == ERR
    assert res["local_ops_alert"] == ERR
    alert_text = (sdir / "ops_alerts.jsonl").read_text(encoding="utf-8")
    assert ERR in alert_text and ERR in err
    assert missing not in alert_text and missing not in err


def test_n02_shadow_notify_enabled_valid_topic_still_blocks_market(tmp_path):
    """影子模式下即便通知开启、主题合规，仍禁止发送市场通知。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    sdir = tmp_path / "s"
    _write_market_queue(sdir / "pending_events.jsonl")
    posted: list[str] = []
    res = notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=_cfg(topic_file, NOTIFY_ENABLED=True),
        effective_mode="shadow",
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
    )
    assert posted == []
    assert res["sent"] == 0
    assert "endpoint_error" not in res
    assert not (sdir / "ops_alerts.jsonl").exists()


# ---------------- N03：close 失败、告警文件写入失败、计算不受影响 ----------------


def test_n03_close_failure_is_topic_file_error(tmp_path, monkeypatch):
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    box = _patch_topic_fd(monkeypatch, topic_file)
    real_close = os.close

    def bad_close(fd):
        real_close(fd)
        if fd == box["fd"]:
            raise OSError(9, f"close failed {topic_file}")

    monkeypatch.setattr(notify.os, "close", bad_close)
    with pytest.raises(notify.EndpointError) as ei:
        notify.validate_ntfy_endpoint(_cfg(topic_file))
    _assert_clean_exception(ei.value, SECRET, topic_file)


def test_n03_ops_alert_write_failure_falls_back_to_stderr(tmp_path, capsys):
    sdir = tmp_path / "s"
    sdir.mkdir()
    (sdir / "ops_alerts.jsonl").mkdir()  # 使追加写入失败
    missing = str(tmp_path / "missing_topic")
    _write_market_queue(sdir / "pending_events.jsonl")
    res = notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=_cfg(missing, NOTIFY_ENABLED=True),
        effective_mode="live",
        poster=lambda *_: (True, 200, "ok"),
    )
    err = capsys.readouterr().err
    assert res["sent"] == 0
    assert res["local_ops_alert"] == ERR
    assert res["local_ops_alert_write_failed"] is True
    assert f"WARNING: 本地运维告警：{ERR}" in err
    assert "WARNING: 本地运维告警文件写入失败" in err
    assert missing not in err


def test_n03_notify_config_faults_do_not_change_compute_and_shadow_records(tmp_path, monkeypatch, capsys):
    """主题文件 close 失败且告警文件不可写时，run_early 计算与影子记录照常完成，退出码为 0。"""
    topic_file = write_topic_file(tmp_path / "topic", SECRET, mode=0o600)
    fwd_dir, sdir, lock_file, env, cfg = _setup_live_env(tmp_path, topic_file=topic_file, notify_enabled=True)
    (sdir / "ops_alerts.jsonl").mkdir(parents=True)
    wdir = fwd_dir / "wprime"
    append_payload(fwd_dir, "2026-12-07")
    append_wprime_main_row(wdir, "2026-12-07", W_prime=0, L1=0, L2=0, L3=0, G2=0)
    append_payload(fwd_dir, "2026-12-08")

    box = _patch_topic_fd(monkeypatch, topic_file)
    real_close = os.close

    def bad_close(fd):
        real_close(fd)
        if fd == box["fd"]:
            box["fd"] = None
            raise OSError(9, "close failed")

    monkeypatch.setattr(notify.os, "close", bad_close)

    def runner(target_wdir: Path, isolated: bool):
        append_wprime_main_row(target_wdir, "2026-12-08", W_prime=1, L1=1, L2=1, L3=0, G2=0)
        return {"status": "ok"}

    posted: list[str] = []
    res = early_run.run_early(
        cfg,
        fwd_data_dir=fwd_dir,
        target_date="2026-12-08",
        lock_path=lock_file,
        shadow_dir=sdir,
        is_trading_day_fn=lambda _d: True,
        wprime_runner=runner,
        research_fetcher=lambda _d, _p: (5100.0, 3.2),
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
        env=env,
    )
    captured = capsys.readouterr()
    assert res["exit_code"] == 0
    assert posted == []
    assert res["notify"]["endpoint_error"] == ERR
    assert res["notify"]["local_ops_alert_write_failed"] is True
    assert (sdir / "shadow_log.csv").is_file()
    assert (sdir / "research_inputs.jsonl").is_file()
    assert SECRET not in captured.err and SECRET not in captured.out
    assert SECRET not in json.dumps(res, ensure_ascii=False)
