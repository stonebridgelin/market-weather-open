"""mw-early 入口：入口自检 -> 非阻塞打开预建全局锁 -> 锁内计算与登记 -> 显式解锁 -> 锁外发通知。

遵循方案 P1 与修复第 1 轮（R1–R9、R12）：
- R1：读取正式 project_b0_inputs 调用 web_build.build.project_b0，禁止静默回退简化路径；
- R2：使用 fwd.config.default_env() 并核对数据根一致，异常按阶段记录脱敏原因不吞异常；
- R3：复用 wprime.constants.MAIN_FILE（wprime_forward.jsonl）与 wprime.chain.verify_chain；
- R4/R5/R6：使用冻结视图 + align_oas_series + 预热件 + 主交易日历重放，研究失败明确记"研究功能异常"并封存缺失记录，不阻断正式事件；
- R7：try/finally 覆盖整个持锁区间；影子比对件首件不可覆盖（重跑另记 .reruns.jsonl），绑定代码版本与输入/结果摘要；
- R8：_invoke_wprime 成功状态白名单（仅 status == "ok" 且无 incidents），并核对目标日主行确已产生；
- R9：计算失败统一走运维类别（ops_compute_failed）；
- R12：只打开管理员预建的 /srv/lock/run.lock（不 O_CREAT），明确区分 lock_busy 与 lock_missing。
"""
from __future__ import annotations

import argparse
import datetime as dt
import errno
import fcntl
import json
import os
from pathlib import Path
import shutil
import sys
from tempfile import TemporaryDirectory
from typing import Callable

from . import notify, shadow, state

COMPARE_FIELDS = state.COMPARE_FIELDS
WPRIME_OK_STATUSES = frozenset({"ok"})


def load_config(config_path: str | Path) -> dict:
    path = Path(config_path)
    return json.loads(path.read_text(encoding="utf-8"))


def load_config_or_off(config_path: str | Path) -> tuple[dict | None, str | None]:
    """加载配置文件；若文件不存在则返回 (None, 'config_missing')，按 EARLY_MODE=off 处理（G2）。"""
    path = Path(config_path)
    if not path.exists():
        return None, "config_missing"
    return json.loads(path.read_text(encoding="utf-8")), None


def _deny_network(*_args, **_kwargs):
    raise RuntimeError("shadow mode forbids any outbound network call")


def copy_wprime_non_lock_files(src_wdir: Path, dst_wdir: Path) -> None:
    """将 data/forward/wprime/ 下既有非锁文件复制到临时目录，供影子期隔离运行。"""
    dst_wdir.mkdir(parents=True, exist_ok=True)
    if not src_wdir.exists():
        return
    for item in src_wdir.iterdir():
        if item.name == ".lock" or item.name.endswith(".lock"):
            continue
        target = dst_wdir / item.name
        if item.is_dir():
            shutil.copytree(item, target)
        else:
            shutil.copy2(item, target)


def read_wprime_main_rows(wdir: Path) -> list[dict]:
    """只读读取并校验 wprime_forward.jsonl；链损坏时抛出 RuntimeError。"""
    status = state.read_wprime_main_chain(wdir)
    if status.state == "corrupt":
        raise RuntimeError(status.reason or "wprime_forward.jsonl 链损坏")
    return status.rows


def extract_compare_record(b0_rows: list[dict], target_date: str) -> dict | None:
    """提取目标日 7 个比对字段；若原始主行缺少任意必需键（含 status 等），直接判该侧证据无效返回 None（B02）。"""
    for r in b0_rows:
        if r["date"] == target_date:
            if r.get("_missing_raw_keys"):
                return None
            return {
                "W_prime": r["w_prime"],
                "L1": r["L1"],
                "L2": r["L2"],
                "L3": r["L3"],
                "G2": r["g2"],
                "b0_red": r["b0_red"],
                "b0_off_streak": r["b0_off_streak"],
            }
    return None


def _write_shadow_run_immutable(run_dir: Path, target_date: str, record: dict) -> str:
    """首件不可覆盖（O_CREAT | O_EXCL）；同日重跑追加写入 .reruns.jsonl（R7）。"""
    run_dir.mkdir(parents=True, exist_ok=True)
    primary_path = run_dir / f"{target_date}.json"
    body = json.dumps(record, ensure_ascii=False, indent=2) + "\n"
    try:
        fd = os.open(str(primary_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        rerun_path = run_dir / f"{target_date}.reruns.jsonl"
        with rerun_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        return "rerun_logged"
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(body)
    return "primary_written"


def entry_self_check(
    fwd_data_dir: Path,
    target_date: str,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    *,
    env=None,
    cal: state.RunCalendar | None = None,
) -> tuple[bool, str, dict | None]:
    """入口三项自检（方案 P1 第 3 条、任务卡二.1、R2）：
    1. 美东当日是 NYSE 交易日（与记录器同一日历口径，含有效非计划休市）；
    2. 当日载荷交易日期 == target_date；
    3. 18:30 冻结快照完成并通过核验（复用 fwd.store.SnapshotIndex.parsed 与 fwd.attest.snapshot_manifest_from_payload）。
    """
    from fwd import attest as fwd_attest
    from fwd import payload as fwd_payload
    from fwd.store import SnapshotIndex

    # 1. NYSE 交易日检查（加载与查询在同一异常处理范围内，均归 calendar_load_error，N02）
    run_calendar = cal or state.RunCalendar(fwd_data_dir, env=env)
    try:
        calendar_state, calendar_reason = run_calendar.inspect(target_date, is_trading_day_fn)
        if calendar_state == "calendar_error":
            return False, f"calendar_load_error:{calendar_reason}", None
        is_session = calendar_state == "trading_day"
    except Exception as exc:  # noqa: BLE001
        reason = exc.reason if isinstance(exc, state.CalendarLoadError) else type(exc).__name__
        return False, f"calendar_load_error:{reason}", None

    if not is_session:
        return False, "non_trading_day", None

    # 2. 当日载荷交易日期 == target_date
    try:
        lines = fwd_payload.read_lines(str(fwd_data_dir))
    except Exception as exc:  # noqa: BLE001
        return False, f"payload_read_error:{type(exc).__name__}", None
    if not lines:
        return False, "payload_empty", None

    try:
        latest_payload = json.loads(lines[-1])
    except ValueError:
        return False, "payload_corrupt_json", None

    if (not isinstance(latest_payload, dict) or not state.is_valid_iso_date(latest_payload.get("date"))
            or "snapshot_frozen_at" not in latest_payload):
        return False, "payload_malformed", None
    frozen = latest_payload["snapshot_frozen_at"]
    if frozen is not None and (not isinstance(frozen, str) or not frozen):
        return False, "payload_malformed", None
    if latest_payload["date"] != target_date:
        return False, f"payload_date_mismatch:{latest_payload.get('date')}", None

    if frozen is None:
        return False, "snapshot_not_frozen", None

    # 3. 快照完整性核验（只读）
    try:
        manifest_hash = fwd_attest.snapshot_manifest_from_payload(latest_payload)
        att = fwd_attest.read(str(fwd_data_dir), target_date)
        if att is not None:
            att_obj = json.loads(att[1].decode("utf-8"))
            if att_obj.get("snapshot_manifest_hash") != manifest_hash:
                return False, "attest_manifest_mismatch", None

        index = SnapshotIndex(str(fwd_data_dir))
        by_key = {(r["source"], r["sha256"]): r for r in index.records()}
        inputs = latest_payload.get("inputs") or {}
        for src_name in sorted(inputs):
            info = inputs[src_name]
            sha = info.get("snapshot_sha256")
            if sha is None:
                continue
            rec = by_key.get((src_name, sha))
            if rec is None:
                return False, f"snapshot_index_missing:{src_name}", None
            index.parsed(rec)
    except Exception as exc:  # noqa: BLE001
        return False, f"snapshot_verify_failed:{type(exc).__name__}", None

    return True, "ok", latest_payload


class NonBlockingLock:
    """只打开管理员预建的 /srv/lock/run.lock（不 O_CREAT），区分 busy 与 missing（R12）。"""

    def __init__(self, lock_path: str | Path):
        self.lock_path = Path(lock_path)
        self._fd: int | None = None

    def acquire_status(self) -> tuple[str, str | None]:
        """返回 (status, detail)，status ∈ {'acquired', 'busy', 'missing', 'error'}。"""
        try:
            fd = os.open(str(self.lock_path), os.O_RDONLY)
        except FileNotFoundError:
            return "missing", f"预建锁文件不存在：{self.lock_path}"
        except OSError as exc:
            return "error", f"打开锁文件失败：{type(exc).__name__}(errno={exc.errno})"

        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            return "busy", "lock_held_by_other_process"
        except OSError as exc:
            os.close(fd)
            if exc.errno in (errno.EAGAIN, errno.EACCES):
                return "busy", "lock_held_by_other_process"
            return "error", f"加锁失败：{type(exc).__name__}(errno={exc.errno})"
        self._fd = fd
        return "acquired", None

    def acquire(self) -> bool:
        st, _ = self.acquire_status()
        return st == "acquired"

    def release(self) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None


def _master_dates_from_calendar(
    fwd_data_dir: Path,
    start_date: str,
    target_date: str,
    env=None,
    cal: state.RunCalendar | None = None,
) -> list[str]:
    """严格从记录器主交易日历生成 [start_date, target_date] 完整交易日轴，禁止静默退回残缺日期轴（N02）。"""
    run_calendar = cal or state.RunCalendar(fwd_data_dir, env=env)
    return [str(ts.date()) for ts in run_calendar.sessions(start_date, target_date)]


def run_early(
    config: dict,
    *,
    fwd_data_dir: Path,
    target_date: str | None = None,
    lock_path: Path | None = None,
    shadow_dir: Path | None = None,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    wprime_runner: Callable[[Path, bool], dict] | None = None,
    research_fetcher: Callable[[str, dict], tuple[float | None, float | None]] | None = None,
    poster: Callable | None = None,
    now_fn: Callable[[], dt.datetime] | None = None,
    env=None,
    allow_insecure_local_test: bool = False,
) -> dict:
    """执行一次 mw-early 完整流程。"""
    # G2：总开关 EARLY_MODE=off 时立即以 0 退出，不计算、不加锁、不写任何文件、不排队、不发送
    if state.is_early_off(config):
        return {"exit_code": 0, "status": "off", "reason": "early_mode_off"}

    now_getter = now_fn or (lambda: dt.datetime.now(dt.timezone.utc))
    if target_date is None:
        from fwd.timeutil import ET
        target_date = str(now_getter().astimezone(ET).date())

    sdir = shadow_dir or Path(config.get("shadow_dir", "data/shadow"))
    shadow_test_dir = sdir / "shadow_test"
    lpath = lock_path or Path(config.get("lock_file", "/srv/lock/run.lock"))

    # 1. 入口自检（不持锁；区分正常休市与日历读取异常，N02）
    run_calendar = state.RunCalendar(fwd_data_dir, env=env)
    try:
        closure_problems = run_calendar.report_closure_problems()
    except Exception:
        closure_problems = []
    ok_check, check_reason, payload = entry_self_check(
        fwd_data_dir, target_date, is_trading_day_fn=is_trading_day_fn, env=env, cal=run_calendar
    )
    if not ok_check:
        if check_reason.startswith("calendar_load_error:"):
            alert_note = f"入口自检主交易日历读取异常（{check_reason}）"
            err_msg = f"入口自检主交易日历读取异常（主交易日历加载失败；{check_reason}）"
            lock = NonBlockingLock(lpath)
            lock_state, lock_detail = lock.acquire_status()
            if lock_state == "missing":
                return {
                    "exit_code": 75, "status": "calendar_error", "reason": lock_detail,
                    "date": target_date, "stage_errors": [err_msg], "closure_problems": closure_problems,
                }
            if lock_state != "acquired":
                return {
                    "exit_code": 1, "status": "calendar_error", "reason": lock_detail,
                    "date": target_date, "stage_errors": [err_msg], "closure_problems": closure_problems,
                }
            effective_mode = "shadow"
            active_dir = shadow_test_dir
            try:
                try:
                    decision = state.resolve_effective_mode(
                        config, shadow_test_dir, is_trading_day_fn=is_trading_day_fn,
                        fwd_data_dir=fwd_data_dir, env=env, cal=run_calendar,
                    )
                    effective_mode = decision.effective_mode
                    if effective_mode == "live":
                        active_dir = sdir
                    else:
                        effective_mode = "shadow"
                except Exception:  # noqa: BLE001
                    effective_mode = "shadow"
                    active_dir = shadow_test_dir
                notify.append_pending_events(
                    active_dir / "pending_events.jsonl",
                    notify.make_compute_failed_events(target_date, alert_note),
                    now=now_getter(),
                )
            finally:
                lock.release()
            notify_summary = notify.flush_all_queues(
                sdir, effective_mode, config, poster=poster, now_fn=now_getter,
                allow_insecure_local_test=allow_insecure_local_test,
            )
            return {
                "exit_code": 1,
                "status": "calendar_error",
                "reason": check_reason,
                "date": target_date,
                "effective_mode": effective_mode,
                "notify": notify_summary,
                "stage_errors": [err_msg],
                "closure_problems": closure_problems,
            }
        reason = check_reason.partition(":")[0]
        if reason in {"payload_malformed", "payload_read_error", "payload_empty", "payload_corrupt_json",
                      "attest_manifest_mismatch", "snapshot_index_missing", "snapshot_verify_failed"}:
            now = now_getter()
            date = notify._et_date(now)
            event = notify.make_ops_event(date, "ops_self_check_failed", reason)
            result = {"exit_code": 1, "status": "self_check_failed", "reason": reason, "date": target_date,
                      "closure_problems": closure_problems}
            try:
                mode = state.resolve_effective_mode(
                    config, shadow_test_dir, is_trading_day_fn=is_trading_day_fn,
                    fwd_data_dir=fwd_data_dir, env=env, cal=run_calendar,
                ).effective_mode
            except Exception:
                mode = "shadow"
            lock = NonBlockingLock(lpath)
            try:
                if not lock.acquire():
                    raise OSError("未取得锁")
                try:
                    notify.enqueue_ops_once(sdir, mode, event, now)
                finally:
                    lock.release()
            except Exception:
                result["local_alert"] = notify._append_local_ops_alert(
                    sdir / "ops_alerts.jsonl", date, reason, now=now, event_type="ops_self_check_failed",
                )
                return result
            try:
                result["notify"] = notify.flush_all_queues(
                    sdir, mode, config, poster=poster, now_fn=now_getter,
                    allow_insecure_local_test=allow_insecure_local_test,
                )
            except Exception:
                result["notify_failed"] = True
            return result
        return {"exit_code": 0, "status": "self_check_skip", "reason": check_reason, "date": target_date, "closure_problems": closure_problems}

    # 2. 只打开预建锁文件并尝试非阻塞排他锁（R12）
    lock = NonBlockingLock(lpath)
    lock_state, lock_detail = lock.acquire_status()
    if lock_state == "busy":
        return {"exit_code": 0, "status": "lock_busy", "date": target_date}
    if lock_state == "missing":
        return {"exit_code": 75, "status": "lock_missing", "reason": lock_detail, "date": target_date}
    if lock_state != "acquired":
        return {"exit_code": 1, "status": "lock_error", "reason": lock_detail, "date": target_date}

    # 3. 整个持锁区间置于 try/finally，保证任何异常路径必定释放锁（R7）
    effective_mode = "shadow"
    mode_reason = "uninitialized"
    active_dir = shadow_test_dir
    pending_path = shadow_test_dir / "pending_events.jsonl"
    notify_log_path = shadow_test_dir / "notify_log.csv"
    research_errors: list[str] = []
    stage_errors: list[str] = []
    run_status = "ok"
    exit_code = 0

    try:
        mode_decision = state.resolve_effective_mode(
            config,
            shadow_test_dir,
            is_trading_day_fn=is_trading_day_fn,
            fwd_data_dir=fwd_data_dir,
            env=env,
            cal=run_calendar,
        )
        effective_mode = mode_decision.effective_mode
        mode_reason = mode_decision.reason
        active_dir = sdir if effective_mode == "live" else shadow_test_dir
        pending_path = active_dir / "pending_events.jsonl"
        notify_log_path = active_dir / "notify_log.csv"
        shadow_log_path = active_dir / "shadow_log.csv"

        if mode_decision.alert_message:
            notify.append_pending_events(
                shadow_test_dir / "pending_events.jsonl",
                [notify.make_ops_event(target_date, "ops_live_fallback", mode_decision.alert_message)],
                now=now_getter(),
            )

        # 加载正式 project_b0_inputs（R1：配置缺失即报错告警，禁止静默回退简化路径）
        try:
            b0_inputs = state.load_project_b0_inputs(config, fwd_data_dir)
        except state.ConfigError as exc:
            err_msg = f"project_b0_inputs 配置错误：{exc}"
            stage_errors.append(err_msg)
            notify.append_pending_events(
                pending_path,
                [notify.make_ops_event(target_date, "ops_config_error", err_msg)],
                now=now_getter(),
            )
            run_status = "config_error"
            exit_code = 1
            b0_inputs = None

        if b0_inputs is not None:
            from wprime import constants as wp_const

            formal_wdir = fwd_data_dir / wp_const.SUBDIR
            formal_chain = state.read_wprime_main_chain(formal_wdir)
            if formal_chain.state == "corrupt":
                err_msg = f"正式主记录链损坏：{formal_chain.reason}"
                stage_errors.append(err_msg)
                notify.append_pending_events(
                    pending_path,
                    notify.make_compute_failed_events(target_date, err_msg),
                    now=now_getter(),
                )
                run_status = "formal_chain_corrupt"
                exit_code = 1
            else:
                formal_has_today = any(str(r.get("date")) == target_date for r in formal_chain.rows)
                cal_start = min([r["date"] for r in b0_inputs.hist_rows] + [b0_inputs.split, target_date])
                try:
                    master_dates = _master_dates_from_calendar(fwd_data_dir, cal_start, target_date, env=env, cal=run_calendar)
                except Exception as cal_exc:  # noqa: BLE001
                    err_msg = f"主交易日历加载失败：{type(cal_exc).__name__}"
                    stage_errors.append(err_msg)
                    notify.append_pending_events(
                        pending_path,
                        notify.make_compute_failed_events(target_date, err_msg),
                        now=now_getter(),
                    )
                    run_status = "calendar_error"
                    exit_code = 1
                    master_dates = None

                if master_dates is not None:
                    code_ver = state.early_code_version()
                    if effective_mode == "shadow":
                        if formal_has_today:
                            _write_shadow_run_immutable(
                                shadow_test_dir / "shadow_runs",
                                target_date,
                                {
                                    "date": target_date,
                                    "independent": False,
                                    "reason": "formal_row_exists",
                                    "code_version": code_ver,
                                    "computed_at": now_getter().isoformat(timespec="seconds"),
                                },
                            )
                            run_status = "shadow_skipped_formal_exists"
                        else:
                            with TemporaryDirectory(prefix="mw-early-shadow-") as tmp:
                                tmp_wdir = Path(tmp) / wp_const.SUBDIR
                                copy_wprime_non_lock_files(formal_wdir, tmp_wdir)
                                wp_ok, wp_detail = _invoke_wprime(
                                    tmp_wdir, fwd_data_dir, wprime_runner, shadow_isolated=True, env=env
                                )
                                tmp_chain = state.read_wprime_main_chain(tmp_wdir) if wp_ok else None
                                has_target = bool(
                                    tmp_chain
                                    and tmp_chain.state == "ok"
                                    and any(str(r.get("date")) == target_date for r in tmp_chain.rows)
                                )
                                if not wp_ok or not has_target:
                                    reason_txt = wp_detail if not wp_ok else (
                                        f"wprime_chain_{tmp_chain.state}:{tmp_chain.reason}"
                                        if tmp_chain and tmp_chain.state != "ok"
                                        else f"target_row_missing:{target_date}"
                                    )
                                    stage_errors.append(f"shadow_wprime:{reason_txt}")
                                    notify.append_pending_events(
                                        pending_path,
                                        notify.make_compute_failed_events(
                                            target_date, f"影子期 W′ 提前计算失败（{reason_txt}）"
                                        ),
                                        now=now_getter(),
                                    )
                                    run_status = "shadow_wprime_failed"
                                else:
                                    b0_rows = state.project_b0_from_main_rows(tmp_chain.rows, b0_inputs)
                                    cmp_rec = extract_compare_record(b0_rows, target_date)
                                    field_errs = state.validate_compare_fields(cmp_rec) if cmp_rec is not None else ["target_missing"]
                                    independent = bool(cmp_rec is not None and not field_errs)
                                    _write_shadow_run_immutable(
                                        shadow_test_dir / "shadow_runs",
                                        target_date,
                                        {
                                            "date": target_date,
                                            "independent": independent,
                                            "fields": cmp_rec,
                                            "field_errors": field_errs,
                                            "code_version": code_ver,
                                            "input_digest": b0_inputs.input_digest,
                                            "result_digest": state.canon_sha256(cmp_rec) if independent else None,
                                            "computed_at": now_getter().isoformat(timespec="seconds"),
                                        },
                                    )
                                    mkt_events = notify.detect_market_events(b0_rows, target_date)
                                    notify.append_pending_events(pending_path, mkt_events, now=now_getter())
                                    if bool(config.get("SHADOW_LOG_ENABLED", True)):
                                        _run_research_isolated(
                                            fwd_data_dir=fwd_data_dir,
                                            storage_dir=shadow_test_dir,
                                            shadow_log_path=shadow_log_path,
                                            b0_rows=b0_rows,
                                            target_date=target_date,
                                            payload=payload,
                                            master_dates=master_dates,
                                            research_fetcher=research_fetcher,
                                            source="测试-提前",
                                            now=now_getter(),
                                            errors=research_errors,
                                            env=env,
                                            cal=run_calendar,
                                        )
                                    run_status = "shadow_ok"
                    else:
                        # live 模式
                        wp_ok, wp_detail = _invoke_wprime(
                            formal_wdir, fwd_data_dir, wprime_runner, shadow_isolated=False, env=env
                        )
                        after_chain = state.read_wprime_main_chain(formal_wdir) if wp_ok else None
                        has_target = bool(
                            after_chain
                            and after_chain.state == "ok"
                            and any(str(r.get("date")) == target_date for r in after_chain.rows)
                        )
                        if not wp_ok or not has_target:
                            reason_txt = wp_detail if not wp_ok else (
                                f"wprime_chain_{after_chain.state}:{after_chain.reason}"
                                if after_chain and after_chain.state != "ok"
                                else f"target_row_missing:{target_date}"
                            )
                            stage_errors.append(f"live_wprime:{reason_txt}")
                            notify.append_pending_events(
                                pending_path,
                                notify.make_compute_failed_events(
                                    target_date, f"mw-early W′ 计算失败（{reason_txt}）"
                                ),
                                now=now_getter(),
                            )
                            run_status = "live_wprime_failed"
                        else:
                            b0_rows = state.project_b0_from_main_rows(after_chain.rows, b0_inputs)
                            mkt_events = notify.detect_market_events(b0_rows, target_date)
                            notify.append_pending_events(pending_path, mkt_events, now=now_getter())
                            if bool(config.get("SHADOW_LOG_ENABLED", True)):
                                _run_research_isolated(
                                    fwd_data_dir=fwd_data_dir,
                                    storage_dir=sdir,
                                    shadow_log_path=shadow_log_path,
                                    b0_rows=b0_rows,
                                    target_date=target_date,
                                    payload=payload,
                                    master_dates=master_dates,
                                    research_fetcher=research_fetcher,
                                    source="提前",
                                    now=now_getter(),
                                    errors=research_errors,
                                    env=env,
                                        cal=run_calendar,
                                )
                            run_status = "live_ok"
    finally:
        # 显式解锁后再进入锁外通知发送
        lock.release()

    # 4. 锁外发送通知（绝不持全局计算锁）
    notify_summary = notify.flush_all_queues(
        sdir, effective_mode, config, poster=poster, now_fn=now_getter,
        allow_insecure_local_test=allow_insecure_local_test,
    )

    return {
        "exit_code": exit_code,
        "status": run_status,
        "date": target_date,
        "effective_mode": effective_mode,
        "mode_reason": mode_reason,
        "notify": notify_summary,
        "research_errors": research_errors,
        "stage_errors": stage_errors,
        "closure_problems": closure_problems,
    }


def _invoke_wprime(
    wdir: Path,
    fwd_data_dir: Path,
    wprime_runner: Callable[[Path, bool], dict] | None,
    shadow_isolated: bool,
    *,
    env=None,
) -> tuple[bool, str]:
    """调用 wprime.daily.run_daily：复用 default_env()、严格成功状态白名单、记录脱敏失败原因（R2、R8）。"""
    try:
        if wprime_runner is not None:
            res = wprime_runner(wdir, shadow_isolated)
        else:
            from wprime.daily import run_daily

            resolved_env = state.resolve_default_env(fwd_data_dir, env=env)
            if shadow_isolated:
                res = run_daily(
                    resolved_env,
                    wdir=str(wdir),
                    tsa_post=_deny_network,
                    crl_fetch=_deny_network,
                    fetch_site=False,
                    echo=False,
                )
            else:
                res = run_daily(resolved_env, wdir=str(wdir), echo=False)
    except Exception as exc:  # noqa: BLE001
        return False, f"invoke_exception:{type(exc).__name__}"

    if not isinstance(res, dict):
        return False, f"invalid_return_type:{type(res).__name__}"
    status = res.get("status")
    if status not in WPRIME_OK_STATUSES:
        return False, f"non_ok_status:{status!r}"
    incidents = res.get("incidents") or []
    if incidents:
        return False, f"wprime_incidents:{len(incidents)}"
    return True, "ok"


def _run_research_isolated(
    *,
    fwd_data_dir: Path,
    storage_dir: Path,
    shadow_log_path: Path,
    b0_rows: list[dict],
    target_date: str,
    payload: dict | None,
    master_dates: list[str] | None,
    research_fetcher: Callable[[str, dict], tuple[float | None, float | None]] | None,
    source: str,
    now: dt.datetime,
    errors: list[str],
    env=None,
    cal: state.RunCalendar | None = None,
) -> None:
    """研究部分独立异常处理（R4、R5、R6、B01、B04）：

    - B01：按预热截止日严格划分两段（预热段止于 warmup_end 含，正式段严格从 warmup_end 后首个交易日起）；
    - B04：外层加最终异常隔离，即使异常登记自身失败也绝不向外抛错，保证锁外正式通知照常发送。
    """
    try:
        target_b0 = next((r for r in b0_rows if r["date"] == target_date), None)
        try:
            init_data = shadow.load_research_init(storage_dir)
            warmup_end = shadow._warmup_end_date(init_data)
            # 确保主交易日历覆盖 warmup_end 至 target_date，便于校验两段无缝衔接
            replay_master = _master_dates_from_calendar(fwd_data_dir, warmup_end, target_date, env=env, cal=cal)
            fwd_b0_rows = [r for r in b0_rows if r["date"] > warmup_end]

            if research_fetcher is not None:
                spx_close, oas_aligned = research_fetcher(target_date, payload or {})
            else:
                spx_close, oas_aligned = shadow.extract_research_day_inputs(
                    fwd_data_dir, target_date, payload, env=env, cal=cal
                )

            shadow.seal_research_input_day(
                storage_dir,
                target_date,
                spx_close,
                oas_aligned,
                master_dates=replay_master,
                now=now,
            )
            ri_map = shadow.load_research_inputs(storage_dir)
            replayed = shadow.replay_shadow_rows(
                fwd_b0_rows, ri_map, master_dates=replay_master, init_data=init_data
            )
            target_row = next((r for r in replayed if r["date"] == target_date), None)
            if target_row is not None:
                shadow.append_shadow_log_once(shadow_log_path, target_row, source=source, now=now)
        except Exception as exc:  # noqa: BLE001
            err_msg = f"{type(exc).__name__}: {exc}"
            errors.append(err_msg)
            try:
                shadow.seal_research_missing_day(storage_dir, target_date, err_msg, now=now)
            except Exception as seal_exc:  # noqa: BLE001
                errors.append(f"seal_missing_failed:{type(seal_exc).__name__}")
                try:
                    shadow.append_research_incident(
                        storage_dir,
                        target_date,
                        f"研究失败且封存缺失记录失败：{err_msg} | {type(seal_exc).__name__}",
                        now=now,
                    )
                except Exception as inc_exc:  # noqa: BLE001
                    errors.append(f"incident_log_failed:{type(inc_exc).__name__}")
            try:
                shadow.append_shadow_log_once(
                    shadow_log_path,
                    shadow.make_research_error_shadow_row(target_date, target_b0),
                    source=source,
                    now=now,
                )
            except Exception as log_exc:  # noqa: BLE001
                errors.append(f"shadow_log_write_failed:{type(log_exc).__name__}")
    except Exception as fatal_exc:  # noqa: BLE001
        errors.append(f"research_outer_guard:{type(fatal_exc).__name__}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="mw-early：记录器完成后立即计算与通知")
    parser.add_argument("--config", required=True, help="early_local.json 路径")
    parser.add_argument("--fwd-data-dir", default="data/forward", help="记录器 data/forward 目录")
    parser.add_argument("--date", default=None, help="目标交易日 YYYY-MM-DD（默认美东当日）")
    args = parser.parse_args(argv)

    if args.date is not None and not state.is_valid_iso_date(args.date):
        print(json.dumps({"exit_code": 2, "status": "invalid_date", "date": args.date}, ensure_ascii=False))
        print("--date 须为合法 YYYY-MM-DD", file=sys.stderr)
        return 2

    cfg, miss_reason = load_config_or_off(args.config)
    if cfg is None:
        print(f"WARNING: early_local.json 缺失（{args.config}），按 EARLY_MODE=off 退出", file=sys.stderr)
        print(json.dumps({"exit_code": 0, "status": "off", "reason": miss_reason}, ensure_ascii=False))
        return 0
    result = run_early(cfg, fwd_data_dir=Path(args.fwd_data_dir), target_date=args.date)
    print(json.dumps(result, ensure_ascii=False))
    return int(result.get("exit_code", 0))


if __name__ == "__main__":
    raise SystemExit(main())
