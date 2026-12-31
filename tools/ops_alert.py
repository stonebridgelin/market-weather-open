"""定时任务失败与备份磁盘告警。全局串行锁只保护队列查重和追加。"""
import argparse
import datetime as dt
import os
from pathlib import Path
import re
import shutil
import signal
import sys
import time

from early import notify, state
from early.run import NonBlockingLock, load_config_or_off

LOCK_WAIT = 45 * 60
RESULTS = {"success", "resources", "protocol", "timeout", "exit-code", "signal", "core-dump",
           "watchdog", "start-limit-hit", "oom-kill", "exec-condition", "condition", "skip-condition"}
SIGNALS = {s.name.removeprefix("SIG") for s in signal.Signals}


def job_note(unit: str) -> str:
    """只允许单元名、systemd 结果枚举及退出状态，拒绝透传异常文本。"""
    if not re.fullmatch(r"mw-[a-zA-Z0-9_.-]+\.service", unit):
        unit = "未知"
    result = os.environ.get("MONITOR_SERVICE_RESULT", "")
    if result not in RESULTS:
        result = "未知"
    code = os.environ.get("MONITOR_EXIT_STATUS", "")
    if code not in SIGNALS and not (re.fullmatch(r"[0-9]{1,3}", code) and int(code) <= 255):
        code = "未知"
    return f"单元={unit}，Result={result}，退出码={code}"


def disk_notes(paths: list[Path]) -> tuple[list[str], bool]:
    notes = []
    seen = set()
    failed = False
    for name, path in zip(("备份", "数据"), paths):
        try:
            device = path.stat().st_dev
            if device in seen:
                continue
            usage = shutil.disk_usage(path)
            if usage.total <= 0:
                raise OSError("容量无效")
            seen.add(device)
            if usage.used * 100 >= usage.total * 85:
                notes.append(f"{name}目录使用率达到 85%")
        except OSError:
            failed = True
            print(f"ops_alert {name}目录磁盘检查失败", file=sys.stderr)
    return notes, failed


def acquire(lock: NonBlockingLock) -> bool:
    deadline = time.monotonic() + LOCK_WAIT
    while True:
        status, _ = lock.acquire_status()
        if status != "busy":
            return status == "acquired"
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        time.sleep(min(1.0, remaining))


def _local_failure(sdir: Path, event: dict, now: dt.datetime) -> None:
    if not notify._append_local_ops_alert(sdir / "ops_alerts.jsonl", event["date"], event["note"],
                                          now=now, event_type=event["event_type"]):
        print("ops_alert 本地告警写入失败", file=sys.stderr)


def _valid_path(value: object) -> bool:
    return isinstance(value, str) and bool(value) and "\x00" not in value


def enqueue(sdir: Path, mode: str, event: dict, now: dt.datetime, lock: NonBlockingLock | None) -> bool:
    try:
        if lock is not None and not acquire(lock):
            raise OSError("未取得锁")
        try:
            notify.enqueue_ops_once(sdir, mode, event, now)
        finally:
            if lock is not None:
                lock.release()
    except Exception:
        _local_failure(sdir, event, now)
        return False
    return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", default="/srv/mw/config/early_local.json")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--unit")
    action.add_argument("--disk-locked", nargs=2, type=Path, metavar=("BACKUP", "DATA"))
    action.add_argument("--flush", action="store_true")
    args = parser.parse_args(argv)
    try:
        config, _ = load_config_or_off(args.config)
    except Exception:
        config = None
    if not isinstance(config, dict):
        config = {}
    shadow_dir = config.get("shadow_dir")
    if shadow_dir is not None and not _valid_path(shadow_dir):
        sdir, mode = Path("data/shadow"), "shadow"
    else:
        sdir = Path(shadow_dir or "data/shadow")
        try:
            mode = state.resolve_effective_mode(config, sdir / "shadow_test", fwd_data_dir=Path("data/forward")).effective_mode
        except Exception:
            mode = "shadow"
    now = dt.datetime.now(dt.timezone.utc)
    day = notify._et_date(now)
    if args.disk_locked:
        notes, failed = disk_notes(args.disk_locked)
        for note in notes:
            event = notify.make_ops_event(day, "ops_disk_low", note)
            if not enqueue(sdir, mode, event, now, None):
                failed = True
        return int(failed)
    if args.unit is not None:
        event = notify.make_ops_event(day, "ops_job_failed", job_note(args.unit))
        lock_file = config.get("lock_file")
        if lock_file is not None and not _valid_path(lock_file):
            # 锁配置错误时不能改用另一把锁，也不能按备份已持锁处理。
            _local_failure(sdir, event, now)
            return 1
        lock = NonBlockingLock(lock_file or "/srv/lock/run.lock")
        if not enqueue(sdir, mode, event, now, lock):
            return 1
    try:
        result = notify.flush_all_queues(sdir, mode, config)
        return int(bool(result.get("failed") or result.get("log_write_failed")))
    except Exception:
        print("ops_alert 发送失败", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
