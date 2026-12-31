"""22:40 钩子：分两种模式调用。

- `--locked`（锁内，不联网）：读取正式 project_b0_inputs 与 wprime_forward.jsonl，影子期逐日比对
  （含独立核验器 tools.wprime_display_check.rebuild_b0 与可选 /4 网页文件核对）、晚间用已核准载荷补记影子记录、
  登记待发事件（计算失败统一走运维类别）；
- `--notify`（锁外，已释放全局锁）：持有独立 .notify.lock 发送所有未确认成功的待发事件。
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Callable

from . import notify, run as early_run, shadow, state


def _validate_run_identity(obj: object) -> bool:
    if not isinstance(obj, dict):
        return False
    pid = obj.get("pid")
    st = obj.get("start_time")
    bid = obj.get("boot_id")
    return (
        type(pid) is int
        and pid > 0
        and isinstance(st, str)
        and bool(st.strip())
        and isinstance(bid, str)
        and bool(bid.strip())
    )


def _cmdline_has_run_web_sh(args: list[str]) -> bool:
    for arg in args:
        if not arg:
            continue
        if os.path.basename(arg) == "run_web.sh" or arg.endswith("/run_web.sh"):
            return True
    return False


def _parse_proc_stat(stat_text: str) -> tuple[int, str]:
    """解析 /proc/<pid>/stat，返回 (ppid, starttime_field_22)。

    安全处理 comm 字段含空格或右括号的情形：定位最后一个 ')' 后，字段 3（state）为索引 0，
    字段 4（ppid）为索引 1，字段 22（starttime）为索引 19。
    """
    rparen = stat_text.rfind(")")
    if rparen < 0:
        raise ValueError("proc_stat_missing_rparen")
    fields = stat_text[rparen + 2:].split()
    if len(fields) < 20:
        raise ValueError("proc_stat_too_few_fields")
    ppid = int(fields[1])
    starttime = fields[19]
    if not starttime.isdigit():
        raise ValueError("proc_stat_invalid_starttime")
    return ppid, starttime


def _resolve_run_web_identity_darwin(start_pid: int) -> tuple[dict | None, str | None]:
    """仅用于本地 macOS 开发/测试环境（无 /proc）时沿父进程链查找 run_web.sh 祖先。"""
    try:
        boot_proc = subprocess.run(
            ["sysctl", "-n", "kern.bootsessionuuid"],
            capture_output=True,
            text=True,
            check=False,
        )
        boot_id = boot_proc.stdout.strip()
        if boot_proc.returncode != 0 or not boot_id:
            return None, "boot_id_read_failed"
    except OSError as exc:
        return None, f"boot_id_read_failed:{type(exc).__name__}"

    cur = start_pid
    visited: set[int] = set()
    while cur > 1 and cur not in visited:
        visited.add(cur)
        try:
            ps_ppid = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(cur)],
                capture_output=True,
                text=True,
                check=False,
            )
            ps_lstart = subprocess.run(
                ["ps", "-o", "lstart=", "-p", str(cur)],
                capture_output=True,
                text=True,
                check=False,
            )
            ps_args = subprocess.run(
                ["ps", "-o", "args=", "-p", str(cur)],
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            return None, f"ps_read_failed:{type(exc).__name__}"
        if ps_ppid.returncode != 0 or not ps_ppid.stdout.strip():
            return None, "proc_stat_read_failed"
        try:
            ppid = int(ps_ppid.stdout.strip())
        except ValueError:
            return None, "proc_stat_parse_failed"
        start_time = ps_lstart.stdout.strip()
        args_tokens = ps_args.stdout.strip().split()
        if _cmdline_has_run_web_sh(args_tokens):
            if not start_time:
                return None, "proc_starttime_empty"
            return {"pid": cur, "start_time": start_time, "boot_id": boot_id}, None
        cur = ppid
    return None, "run_web_ancestor_not_found"


def resolve_run_web_identity(
    *,
    pid: int | None = None,
    proc_root: Path = Path("/proc"),
) -> tuple[dict | None, str | None]:
    """沿进程链向上查找最近一个命令行含 run_web.sh 的祖先进程，返回其执行身份（B06）。

    Linux 生产路径严格读取：
    - /proc/<pid>/cmdline（含 run_web.sh）
    - /proc/<pid>/stat 第 22 字段（启动时间 starttime）与第 4 字段（ppid）
    - /proc/sys/kernel/random/boot_id
    返回 (identity_dict, None) 或 (None, error_reason)。
    """
    start_pid = os.getpid() if pid is None else int(pid)
    if sys.platform == "darwin" and proc_root == Path("/proc") and not proc_root.exists():
        return _resolve_run_web_identity_darwin(start_pid)

    boot_id_path = proc_root / "sys" / "kernel" / "random" / "boot_id"
    try:
        boot_id = boot_id_path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"boot_id_read_failed:{type(exc).__name__}"
    if not boot_id:
        return None, "boot_id_empty"

    cur = start_pid
    visited: set[int] = set()
    while cur > 0 and cur not in visited:
        visited.add(cur)
        stat_path = proc_root / str(cur) / "stat"
        cmd_path = proc_root / str(cur) / "cmdline"
        try:
            stat_text = stat_path.read_text(encoding="utf-8")
            ppid, start_time = _parse_proc_stat(stat_text)
            raw_cmd = cmd_path.read_bytes()
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            return None, f"proc_read_failed:{type(exc).__name__}"

        cmd_args = [tok.decode("utf-8", errors="replace") for tok in raw_cmd.split(b"\x00") if tok]
        if _cmdline_has_run_web_sh(cmd_args):
            return {"pid": cur, "start_time": start_time, "boot_id": boot_id}, None
        if ppid <= 0 or ppid == cur:
            break
        cur = ppid

    return None, "run_web_ancestor_not_found"


def _get_run_identity(
    run_identity_fn: Callable[[], tuple[dict | None, str | None]] | None = None,
) -> tuple[dict | None, str | None]:
    if run_identity_fn is not None:
        try:
            ident, err = run_identity_fn()
        except Exception as exc:  # noqa: BLE001
            return None, f"identity_fn_error:{type(exc).__name__}"
        if err or not _validate_run_identity(ident):
            return None, err or "identity_invalid"
        return ident, None
    return resolve_run_web_identity()


def _append_compare_row(compare_path: Path, row: dict) -> None:
    compare_path.parent.mkdir(parents=True, exist_ok=True)
    with compare_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(row, ensure_ascii=False) + "\n")


def _existing_counted_dates(compare_path: Path) -> set[str]:
    if not compare_path.exists():
        return set()
    dates: set[str] = set()
    try:
        raw_lines = compare_path.read_bytes().decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return dates
    for line in raw_lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and obj.get("counted") is True and obj.get("matched") is True and obj.get("date"):
            dates.add(str(obj["date"]))
    return dates


def _load_approved_payload_for_date(fwd_data_dir: Path, target_date: str) -> dict | None:
    """从 rwarn_forward_payloads.jsonl 读取目标日已核准载荷（晚间补算绝不传 payload=None，R4）。"""
    from fwd import payload as fwd_payload

    try:
        lines = fwd_payload.read_lines(str(fwd_data_dir))
    except Exception:  # noqa: BLE001
        return None
    for line in reversed(lines):
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if str(obj.get("date")) == target_date:
            return obj
    return None


def run_late_locked(
    config: dict,
    *,
    fwd_data_dir: Path,
    wprime_rc: int,
    target_date: str | None = None,
    shadow_dir: Path | None = None,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    research_fetcher: Callable[[str, dict], tuple[float | None, float | None]] | None = None,
    now_fn: Callable[[], dt.datetime] | None = None,
    env=None,
    run_identity_fn: Callable[[], tuple[dict | None, str | None]] | None = None,
) -> dict:
    """22:40 锁内步骤（绝不联网）。"""
    # G2：总开关 EARLY_MODE=off 时立即以 0 退出，不计算、不写任何文件、不排队、不发送
    if state.is_early_off(config):
        return {"exit_code": 0, "status": "off", "reason": "early_mode_off", "closure_problems": []}

    now_getter = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    if target_date is None:
        from fwd.timeutil import ET
        target_date = str(now_getter().astimezone(ET).date())

    sdir = shadow_dir or Path(config.get("shadow_dir", "data/shadow"))
    shadow_test_dir = sdir / "shadow_test"
    run_calendar = state.RunCalendar(fwd_data_dir, env=env)
    try:
        closure_problems = run_calendar.report_closure_problems()
        calendar_state, calendar_reason = run_calendar.inspect(target_date, is_trading_day_fn)
    except Exception as exc:  # noqa: BLE001
        calendar_state = "calendar_error"
        calendar_reason = exc.reason if isinstance(exc, state.CalendarLoadError) else type(exc).__name__
        closure_problems = []
    if calendar_state == "non_trading_day":
        if wprime_rc != 0:
            mode = state.resolve_effective_mode(
                config, shadow_test_dir, is_trading_day_fn=is_trading_day_fn,
                fwd_data_dir=fwd_data_dir, env=env, cal=run_calendar,
            ).effective_mode
            active_dir = sdir if mode == "live" else shadow_test_dir
            notify.append_pending_events(
                active_dir / "pending_events.jsonl",
                notify.make_compute_failed_events(target_date, f"22:40 wprime daily 退出码 {wprime_rc}"),
                now=now_getter(),
            )
        return {"exit_code": 0, "status": "non_trading_day", "date": target_date, "closure_problems": closure_problems}
    if calendar_state == "calendar_error":
        mode = state.resolve_effective_mode(
            config, shadow_test_dir, is_trading_day_fn=is_trading_day_fn,
            fwd_data_dir=fwd_data_dir, env=env, cal=run_calendar,
        ).effective_mode
        active_dir = sdir if mode == "live" else shadow_test_dir
        err_msg = f"入口自检主交易日历读取异常（calendar_load_error:{calendar_reason}）"
        notify.append_pending_events(
            active_dir / "pending_events.jsonl",
            notify.make_compute_failed_events(target_date, err_msg),
            now=now_getter(),
        )
        return {"exit_code": 1, "status": "calendar_error", "reason": calendar_reason, "date": target_date, "closure_problems": closure_problems}

    # B06：每次 --locked 开始时，先使同日旧的待核验标记失效（移入审计目录并记审计日志，不删除）
    _invalidate_pending_web_verify(shadow_test_dir, target_date, "superseded_by_locked_run", now_getter())
    mode_decision = state.resolve_effective_mode(
        config,
        shadow_test_dir,
        is_trading_day_fn=is_trading_day_fn,
        fwd_data_dir=fwd_data_dir,
        env=env,
        cal=run_calendar,
    )
    effective_mode = mode_decision.effective_mode
    active_dir = sdir if effective_mode == "live" else shadow_test_dir
    pending_path = active_dir / "pending_events.jsonl"
    shadow_log_path = active_dir / "shadow_log.csv"
    research_errors: list[str] = []

    if mode_decision.alert_message:
        notify.append_pending_events(
            shadow_test_dir / "pending_events.jsonl",
            [notify.make_ops_event(target_date, "ops_live_fallback", mode_decision.alert_message)],
            now=now_getter(),
        )

    # 1. 若 wprime daily 失败：统一走运维类别（R9），并封存研究缺失与任务失败记录（R6）
    if wprime_rc != 0:
        notify.append_pending_events(
            pending_path,
            notify.make_compute_failed_events(target_date, f"22:40 wprime daily 退出码 {wprime_rc}"),
            now=now_getter(),
        )
        if bool(config.get("SHADOW_LOG_ENABLED", True)):
            try:
                shadow.seal_research_missing_day(
                    active_dir, target_date, f"wprime_daily_rc_{wprime_rc}", now=now_getter()
                )
            except Exception as exc:  # noqa: BLE001
                research_errors.append(f"seal_missing:{type(exc).__name__}: {exc}")
            try:
                src_label = "晚间补算" if effective_mode == "live" else "测试-晚间补算"
                shadow.append_shadow_log_once(
                    shadow_log_path,
                    shadow.make_failed_shadow_row(target_date),
                    source=src_label,
                    now=now_getter(),
                )
            except Exception as exc:  # noqa: BLE001
                research_errors.append(f"{type(exc).__name__}: {exc}")
        return {
            "exit_code": 0,
            "status": "wprime_failed_recorded",
            "date": target_date,
            "effective_mode": effective_mode,
            "mode_reason": mode_decision.reason,
            "research_errors": research_errors,
            "closure_problems": closure_problems,
        }

    # 2. 加载正式 project_b0_inputs（R1：缺失即报错告警，禁止回退简化路径）
    try:
        b0_inputs = state.load_project_b0_inputs(config, fwd_data_dir)
    except state.ConfigError as exc:
        err_msg = f"22:40 project_b0_inputs 配置错误：{exc}"
        notify.append_pending_events(
            pending_path,
            [notify.make_ops_event(target_date, "ops_config_error", err_msg)],
            now=now_getter(),
        )
        return {
            "exit_code": 1,
            "status": "config_error",
            "reason": err_msg,
            "date": target_date,
            "effective_mode": effective_mode,
            "mode_reason": mode_decision.reason,
            "research_errors": research_errors,
            "closure_problems": closure_problems,
        }

    # 3. 核验并读取 wprime_forward.jsonl（R3：区分 missing_file / empty_chain / corrupt / 缺当日行）
    from wprime import constants as wp_const

    formal_wdir = fwd_data_dir / wp_const.SUBDIR
    formal_chain = state.read_wprime_main_chain(formal_wdir)
    if formal_chain.state == "corrupt":
        err_msg = f"22:40 正式主记录链损坏：{formal_chain.reason}"
        notify.append_pending_events(
            pending_path,
            notify.make_compute_failed_events(target_date, err_msg),
            now=now_getter(),
        )
        return {
            "exit_code": 1,
            "status": "formal_chain_corrupt",
            "reason": err_msg,
            "date": target_date,
            "effective_mode": effective_mode,
            "mode_reason": mode_decision.reason,
            "research_errors": research_errors,
            "closure_problems": closure_problems,
        }

    b0_rows = state.project_b0_from_main_rows(formal_chain.rows, b0_inputs) if formal_chain.rows else []
    formal_today = early_run.extract_compare_record(b0_rows, target_date)

    # 若正式主行缺失目标日，不得记为成功（R3）
    if formal_today is None:
        reason = (
            f"formal_chain_{formal_chain.state}"
            if formal_chain.state != "ok"
            else f"formal_target_row_missing:{target_date}"
        )
        notify.append_pending_events(
            pending_path,
            notify.make_compute_failed_events(target_date, f"22:40 正式 W′ 主行缺失（{reason}）"),
            now=now_getter(),
        )
        compare_result = None
        if effective_mode == "shadow":
            compare_result = _compare_shadow_day(
                shadow_test_dir=shadow_test_dir,
                target_date=target_date,
                formal_fields=None,
                b0_inputs=b0_inputs,
                b0_rows=b0_rows,
                now=now_getter(),
                is_trading_day_fn=is_trading_day_fn,
                fwd_data_dir=fwd_data_dir,
                env=env,
                cal=run_calendar,
            )
        return {
            "exit_code": 1,
            "status": "formal_missing_target",
            "reason": reason,
            "date": target_date,
            "effective_mode": effective_mode,
            "mode_reason": mode_decision.reason,
            "compare": compare_result,
            "research_errors": research_errors,
            "closure_problems": closure_problems,
        }

    compare_result = None
    if effective_mode == "shadow":
        compare_result = _compare_shadow_day(
            shadow_test_dir=shadow_test_dir,
            target_date=target_date,
            formal_fields=formal_today,
            b0_inputs=b0_inputs,
            b0_rows=b0_rows,
            now=now_getter(),
            is_trading_day_fn=is_trading_day_fn,
            fwd_data_dir=fwd_data_dir,
            env=env,
            cal=run_calendar,
            allow_final_count=False,
            run_identity_fn=run_identity_fn,
        )
    else:
        mkt_events = notify.detect_market_events(b0_rows, target_date)
        notify.append_pending_events(pending_path, mkt_events, now=now_getter())

        # 研究部分独立异常处理：只有当日尚无影子记录时才用已核准载荷补记（source="晚间补算"，R4/N02/B04）
        if bool(config.get("SHADOW_LOG_ENABLED", True)) and target_date not in shadow.shadow_log_dates(shadow_log_path):
            approved_payload = _load_approved_payload_for_date(fwd_data_dir, target_date)
            cal_start = min([r["date"] for r in b0_inputs.hist_rows] + [b0_inputs.split, target_date])
            try:
                master_dates = early_run._master_dates_from_calendar(
                    fwd_data_dir, cal_start, target_date, env=env, cal=run_calendar
                )
            except Exception as cal_exc:  # noqa: BLE001
                err_msg = f"22:40 主交易日历加载失败：{type(cal_exc).__name__}"
                research_errors.append(err_msg)
                notify.append_pending_events(
                    pending_path,
                    notify.make_compute_failed_events(target_date, err_msg),
                    now=now_getter(),
                )
                return {
                    "exit_code": 1,
                    "status": "calendar_error",
                    "reason": err_msg,
                    "date": target_date,
                    "effective_mode": effective_mode,
                    "mode_reason": mode_decision.reason,
                    "research_errors": research_errors,
                    "closure_problems": closure_problems,
                }
            early_run._run_research_isolated(
                fwd_data_dir=fwd_data_dir,
                storage_dir=sdir,
                shadow_log_path=shadow_log_path,
                b0_rows=b0_rows,
                target_date=target_date,
                payload=approved_payload,
                master_dates=master_dates,
                research_fetcher=research_fetcher,
                source="晚间补算",
                now=now_getter(),
                errors=research_errors,
                env=env,
                cal=run_calendar,
            )

    return {
        "exit_code": 0,
        "status": "ok",
        "date": target_date,
        "effective_mode": effective_mode,
        "mode_reason": mode_decision.reason,
        "compare": compare_result,
        "research_errors": research_errors,
        "closure_problems": closure_problems,
    }


def _pending_web_verify_path(shadow_test_dir: Path, target_date: str) -> Path:
    return shadow_test_dir / "pending_web_verify" / f"{target_date}.json"


def _invalidate_pending_web_verify(
    shadow_test_dir: Path,
    target_date: str,
    reason: str,
    now: dt.datetime,
) -> bool:
    """将同日旧待核验文件移入审计归档目录并追加审计日志（绝不直接删除，B06）。"""
    pend_path = _pending_web_verify_path(shadow_test_dir, target_date)
    if not pend_path.exists():
        return False
    raw = pend_path.read_bytes()
    ts = now.isoformat(timespec="seconds")
    audit_dir = shadow_test_dir / "pending_web_verify" / "audit"
    audit_dir.mkdir(parents=True, exist_ok=True)
    safe_ts = ts.replace(":", "").replace("+", "_")
    seq = 0
    archived = audit_dir / f"{target_date}.{safe_ts}.{seq}.json"
    while archived.exists():
        seq += 1
        archived = audit_dir / f"{target_date}.{safe_ts}.{seq}.json"
    pend_path.rename(archived)

    from hashlib import sha256

    audit_log = shadow_test_dir / "pending_web_verify_audit.jsonl"
    entry = {
        "date": target_date,
        "invalidated_at": ts,
        "reason": reason,
        "archived_file": archived.name,
        "sha256": sha256(raw).hexdigest(),
        "byte_len": len(raw),
    }
    with audit_log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return True


def _compare_shadow_day(
    *,
    shadow_test_dir: Path,
    target_date: str,
    formal_fields: dict | None,
    b0_inputs: state.B0Inputs,
    b0_rows: list[dict],
    now: dt.datetime,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    fwd_data_dir: Path | None = None,
    env=None,
    cal: state.RunCalendar | None = None,
    allow_final_count: bool = False,
    run_identity_fn: Callable[[], tuple[dict | None, str | None]] | None = None,
) -> dict:
    """影子期逐日比对（R1、R7、B02、B06）：
    - allow_final_count=False（--locked 构建前阶段）：一律不产生新的有效验收计数，
      仅完成早晚结果与独立核验器 rebuild_b0 比对；一致时登记待核验标记 pending_web_verify/<date>.json；
    - allow_final_count=True（--verify-web 构建后阶段）：检查最新构建的 /4 网页文件覆盖目标日且一致，
      三项核验全部通过才落最终计数 counted=True。
    """
    compare_path = shadow_test_dir / "compare.jsonl"
    fail_flag = shadow_test_dir / "compare_failed.json"
    run_file = shadow_test_dir / "shadow_runs" / f"{target_date}.json"
    ts = now.isoformat(timespec="seconds")
    code_ver = state.early_code_version()

    def _record_and_return(rec: dict) -> dict:
        _append_compare_row(compare_path, rec)
        return rec

    if not state.is_valid_iso_date(target_date):
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "invalid_date_format",
            "code_version": code_ver,
        })

    run_calendar = cal
    if run_calendar is None and (fwd_data_dir is not None or env is not None):
        run_calendar = state.RunCalendar(fwd_data_dir or Path(env.data_dir), env=env)
    if run_calendar is not None:
        trading_checker = lambda d: run_calendar.inspect(d, is_trading_day_fn)[0] == "trading_day"
    else:
        trading_checker = is_trading_day_fn or (
            lambda d: state._default_is_trading_day(d, fwd_data_dir=fwd_data_dir, env=env)
        )
    try:
        is_session = bool(trading_checker(target_date))
    except Exception as exc:  # noqa: BLE001
        reason = exc.reason if isinstance(exc, state.CalendarLoadError) else type(exc).__name__
        return {
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": f"calendar_error:{reason}",
            "code_version": code_ver,
        }
    if not is_session:
        return {
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "non_trading_day",
            "code_version": code_ver,
        }

    if fail_flag.exists():
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "stopped_after_prior_mismatch",
            "code_version": code_ver,
        })

    if not run_file.exists():
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "early_run_missing",
            "code_version": code_ver,
        })

    try:
        early_obj = json.loads(run_file.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": f"early_run_corrupt:{type(exc).__name__}",
            "code_version": code_ver,
        })

    if not isinstance(early_obj, dict) or early_obj.get("date") != target_date:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "early_date_mismatch",
            "code_version": code_ver,
        })

    indep = early_obj.get("independent")
    if not state.is_true_bool(indep) or indep is not True:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": str(early_obj.get("reason", "early_not_independent")),
            "code_version": code_ver,
        })

    early_fields = early_obj.get("fields")
    early_errs = state.validate_compare_fields(early_fields)
    if early_errs:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "early_fields_invalid",
            "field_errors": early_errs,
            "code_version": code_ver,
        })

    # B02：严格校验早间比对件自身证据完整（禁止用 formal 摘要代填缺失字段）
    early_code_ver = early_obj.get("code_version")
    early_input_digest = early_obj.get("input_digest")
    early_result_digest = early_obj.get("result_digest")
    if (
        not state.is_sha256_hex(early_code_ver)
        or not state.is_sha256_hex(early_input_digest)
        or not state.is_sha256_hex(early_result_digest)
        or early_result_digest != state.canon_sha256(early_fields)
    ):
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "early_evidence_incomplete",
            "code_version": code_ver,
        })

    if formal_fields is None:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "formal_result_incomplete",
            "code_version": code_ver,
        })

    formal_errs = state.validate_compare_fields(formal_fields)
    if formal_errs:
        return _record_and_return({
            "date": target_date,
            "compared_at": ts,
            "matched": None,
            "counted": False,
            "reason": "formal_fields_invalid",
            "field_errors": formal_errs,
            "code_version": code_ver,
        })

    # 逐字段严格比较（所有 7 个键均已校验存在且类型合法）
    diffs = {
        k: {"early": early_fields[k], "formal": formal_fields[k]}
        for k in state.COMPARE_FIELDS
        if early_fields[k] != formal_fields[k]
    }

    # 第三方核对：
    # - --locked 阶段（allow_final_count=False）：只检查独立核验器 rebuild_b0，绝不因构建前已有旧/同日网页而提前计数（B06）；
    # - --verify-web 阶段（allow_final_count=True）：同时核对构建后的 /4 网页文件覆盖 target_date 且完全一致。
    third_party = state.verify_b0_with_third_party(b0_inputs, b0_rows, target_date=target_date)

    formal_input_digest = b0_inputs.input_digest
    formal_result_digest = state.canon_sha256(formal_fields)
    binding_ok = (
        early_code_ver == code_ver
        and early_input_digest == formal_input_digest
        and early_result_digest == formal_result_digest
    )

    has_tp_mismatch = third_party["mismatch"] if allow_final_count else (not third_party["verifier_ok"])
    if diffs or has_tp_mismatch or not binding_ok:
        if diffs:
            reason = "field_mismatch"
        elif has_tp_mismatch:
            reason = "third_party_b0_mismatch"
        else:
            reason = "batch_binding_mismatch"
        rec = {
            "date": target_date,
            "compared_at": ts,
            "matched": False,
            "counted": False,
            "reason": reason,
            "diffs": diffs,
            "third_party_b0_matched": bool(third_party["verifier_ok"] and (not allow_final_count or not third_party["published_v4_diffs"])),
            "verifier_diffs": third_party["verifier_diffs"],
            "published_v4_checked": bool(third_party["published_v4_checked"]) if allow_final_count else False,
            "published_v4_status": third_party["published_v4_status"] if allow_final_count else "pending_post_build",
            "published_v4_diffs": third_party["published_v4_diffs"] if allow_final_count else {},
            "code_version": code_ver,
            "early_code_version": early_code_ver,
            "formal_code_version": code_ver,
            "early_input_digest": early_input_digest,
            "formal_input_digest": formal_input_digest,
            "early_result_digest": early_result_digest,
            "formal_result_digest": formal_result_digest,
            "fields": formal_fields,
        }
        _append_compare_row(compare_path, rec)
        fail_flag.parent.mkdir(parents=True, exist_ok=True)
        fail_flag.write_text(json.dumps(rec, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        notify.append_pending_events(
            shadow_test_dir / "pending_events.jsonl",
            [notify.make_ops_event(target_date, "ops_shadow_mismatch", f"影子期 {target_date} 比对不一致（{reason}）")],
            now=now,
        )
        return rec

    # B06：--locked 构建前阶段一律不计数，绑定本次 run_web.sh 执行身份后登记待核验标记
    if not allow_final_count:
        run_ident, ident_err = _get_run_identity(run_identity_fn)
        if run_ident is None:
            rec = {
                "date": target_date,
                "compared_at": ts,
                "matched": True,
                "counted": False,
                "reason": f"run_identity_unavailable:{ident_err}",
                "third_party_b0_matched": True,
                "published_v4_checked": False,
                "published_v4_status": "pending_post_build",
                "code_version": code_ver,
                "early_code_version": early_code_ver,
                "formal_code_version": code_ver,
                "early_input_digest": early_input_digest,
                "formal_input_digest": formal_input_digest,
                "early_result_digest": early_result_digest,
                "formal_result_digest": formal_result_digest,
                "fields": formal_fields,
            }
            return _record_and_return(rec)

        pend_path = _pending_web_verify_path(shadow_test_dir, target_date)
        pend_path.parent.mkdir(parents=True, exist_ok=True)
        pend_path.write_text(
            json.dumps(
                {
                    "date": target_date,
                    "registered_at": ts,
                    "run_identity": run_ident,
                    "code_version": code_ver,
                    "early_code_version": early_code_ver,
                    "formal_code_version": code_ver,
                    "early_input_digest": early_input_digest,
                    "formal_input_digest": formal_input_digest,
                    "early_result_digest": early_result_digest,
                    "formal_result_digest": formal_result_digest,
                },
                ensure_ascii=False,
                indent=2,
            ) + "\n",
            encoding="utf-8",
        )
        rec = {
            "date": target_date,
            "compared_at": ts,
            "matched": True,
            "counted": False,
            "reason": "pending_published_v4_verify",
            "third_party_b0_matched": True,
            "published_v4_checked": False,
            "published_v4_status": "pending_post_build",
            "code_version": code_ver,
            "early_code_version": early_code_ver,
            "formal_code_version": code_ver,
            "early_input_digest": early_input_digest,
            "formal_input_digest": formal_input_digest,
            "early_result_digest": early_result_digest,
            "formal_result_digest": formal_result_digest,
            "fields": formal_fields,
        }
        return _record_and_return(rec)

    # --verify-web 阶段：若构建后网页 /4 仍未覆盖目标日（如 build.py 跳过/失败），暂不计数、不记比对不一致
    if not third_party["published_v4_checked"]:
        rec = {
            "date": target_date,
            "compared_at": ts,
            "matched": True,
            "counted": False,
            "reason": "pending_published_v4_verify",
            "third_party_b0_matched": True,
            "published_v4_checked": False,
            "published_v4_status": third_party["published_v4_status"],
            "code_version": code_ver,
            "early_code_version": early_code_ver,
            "formal_code_version": code_ver,
            "early_input_digest": early_input_digest,
            "formal_input_digest": formal_input_digest,
            "early_result_digest": early_result_digest,
            "formal_result_digest": formal_result_digest,
            "fields": formal_fields,
        }
        return _record_and_return(rec)

    already_counted = target_date in _existing_counted_dates(compare_path)
    rec = {
        "date": target_date,
        "compared_at": ts,
        "matched": True,
        "counted": not already_counted,
        "reason": "duplicate_date" if already_counted else "matched",
        "third_party_b0_matched": True,
        "published_v4_checked": True,
        "published_v4_status": third_party["published_v4_status"],
        "code_version": code_ver,
        "early_code_version": early_code_ver,
        "formal_code_version": code_ver,
        "early_input_digest": early_input_digest,
        "formal_input_digest": formal_input_digest,
        "early_result_digest": early_result_digest,
        "formal_result_digest": formal_result_digest,
        "fields": formal_fields,
    }
    return _record_and_return(rec)


def run_late_verify_web(
    config: dict,
    *,
    fwd_data_dir: Path,
    wprime_rc: int,
    target_date: str | None = None,
    shadow_dir: Path | None = None,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    now_fn: Callable[[], dt.datetime] | None = None,
    env=None,
    run_identity_fn: Callable[[], tuple[dict | None, str | None]] | None = None,
) -> dict:
    """build.py 完成后（仍在全局锁内、不联网）依据构建前登记的待核验记录完成目标日网页 /4 核验并落计数（B06、N06）。

    不重新判定运行模式、不因模式切换而跳过：读取并严格校验待核验记录的完整性、日期、run_web.sh 执行身份
    （pid、start_time、boot_id）、三个代码版本字段（code_version/early_code_version/formal_code_version）、
    输入摘要与结果摘要，全部与本次重新计算一致后才执行网页 /4 核验与计数；任一不符不得计数并登记审计。
    """
    # G2：总开关 EARLY_MODE=off 时立即以 0 退出，不计算、不写任何文件
    if state.is_early_off(config):
        return {"exit_code": 0, "status": "off", "reason": "early_mode_off", "closure_problems": []}

    now_getter = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    now_ts = now_getter()
    if target_date is None:
        from fwd.timeutil import ET
        target_date = str(now_ts.astimezone(ET).date())

    sdir = shadow_dir or Path(config.get("shadow_dir", "data/shadow"))
    shadow_test_dir = sdir / "shadow_test"
    run_calendar = state.RunCalendar(fwd_data_dir, env=env)
    try:
        closure_problems = run_calendar.report_closure_problems()
        calendar_state, calendar_reason = run_calendar.inspect(target_date, is_trading_day_fn)
    except Exception as exc:  # noqa: BLE001
        calendar_state = "calendar_error"
        calendar_reason = exc.reason if isinstance(exc, state.CalendarLoadError) else type(exc).__name__
        closure_problems = []
    if calendar_state == "non_trading_day":
        return {"exit_code": 0, "status": "non_trading_day", "date": target_date, "closure_problems": closure_problems}
    if calendar_state == "calendar_error":
        return {"exit_code": 1, "status": "calendar_error", "reason": calendar_reason, "date": target_date, "closure_problems": closure_problems}

    compare_path = shadow_test_dir / "compare.jsonl"
    pend_path = _pending_web_verify_path(shadow_test_dir, target_date)
    if wprime_rc != 0 or not pend_path.is_file():
        return {
            "exit_code": 0,
            "status": "skipped",
            "date": target_date,
            "closure_problems": closure_problems,
        }

    def _reject_pending(reason: str) -> dict:
        rec = {
            "date": target_date,
            "compared_at": now_ts.isoformat(timespec="seconds"),
            "matched": None,
            "counted": False,
            "reason": reason,
            "code_version": state.early_code_version(),
        }
        _append_compare_row(compare_path, rec)
        _invalidate_pending_web_verify(shadow_test_dir, target_date, reason, now_ts)
        return {
            "exit_code": 1,
            "status": reason,
            "date": target_date,
            "compare": rec,
            "closure_problems": closure_problems,
        }

    # 1. 读取并校验待核验记录的完整性、日期、执行身份、三项代码版本与两项摘要
    try:
        raw_text = pend_path.read_bytes().decode("utf-8")
        if not raw_text.strip():
            return _reject_pending("pending_web_verify_empty")
        pend_obj = json.loads(raw_text)
    except (OSError, UnicodeDecodeError, ValueError):
        return _reject_pending("pending_web_verify_corrupt")

    if not isinstance(pend_obj, dict) or pend_obj.get("date") != target_date:
        return _reject_pending("pending_web_verify_invalid")

    pend_ident = pend_obj.get("run_identity")
    if not _validate_run_identity(pend_ident):
        return _reject_pending("pending_web_verify_run_identity_invalid")

    cur_ident, ident_err = _get_run_identity(run_identity_fn)
    if cur_ident is None:
        return _reject_pending(f"run_identity_unavailable:{ident_err}")
    if (
        pend_ident["pid"] != cur_ident["pid"]
        or pend_ident["start_time"] != cur_ident["start_time"]
        or pend_ident["boot_id"] != cur_ident["boot_id"]
    ):
        return _reject_pending("pending_web_verify_run_identity_mismatch")

    # N06：code_version、early_code_version、formal_code_version 三字段全部必填且须为合法 SHA-256
    req_digests = (
        "code_version",
        "early_code_version",
        "formal_code_version",
        "early_input_digest",
        "formal_input_digest",
        "early_result_digest",
        "formal_result_digest",
    )
    if any(not state.is_sha256_hex(pend_obj.get(k)) for k in req_digests):
        return _reject_pending("pending_web_verify_invalid")
    if (
        pend_obj["early_input_digest"] != pend_obj["formal_input_digest"]
        or pend_obj["early_result_digest"] != pend_obj["formal_result_digest"]
    ):
        return _reject_pending("pending_web_verify_digest_mismatch")

    try:
        b0_inputs = state.load_project_b0_inputs(config, fwd_data_dir)
    except state.ConfigError as exc:
        return {
            "exit_code": 1,
            "status": "config_error",
            "reason": str(exc),
            "date": target_date,
            "closure_problems": closure_problems,
        }

    from wprime import constants as wp_const

    formal_chain = state.read_wprime_main_chain(fwd_data_dir / wp_const.SUBDIR)
    if formal_chain.state != "ok":
        return {
            "exit_code": 1,
            "status": f"formal_chain_{formal_chain.state}",
            "date": target_date,
            "closure_problems": closure_problems,
        }

    b0_rows = state.project_b0_from_main_rows(formal_chain.rows, b0_inputs)
    formal_today = early_run.extract_compare_record(b0_rows, target_date)
    if formal_today is None or state.validate_compare_fields(formal_today):
        return _reject_pending("pending_web_verify_formal_invalid")

    # 2. 核对待核验记录中的三个代码版本、输入摘要与结果摘要与本次重新计算完全一致（N06）
    current_code_ver = state.early_code_version()
    current_input_digest = b0_inputs.input_digest
    current_result_digest = state.canon_sha256(formal_today)
    if (
        pend_obj["code_version"] != current_code_ver
        or pend_obj["early_code_version"] != current_code_ver
        or pend_obj["formal_code_version"] != current_code_ver
        or pend_obj["formal_input_digest"] != current_input_digest
        or pend_obj["formal_result_digest"] != current_result_digest
    ):
        return _reject_pending("pending_web_verify_digest_mismatch")

    cmp_res = _compare_shadow_day(
        shadow_test_dir=shadow_test_dir,
        target_date=target_date,
        formal_fields=formal_today,
        b0_inputs=b0_inputs,
        b0_rows=b0_rows,
        now=now_ts,
        is_trading_day_fn=is_trading_day_fn,
        fwd_data_dir=fwd_data_dir,
        env=env,
        cal=run_calendar,
        allow_final_count=True,
    )
    # 核验完成后将待核验记录移入审计归档（不删除）
    if cmp_res.get("counted") is True or cmp_res.get("matched") is False or cmp_res.get("reason") == "duplicate_date":
        _invalidate_pending_web_verify(shadow_test_dir, target_date, f"completed:{cmp_res.get('reason')}", now_ts)
    return {
        "exit_code": 0,
        "status": "ok",
        "date": target_date,
        "compare": cmp_res,
        "closure_problems": closure_problems,
    }


def run_late_notify(
    config: dict,
    *,
    shadow_dir: Path | None = None,
    poster: Callable | None = None,
    now_fn: Callable[[], dt.datetime] | None = None,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    fwd_data_dir: Path | None = None,
    env=None,
    allow_insecure_local_test: bool = False,
) -> dict:
    """22:40 锁外步骤：发送所有未确认成功的待发事件。"""
    # G2：总开关 EARLY_MODE=off 时立即以 0 退出，不写任何文件、不发送
    if state.is_early_off(config):
        return {"exit_code": 0, "status": "off", "reason": "early_mode_off", "closure_problems": []}

    sdir = shadow_dir or Path(config.get("shadow_dir", "data/shadow"))
    shadow_test_dir = sdir / "shadow_test"
    calendar_dir = fwd_data_dir or (Path(env.data_dir) if env is not None else Path("data/forward"))
    run_calendar = state.RunCalendar(calendar_dir, env=env)
    try:
        closure_problems = run_calendar.report_closure_problems()
    except Exception:
        closure_problems = []
    mode_decision = state.resolve_effective_mode(
        config,
        shadow_test_dir,
        is_trading_day_fn=is_trading_day_fn,
        fwd_data_dir=fwd_data_dir,
        env=env,
        cal=run_calendar,
    )
    effective_mode = mode_decision.effective_mode

    notify_res = notify.flush_all_queues(
        sdir, effective_mode, config, poster=poster, now_fn=now_fn,
        allow_insecure_local_test=allow_insecure_local_test,
    )
    failed = bool(
        notify_res.get("failed")
        or notify_res.get("skipped_no_endpoint")
        or notify_res.get("unknown_new")
        or notify_res.get("log_write_failed")
        or notify_res.get("cooldown_active")
        or notify_res.get("cooldown_invalid")
    )
    return {
        "exit_code": 1 if failed else 0,
        "effective_mode": effective_mode,
        "notify": notify_res,
        "closure_problems": closure_problems,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="22:40 钩子：锁内补记比对 / 锁外补发通知")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--locked", action="store_true", help="锁内模式（build.py 之前，不联网）")
    mode_group.add_argument("--verify-web", action="store_true", help="锁内网页 /4 核验模式（build.py 之后、解锁之前，不联网）")
    mode_group.add_argument("--notify", action="store_true", help="锁外通知模式")
    parser.add_argument("--config", required=True, help="early_local.json 路径")
    parser.add_argument("--fwd-data-dir", default="data/forward", help="记录器 data/forward 目录")
    parser.add_argument("--wprime-rc", type=int, default=0, help="wprime daily 原始退出码（--locked / --verify-web 使用）")
    parser.add_argument("--date", default=None, help="目标交易日 YYYY-MM-DD（默认美东当日）")
    args = parser.parse_args(argv)

    if args.date is not None and not state.is_valid_iso_date(args.date):
        print(json.dumps({"exit_code": 2, "status": "invalid_date", "date": args.date}, ensure_ascii=False))
        print("--date 须为合法 YYYY-MM-DD", file=sys.stderr)
        return 2

    cfg, miss_reason = early_run.load_config_or_off(args.config)
    if cfg is None:
        print(f"WARNING: early_local.json 缺失（{args.config}），按 EARLY_MODE=off 退出", file=sys.stderr)
        print(json.dumps({"exit_code": 0, "status": "off", "reason": miss_reason}, ensure_ascii=False))
        return 0
    if args.locked:
        res = run_late_locked(
            cfg,
            fwd_data_dir=Path(args.fwd_data_dir),
            wprime_rc=args.wprime_rc,
            target_date=args.date,
        )
    elif args.verify_web:
        res = run_late_verify_web(
            cfg,
            fwd_data_dir=Path(args.fwd_data_dir),
            wprime_rc=args.wprime_rc,
            target_date=args.date,
        )
    else:
        res = run_late_notify(cfg, fwd_data_dir=Path(args.fwd_data_dir))
    print(json.dumps(res, ensure_ascii=False))
    return int(res.get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
