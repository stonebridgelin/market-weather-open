"""ntfy 通知、事件生成、逐行容错队列、独立发送锁、通知日志与去重。

遵循方案 P1 与修复第 1 轮（R9–R11、R13）：
- R9：计算失败统一走运维类别（ops_compute_failed），不同时登记市场与运维两个事件；
- R10：pending_events.jsonl 逐行容错（损坏行隔离到 pending_events.corrupt.jsonl 并告警），
  独立的通知发送互斥锁（.notify.lock，不占全局计算锁 /srv/lock/run.lock）；
- R11：每次发送尝试都写 notify_log.csv；"最多重试 3 次" = 首次发送 + 最多 3 次重试（共 <= 4 次）；
- R13：固定受信端点（HTTPS、配置中的主机、拒绝重定向）；标题按 RFC 2047 或 ASCII 编码避免乱码；
  日志、详情与异常中绝不出现主题名与凭证。
"""
from __future__ import annotations

import csv
import base64
import datetime as dt
import email.utils
from email.header import Header
import fcntl
from hashlib import sha256
import json
import http.client
import math
import os
from pathlib import Path
import re
import ssl
import stat
import sys
import time
from typing import Callable, Iterable
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import HTTPHandler, HTTPSHandler, HTTPRedirectHandler, Request, build_opener

NOTIFY_LOG_FIELDS = [
    "date",
    "event_type",
    "attempt",
    "attempted_at",
    "acked_at",
    "result",
    "http_status",
    "detail",
    "event_key",
]

LEGACY_NOTIFY_LOG_FIELDS = NOTIFY_LOG_FIELDS[:-1]

MARKET_EVENT_TYPES = frozenset({
    "red_on",
    "red_off",
    "b0_streak_reset",
    "g2_on",
    "g2_off",
    "wprime_na",
    "wprime_recovered",
})

RECENT_OPS = frozenset({"ops_job_failed", "ops_disk_low", "ops_self_check_failed"})

OPS_EVENT_TYPES = frozenset({
    *RECENT_OPS,
    "ops_shadow_mismatch",
    "ops_live_fallback",
    "ops_compute_failed",
    "ops_queue_corrupt",
    "ops_config_error",
    "ops_unknown_event",
    "ops_delivery_unknown",
})

HIGH_PRIORITY_EVENTS = frozenset({
    *RECENT_OPS,
    "ops_shadow_mismatch",
    "ops_live_fallback",
    "ops_compute_failed",
    "ops_queue_corrupt",
    "ops_config_error",
    "ops_unknown_event",
    "ops_delivery_unknown",
})

EVENT_LABELS = {
    "ops_job_failed": "运维告警：定时任务失败",
    "ops_disk_low": "运维告警：磁盘使用率达到 85%",
    "ops_self_check_failed": "运维告警：早间入口自检失败",
    "red_on": "新亮红灯（B0）",
    "red_off": "红灯解除（B0）",
    "b0_streak_reset": "红灯解除确认已重置（W′ 重新成立）",
    "g2_on": "黄灯 G2 亮起",
    "g2_off": "黄灯 G2 熄灭",
    "wprime_na": "W′ 当日不可判（NA）",
    "wprime_recovered": "W′ 从不可判恢复",
    "ops_shadow_mismatch": "运维告警：影子期比对不一致",
    "ops_live_fallback": "运维告警：live 准入未满足，已降级 shadow",
    "ops_compute_failed": "运维告警：当日计算失败",
    "ops_queue_corrupt": "运维告警：待发通知队列存在损坏行已隔离",
    "ops_config_error": "运维告警：正式配置缺失或非法",
    "ops_unknown_event": "运维告警：检测到未知或非法通知事件类型已拒发",
    "ops_delivery_unknown": "运维告警：通知投递结果未知，需人工核对",
}


def classify_event_type(event_type: str) -> str | None:
    """事件类别只由事件类型白名单映射决定，绝不信任记录中的 category 字段（B05）。"""
    if event_type in MARKET_EVENT_TYPES:
        return "market"
    if event_type in OPS_EVENT_TYPES:
        return "ops"
    return None

_TOPIC_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


class EndpointError(ValueError):
    """通知端点或主题校验失败。"""


class _NoRedirectHandler(HTTPRedirectHandler):
    """严格禁止跟随任何 HTTP 重定向（R13）。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise HTTPError(req.full_url, code, "redirect_blocked", headers, fp)


class NotifySendLock:
    """独立的通知发送互斥锁（.notify.lock），不占用全局计算锁 /srv/lock/run.lock（R10）。"""

    def __init__(self, lock_path: Path):
        self.lock_path = lock_path
        self._fd: int | None = None

    def __enter__(self) -> "NotifySendLock":
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
        except Exception:
            os.close(fd)
            raise
        self._fd = fd
        return self

    def __exit__(self, *_exc) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def _now_iso(now: dt.datetime | None = None) -> str:
    ts = now or dt.datetime.now(dt.timezone.utc)
    return ts.isoformat(timespec="seconds")


def _et_date(ts: dt.datetime) -> str:
    """返回纽约当日日期；队列时间戳本身继续保留原时区。"""
    from fwd.timeutil import ET

    return ts.astimezone(ET).date().isoformat()


def encode_http_title(title: str) -> str:
    """将 HTTP Title 头编码为纯 ASCII 或 RFC 2047 UTF-8 Base64，彻底避免中文乱码（R13）。"""
    clean = " ".join(title.splitlines()).strip() or "market_weather"
    if clean.isascii():
        return clean
    return Header(clean, "utf-8", maxlinelen=10000).encode()


TOPIC_FILE_ERR = "主题文件不合规"


_TOPIC_FILE_MAX_BYTES = 1024


def _perm_ok(mode: int) -> bool:
    perm = stat.S_IMODE(mode)
    return (perm & 0o007) == 0 and (perm & ~0o640) == 0


def _stat_sig(st: os.stat_result) -> tuple:
    """用于前后比对的文件状态签名（B02）。"""
    return (st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns, st.st_mode)


def _read_fd_to_eof(fd: int) -> bytes | None:
    """从当前位置循环读到 EOF，累计超过 1024 字节返回 None（B01）。"""
    chunks: list[bytes] = []
    total = 0
    while True:
        chunk = os.read(fd, _TOPIC_FILE_MAX_BYTES + 1 - total)
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > _TOPIC_FILE_MAX_BYTES:
            return None
    return b"".join(chunks)


def _read_topic_file_bytes(path_value: str) -> bytes | None:
    """读取主题文件全部字节；任何不合规或异常均返回 None，绝不向外抛出底层异常（B01、B02、N01、N03）。

    - 循环读取直到 EOF，累计不超过 1024 字节，读到的总长度必须等于打开后 fstat() 的文件大小；
    - 读取前后比较 st_size、st_mtime_ns、st_ctime_ns（及设备号、inode、权限位），读完后再核验一次权限；
    - 用同一文件描述符 seek 回开头再完整读一遍，两次字节必须完全一致（防读取期间被等长改写）；
    - os.close() 失败同样视为不合规。
    """
    try:
        st_link = os.lstat(path_value)
    except Exception:  # noqa: BLE001
        return None
    if not stat.S_ISREG(st_link.st_mode) or not _perm_ok(st_link.st_mode):
        return None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(path_value, flags)
    except Exception:  # noqa: BLE001
        return None

    ok = False
    data: bytes | None = None
    try:
        st_before = os.fstat(fd)
        expected = st_before.st_size
        if (
            stat.S_ISREG(st_before.st_mode)
            and _perm_ok(st_before.st_mode)
            and 0 < expected <= _TOPIC_FILE_MAX_BYTES
        ):
            first = _read_fd_to_eof(fd)
            if first is not None and len(first) == expected:
                st_mid = os.fstat(fd)
                if _stat_sig(st_mid) == _stat_sig(st_before):
                    os.lseek(fd, 0, os.SEEK_SET)
                    second = _read_fd_to_eof(fd)
                    st_after = os.fstat(fd)
                    if (
                        second is not None
                        and second == first
                        and _stat_sig(st_after) == _stat_sig(st_before)
                        and stat.S_ISREG(st_after.st_mode)
                        and _perm_ok(st_after.st_mode)
                    ):
                        data = first
                        ok = True
    except Exception:  # noqa: BLE001
        ok = False
    finally:
        try:
            os.close(fd)
        except Exception:  # noqa: BLE001
            ok = False
    if not ok:
        return None
    return data


def _topic_from_bytes(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except Exception:  # noqa: BLE001
        return None
    if text.endswith("\r\n"):
        topic = text[:-2]
    elif text.endswith("\n"):
        topic = text[:-1]
    else:
        topic = text
    if (
        not topic
        or "\n" in topic
        or "\r" in topic
        or topic != topic.strip()
        or topic.startswith("<")
        or ".." in topic
        or not _TOPIC_RE.match(topic)
    ):
        return None
    return topic


def read_ntfy_topic_file(path_value: object) -> str:
    """从独立秘密文件读取 ntfy 主题（G1）。

    要求：
    - 必须是普通文件，不能是符号链接；
    - 不能对其他用户可读（权限高于 0640 或含 other/组写/执行位一律拒绝）；
    - 循环读到 EOF，累计不超过 1024 字节，且读取长度与 fstat() 文件大小一致、读取期间大小不变（B01）；
    - 内容为单行（允许末尾至多一个换行符），且符合主题字符规则；
    - 任何不合规均只抛出固定错误 "主题文件不合规"，且在 except 块之外抛出，
      不携带 __cause__ / __context__ 原始异常链（N01），绝不泄露主题或路径内容。
    """
    topic: str | None = None
    if isinstance(path_value, str) and path_value.strip() and "\x00" not in path_value:
        raw = _read_topic_file_bytes(path_value)
        if raw is not None:
            topic = _topic_from_bytes(raw)
    if topic is None:
        raise EndpointError(TOPIC_FILE_ERR)
    return topic


_LOCAL_ALERT_STDERR = f"WARNING: 本地运维告警：{TOPIC_FILE_ERR}"
_LOCAL_ALERT_WRITE_FAILED_STDERR = "WARNING: 本地运维告警文件写入失败"


def _append_local_ops_alert(
    alert_path: Path,
    date: str,
    detail: str,
    *,
    now: dt.datetime,
    event_type: str = "ops_config_error",
) -> bool:
    """当通知通道本身不合规时，记录本地运维告警（绝不含秘密主题）。

    写入失败不抛出（N03），返回 False，由调用方向 stderr 输出固定脱敏告警。
    """
    rec = {
        "date": date,
        "event_type": event_type,
        "detail": detail,
        "recorded_at": _now_iso(now),
    }
    try:
        alert_path.parent.mkdir(parents=True, exist_ok=True)
        new_file = not alert_path.exists()
        with alert_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        if new_file:
            dir_fd = os.open(str(alert_path.parent), os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
    except Exception:  # noqa: BLE001
        return False
    return True


def _record_topic_file_alert(notify_log_path: Path, date: str, now: dt.datetime, summary: dict) -> None:
    """主题文件不合规时的统一本地告警：落盘 ops_alerts.jsonl + 固定 stderr；任何失败都不外抛（N02、N03）。"""
    written = _append_local_ops_alert(
        notify_log_path.parent / "ops_alerts.jsonl", date, TOPIC_FILE_ERR, now=now
    )
    try:
        print(_LOCAL_ALERT_STDERR, file=sys.stderr)
        if not written:
            print(_LOCAL_ALERT_WRITE_FAILED_STDERR, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    summary["local_ops_alert"] = TOPIC_FILE_ERR
    if not written:
        summary["local_ops_alert_write_failed"] = True


def validate_ntfy_endpoint(
    config: dict,
    *,
    allow_insecure_local_test: bool = False,
) -> tuple[str, str, dict[str, str]]:
    """校验 ntfy 受信端点：要求 HTTPS、固定主机、从独立秘密文件读取合法主题、禁止路径/查询注入（R13、G1）。

    返回 (endpoint_url, topic, extra_headers)。
    """
    base_url = str(config.get("ntfy_url", "")).strip().rstrip("/")
    if not base_url:
        raise EndpointError("ntfy_url_missing")
    # G1：只从独立秘密文件读取主题，禁止直接从 early_local.json 读明文主题
    topic = read_ntfy_topic_file(config.get("ntfy_topic_file"))

    # N04：URL 解析（含 hostname/username/password/port 属性访问）可能抛 ValueError；
    # 在 except 内只记失败状态，退出后抛固定、脱敏的 EndpointError，不保留异常链。
    url_parts: tuple | None = None
    try:
        parsed = urlparse(base_url)
        url_parts = (
            parsed.scheme,
            (parsed.hostname or "").lower(),
            parsed.username,
            parsed.password,
            parsed.port,
            parsed.query,
            parsed.fragment,
        )
    except Exception:  # noqa: BLE001
        url_parts = None
    if url_parts is None:
        raise EndpointError("ntfy_url_invalid")
    scheme, host, username, password, _port, query, fragment = url_parts
    if not host:
        raise EndpointError("ntfy_host_missing")
    if username or password or query or fragment:
        raise EndpointError("ntfy_url_invalid_components")

    if scheme != "https":
        if not (allow_insecure_local_test and scheme == "http" and host in ("localhost",)):
            raise EndpointError("ntfy_https_required")

    allowed = config.get("ntfy_allowed_hosts")
    if allowed is not None:
        if not isinstance(allowed, list) or not all(isinstance(h, str) and h.strip() for h in allowed):
            raise EndpointError("ntfy_allowed_hosts_invalid")
        allowed_set = {h.strip().lower() for h in allowed}
        if host not in allowed_set:
            raise EndpointError("ntfy_host_not_allowed")

    extra_headers: dict[str, str] = {}
    token = str(config.get("ntfy_token", "")).strip()
    if token and not token.startswith("<"):
        extra_headers["Authorization"] = f"Bearer {token}"

    endpoint = f"{base_url}/{topic}"
    return endpoint, topic, extra_headers


def detect_market_events(history_rows: list[dict], target_date: str) -> list[dict]:
    """根据完整历史公开状态链（仅含 W′、B0、G2，不含任何研究列）推导目标交易日的市场状态变化事件。"""
    idx = None
    for i, row in enumerate(history_rows):
        if row["date"] == target_date:
            idx = i
            break
    if idx is None or idx == 0:
        return []

    curr = history_rows[idx]
    prev = history_rows[idx - 1]
    events: list[dict] = []

    # 1. W′ 不可判 / 从不可判恢复
    prev_wp = prev.get("w_prime")
    curr_wp = curr.get("w_prime")
    if prev_wp is not None and curr_wp is None:
        events.append(_make_event(target_date, "wprime_na", "market", curr))
    elif prev_wp is None and curr_wp is not None:
        events.append(_make_event(target_date, "wprime_recovered", "market", curr))

    # 2. B0 红灯新亮 / 解除 / 解除确认重置（跨 NA 看最近一个有效 b0_red）
    curr_b0 = curr.get("b0_red")
    prev_valid_b0 = None
    for j in range(idx - 1, -1, -1):
        val = history_rows[j].get("b0_red")
        if val is not None:
            prev_valid_b0 = val
            break

    if curr_b0 == 1 and prev_valid_b0 == 0:
        events.append(_make_event(target_date, "red_on", "market", curr))
    elif curr_b0 == 0 and prev_valid_b0 == 1:
        events.append(_make_event(target_date, "red_off", "market", curr))
    elif curr_b0 == 1 and prev.get("b0_red") == 1 and (prev.get("b0_off_streak") or 0) > 0 and curr_wp == 1:
        events.append(_make_event(target_date, "b0_streak_reset", "market", curr))

    # 3. G2 变化（只比有效值 0 <-> 1，跨 NA 记忆最近有效值）
    curr_g2 = curr.get("g2")
    if curr_g2 in (0, 1):
        prev_valid_g2 = None
        for j in range(idx - 1, -1, -1):
            val = history_rows[j].get("g2")
            if val in (0, 1):
                prev_valid_g2 = val
                break
        if prev_valid_g2 == 0 and curr_g2 == 1:
            events.append(_make_event(target_date, "g2_on", "market", curr))
        elif prev_valid_g2 == 1 and curr_g2 == 0:
            events.append(_make_event(target_date, "g2_off", "market", curr))

    return events


def _make_event(date: str, event_type: str, category: str, state_row: dict | None = None, note: str | None = None) -> dict:
    public_state = None
    if state_row is not None:
        public_state = {
            "w_prime": state_row.get("w_prime"),
            "b0_red": state_row.get("b0_red"),
            "b0_off_streak": state_row.get("b0_off_streak"),
            "g2": state_row.get("g2"),
        }
    return {
        "date": date,
        "event_type": event_type,
        "category": category,      # "market" | "ops"
        "priority": "high" if event_type in HIGH_PRIORITY_EVENTS else "default",
        "public_state": public_state,
        "note": note,
    }


def event_key(event: dict) -> str:
    """按事件身份生成不落入队列的去重键。"""
    date = str(event.get("date", ""))
    event_type = str(event.get("event_type", ""))
    category = classify_event_type(event_type)
    if category == "market":
        return f"mkt:{date}:{event_type}"
    note = event.get("note")
    note_text = "" if note is None else str(note)
    note_hash = sha256(note_text.encode("utf-8")).hexdigest()[:16]
    if category == "ops":
        return f"ops:{date}:{event_type}:{note_hash}"
    return f"unknown:{date}:{event_type}:{note_hash}"


def make_ops_event(date: str, event_type: str, note: str) -> dict:
    if event_type not in OPS_EVENT_TYPES:
        raise ValueError(f"未知运维事件类型：{event_type}")
    return _make_event(date, event_type, "ops", state_row=None, note=note)


def make_compute_failed_events(date: str, note: str = "W′ 当日计算失败") -> list[dict]:
    """计算失败统一走运维类别，不同时登记市场与运维两个事件（R9）。"""
    return [make_ops_event(date, "ops_compute_failed", note)]


def enqueue_ops_once(sdir: Path, mode: str, event: dict, now: dt.datetime) -> None:
    """调用者已持全局串行锁。切换模式前后仍按同一个事件键去重。"""
    live, shadow = sdir / "pending_events.jsonl", sdir / "shadow_test/pending_events.jsonl"
    key = event_key(event)
    for path in (live, shadow):
        pending, _ = read_pending_events_tolerant(path, now=now)
        if any(event_key(old) == key for old in pending):
            return
    if append_pending_events(live if mode == "live" else shadow, [event], now=now) != 1:
        raise OSError("告警未入队")


def append_pending_events(pending_path: Path, events: list[dict], now: dt.datetime | None = None) -> int:
    """将待发事件持久化追加到 pending_events.jsonl。

    B03：追加前检查尾行是否以换行符结尾；若尾行不完整（无换行符），先隔离保存损坏片段至
    pending_events.corrupt.jsonl 并补写换行符恢复行边界，再从新行开始追加有效事件与告警，
    既保留损坏证据，又绝不吞并后续有效事件。
    """
    if not events:
        return 0
    pending_path.parent.mkdir(parents=True, exist_ok=True)
    ts_dt = now or dt.datetime.now(dt.timezone.utc)
    ts = _now_iso(ts_dt)

    extra_alert: list[dict] = []
    if pending_path.exists() and pending_path.stat().st_size > 0:
        raw = pending_path.read_bytes()
        if raw and not raw.endswith(b"\n"):
            last_nl = raw.rfind(b"\n")
            tail = raw[last_nl + 1:]
            line_no = raw[:last_nl + 1].count(b"\n") + 1
            _quarantine_corrupt_lines(
                pending_path,
                [{
                    "line_no": line_no,
                    "line_sha256": sha256(tail).hexdigest(),
                    "error": "truncated_tail_no_newline",
                    "byte_len": len(tail),
                }],
                now=ts_dt,
            )
            with pending_path.open("ab") as fh:
                fh.write(b"\n")
                fh.flush()
            if not any(ev.get("event_type") == "ops_queue_corrupt" for ev in events):
                extra_alert.append(
                    make_ops_event(
                _et_date(ts_dt),
                        "ops_queue_corrupt",
                        f"待发队列第 {line_no} 行尾行缺少换行符，已隔离并恢复行边界",
                    )
                )

    to_write = list(events) + extra_alert
    with pending_path.open("a", encoding="utf-8") as fh:
        for ev in to_write:
            rec = dict(ev, queued_at=ts)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        fh.flush()
    return len(events)


def _quarantine_corrupt_lines(pending_path: Path, corrupt_entries: list[dict], now: dt.datetime | None = None) -> int:
    """将损坏队列行隔离记录到 pending_events.corrupt.jsonl（按 line_no + line_sha256 去重）。"""
    if not corrupt_entries:
        return 0
    qpath = pending_path.with_name("pending_events.corrupt.jsonl")
    seen: set[tuple[int, str]] = set()
    if qpath.exists():
        for raw_line in qpath.read_bytes().splitlines():
            if not raw_line.strip():
                continue
            try:
                obj = json.loads(raw_line.decode("utf-8"))
                seen.add((int(obj["line_no"]), str(obj["line_sha256"])))
            except Exception:  # noqa: BLE001
                continue
    added = 0
    ts = _now_iso(now)
    qpath.parent.mkdir(parents=True, exist_ok=True)
    with qpath.open("a", encoding="utf-8") as fh:
        for entry in corrupt_entries:
            key = (entry["line_no"], entry["line_sha256"])
            if key in seen:
                continue
            seen.add(key)
            rec = dict(entry, quarantined_at=ts)
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            added += 1
    return added


def read_pending_events_tolerant(pending_path: Path, now: dt.datetime | None = None) -> tuple[list[dict], list[dict]]:
    """逐行容错读取待发队列：单行（含尾行）损坏不会阻断其余有效事件，损坏行自动隔离（R10）。"""
    if not pending_path.exists():
        return [], []
    valid: list[dict] = []
    corrupt: list[dict] = []
    raw_bytes = pending_path.read_bytes()
    for line_no, raw_line in enumerate(raw_bytes.split(b"\n"), 1):
        if not raw_line.strip():
            continue
        line_hash = sha256(raw_line).hexdigest()
        try:
            text = raw_line.decode("utf-8")
            obj = json.loads(text)
            if not isinstance(obj, dict) or not obj.get("date") or not obj.get("event_type"):
                raise ValueError("missing_required_fields")
            valid.append(obj)
        except Exception as exc:  # noqa: BLE001
            corrupt.append({
                "line_no": line_no,
                "line_sha256": line_hash,
                "error": f"{type(exc).__name__}",
                "byte_len": len(raw_line),
            })
    if corrupt:
        _quarantine_corrupt_lines(pending_path, corrupt, now=now)
    return valid, corrupt


def read_pending_events(pending_path: Path) -> list[dict]:
    valid, _ = read_pending_events_tolerant(pending_path)
    return valid


def _decode_notify_log(notify_log_path: Path) -> tuple[list[dict], int, bool]:
    """按物理列解析 8/9 列日志，返回有效行、坏行数和是否有活动尾段。"""
    if not notify_log_path.exists() or notify_log_path.stat().st_size == 0:
        return [], 0, False
    raw = notify_log_path.read_bytes()
    has_tail = bool(raw and not raw.endswith(b"\n"))
    complete = raw if not has_tail else raw[:raw.rfind(b"\n") + 1]
    lines = complete.splitlines()
    if not lines:
        return [], 0, has_tail
    try:
        header = next(csv.reader([lines[0].decode("utf-8")]))
    except Exception:  # noqa: BLE001
        return [], max(1, len(lines) - 1), has_tail
    if header not in (LEGACY_NOTIFY_LOG_FIELDS, NOTIFY_LOG_FIELDS):
        return [], max(1, len(lines) - 1), has_tail
    valid: list[dict] = []
    bad = 0
    for raw_line in lines[1:]:
        if not raw_line:
            continue
        try:
            values = next(csv.reader([raw_line.decode("utf-8")]))
        except Exception:  # noqa: BLE001
            bad += 1
            continue
        if len(values) not in (8, 9):
            bad += 1
            continue
        fields = NOTIFY_LOG_FIELDS if len(values) == 9 else LEGACY_NOTIFY_LOG_FIELDS
        valid.append(dict(zip(fields, values)))
    return valid, bad, has_tail


def confirmed_event_keys(notify_log_path: Path) -> set[str]:
    """读取有 event_key 的服务端确认集合；旧 8 列确认由调用方按时间兼容。"""
    rows, _bad, _tail = _decode_notify_log(notify_log_path)
    return {row["event_key"] for row in rows if row.get("result") == "ok" and row.get("event_key")}


def _fsync_directory(path: Path) -> None:
    dir_fd = os.open(str(path), os.O_RDONLY)
    try:
        os.fsync(dir_fd)
    finally:
        os.close(dir_fd)


def _isolate_notify_log_tail(path: Path) -> bool:
    """先 fsync 保存无换行残尾证据，再截断到最后一条完整记录。"""
    if not path.exists() or path.stat().st_size == 0:
        return False
    raw = path.read_bytes()
    if raw.endswith(b"\n"):
        return False
    end = raw.rfind(b"\n") + 1
    tail = raw[end:]
    corrupt_path = path.with_name("notify_log.corrupt.jsonl")
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    with corrupt_path.open("ab") as fh:
        item = {
            "raw_base64": base64.b64encode(tail).decode("ascii"),
            "sha256": sha256(tail).hexdigest(),
            "byte_len": len(tail),
        }
        fh.write((json.dumps(item, separators=(",", ":")) + "\n").encode("utf-8"))
        fh.flush()
        os.fsync(fh.fileno())
    with path.open("r+b") as fh:
        fh.truncate(end)
        fh.flush()
        os.fsync(fh.fileno())
    return True


def append_notify_log(notify_log_path: Path, rows: list[dict]) -> None:
    """可靠追加通知日志。调用方在 .notify.lock 内调用此函数。"""
    notify_log_path.parent.mkdir(parents=True, exist_ok=True)
    exists = notify_log_path.exists() and notify_log_path.stat().st_size > 0
    if exists:
        _isolate_notify_log_tail(notify_log_path)
        try:
            header_line = notify_log_path.read_bytes().splitlines()[0].decode("utf-8")
            header = next(csv.reader([header_line]))
        except Exception as exc:  # noqa: BLE001
            raise ValueError("notify_log_header_invalid") from exc
        if header not in (LEGACY_NOTIFY_LOG_FIELDS, NOTIFY_LOG_FIELDS):
            raise ValueError("notify_log_header_invalid")
    with notify_log_path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        if not exists or notify_log_path.stat().st_size == 0:
            writer.writerow(NOTIFY_LOG_FIELDS)
        for row in rows:
            writer.writerow([row.get(key, "") for key in NOTIFY_LOG_FIELDS])
        fh.flush()
        os.fsync(fh.fileno())
    if not exists:
        _fsync_directory(notify_log_path.parent)


def _record_local_alert(notify_log_path: Path, date: str, detail: str, summary: dict, *, event_type: str = "ops_config_error", now: dt.datetime) -> bool:
    written = _append_local_ops_alert(
        notify_log_path.parent / "ops_alerts.jsonl", date, detail, now=now, event_type=event_type
    )
    try:
        print("WARNING: 本地运维告警：通知流程需要人工检查", file=sys.stderr)
        if not written:
            print(_LOCAL_ALERT_WRITE_FAILED_STDERR, file=sys.stderr)
    except Exception:  # noqa: BLE001
        pass
    summary.setdefault("local_ops_alerts", []).append(detail)
    if not written:
        summary["local_ops_alert_write_failed"] = True
        summary["log_write_failed"] = True
    return written


def _local_unknown_alert_exists(notify_log_path: Path, event_key_value: str) -> bool:
    path = notify_log_path.parent / "ops_alerts.jsonl"
    if not path.exists():
        return False
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            item = json.loads(line)
            if item.get("event_type") == "ops_delivery_unknown" and event_key_value in str(item.get("detail", "")):
                return True
    except Exception:  # noqa: BLE001
        return False
    return False


def _alert_unknown_event_locally(
    notify_log_path: Path,
    event: dict,
    summary: dict,
    *,
    now: dt.datetime,
) -> bool:
    key = event_key(event)
    if _local_unknown_alert_exists(notify_log_path, key):
        return False
    detail = f"通知结果未知；原事件日期={event['date']}，类型={event['event_type']}，event_key={key}。"
    _record_local_alert(
        notify_log_path, str(event["date"]), detail, summary,
        event_type="ops_delivery_unknown", now=now,
    )
    summary["unknown_new"] += 1
    return True


def format_message(date: str, events: list[dict], site_url: str) -> tuple[str, str, str]:
    """格式化单条 ntfy 消息（只含日期、公开市场状态与网站链接，绝不含 topic、凭证或研究列）。"""
    labels = [EVENT_LABELS.get(ev["event_type"], ev["event_type"]) for ev in events]
    is_high = any(ev.get("priority") == "high" or ev["event_type"] in HIGH_PRIORITY_EVENTS for ev in events)
    title = f"市场天气 {date}：{' / '.join(dict.fromkeys(labels))}"

    lines = [f"日期：{date}", f"事件：{'；'.join(labels)}"]
    st = next((ev.get("public_state") for ev in events if ev.get("public_state")), None)
    if st is not None:
        wp = "NA" if st["w_prime"] is None else str(st["w_prime"])
        b0 = "NA" if st["b0_red"] is None else ("红灯" if st["b0_red"] == 1 else "非红")
        g2 = "NA" if st["g2"] is None else ("黄灯" if st["g2"] == 1 else "灭")
        streak = st.get("b0_off_streak", 0)
        lines.append(f"公开状态：B0={b0}（解除计数 {streak}），W′={wp}，G2={g2}")
    notes = [ev["note"] for ev in events if ev.get("note")]
    if notes:
        lines.append(f"说明：{'；'.join(dict.fromkeys(notes))}")
    if site_url:
        lines.append(f"网站：{site_url}")
    priority = "high" if is_high else "default"
    return title, "\n".join(lines), priority


def _default_ntfy_post(
    url: str,
    title: str,
    body: str,
    priority: str,
    timeout: float = 10.0,
    extra_headers: dict[str, str] | None = None,
) -> tuple[bool, int | None, str]:
    """发送单次 ntfy HTTP POST：禁止重定向、RFC 2047 标题编码、绝不在 detail 泄露 URL/topic/凭证（R13）。"""
    headers = {
        "Title": encode_http_title(title),
        "Priority": priority,
        "Content-Type": "text/plain; charset=utf-8",
    }
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, data=body.encode("utf-8"), method="POST", headers=headers)
    opener = build_opener(_NoRedirectHandler(), _TrackedHTTPHandler(), _TrackedHTTPSHandler())
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = getattr(resp, "status", None)
            if not isinstance(status, int):
                return False, None, "unknown:missing_status"
            if 200 <= status < 300:
                return True, status, "ok"
            if status == 429:
                seconds = _retry_after_seconds(getattr(resp, "headers", {}).get("Retry-After"))
                return False, status, f"http_429:retry_after_seconds={seconds}"
            return False, status, f"http_{status}"
    except HTTPError as err:
        if err.reason == "redirect_blocked" or 300 <= err.code < 400:
            return False, err.code, f"redirect_blocked_{err.code}"
        if err.code == 429:
            seconds = _retry_after_seconds(err.headers.get("Retry-After") if err.headers else None)
            return False, err.code, f"http_429:retry_after_seconds={seconds}"
        return False, err.code, f"http_{err.code}"
    except URLError as err:
        if isinstance(err.reason, _ConnectFailure):
            return False, None, f"not_sent:{err.reason.reason_type}"
        return False, None, f"unknown:{type(err.reason).__name__}"
    except Exception as err:  # noqa: BLE001
        return False, None, f"unknown:{type(err).__name__}"


class _ConnectFailure(OSError):
    def __init__(self, reason_type: str):
        super().__init__(reason_type)
        self.reason_type = reason_type


class _TrackedHTTPConnection(http.client.HTTPConnection):
    def connect(self):
        try:
            return super().connect()
        except Exception as exc:  # noqa: BLE001
            raise _ConnectFailure(type(exc).__name__) from None


class _TrackedHTTPSConnection(http.client.HTTPSConnection):
    def connect(self):
        try:
            return super().connect()
        except Exception as exc:  # noqa: BLE001
            raise _ConnectFailure(type(exc).__name__) from None


class _TrackedHTTPHandler(HTTPHandler):
    def http_open(self, req):
        return self.do_open(_TrackedHTTPConnection, req)


class _TrackedHTTPSHandler(HTTPSHandler):
    def https_open(self, req):
        return self.do_open(_TrackedHTTPSConnection, req, context=ssl.create_default_context())


def _retry_after_seconds(value: str | None, *, now: dt.datetime | None = None) -> int:
    default = 3600
    if value is None:
        return default
    value = str(value).strip()
    try:
        seconds = int(value)
        if seconds < 0:
            return default
    except ValueError:
        try:
            parsed = email.utils.parsedate_to_datetime(value)
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            base = now or dt.datetime.now(dt.timezone.utc)
            seconds = math.ceil((parsed.astimezone(dt.timezone.utc) - base.astimezone(dt.timezone.utc)).total_seconds())
        except Exception:  # noqa: BLE001
            return default
    return max(0, min(86400, seconds))


def _sanitize_detail(detail: str, secrets: Iterable[str]) -> str:
    """先识别通用凭据，再按最长匹配替换秘密，避免同名主题破坏凭据前缀。"""
    from urllib.parse import quote, quote_plus

    try:
        out = str(detail)
        out = re.sub(r"(?i)([a-z][a-z0-9+.-]*://)[^/\s?#]+@", r"\1<redacted>@", out)
        out = re.sub(r"(?i)\b(?:proxy-)?authorization\s*:\s*[^\r\n]*", "<redacted>", out)
        out = re.sub(r"(?i)\bbearer\s+\S+", "<redacted>", out)
        variants = {v for s in secrets if s for v in (s, quote(s, safe=""), quote_plus(s))}
        if variants:
            def pattern(value):
                return "".join(f"(?i:{part})" if re.fullmatch(r"%[0-9a-fA-F]{2}", part) else re.escape(part)
                               for part in re.split(r"(%[0-9a-fA-F]{2})", value) if part)

            out = re.sub("|".join(pattern(v) for v in sorted(variants, key=len, reverse=True)), "<redacted>", out)
        return out.replace("\r", " ").replace("\n", " ")
    except Exception:
        return "<redacted>"


def flush_pending_notifications(
    pending_path: Path,
    notify_log_path: Path,
    config: dict,
    effective_mode: str,
    poster: Callable | None = None,
    max_retries: int = 3,
    timeout: float = 10.0,
    now_fn: Callable[[], dt.datetime] | None = None,
    allow_insecure_local_test: bool = False,
) -> dict:
    """在独立通知锁内发送，并用 fsync 日志阻止不确定结果被自动重发。"""
    now_getter = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    lock_path = notify_log_path.parent / ".notify.lock"
    with NotifySendLock(lock_path):
        return _flush_pending_locked(
            pending_path, notify_log_path, config, effective_mode,
            poster=poster, max_retries=max_retries, timeout=timeout,
            now_getter=now_getter, allow_insecure_local_test=allow_insecure_local_test,
        )


def _parse_log_time(value: str) -> dt.datetime | None:
    try:
        parsed = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _legacy_ok_confirms(event: dict, rows: list[dict]) -> bool:
    raw_queued_at = event.get("queued_at")
    has_queued_at = raw_queued_at not in (None, "")
    queued_at = _parse_log_time(str(raw_queued_at)) if has_queued_at else None
    for row in rows:
        if row.get("event_key") or row.get("result") != "ok":
            continue
        if row.get("date") != str(event.get("date")) or row.get("event_type") != str(event.get("event_type")):
            continue
        if not has_queued_at:
            return True
        if queued_at is None:
            continue
        attempted_at = _parse_log_time(row.get("attempted_at", ""))
        if attempted_at is not None and queued_at <= attempted_at:
            return True
    return False


def _cooldown_from_rows(rows: list[dict]) -> tuple[dt.datetime | None, bool]:
    latest: dt.datetime | None = None
    invalid = False
    for row in rows:
        detail = str(row.get("detail", ""))
        marker = "cooldown_until="
        if marker not in detail:
            continue
        remainder = detail.split(marker, 1)[1].strip()
        if not remainder:
            invalid = True
            continue
        raw_value = remainder.split(None, 1)[0].strip(";,)")
        parsed = _parse_log_time(raw_value)
        if parsed is None:
            invalid = True
        elif latest is None or parsed > latest:
            latest = parsed
    return latest, invalid


def _retry_after_from_detail(detail: str, attempt_time: dt.datetime) -> int:
    match = re.search(r"retry[_-]?after(?:_seconds)?\s*[=:]\s*([^\s,;]+)", detail, flags=re.IGNORECASE)
    if match:
        return _retry_after_seconds(match.group(1), now=attempt_time)
    return 3600


def _flush_pending_locked(
    pending_path: Path,
    notify_log_path: Path,
    config: dict,
    effective_mode: str,
    *,
    poster: Callable | None,
    max_retries: int,
    timeout: float,
    now_getter: Callable[[], dt.datetime],
    allow_insecure_local_test: bool,
) -> dict:
    now_ts = now_getter()
    today_str = _et_date(now_ts)
    rows, log_bad_lines, has_log_tail = _decode_notify_log(notify_log_path)
    summary = {
        "sent": 0,
        "failed": 0,
        "skipped_no_endpoint": 0,
        "groups": 0,
        "corrupt_lines": 0,
        "rejected_unknown_types": 0,
        "category_conflicts": 0,
        "attempts": 0,
        "log_bad_lines": log_bad_lines,
        "log_write_failed": False,
        "cooldown_active": False,
        "unknown_new": 0,
        "expired_ops": 0,
    }
    if log_bad_lines:
        _record_local_alert(
            notify_log_path, today_str,
            f"通知日志包含 {log_bad_lines} 条无法解析的行，未用于确认发送结果",
            summary, now=now_ts,
        )
    cooldown_until, cooldown_invalid = _cooldown_from_rows(rows)
    if cooldown_invalid:
        summary["cooldown_invalid"] = True
        _record_local_alert(notify_log_path, today_str, "通知日志中的 cooldown_until 无法解析，已停止发送", summary, now=now_ts)
        return summary
    now_utc = now_ts.astimezone(dt.timezone.utc)
    if cooldown_until is not None and now_utc < cooldown_until:
        summary["cooldown_active"] = True
        summary["cooldown_until"] = cooldown_until.isoformat(timespec="seconds")
        return summary

    pending, corrupt_lines = read_pending_events_tolerant(pending_path, now=now_ts)
    summary["corrupt_lines"] = len(corrupt_lines)
    if corrupt_lines:
        pending.append(make_ops_event(
            today_str, "ops_queue_corrupt",
            f"待发队列发现 {len(corrupt_lines)} 条损坏行，已隔离至 pending_events.corrupt.jsonl",
        ))

    latest_by_key: dict[str, dict] = {}
    ok_keys: set[str] = set()
    for row in rows:
        key = row.get("event_key", "")
        if not key:
            continue
        latest_by_key[key] = row
        if row.get("result") == "ok":
            ok_keys.add(key)

    notify_enabled = bool(config.get("NOTIFY_ENABLED", False))
    ops_enabled = bool(config.get("OPS_ALERT_ENABLED", True))
    site_url = str(config.get("site_url", "")).strip()
    token_raw = str(config.get("ntfy_token", "")).strip()
    grouped: dict[tuple[str, str], list[dict]] = {}
    seen_in_batch: set[str] = set()
    unknown_events: list[dict] = []
    rejected_unknown = 0
    category_conflicts = 0
    queue_keys: set[str] = set()

    expired_keys: set[str] = set()

    def expired(event: dict, eastern_date: str) -> bool:
        """分组和每次实际尝试使用同一美东日界，重复队列行只计一次。"""
        if event["event_type"] not in RECENT_OPS:
            return False
        try:
            age = (dt.date.fromisoformat(eastern_date) - dt.date.fromisoformat(str(event["date"]))).days
        except ValueError:
            age = -1
        if 0 <= age <= 3:
            return False
        expired_keys.add(event_key(event))
        summary["expired_ops"] = len(expired_keys)
        return True

    for ev in pending:
        date = str(ev["date"])
        etype = str(ev["event_type"])
        cat = classify_event_type(etype)
        if cat is None:
            rejected_unknown += 1
            continue
        declared_cat = ev.get("category")
        if declared_cat is not None and str(declared_cat) != cat:
            category_conflicts += 1
        key = event_key(ev)
        queue_keys.add(key)
        latest = latest_by_key.get(key)
        if key in ok_keys or _legacy_ok_confirms(ev, rows):
            continue
        if latest and latest.get("result") in {"sending", "unknown"}:
            if etype != "ops_delivery_unknown":
                note = f"原事件日期={date}，类型={etype}，event_key={key}；投递结果未知，请人工核对。"
                unknown_events.append(make_ops_event(date, "ops_delivery_unknown", note))
                _alert_unknown_event_locally(notify_log_path, ev, summary, now=now_ts)
            else:
                _alert_unknown_event_locally(notify_log_path, ev, summary, now=now_ts)
            continue
        if expired(ev, today_str):
            continue
        if key in seen_in_batch:
            continue
        if cat == "market" and (effective_mode != "live" or not notify_enabled):
            continue
        if cat == "ops" and not ops_enabled:
            continue
        seen_in_batch.add(key)
        grouped.setdefault((date, cat), []).append(dict(ev, category=cat))

    if rejected_unknown and ops_enabled:
        unknown_event = make_ops_event(
            today_str, "ops_unknown_event",
            f"待发队列检测到 {rejected_unknown} 条未知事件类型，已拒绝发送",
        )
        unknown_key = event_key(unknown_event)
        latest = latest_by_key.get(unknown_key)
        if latest and latest.get("result") in {"sending", "unknown"}:
            _alert_unknown_event_locally(notify_log_path, unknown_event, summary, now=now_ts)
        elif unknown_key not in ok_keys and unknown_key not in seen_in_batch:
            grouped.setdefault((today_str, "ops"), []).append(unknown_event)
            seen_in_batch.add(unknown_key)
    summary["rejected_unknown_types"] = rejected_unknown
    summary["category_conflicts"] = category_conflicts

    # 日志有未知状态但队列已不存在时只告警，不凭日志重建消息正文。
    orphan_unknown = [
        key for key, row in latest_by_key.items()
        if key not in ok_keys
        and row.get("result") in {"sending", "unknown"}
        and key not in queue_keys
        and row.get("event_type") not in {"ops_delivery_unknown", "ops_unknown_event"}
    ]
    if orphan_unknown:
        summary["unknown_new"] += len(orphan_unknown)
        _record_local_alert(
            notify_log_path, today_str,
            f"有 {len(orphan_unknown)} 条通知结果未知，但队列事件已不存在，需人工核对",
            summary, now=now_ts,
        )

    for ev in unknown_events:
        key = event_key(ev)
        if key in ok_keys or key in seen_in_batch:
            continue
        latest = latest_by_key.get(key)
        if latest and latest.get("result") in {"sending", "unknown"}:
            _alert_unknown_event_locally(notify_log_path, ev, summary, now=now_ts)
            continue
        seen_in_batch.add(key)
        if ops_enabled:
            grouped.setdefault((str(ev["date"]), "ops"), []).append(ev)
    summary["groups"] = len(grouped)

    if summary.get("log_write_failed"):
        return summary

    if not grouped:
        if notify_enabled:
            try:
                validate_ntfy_endpoint(config, allow_insecure_local_test=allow_insecure_local_test)
            except EndpointError as err:
                summary["endpoint_error"] = str(err)
                if str(err) == TOPIC_FILE_ERR:
                    _record_topic_file_alert(notify_log_path, today_str, now_ts, summary)
        return summary

    try:
        endpoint, topic, extra_headers = validate_ntfy_endpoint(
            config, allow_insecure_local_test=allow_insecure_local_test
        )
    except EndpointError as err:
        summary["skipped_no_endpoint"] = len(grouped)
        summary["endpoint_error"] = str(err)
        if notify_enabled and str(err) == TOPIC_FILE_ERR:
            _record_topic_file_alert(notify_log_path, today_str, now_ts, summary)
        return summary
    secrets = [value for value in (topic, token_raw, endpoint) if value and not value.startswith("<")]
    total_attempts = 1 + max(0, int(max_retries))
    stop_all = False
    groups_to_send = sorted(grouped.items())
    group_index = 0

    while group_index < len(groups_to_send):
        (date, cat), group_events = groups_to_send[group_index]
        group_index += 1
        sendable = []
        for event in group_events:
            key = event_key(event)
            latest = latest_by_key.get(key)
            if key in ok_keys or (latest and latest.get("result") == "ok"):
                continue
            if latest and latest.get("result") in {"sending", "unknown"}:
                _alert_unknown_event_locally(notify_log_path, event, summary, now=now_getter())
                if summary.get("log_write_failed"):
                    stop_all = True
                    break
                if event.get("event_type") != "ops_delivery_unknown":
                    note = f"原事件日期={event['date']}，类型={event['event_type']}，event_key={key}；投递结果未知，请人工核对。"
                    alert_event = make_ops_event(str(event["date"]), "ops_delivery_unknown", note)
                    alert_key = event_key(alert_event)
                    alert_latest = latest_by_key.get(alert_key)
                    if alert_key not in seen_in_batch and alert_key not in ok_keys and not (
                        alert_latest and alert_latest.get("result") in {"sending", "unknown", "ok"}
                    ):
                        seen_in_batch.add(alert_key)
                        groups_to_send.append(((str(alert_event["date"]), "ops"), [alert_event]))
                continue
            sendable.append(event)
        group_events = sendable
        if stop_all:
            break
        if not group_events:
            continue
        if effective_mode == "shadow" and (cat != "ops" or any(ev["event_type"] not in OPS_EVENT_TYPES for ev in group_events)):
            continue
        group_delivered = False
        group_failed = False
        not_sent_failures = 0
        for attempt in range(1, total_attempts + 1):
            attempt_time = now_getter()
            attempt_day = _et_date(attempt_time)
            group_events = [ev for ev in group_events if not expired(ev, attempt_day)]
            if not group_events:
                break
            title, body, priority = format_message(date, group_events, site_url)
            attempted_at = _now_iso(attempt_time)
            event_rows = [
                {
                    "date": date, "event_type": ev["event_type"], "attempt": str(attempt),
                    "attempted_at": attempted_at, "acked_at": "", "result": "sending",
                    "http_status": "", "detail": "", "event_key": event_key(ev),
                }
                for ev in group_events
            ]
            try:
                append_notify_log(notify_log_path, event_rows)
                for row in event_rows:
                    latest_by_key[row["event_key"]] = row
            except Exception as exc:  # noqa: BLE001
                summary["log_write_failed"] = True
                summary["failed"] += 1
                _record_local_alert(notify_log_path, today_str, f"通知 sending 日志写入失败：{type(exc).__name__}", summary, now=attempt_time)
                stop_all = True
                group_failed = True
                break

            summary["attempts"] += 1
            try:
                if poster is not None:
                    posted_ok, http_status, detail = poster(endpoint, title, body, priority, timeout)
                else:
                    posted_ok, http_status, detail = _default_ntfy_post(
                        endpoint, title, body, priority, timeout, extra_headers=extra_headers
                    )
            except Exception as exc:  # noqa: BLE001
                posted_ok, http_status, detail = False, None, f"unknown:{type(exc).__name__}"
            detail = _sanitize_detail(str(detail), secrets)
            status_ok = isinstance(http_status, int) and 200 <= http_status < 300
            is_429 = http_status == 429
            not_sent = http_status is None and detail.startswith("not_sent:")
            is_unknown = http_status is None and not not_sent
            if status_ok:
                result_name = "ok"
                group_delivered = True
                acked_at = attempted_at
            elif is_unknown:
                result_name = "unknown"
                acked_at = ""
                group_failed = True
            else:
                result_name = "failed"
                acked_at = ""
                group_failed = True
                if not_sent:
                    not_sent_failures += 1
            result_detail = detail
            if is_429:
                wait_seconds = _retry_after_from_detail(detail, attempt_time)
                cooldown_until = attempt_time.astimezone(dt.timezone.utc) + dt.timedelta(seconds=wait_seconds)
                result_detail = f"http_429:cooldown_until={cooldown_until.isoformat(timespec='seconds')}"
            result_rows = [
                {
                    "date": date, "event_type": ev["event_type"], "attempt": str(attempt),
                    "attempted_at": attempted_at, "acked_at": acked_at,
                    "result": result_name, "http_status": "" if http_status is None else str(http_status),
                    "detail": result_detail, "event_key": event_key(ev),
                }
                for ev in group_events
            ]
            try:
                append_notify_log(notify_log_path, result_rows)
                for row in result_rows:
                    latest_by_key[row["event_key"]] = row
                    if row["result"] == "ok":
                        ok_keys.add(row["event_key"])
            except Exception as exc:  # noqa: BLE001
                summary["log_write_failed"] = True
                summary["failed"] += 1
                _record_local_alert(notify_log_path, today_str, f"通知结果日志写入失败：{type(exc).__name__}", summary, now=attempt_time)
                stop_all = True
                group_failed = True
                break

            if result_name == "ok" or result_name == "unknown":
                if result_name == "unknown":
                    for event in group_events:
                        _alert_unknown_event_locally(notify_log_path, event, summary, now=attempt_time)
                        if summary.get("log_write_failed"):
                            stop_all = True
                            break
                        if event.get("event_type") == "ops_delivery_unknown" or not ops_enabled:
                            continue
                        note = f"原事件日期={event['date']}，类型={event['event_type']}，event_key={event_key(event)}；投递结果未知，请人工核对。"
                        alert_event = make_ops_event(str(event["date"]), "ops_delivery_unknown", note)
                        alert_key = event_key(alert_event)
                        alert_latest = latest_by_key.get(alert_key)
                        if alert_key not in seen_in_batch and alert_key not in ok_keys and not (
                            alert_latest and alert_latest.get("result") in {"sending", "unknown", "ok"}
                        ):
                            seen_in_batch.add(alert_key)
                            groups_to_send.append(((str(alert_event["date"]), "ops"), [alert_event]))
                break
            if is_429:
                summary["cooldown_active"] = True
                summary["cooldown_until"] = cooldown_until.isoformat(timespec="seconds")
                stop_all = True
                break
            if not_sent and attempt < total_attempts:
                delays = (1, 3, 7)
                time.sleep(delays[min(attempt - 1, len(delays) - 1)])
        if group_delivered:
            summary["sent"] += 1
        elif group_failed and not summary.get("log_write_failed"):
            summary["failed"] += 1
        if not_sent_failures >= total_attempts:
            _record_local_alert(
                notify_log_path, today_str,
                f"通知请求未发出，已重试 {not_sent_failures} 次；event_key={event_key(group_events[0])}",
                summary, now=now_getter(),
            )
        if stop_all:
            break

    return summary


def _latest_cooldown(paths: Iterable[Path]) -> tuple[dt.datetime | None, bool]:
    latest: dt.datetime | None = None
    invalid = False
    for path in paths:
        rows, _bad, _tail = _decode_notify_log(path)
        cooldown, bad = _cooldown_from_rows(rows)
        invalid = invalid or bad
        if cooldown is not None and (latest is None or cooldown > latest):
            latest = cooldown
    return latest, invalid


def flush_all_queues(
    sdir: Path,
    effective_mode: str,
    config: dict,
    poster: Callable | None = None,
    max_retries: int = 3,
    timeout: float = 10.0,
    now_fn: Callable[[], dt.datetime] | None = None,
    allow_insecure_local_test: bool = False,
) -> dict:
    """先处理生效目录，再按 shadow 规则检查另一个目录。"""
    now_getter = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    shadow_dir = sdir / "shadow_test"
    live_dir = sdir
    ordered = [live_dir, shadow_dir] if effective_mode == "live" else [shadow_dir, live_dir]
    log_paths = [directory / "notify_log.csv" for directory in (live_dir, shadow_dir)]
    cooldown, invalid = _latest_cooldown(log_paths)
    now_utc = now_getter().astimezone(dt.timezone.utc)
    if invalid or (cooldown is not None and now_utc < cooldown):
        result = {
            "sent": 0, "failed": 0, "skipped_no_endpoint": 0, "attempts": 0,
            "cooldown_active": not invalid, "cooldown_invalid": invalid,
            "cooldown_until": cooldown.isoformat(timespec="seconds") if cooldown else None,
            "log_write_failed": False, "unknown_new": 0, "expired_ops": 0, "directories": [],
        }
        if invalid:
            for path in log_paths:
                if path.exists():
                    _record_local_alert(path, _et_date(now_utc), "两目录通知日志中的 cooldown_until 无法解析，已停止发送", result, now=now_utc)
        return result

    results = []
    combined = {"sent": 0, "failed": 0, "skipped_no_endpoint": 0, "attempts": 0, "unknown_new": 0, "expired_ops": 0, "log_write_failed": False, "cooldown_active": False, "directories": []}
    for directory in ordered:
        pending = directory / "pending_events.jsonl"
        log = directory / "notify_log.csv"
        if not pending.exists() and not log.exists():
            continue
        mode = effective_mode if directory == ordered[0] else "shadow"
        result = flush_pending_notifications(
            pending, log, config, effective_mode=mode, poster=poster, max_retries=max_retries,
            timeout=timeout, now_fn=now_getter, allow_insecure_local_test=allow_insecure_local_test,
        )
        results.append(result)
        combined["directories"].append({"directory": str(directory), **result})
        for key in ("sent", "failed", "skipped_no_endpoint", "attempts", "unknown_new", "expired_ops"):
            combined[key] += int(result.get(key, 0) or 0)
        combined["log_write_failed"] = combined["log_write_failed"] or bool(result.get("log_write_failed"))
        combined["cooldown_active"] = combined["cooldown_active"] or bool(result.get("cooldown_active"))
        combined["cooldown_invalid"] = combined.get("cooldown_invalid", False) or bool(result.get("cooldown_invalid"))
        if result.get("cooldown_until"):
            combined["cooldown_until"] = result["cooldown_until"]
        if result.get("log_bad_lines"):
            combined["log_bad_lines"] = combined.get("log_bad_lines", 0) + int(result["log_bad_lines"])
        if result.get("endpoint_error"):
            combined["endpoint_error"] = result["endpoint_error"]
        if result.get("local_ops_alert"):
            combined["local_ops_alert"] = result["local_ops_alert"]
        if result.get("local_ops_alert_write_failed"):
            combined["local_ops_alert_write_failed"] = True
        if result.get("local_ops_alerts"):
            combined.setdefault("local_ops_alerts", []).extend(result["local_ops_alerts"])
        if result.get("cooldown_invalid") or result.get("log_write_failed") or result.get("cooldown_active"):
            break
    combined["results"] = results
    return combined
