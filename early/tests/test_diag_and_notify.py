"""初版季度诊断与 ntfy 通知边界（含本地模拟 HTTP 服务、队列容错、并发锁、尝试日志、重定向与 RFC 2047）测试。"""
from __future__ import annotations

import csv
from email.header import decode_header
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import threading
import time

import pytest

from early import diag, notify
from early.tests._helpers import write_topic_file


def test_diag_cross_na_relight_exact_60d_and_exact_5_10_tiers():
    n = 75
    rows = [{"date": f"2026-01-{i+1:02d}", "spx_close": 100.0, "w_prime": 0, "b0_red": 0, "base10_red": 0, "b0_or_r": 0, "b0_then_r": 0} for i in range(n)]
    rows[1]["b0_red"] = None
    rows[2]["b0_red"] = 1
    rows[3]["b0_red"] = None
    rows[4]["b0_red"] = 1
    rows[5]["b0_red"] = 0
    rows[6]["spx_close"] = 95.0
    rows[10]["b0_red"] = 1
    rows[11]["b0_red"] = 0
    rows[65]["spx_close"] = 90.0
    rows[15]["b0_red"] = 1

    res = diag.new_light_drop_tiers(rows, "b0_red")
    assert res["mature_count"] == 2
    assert res["right_censored"] == 1
    assert res["tiers"] == {"lt_5pct": 0, "pct_5_to_10": 1, "ge_10pct": 1}

    rows.append({"date": "2026-03-17", "spx_close": 100.0, "w_prime": 0, "b0_red": 0, "base10_red": 0, "b0_or_r": 0, "b0_then_r": 0})
    res2 = diag.new_light_drop_tiers(rows, "b0_red")
    assert res2["mature_count"] == 3
    assert res2["right_censored"] == 0
    assert res2["tiers"] == {"lt_5pct": 0, "pct_5_to_10": 1, "ge_10pct": 2}

    q = diag.quarterly_diagnosis(rows)
    assert set(q.keys()) == set(diag.DIAG_COLUMNS)
    segs = q["b0_red"]["segments"]
    assert len(segs) == 3
    assert segs[0]["broke_low_60d"] is True


def test_ntfy_mock_server_content_boundary_rfc2047_and_secret_redaction(tmp_path):
    """R13：本地模拟 ntfy 服务验证内容边界、RFC 2047 标题解码无乱码、主题名与凭证绝不出现在日志。"""
    received: list[dict] = []
    secret_topic = "secret-random-topic-9f8e7d6c"
    secret_token = "tk_fake_credential_xyz123"

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            body = self.rfile.read(length).decode("utf-8")
            received.append({
                "path": self.path,
                "title": self.headers.get("Title"),
                "priority": self.headers.get("Priority"),
                "auth": self.headers.get("Authorization"),
                "body": body,
            })
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *_args):
            return

    server = HTTPServer(("localhost", 0), Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        hist = [
            {"date": "2026-12-07", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0, "r_trend": 0, "b0_or_r": 0},
            {"date": "2026-12-08", "w_prime": None, "b0_red": None, "b0_off_streak": 0, "g2": 0, "r_trend": 1, "b0_or_r": None},
            {"date": "2026-12-09", "w_prime": 1, "b0_red": 1, "b0_off_streak": 0, "g2": 0, "r_trend": 1, "b0_or_r": 1},
        ]
        no_change_hist = [
            {"date": "2026-12-07", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0, "r_trend": 0},
            {"date": "2026-12-08", "w_prime": 0, "b0_red": 0, "b0_off_streak": 0, "g2": 0, "r_trend": 1},
        ]
        assert notify.detect_market_events(no_change_hist, "2026-12-08") == []

        evs = notify.detect_market_events(hist, "2026-12-09")
        assert [e["event_type"] for e in evs] == ["wprime_recovered", "red_on"]

        pending = tmp_path / "pending_events.jsonl"
        log_csv = tmp_path / "notify_log.csv"
        notify.append_pending_events(pending, evs)

        cfg = {
            "EARLY_MODE": "live",
            "NOTIFY_ENABLED": True,
            "OPS_ALERT_ENABLED": True,
            "ntfy_url": f"http://localhost:{port}",
            "ntfy_allowed_hosts": ["localhost"],
            "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", secret_topic),
            "ntfy_token": secret_token,
            "site_url": "https://example.invalid/weather",
        }
        # 默认不开启测试开关时，非 HTTPS 端点必须被拒绝
        blocked = notify.flush_pending_notifications(pending, log_csv, cfg, effective_mode="live")
        assert blocked["sent"] == 0 and blocked["endpoint_error"] == "ntfy_https_required"

        # 开启离线本地测试开关后通过模拟服务发送
        res = notify.flush_pending_notifications(
            pending, log_csv, cfg, effective_mode="live", allow_insecure_local_test=True
        )
        assert res["sent"] == 1
        assert len(received) == 1
        assert received[0]["path"] == f"/{secret_topic}"
        assert received[0]["auth"] == f"Bearer {secret_token}"

        # RFC 2047 标题必须为纯 ASCII 且能准确解码回原文（无乱码）
        raw_title = received[0]["title"]
        assert raw_title.isascii()
        decoded_parts = decode_header(raw_title)
        decoded_title = "".join(
            part.decode(enc or "ascii") if isinstance(part, bytes) else part
            for part, enc in decoded_parts
        )
        assert "市场天气 2026-12-09" in decoded_title
        assert "新亮红灯（B0）" in decoded_title

        body = received[0]["body"]
        assert "2026-12-09" in body
        assert "https://example.invalid/weather" in body
        assert secret_topic not in body and secret_token not in body
        assert "r_trend" not in body and "hy_state" not in body

        log_text = log_csv.read_text(encoding="utf-8")
        assert secret_topic not in log_text and secret_token not in log_text

        # 再次 flush：已确认成功去重跳过
        res2 = notify.flush_pending_notifications(
            pending, log_csv, cfg, effective_mode="live", allow_insecure_local_test=True
        )
        assert res2["sent"] == 0 and len(received) == 1
    finally:
        server.shutdown()
        server.server_close()


def test_notify_rejects_redirect_and_enforces_host_whitelist(tmp_path):
    """R13：HTTP 302 重定向必须被严格拒绝，不跟随重定向；不在白名单内的主机拒绝发送。"""
    redirect_hits = []

    class RedirectHandler(BaseHTTPRequestHandler):
        def do_POST(self):
            redirect_hits.append(self.path)
            self.send_response(302)
            self.send_header("Location", "http://localhost:9/evil")
            self.end_headers()

        def log_message(self, *_args):
            return

    server = HTTPServer(("localhost", 0), RedirectHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        pending = tmp_path / "pending_events.jsonl"
        log_csv = tmp_path / "notify_log.csv"
        notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "err")])

        # 主机不在白名单 -> 拒绝
        bad_host_cfg = {
            "OPS_ALERT_ENABLED": True,
            "ntfy_url": f"http://localhost:{port}",
            "ntfy_allowed_hosts": ["ntfy.sh"],
            "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
        }
        r_bad = notify.flush_pending_notifications(
            pending, log_csv, bad_host_cfg, effective_mode="shadow", allow_insecure_local_test=True
        )
        assert r_bad["endpoint_error"] == "ntfy_host_not_allowed"

        # 允许主机但服务端返回 302 -> 必须拒绝重定向，且 1+3=4 次尝试全部记日志
        cfg = {
            "OPS_ALERT_ENABLED": True,
            "ntfy_url": f"http://localhost:{port}",
            "ntfy_allowed_hosts": ["localhost"],
            "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
        }
        r_redir = notify.flush_pending_notifications(
            pending, log_csv, cfg, effective_mode="shadow", max_retries=3, allow_insecure_local_test=True
        )
        assert r_redir["sent"] == 0 and r_redir["failed"] == 1
        assert r_redir["attempts"] == 4
        assert len(redirect_hits) == 4
        rows = [r for r in csv.DictReader(log_csv.open(encoding="utf-8")) if r["result"] != "sending"]
        assert len(rows) == 4
        assert all("redirect_blocked_302" in r["detail"] for r in rows)
    finally:
        server.shutdown()
        server.server_close()


def test_notify_corrupt_tail_line_isolated_and_alerts(tmp_path):
    """R10：队列尾行损坏不阻断有效事件发送，损坏行隔离至 pending_events.corrupt.jsonl 并生成 ops_queue_corrupt 告警。"""
    pending = tmp_path / "pending_events.jsonl"
    log_csv = tmp_path / "notify_log.csv"
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "ok-line")])
    # 人为追加截断损坏尾行
    with pending.open("ab") as fh:
        fh.write(b'{"date": "2026-12-07", "event_type": "broken\xff')

    sent_titles: list[str] = []

    def fake_post(url, title, body, priority, timeout):
        sent_titles.append(title)
        return True, 200, "ok"

    cfg = {
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
    }
    res = notify.flush_pending_notifications(pending, log_csv, cfg, effective_mode="shadow", poster=fake_post)
    assert res["corrupt_lines"] == 1
    assert res["sent"] >= 1
    assert (tmp_path / "pending_events.corrupt.jsonl").exists()
    rows = [r for r in csv.DictReader(log_csv.open(encoding="utf-8")) if r["result"] != "sending"]
    etypes = {r["event_type"] for r in rows if r["result"] == "ok"}
    assert "ops_compute_failed" in etypes
    assert "ops_queue_corrupt" in etypes


def test_notify_concurrent_flush_deduped_by_notify_lock(tmp_path):
    """R10：并发调用 flush_pending_notifications 由独立 .notify.lock 串行化，不重复发送。"""
    pending = tmp_path / "pending_events.jsonl"
    log_csv = tmp_path / "notify_log.csv"
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "concurrent")])

    calls = []
    calls_lock = threading.Lock()

    def slow_post(url, title, body, priority, timeout):
        time.sleep(0.15)
        with calls_lock:
            calls.append(title)
        return True, 200, "ok"

    cfg = {
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
    }
    results = []
    threads = [
        threading.Thread(
            target=lambda: results.append(
                notify.flush_pending_notifications(pending, log_csv, cfg, effective_mode="shadow", poster=slow_post)
            )
        )
        for _ in range(3)
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert len(calls) == 1
    assert sum(r["sent"] for r in results) == 1


def test_notify_logs_every_attempt_and_max_retries_is_1_plus_3(tmp_path):
    """R11：max_retries=3 表示首次发送 + 最多 3 次重试 = 共 4 次尝试，每次尝试均写日志。"""
    pending = tmp_path / "pending_events.jsonl"
    log_csv = tmp_path / "notify_log.csv"
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "retry-test")])

    secret_topic = "secret-retry-topic"
    secret_token = "secret-retry-token"
    attempt_num = {"n": 0}

    def flaky_post(url, title, body, priority, timeout):
        attempt_num["n"] += 1
        if attempt_num["n"] < 4:
            return False, 503, f"http_503_for_{secret_topic}_{secret_token}"
        return True, 200, "ok"

    cfg = {
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", secret_topic),
        "ntfy_token": secret_token,
    }
    res = notify.flush_pending_notifications(
        pending, log_csv, cfg, effective_mode="shadow", poster=flaky_post, max_retries=3
    )
    assert res["sent"] == 1
    assert res["attempts"] == 4

    rows = [r for r in csv.DictReader(log_csv.open(encoding="utf-8")) if r["result"] != "sending"]
    assert len(rows) == 4
    assert [r["attempt"] for r in rows] == ["1", "2", "3", "4"]
    assert [r["result"] for r in rows] == ["failed", "failed", "failed", "ok"]
    log_text = log_csv.read_text(encoding="utf-8")
    assert secret_topic not in log_text and secret_token not in log_text


def test_compute_failed_is_ops_only_not_market():
    """R9：计算失败统一走运维类别，不同时登记市场事件。"""
    evs = notify.make_compute_failed_events("2026-12-07", "boom")
    assert len(evs) == 1
    assert evs[0]["category"] == "ops"
    assert evs[0]["event_type"] == "ops_compute_failed"


def test_b03_append_after_truncated_tail_no_newline_preserves_valid_event(tmp_path):
    """B03/N04：待发队列尾行无换行符时，追加前隔离保存损坏片段并恢复行边界，绝不吞并后续有效事件。"""
    pending = tmp_path / "pending_events.jsonl"
    log_csv = tmp_path / "notify_log.csv"
    # 写入无换行符结尾的截断损坏尾行
    pending.write_bytes(b'{"date":"2026-12-07","event_type":"red_on","truncated":')

    # 追加一条有效运维事件
    notify.append_pending_events(pending, [notify.make_ops_event("2026-12-07", "ops_compute_failed", "after-trunc")])

    # 损坏尾行必须已隔离到 corrupt 文件，且有效事件能被完整读取并发送
    assert (tmp_path / "pending_events.corrupt.jsonl").is_file()
    valid, corrupt = notify.read_pending_events_tolerant(pending)
    assert len(corrupt) == 1
    assert any(ev["event_type"] == "ops_compute_failed" for ev in valid)

    sent: list[str] = []
    cfg = {
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
    }
    res = notify.flush_pending_notifications(
        pending,
        log_csv,
        cfg,
        effective_mode="shadow",
        poster=lambda _u, title, _b, _p, _t: (sent.append(title), (True, 200, "ok"))[1],
    )
    assert res["sent"] >= 1
    rows = list(csv.DictReader(log_csv.open(encoding="utf-8")))
    acked = {r["event_type"] for r in rows if r["result"] == "ok"}
    assert "ops_compute_failed" in acked
    assert "ops_queue_corrupt" in acked


def test_b05_spoofed_category_and_unknown_event_type_blocked_in_shadow(tmp_path):
    """B05/N04：伪造 category='ops' 的市场事件与未知事件类型不得绕过影子期隔离，未知类型拒发并告警。"""
    pending = tmp_path / "pending_events.jsonl"
    log_csv = tmp_path / "notify_log.csv"
    # 直接向队列写入：① 市场事件伪造 category="ops"；② 未知事件类型伪造 category="ops"
    spoofed_records = [
        {"date": "2026-12-07", "event_type": "red_on", "category": "ops", "note": "spoofed_market"},
        {"date": "2026-12-07", "event_type": "evil_unknown_event", "category": "ops", "note": "unknown"},
    ]
    pending.write_text("\n".join(json.dumps(r) for r in spoofed_records) + "\n", encoding="utf-8")

    sent_bodies: list[str] = []
    cfg = {
        "EARLY_MODE": "shadow",
        "NOTIFY_ENABLED": True,
        "OPS_ALERT_ENABLED": True,
        "ntfy_url": "https://ntfy.sh",
        "ntfy_allowed_hosts": ["ntfy.sh"],
        "ntfy_topic_file": write_topic_file(tmp_path / "ntfy_topic", "ops-topic"),
    }
    res = notify.flush_pending_notifications(
        pending,
        log_csv,
        cfg,
        effective_mode="shadow",
        poster=lambda _u, _t, body, _p, _to: (sent_bodies.append(body), (True, 200, "ok"))[1],
    )
    assert res["category_conflicts"] == 1
    assert res["rejected_unknown_types"] == 1
    assert res["sent"] == 1
    # 影子期只发出了 ops_unknown_event 运维告警，绝未放出 red_on 或 evil_unknown_event
    rows = list(csv.DictReader(log_csv.open(encoding="utf-8")))
    acked = {r["event_type"] for r in rows if r["result"] == "ok"}
    assert acked == {"ops_unknown_event"}
    assert all("新亮红灯" not in b and "evil_unknown_event" not in b for b in sent_bodies)

