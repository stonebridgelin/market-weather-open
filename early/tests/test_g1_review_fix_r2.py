"""G1 复审修复第 2 轮（ChatGPT 复审 B02、N04）回归测试。"""
from __future__ import annotations

import json
import os
from pathlib import Path
import traceback

import pytest

from early import notify
from early.tests._helpers import write_topic_file

ERR = "主题文件不合规"
OLD_TOPIC = "ABC111"
NEW_TOPIC = "XYZ222"


def _cfg(topic_file: str, **extra) -> dict:
    cfg = {
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": topic_file,
        "site_url": "https://example.invalid",
        "NOTIFY_ENABLED": True,
    }
    cfg.update(extra)
    return cfg


def _write_queue(path: Path, event_type: str, date: str = "2026-12-08") -> None:
    cat = notify.classify_event_type(event_type)
    ev = {"date": date, "event_type": event_type, "category": cat, "detail": "x"}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(ev, ensure_ascii=False) + "\n", encoding="utf-8")


def _patch_topic_read(monkeypatch, topic_path: str, on_read) -> None:
    """只对主题文件 fd 的 os.read 打桩；on_read(call_no, fd, n, real_read) 返回本次读到的字节。"""
    real_open = os.open
    real_read = os.read
    box: dict = {"fd": None, "n": 0}

    def fake_open(path, flags, *args, **kwargs):
        fd = real_open(path, flags, *args, **kwargs)
        if str(path) == topic_path:
            box["fd"] = fd
            box["n"] = 0
        return fd

    def fake_read(fd, n):
        if fd == box["fd"]:
            box["n"] += 1
            return on_read(box["n"], fd, n, real_read)
        return real_read(fd, n)

    monkeypatch.setattr(notify.os, "open", fake_open)
    monkeypatch.setattr(notify.os, "read", fake_read)


def _rewrite_same_length(path: str, content: str) -> None:
    """原地等长改写（不改变 inode 与大小）。"""
    with open(path, "r+b") as fh:
        fh.write(f"{content}\n".encode("ascii"))
        fh.flush()
        os.fsync(fh.fileno())


def _flush(sdir: Path, cfg: dict, mode: str, posted: list) -> dict:
    return notify.flush_pending_notifications(
        pending_path=sdir / "pending_events.jsonl",
        notify_log_path=sdir / "notify_log.csv",
        config=cfg,
        effective_mode=mode,
        poster=lambda u, *_: (posted.append(u), (True, 200, "ok"))[1],
    )


# ---------------- B02：读取期间被等长改写 ----------------


def test_b02_same_length_rewrite_during_read_not_sent_not_confirmed(tmp_path, monkeypatch):
    """第一遍读到 3 字节后文件被等长改写为新主题：不发送、不确认，发送与确认次数均为 0。"""
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)

    def on_read(call_no, fd, n, real_read):
        chunk = real_read(fd, min(n, 3))
        if call_no == 1:
            _rewrite_same_length(topic_file, NEW_TOPIC)
        return chunk

    _patch_topic_read(monkeypatch, topic_file, on_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    assert str(ei.value) == ERR
    assert ei.value.__cause__ is None and ei.value.__context__ is None

    # 恢复原内容后，经完整发送流程再次在读取中途等长改写
    write_topic_file(Path(topic_file), OLD_TOPIC, mode=0o600)
    sdir = tmp_path / "s"
    _write_queue(sdir / "pending_events.jsonl", "red_on")
    posted: list[str] = []
    res = _flush(sdir, _cfg(topic_file), "live", posted)
    assert posted == []
    assert res["sent"] == 0 and res["attempts"] == 0
    assert res["endpoint_error"] == ERR
    assert notify.confirmed_event_keys(sdir / "notify_log.csv") == set()
    alert_text = (sdir / "ops_alerts.jsonl").read_text(encoding="utf-8")
    for t in (OLD_TOPIC, NEW_TOPIC, "ABC", "222"):
        assert t not in alert_text


def test_b02_rewrite_with_same_bytes_detected_by_stat(tmp_path, monkeypatch):
    """第二遍读完时文件被以相同字节改写：两遍字节相同，但 mtime/ctime 变化，仍判不合规。"""
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)
    st0 = os.stat(topic_file)

    def on_read(call_no, fd, n, real_read):
        data = real_read(fd, n)
        if data == b"" and call_no >= 3:  # 第二遍的 EOF
            _rewrite_same_length(topic_file, OLD_TOPIC)
            # 确保时间戳可观测地变化（避免时间粒度造成的偶然相等）
            os.utime(topic_file, ns=(st0.st_atime_ns, st0.st_mtime_ns + 1_000_000_000))
        return data

    _patch_topic_read(monkeypatch, topic_file, on_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    assert str(ei.value) == ERR


def test_b02_permission_changed_during_read_rejected(tmp_path, monkeypatch):
    """读取期间权限被改为对其他用户可读：读完后的权限核验不通过。"""
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)

    def on_read(call_no, fd, n, real_read):
        data = real_read(fd, n)
        if call_no == 1:
            os.chmod(topic_file, 0o644)
        return data

    _patch_topic_read(monkeypatch, topic_file, on_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    assert str(ei.value) == ERR


def test_b02_second_pass_differs_rejected(tmp_path, monkeypatch):
    """两遍读到的字节不一致（模拟状态未变但内容不同）：判不合规。"""
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)
    first_pass_done = {"v": False}

    def on_read(call_no, fd, n, real_read):
        data = real_read(fd, n)
        if data == b"":
            first_pass_done["v"] = True
            return data
        if first_pass_done["v"]:
            return f"{NEW_TOPIC}\n".encode("ascii")[: len(data)]
        return data

    _patch_topic_read(monkeypatch, topic_file, on_read)
    with pytest.raises(notify.EndpointError) as ei:
        notify.read_ntfy_topic_file(topic_file)
    assert str(ei.value) == ERR


def test_b02_normal_file_still_reads_correctly(tmp_path):
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)
    endpoint, topic, _ = notify.validate_ntfy_endpoint(_cfg(topic_file))
    assert topic == OLD_TOPIC and endpoint == f"https://ntfy.sh/{OLD_TOPIC}"


# ---------------- N04：ntfy_url 格式错误 ----------------


def test_n04_validate_bad_url_raises_fixed_error_without_chain(tmp_path):
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)
    with pytest.raises(notify.EndpointError) as ei:
        notify.validate_ntfy_endpoint(_cfg(topic_file, ntfy_url="https://["))
    exc = ei.value
    assert str(exc) == "ntfy_url_invalid"
    assert exc.__cause__ is None and exc.__context__ is None
    tb_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
    assert "ValueError" not in tb_text and OLD_TOPIC not in tb_text


@pytest.mark.parametrize(
    "mode,queue_event",
    [
        ("shadow", None),          # 影子模式、空队列
        ("live", "red_on"),        # 正常待发市场事件队列
        ("shadow", "ops_compute_failed"),  # 影子模式、待发运维事件
    ],
)
def test_n04_bad_url_degrades_as_config_error(tmp_path, mode, queue_event):
    topic_file = write_topic_file(tmp_path / "topic", OLD_TOPIC, mode=0o600)
    sdir = tmp_path / "s"
    sdir.mkdir()
    if queue_event:
        _write_queue(sdir / "pending_events.jsonl", queue_event)
    posted: list[str] = []
    res = _flush(sdir, _cfg(topic_file, ntfy_url="https://["), mode, posted)
    assert posted == []
    assert res["sent"] == 0 and res["attempts"] == 0
    assert res["endpoint_error"] == "ntfy_url_invalid"
    if queue_event:
        assert res["skipped_no_endpoint"] == 1
    assert notify.confirmed_event_keys(sdir / "notify_log.csv") == set()
    assert OLD_TOPIC not in json.dumps(res, ensure_ascii=False)
