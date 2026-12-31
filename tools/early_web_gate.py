"""早间发布只读门控。调用者须已持有全局锁。"""
import argparse
import datetime as dt
import json
import os
from pathlib import Path
from zoneinfo import ZoneInfo

from early import state


class GateArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        # 参数错误也走门控 JSON 出口。--help 仍由 argparse 处理。
        raise ValueError(message)


def eastern_time():
    return dt.datetime.now(ZoneInfo("America/New_York")).time()


def target_date(value):
    if not state.is_valid_iso_date(value):
        raise argparse.ArgumentTypeError("需要合法的 YYYY-MM-DD 日期")
    return value


def reject_constant(value):
    raise ValueError("非法 JSON 常量")


def read_object(path):
    value = json.loads(path.read_text(encoding="utf-8"), parse_constant=reject_constant)
    if not isinstance(value, dict):
        raise ValueError("需要 JSON 对象")
    return value


def decide(args):
    if not dt.time(18, 5) <= eastern_time() < dt.time(18, 50):
        return 10, "outside_early_window"
    config = read_object(args.config)
    if config.get("EARLY_WEB_ENABLED") is not True:
        return 10, "disabled"
    root = args.fwd_data_dir
    cal = state.RunCalendar(root)
    day, _ = cal.inspect(args.date)
    if day == "non_trading_day":
        return 10, day
    if day != "trading_day":
        return 2, "calendar_error"
    shadow = Path(config.get("shadow_dir", "data/shadow")) / "shadow_test"
    mode = state.resolve_effective_mode(config, shadow, fwd_data_dir=root, cal=cal)
    if mode.reason == "compare_calendar_error":
        return 2, "calendar_error"
    if mode.effective_mode != "live":
        return 10, "not_live"

    web = read_object(args.web_config)
    web_root = web.get("data_dir")
    try:
        same_root = isinstance(web_root, str) and os.path.isdir(web_root) and os.path.samefile(web_root, root)
    except (OSError, ValueError):
        same_root = False
    if not same_root:
        return 2, "data_root_mismatch"
    last = None
    with (root / "rwarn_forward_payloads.jsonl").open("rb") as stream:
        for line in stream:
            if line.endswith(b"\n"):
                last = line
    if last is None or json.loads(last)["date"] != args.date:
        return 10, "payload_not_target"

    try:
        chain = state.read_wprime_main_chain(root / "wprime")
    except (AttributeError, KeyError, TypeError, ValueError):
        # 主链行是非对象或缺失日期时，链校验可能直接抛出结构错误。
        return 2, "wprime_chain_invalid"
    if chain.state == "corrupt":
        return 2, "wprime_chain_invalid"
    # 主链校验已经要求日期严格递增。
    row = chain.rows[-1] if chain.rows else {}
    if (row.get("date"), row.get("status"), row.get("phase")) != (args.date, "computed", "live"):
        return 10, "wprime_not_ready"
    path = Path(web["work_dir"]) / "state.json"
    try:
        publication = read_object(path)
    except (OSError, ValueError):
        return 2, "web_state_unreadable"
    if any(publication.get(key) for key in (
        "pending", "candidate", "pending_rebase", "first_unrecorded", "pending_switch"
    )):
        return 10, "web_state_not_clean"
    return 0, "ok"


def main(argv=None):
    parser = GateArgumentParser()
    for name in ("config", "web-config", "fwd-data-dir"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--date", type=target_date, required=True)
    try:
        rc, reason = decide(parser.parse_args(argv))
    except state.CalendarLoadError:
        rc, reason = 2, "calendar_error"
    except Exception:
        rc, reason = 2, "gate_error"
    print(json.dumps({"go": rc == 0, "reason": reason}, separators=(",", ":")))
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
