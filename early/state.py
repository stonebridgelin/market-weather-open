"""实际运行模式判定、正式 B0 输入加载、主记录链读取与状态机无状态历史重放。

遵循任务卡第 2.1 稿与修复第 1 轮（R1–R3、R7）：
- `resolve_default_env()` 复用 `fwd.config.default_env()` 并校验数据根一致性；
- `read_wprime_main_chain()` 复用 `wprime.constants.MAIN_FILE`（`wprime_forward.jsonl`）与 `wprime.chain.verify_chain()`；
- `load_project_b0_inputs()` 从正式配置加载回测行、重设件、分界日与记录器主日历，禁止静默回退简化路径；
- `verify_b0_with_third_party()` 与独立核验器 `tools.wprime_display_check.rebuild_b0` 及可选 `/4` 网页文件逐日核对 B0；
- `resolve_effective_mode()` 严格校验日期为合法 NYSE 交易日、字段类型合法、批次摘要完整、任意读取/解码异常一律拒绝 live。
"""
from __future__ import annotations

from dataclasses import dataclass
import datetime as dt
from fractions import Fraction
from hashlib import sha256
import json
import math
from pathlib import Path
from typing import Callable, Iterable

from . import TREND_PY_SHA256
from . import trend as trend_mod

LIVE_MIN_VALID_DAYS = 5
COMPARE_FIELDS = ("W_prime", "L1", "L2", "L3", "G2", "b0_red", "b0_off_streak")
BATCH_BINDING_KEYS = (
    "code_version",
    "early_code_version",
    "formal_code_version",
    "early_input_digest",
    "formal_input_digest",
    "early_result_digest",
    "formal_result_digest",
)


def is_sha256_hex(val: object) -> bool:
    return isinstance(val, str) and len(val) == 64 and all(c in "0123456789abcdef" for c in val)


def is_true_bool(val: object) -> bool:
    return type(val) is bool


class ConfigError(ValueError):
    """正式配置缺失或非法时抛出，禁止静默回退。"""


class CalendarLoadError(RuntimeError):
    """记录器日历或休市登记无法可靠判定。"""

    def __init__(self, reason: str, message: str | None = None):
        self.reason = reason
        super().__init__(message or reason)


class RunCalendar:
    """单次入口运行共用的记录器日历快照与其加载错误。"""

    def __init__(self, fwd_data_dir: Path, env=None):
        self.fwd_data_dir = Path(fwd_data_dir)
        self.env = env
        self._loaded = False
        self._calendar = None
        self._invalid_dates: set[str] = set()
        self._closure_problems: list[str] = []
        self._error: Exception | None = None
        self._problems_reported = False

    def load(self):
        if not self._loaded:
            self._loaded = True
            try:
                self._calendar, self._invalid_dates, self._closure_problems = load_recorder_calendar_checked(
                    self.fwd_data_dir, env=self.env
                )
            except Exception as exc:  # noqa: BLE001
                self._error = exc
        if self._error is not None:
            raise self._error
        return self._calendar

    @property
    def closure_problems(self) -> list[str]:
        self.load()
        return list(self._closure_problems)

    def report_closure_problems(self) -> list[str]:
        problems = self.closure_problems
        if problems and not self._problems_reported:
            import sys
            for problem in problems:
                print(problem, file=sys.stderr)
            self._problems_reported = True
        return problems

    def inspect(self, date_str: str, is_trading_day_fn: Callable[[str], bool] | None = None) -> tuple[str, str | None]:
        cal = self.load()
        is_session = bool(is_trading_day_fn(date_str)) if is_trading_day_fn is not None else bool(cal.is_session(date_str))
        if not is_session:
            return "non_trading_day", None
        if date_str in self._invalid_dates:
            return "calendar_error", "closure_invalid_target"
        return "trading_day", None

    def is_trading_day(self, date_str: str) -> bool:
        status, reason = self.inspect(date_str)
        if status == "calendar_error":
            raise CalendarLoadError(reason or "calendar_error")
        return status == "trading_day"

    def is_effective_session(self, date_str: str) -> bool:
        """仅按已加载的实际市场日历判断日期，供历史记录复核使用。"""
        return bool(self.load().is_session(date_str))

    def sessions(self, start_date: str, end_date: str):
        return self.load().sessions(start_date, end_date)


@dataclass(frozen=True)
class ModeDecision:
    configured_mode: str
    effective_mode: str          # "shadow" | "live"
    reason: str
    alert_message: str | None = None
    valid_days: int = 0


@dataclass(frozen=True)
class WprimeChainStatus:
    state: str                   # "missing_file" | "empty_chain" | "ok" | "corrupt"
    rows: list[dict]
    reason: str | None = None


@dataclass(frozen=True)
class B0Inputs:
    backtest_rows: list[dict]
    hist_rows: list[dict]
    split: str
    input_digest: str
    display_published_path: Path | None = None


def canon_sha256(obj) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")
    return sha256(raw).hexdigest()


def early_code_version() -> str:
    """计算 early/ 与 wprime 核心代码的版本摘要，供影子验收批次绑定。"""
    from wprime import constants as wp_const

    early_dir = Path(__file__).resolve().parent
    manifest: dict[str, str] = {}
    for p in sorted(early_dir.glob("*.py")):
        manifest[f"early/{p.name}"] = sha256(p.read_bytes()).hexdigest()
    manifest["wprime_code_sha256"] = wp_const.code_sha256()
    return canon_sha256(manifest)


def verify_trend_sha256() -> str:
    path = Path(trend_mod.__file__).resolve()
    actual = sha256(path.read_bytes()).hexdigest()
    if actual != TREND_PY_SHA256:
        raise RuntimeError(
            f"early/trend.py SHA-256 不符：期望 {TREND_PY_SHA256}，实际 {actual}"
        )
    return actual


def resolve_default_env(fwd_data_dir: Path, env=None):
    """复用 fwd.config.default_env() 并核对配置数据根与 CLI 数据根一致（R2）。"""
    if env is not None:
        if Path(env.data_dir).resolve() != fwd_data_dir.resolve():
            raise ConfigError(
                f"注入 Env.data_dir ({Path(env.data_dir).resolve()}) 与 fwd_data_dir ({fwd_data_dir.resolve()}) 不一致"
            )
        return env
    from fwd.config import default_env

    loaded = default_env()
    if Path(loaded.data_dir).resolve() != fwd_data_dir.resolve():
        raise ConfigError(
            f"default_env().data_dir ({Path(loaded.data_dir).resolve()}) 与 --fwd-data-dir ({fwd_data_dir.resolve()}) 不一致"
        )
    return loaded


def load_recorder_calendar_checked(fwd_data_dir: Path, env=None):
    """加载记录器日历，并返回无效登记日期与原始问题文本。"""
    from fwd import closures as fwd_closures
    from fwd.cal import Calendar
    from fwd.daily import load_trust
    from fwd.evaluate import load_compromised

    registry_path = Path(fwd_closures.FILE)
    evidence_dir = Path(fwd_closures.EVID)
    try:
        entries = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise CalendarLoadError("closures_file_invalid", f"closures.json 无法读取或解析（{type(exc).__name__}）") from exc
    if not isinstance(entries, list):
        raise CalendarLoadError("closures_file_invalid", "closures.json 须为数组")
    all_dates: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or not is_valid_iso_date(entry.get("date")):
            raise CalendarLoadError("closures_file_invalid", "closures.json 的每项须为含合法 ISO date 的对象")
        all_dates.add(entry["date"])
    if entries and not evidence_dir.is_dir():
        raise CalendarLoadError("closures_evidence_missing", "closures_evidence/ 缺失但登记文件非空")

    try:
        resolved_env = resolve_default_env(fwd_data_dir, env=env)
        roots, inter = load_trust(resolved_env)
        comp, _ = load_compromised(resolved_env.params)
        valid_dates, problems = fwd_closures.local_valid(
            resolved_env.params,
            roots,
            inter,
            path=str(registry_path),
            evid_dir=str(evidence_dir),
            compromised=comp,
        )
        invalid_dates = all_dates - set(valid_dates)
        return Calendar.load(shut=valid_dates), invalid_dates, list(problems)
    except CalendarLoadError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise CalendarLoadError("calendar_load_error", f"主交易日历加载失败（{type(exc).__name__}）") from exc


def load_recorder_calendar(fwd_data_dir: Path, env=None):
    """兼容旧调用方，返回与记录器一致的 NYSE 主日历。"""
    return load_recorder_calendar_checked(fwd_data_dir, env=env)[0]


def is_valid_iso_date(value: object) -> bool:
    if not isinstance(value, str) or len(value) != 10:
        return False
    try:
        return dt.date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _default_is_trading_day(date_str: str, fwd_data_dir: Path | None = None, env=None, cal: RunCalendar | None = None) -> bool:
    if not is_valid_iso_date(date_str):
        return False
    if cal is not None:
        return cal.is_trading_day(date_str)
    if fwd_data_dir is not None or env is not None:
        cal = load_recorder_calendar(fwd_data_dir or Path(env.data_dir), env=env)
        return bool(cal.is_session(date_str))
    from fwd.cal import Calendar

    cal = Calendar.load()
    return bool(cal.is_session(date_str))


def read_wprime_main_chain(wdir: Path) -> WprimeChainStatus:
    """复用 wprime.constants.MAIN_FILE 与 wprime.chain.verify_chain 只读核验主记录链（R3）。

    明确区分：missing_file / empty_chain / ok / corrupt。
    """
    from wprime import chain as wp_chain
    from wprime import constants as wp_const

    main_path = wdir / wp_const.MAIN_FILE
    if not main_path.exists():
        return WprimeChainStatus(state="missing_file", rows=[], reason=f"{wp_const.MAIN_FILE} 不存在")
    try:
        lines, tail = wp_chain.read_complete_lines(str(main_path))
    except OSError as exc:
        return WprimeChainStatus(state="corrupt", rows=[], reason=f"主记录文件不可读：{type(exc).__name__}")
    if tail:
        return WprimeChainStatus(state="corrupt", rows=[], reason=f"{wp_const.MAIN_FILE} 末尾存在不完整残尾")
    if not lines:
        return WprimeChainStatus(state="empty_chain", rows=[], reason=f"{wp_const.MAIN_FILE} 为合法空链")
    ver = wp_chain.verify_chain(lines)
    if ver["first_break"] is not None:
        return WprimeChainStatus(
            state="corrupt",
            rows=[],
            reason=f"{wp_const.MAIN_FILE} 第 {ver['first_break']} 行链校验失败：{ver['reason']}",
        )
    return WprimeChainStatus(state="ok", rows=ver["rows"], reason=None)


def _is_placeholder(val: object) -> bool:
    return isinstance(val, str) and (val.strip().startswith("<") or not val.strip())


def load_project_b0_inputs(
    config: dict,
    fwd_data_dir: Path,
    *,
    hist_rows_override: list[dict] | None = None,
) -> B0Inputs:
    """从正式配置 project_b0_inputs 加载回测行、重设件、分界日与记录器主日历（R1）。

    配置缺失、含占位符、文件缺失或结构无效时立即抛出 ConfigError，禁止静默回退简化路径。
    """
    raw_cfg = config.get("project_b0_inputs")
    if not isinstance(raw_cfg, dict) or not raw_cfg:
        raise ConfigError("配置缺少有效的 project_b0_inputs 对象，拒绝回退简化 B0 路径")

    bt_path_raw = raw_cfg.get("display_backtest_path") or raw_cfg.get("backtest_rows_path")
    if not isinstance(bt_path_raw, str) or _is_placeholder(bt_path_raw):
        raise ConfigError("project_b0_inputs 缺少有效的 display_backtest_path")
    bt_path = Path(bt_path_raw)
    if not bt_path.is_file():
        raise ConfigError(f"display_backtest 文件不存在：{bt_path}")
    try:
        bt_bytes = bt_path.read_bytes()
        bt_doc = json.loads(bt_bytes.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise ConfigError(f"display_backtest 文件无法解析：{type(exc).__name__}") from exc

    if isinstance(bt_doc, dict) and isinstance(bt_doc.get("rows"), list):
        bt_rows = list(bt_doc["rows"])
        manifest = bt_doc.get("manifest") or {}
        d_launch = manifest.get("D_launch") or bt_doc.get("D_launch")
    else:
        raise ConfigError("display_backtest 文件结构无效：缺少 rows 列表")

    rebase_sha = None
    rebase_raw = raw_cfg.get("display_rebase_path")
    split = raw_cfg.get("split")
    if rebase_raw is not None and rebase_raw != "":
        if not isinstance(rebase_raw, str) or _is_placeholder(rebase_raw):
            raise ConfigError("project_b0_inputs.display_rebase_path 为无效占位符")
        rb_path = Path(rebase_raw)
        if not rb_path.is_file():
            raise ConfigError(f"display_rebase 文件不存在：{rb_path}")
        try:
            rb_bytes = rb_path.read_bytes()
            rb_doc = json.loads(rb_bytes.decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError) as exc:
            raise ConfigError(f"display_rebase 文件无法解析：{type(exc).__name__}") from exc
        if not isinstance(rb_doc, dict) or not isinstance(rb_doc.get("extension_rows"), list) or not is_valid_iso_date(rb_doc.get("forward_start")):
            raise ConfigError("display_rebase 文件缺少有效的 extension_rows 或 forward_start")
        bt_rows = bt_rows + list(rb_doc["extension_rows"])
        split = rb_doc["forward_start"]
        rebase_sha = sha256(rb_bytes).hexdigest()
    elif split is None:
        split = d_launch

    if not is_valid_iso_date(split):
        raise ConfigError(f"无法确定合法分界日 split：{split!r}")

    if hist_rows_override is not None:
        hist_rows = list(hist_rows_override)
        payload_digest = canon_sha256([r.get("date") for r in hist_rows])
    else:
        from fwd import payload as fwd_payload

        try:
            pl_lines = fwd_payload.read_lines(str(fwd_data_dir))
        except Exception as exc:  # noqa: BLE001
            raise ConfigError(f"无法读取记录器载荷主日历：{type(exc).__name__}") from exc
        hist_rows = []
        hashes = []
        for line in pl_lines:
            try:
                obj = json.loads(line)
            except ValueError as exc:
                raise ConfigError("记录器载荷文件存在损坏行") from exc
            hist_rows.append({"date": str(obj["date"]), "payload_hash": sha256(line).hexdigest()})
            hashes.append(sha256(line).hexdigest())
        payload_digest = canon_sha256(hashes)

    pub_path: Path | None = None
    pub_raw = raw_cfg.get("display_published_path")
    if isinstance(pub_raw, str) and not _is_placeholder(pub_raw):
        pub_path = Path(pub_raw)
    elif isinstance(raw_cfg.get("web_config"), str) and not _is_placeholder(raw_cfg["web_config"]):
        wcfg_path = Path(raw_cfg["web_config"])
        if wcfg_path.is_file():
            try:
                wcfg = json.loads(wcfg_path.read_text(encoding="utf-8"))
                if isinstance(wcfg.get("repo_dir"), str) and wcfg["repo_dir"]:
                    pub_path = Path(wcfg["repo_dir"]) / "data" / "wprime_display.json"
            except (OSError, ValueError):
                pub_path = None

    digest = canon_sha256({
        "backtest_sha256": sha256(bt_bytes).hexdigest(),
        "rebase_sha256": rebase_sha,
        "split": split,
        "payload_digest": payload_digest,
    })
    return B0Inputs(
        backtest_rows=bt_rows,
        hist_rows=hist_rows,
        split=split,
        input_digest=digest,
        display_published_path=pub_path,
    )


REQUIRED_MAIN_ROW_KEYS = ("date", "status", "W_prime", "L1", "L2", "L3", "G2")


def project_b0_from_main_rows(
    main_rows: list[dict],
    b0_inputs: B0Inputs,
) -> list[dict]:
    """将 W′ 主记录链转为公开行并通过 web_build.build.project_b0 推导 B0（含缺行日与回测延续）。

    B02：转换前先检查原始主行必需键是否存在，绝不用 .get() 将缺失键伪装成合法 NA。
    """
    norm_rows = []
    missing_by_date: dict[str, list[str]] = {}
    for r in main_rows:
        day = str(r["date"])
        if day < b0_inputs.split:
            continue
        missing_keys = [k for k in REQUIRED_MAIN_ROW_KEYS if k not in r]
        if missing_keys:
            missing_by_date[day] = missing_keys
        computed = r.get("status") == "computed"
        norm_rows.append({
            "date": day,
            "w_prime": r["W_prime"] if (computed and "W_prime" in r) else None,
            "g2": r["G2"] if (computed and "G2" in r) else None,
            "L1": r["L1"] if "L1" in r else None,
            "L2": r["L2"] if "L2" in r else None,
            "L3": r["L3"] if "L3" in r else None,
            "status": r.get("status"),
        })
    if not norm_rows:
        return []

    _, decorated = replay_b0_via_web_build(
        b0_inputs.backtest_rows,
        norm_rows,
        b0_inputs.hist_rows,
        b0_inputs.split,
    )
    by_date = {r["date"]: r for r in norm_rows}
    out = []
    for d in decorated:
        day = d["date"]
        orig = by_date[day]
        entry = {
            "date": day,
            "w_prime": d["w_prime"],
            "g2": d["g2"],
            "b0_red": d["red_display"],
            "b0_off_streak": d["red_off_streak"],
            "L1": orig["L1"],
            "L2": orig["L2"],
            "L3": orig["L3"],
            "status": orig["status"],
        }
        if day in missing_by_date:
            entry["_missing_raw_keys"] = missing_by_date[day]
        out.append(entry)
    return out


def verify_b0_with_third_party(
    b0_inputs: B0Inputs,
    b0_rows: list[dict],
    *,
    target_date: str | None = None,
) -> dict:
    """第三方核对（R1、N01）：
    1. 与独立核验器 tools.wprime_display_check.rebuild_b0 逐日比较 B0（red_display、red_off_streak）；
    2. 若最终网页 /4 文件（display_published_path）存在，逐日比较已发布行与本侧 B0；
       必须覆盖目标交易日 target_date，若 /4 文件尚未包含目标日（构建前旧文件）则记为未核对，不得视为通过。
    """
    from tools.wprime_display_check import rebuild_b0

    tgt = target_date or (b0_rows[-1]["date"] if b0_rows else None)
    norm_rows = [
        {"date": r["date"], "w_prime": r["w_prime"], "g2": r["g2"]}
        for r in b0_rows
    ]
    payload_dates = [r["date"] for r in b0_inputs.hist_rows]
    _, rebuilt_rows = rebuild_b0(b0_inputs.backtest_rows, norm_rows, payload_dates, b0_inputs.split)
    rebuilt_by_date = {r["date"]: r for r in rebuilt_rows}

    verifier_diffs: dict[str, dict] = {}
    for row in b0_rows:
        day = row["date"]
        rb = rebuilt_by_date.get(day)
        if rb is None:
            verifier_diffs[day] = {"reason": "missing_in_rebuild_b0"}
            continue
        if rb.get("red_display") != row.get("b0_red") or rb.get("red_off_streak") != row.get("b0_off_streak"):
            verifier_diffs[day] = {
                "early_or_formal": {"b0_red": row.get("b0_red"), "b0_off_streak": row.get("b0_off_streak")},
                "rebuild_b0": {"b0_red": rb.get("red_display"), "b0_off_streak": rb.get("red_off_streak")},
            }

    published_checked = False
    published_status = "not_configured"
    published_diffs: dict[str, dict] = {}
    if b0_inputs.display_published_path is not None:
        if not b0_inputs.display_published_path.is_file():
            published_status = "file_missing"
        else:
            try:
                pub_doc = json.loads(b0_inputs.display_published_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, ValueError) as exc:
                published_status = "read_error"
                published_diffs["__file__"] = {"reason": f"published_read_error:{type(exc).__name__}"}
            else:
                if pub_doc.get("schema") != "mw-wprime-display/4" or not isinstance(pub_doc.get("rows"), list):
                    published_status = "not_v4_schema"
                else:
                    req_v4_keys = ("date", "w_prime", "g2", "red_display", "red_off_streak")
                    pub_by_date: dict[str, dict] = {}
                    pub_counts: dict[str, int] = {}
                    for r in pub_doc["rows"]:
                        if isinstance(r, dict) and "date" in r:
                            d_key = str(r["date"])
                            pub_counts[d_key] = pub_counts.get(d_key, 0) + 1
                            if d_key not in pub_by_date:
                                pub_by_date[d_key] = r
                    for row in b0_rows:
                        day = row["date"]
                        if day not in pub_by_date:
                            continue
                        # B06：网页 /4 中目标日期出现重复行时判为不一致，不得计数
                        if pub_counts.get(day, 0) > 1:
                            published_diffs[day] = {
                                "reason": "published_v4_duplicate_date",
                                "count": pub_counts[day],
                            }
                            continue
                        pr = pub_by_date[day]
                        # B06：先校验网页 /4 目标行必需键完整，绝不用 .get() 将缺键误判为合法 NA
                        missing_v4 = [k for k in req_v4_keys if k not in pr]
                        if missing_v4:
                            published_diffs[day] = {
                                "reason": "published_v4_missing_keys",
                                "missing_keys": missing_v4,
                            }
                            continue
                        if (
                            pr["red_display"] != row["b0_red"]
                            or pr["red_off_streak"] != row["b0_off_streak"]
                            or pr["w_prime"] != row["w_prime"]
                            or pr["g2"] != row["g2"]
                        ):
                            published_diffs[day] = {
                                "formal": {
                                    "w_prime": row["w_prime"],
                                    "g2": row["g2"],
                                    "b0_red": row["b0_red"],
                                    "b0_off_streak": row["b0_off_streak"],
                                },
                                "published_v4": {
                                    "w_prime": pr["w_prime"],
                                    "g2": pr["g2"],
                                    "b0_red": pr["red_display"],
                                    "b0_off_streak": pr["red_off_streak"],
                                },
                            }
                    if published_diffs:
                        published_status = "mismatch"
                        published_checked = bool(tgt and tgt in pub_by_date)
                    elif tgt is not None and tgt in pub_by_date:
                        published_checked = True
                        published_status = "verified"
                    else:
                        published_checked = False
                        published_status = "unverified_target_not_in_published"

    verifier_ok = not verifier_diffs
    mismatch = bool(verifier_diffs or published_diffs)
    return {
        "ok": verifier_ok and published_checked and not published_diffs,
        "verifier_ok": verifier_ok,
        "mismatch": mismatch,
        "verifier_diffs": verifier_diffs,
        "published_v4_checked": published_checked,
        "published_v4_status": published_status,
        "published_v4_diffs": published_diffs,
    }


def _is_valid_flag_or_none(val: object) -> bool:
    if val is None:
        return True
    if isinstance(val, bool):
        return False
    return isinstance(val, int) and val in (0, 1)


def _is_valid_nonneg_int(val: object) -> bool:
    if isinstance(val, bool):
        return False
    return isinstance(val, int) and val >= 0


def validate_compare_fields(fields: object) -> list[str]:
    """严格校验 7 个比对字段：键必须齐全、类型合法、区分合法 NA（None）与字段缺失（R7）。"""
    if not isinstance(fields, dict):
        return ["fields 不是对象"]
    errors: list[str] = []
    for key in COMPARE_FIELDS:
        if key not in fields:
            errors.append(f"缺少字段 {key}")
            continue
        val = fields[key]
        if key == "b0_off_streak":
            if not _is_valid_nonneg_int(val):
                errors.append(f"字段 {key} 类型或取值非法：{val!r}")
        else:
            if not _is_valid_flag_or_none(val):
                errors.append(f"字段 {key} 类型或取值非法：{val!r}")
    return errors


def is_early_off(config: dict | None) -> bool:
    """判断 EARLY_MODE 是否为 off（总开关关闭；G2）。"""
    if not isinstance(config, dict):
        return False
    return str(config.get("EARLY_MODE", "shadow")).strip().lower() == "off"


def resolve_effective_mode(
    config: dict,
    shadow_test_dir: Path,
    *,
    is_trading_day_fn: Callable[[str], bool] | None = None,
    fwd_data_dir: Path | None = None,
    env=None,
    cal: RunCalendar | None = None,
) -> ModeDecision:
    """`run.py` 与 `late.py` 共用的实际运行模式判定函数（任务卡二.5、R7、G2）。

    只有同时满足以下全部条件才按 live 运行：
    1. 配置 `EARLY_MODE == "live"`；
    2. 无失败标记文件 `compare_failed.json` 且比对记录中无 `matched is False`；
    3. 验收文件 `compare.jsonl` 存在且完整可读（UTF-8 合法、每行 JSON 合法、必需字段齐全且类型合法）；
    4. 每条记录的日期必须是合法 NYSE 交易日（周末/休市日拒绝 live）；
    5. 有效一致比对日（`counted is True and matched is True` 且批次绑定摘要完整的唯一交易日）>= 5。
    任何读取/解码/解析/校验异常一律降级 shadow 并告警。
    """
    configured = str(config.get("EARLY_MODE", "shadow")).strip().lower()
    if configured == "off":
        return ModeDecision(configured_mode="off", effective_mode="off", reason="configured_off")
    if configured != "live":
        return ModeDecision(configured_mode=configured, effective_mode="shadow", reason="configured_shadow")

    fail_flag = shadow_test_dir / "compare_failed.json"
    if fail_flag.exists():
        return ModeDecision(
            configured_mode="live",
            effective_mode="shadow",
            reason="compare_failed_flag",
            alert_message="影子期存在未清除的比对失败标记，拒绝切换 live，已降级按 shadow 运行",
        )

    compare_path = shadow_test_dir / "compare.jsonl"
    if not compare_path.exists():
        return ModeDecision(
            configured_mode="live",
            effective_mode="shadow",
            reason="compare_file_missing",
            alert_message="影子期验收文件 compare.jsonl 缺失，拒绝切换 live，已降级按 shadow 运行",
        )

    try:
        raw_bytes = compare_path.read_bytes()
        raw_lines = raw_bytes.decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        return ModeDecision(
            configured_mode="live",
            effective_mode="shadow",
            reason="compare_file_unreadable",
            alert_message=f"影子期验收文件不可读或编码非法（{type(exc).__name__}），拒绝切换 live，已降级按 shadow 运行",
        )

    run_calendar = cal
    if run_calendar is None and (fwd_data_dir is not None or env is not None):
        run_calendar = RunCalendar(fwd_data_dir or Path(env.data_dir), env=env)

    if run_calendar is not None:
        trading_day_checker = run_calendar.is_effective_session
    elif is_trading_day_fn is not None:
        trading_day_checker = is_trading_day_fn
    else:
        trading_day_checker = lambda d: _default_is_trading_day(d, fwd_data_dir=fwd_data_dir, env=env)
    current_code_ver = early_code_version()

    valid_dates: set[str] = set()
    for line_no, line in enumerate(raw_lines, 1):
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_file_corrupt",
                alert_message=f"影子期验收文件第 {line_no} 行损坏，拒绝切换 live，已降级按 shadow 运行",
            )
        if not isinstance(obj, dict):
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_file_schema_error",
                alert_message=f"影子期验收文件第 {line_no} 行不是 JSON 对象，拒绝切换 live，已降级按 shadow 运行",
            )
        if "date" not in obj or "matched" not in obj or "counted" not in obj:
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_file_schema_error",
                alert_message=f"影子期验收文件第 {line_no} 行缺少必要字段，拒绝切换 live，已降级按 shadow 运行",
            )
        day = obj["date"]
        matched = obj["matched"]
        counted = obj["counted"]
        if not is_valid_iso_date(day):
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_invalid_date",
                alert_message=f"影子期验收文件第 {line_no} 行日期格式非法（{day!r}），拒绝切换 live，已降级按 shadow 运行",
            )
        try:
            is_session = bool(trading_day_checker(day))
        except Exception as exc:  # noqa: BLE001
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_calendar_error",
                alert_message=f"影子期验收交易日历校验失败（{type(exc).__name__}），拒绝切换 live，已降级按 shadow 运行",
            )
        if not is_session:
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_non_trading_day",
                alert_message=f"影子期验收文件第 {line_no} 行日期 {day} 不是合法 NYSE 交易日，拒绝切换 live，已降级按 shadow 运行",
            )
        if not is_true_bool(counted) or (matched is not None and not is_true_bool(matched)):
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_type_error",
                alert_message=f"影子期验收文件第 {line_no} 行 matched/counted 不是真布尔类型，拒绝切换 live，已降级按 shadow 运行",
            )
        if matched is False:
            return ModeDecision(
                configured_mode="live",
                effective_mode="shadow",
                reason="compare_mismatch_recorded",
                alert_message=f"影子期验收记录中 {day} 存在比对不一致，拒绝切换 live，已降级按 shadow 运行",
            )
        if counted is True:
            if matched is not True:
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_inconsistent_flags",
                    alert_message=f"影子期验收文件第 {line_no} 行 counted=true 但 matched!=true，拒绝切换 live，已降级按 shadow 运行",
                )
            tp_ok = obj.get("third_party_b0_matched")
            if not is_true_bool(tp_ok) or tp_ok is not True:
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_missing_third_party_ok",
                    alert_message=f"影子期验收文件第 {line_no} 行缺少真布尔 third_party_b0_matched=true，拒绝切换 live，已降级按 shadow 运行",
                )
            pub_ok = obj.get("published_v4_checked")
            if not is_true_bool(pub_ok) or pub_ok is not True or obj.get("published_v4_status") != "verified":
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_published_v4_unverified",
                    alert_message=f"影子期验收文件第 {line_no} 行网页 /4 核对未完成或未通过，拒绝切换 live，已降级按 shadow 运行",
                )
            bad_bind = [k for k in BATCH_BINDING_KEYS if not is_sha256_hex(obj.get(k))]
            if bad_bind:
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_missing_batch_binding",
                    alert_message=f"影子期验收文件第 {line_no} 行缺少或非法批次绑定摘要 {bad_bind}，拒绝切换 live，已降级按 shadow 运行",
                )
            if (
                obj["early_code_version"] != obj["formal_code_version"]
                or obj["code_version"] != obj["formal_code_version"]
                or obj["early_input_digest"] != obj["formal_input_digest"]
                or obj["early_result_digest"] != obj["formal_result_digest"]
            ):
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_batch_digest_mismatch",
                    alert_message=f"影子期验收文件第 {line_no} 行两边代码版本或输入/结果摘要不一致，拒绝切换 live，已降级按 shadow 运行",
                )
            fields_obj = obj.get("fields")
            field_errs = validate_compare_fields(fields_obj)
            if field_errs or canon_sha256(fields_obj) != obj["formal_result_digest"]:
                return ModeDecision(
                    configured_mode="live",
                    effective_mode="shadow",
                    reason="compare_fields_evidence_invalid",
                    alert_message=f"影子期验收文件第 {line_no} 行原始字段证据缺失或与结果摘要不符，拒绝切换 live，已降级按 shadow 运行",
                )
            # B02：只累计当前运行代码版本下的有效验收日，版本变更后重新累计（旧版本记录保留供审计）
            if obj["code_version"] == current_code_ver:
                valid_dates.add(day)

    if len(valid_dates) < LIVE_MIN_VALID_DAYS:
        return ModeDecision(
            configured_mode="live",
            effective_mode="shadow",
            reason="insufficient_valid_days",
            alert_message=(
                f"影子期有效比对日仅 {len(valid_dates)} 天（需 >= {LIVE_MIN_VALID_DAYS} 天），"
                "拒绝切换 live，已降级按 shadow 运行"
            ),
            valid_days=len(valid_dates),
        )

    return ModeDecision(
        configured_mode="live",
        effective_mode="live",
        reason="admitted",
        alert_message=None,
        valid_days=len(valid_dates),
    )


def compute_trend_r(closes: Iterable[float | int | str | Fraction | None]) -> tuple[list[Fraction | None], list[int | None]]:
    """调用 early/trend.py 的 trend() 计算 MA200 与 R。

    严格遵循：缺失（None 或 NaN）转为 None，绝不将 NaN 传入 trend()；
    有效收盘转为 Fraction(str(x))。
    """
    verify_trend_sha256()
    converted: list[Fraction | None] = []
    for x in closes:
        if x is None:
            converted.append(None)
        elif isinstance(x, float) and math.isnan(x):
            converted.append(None)
        elif isinstance(x, Fraction):
            if x <= 0:
                raise ValueError(f"非法非正收盘价：{x}")
            converted.append(x)
        else:
            val = Fraction(str(x))
            if val <= 0:
                raise ValueError(f"非法非正收盘价：{x}")
            converted.append(val)
    return trend_mod.trend(converted)


def replay_base10(wprime_values: Iterable[int | None]) -> list[int]:
    """冻结 3 §3.3 比较线红灯段状态机（W′ 连续 10 个有效交易日为 0 才熄灭）。"""
    red = False
    can_open = True
    zero_streak = 0
    out: list[int] = []
    for val in wprime_values:
        if not red:
            if val == 1 and can_open:
                red = True
                zero_streak = 0
                out.append(1)
            else:
                if val == 0:
                    can_open = True
                out.append(0)
        else:
            if val == 0:
                zero_streak += 1
                if zero_streak >= 10:
                    red = False
                    zero_streak = 0
                    can_open = True
                    out.append(0)
                else:
                    out.append(1)
            else:
                zero_streak = 0
                out.append(1)
    return out


def replay_b0_or_r(b0_values: Iterable[int | None], r_values: Iterable[int | None]) -> list[int | None]:
    """任务卡二.8 真值表：
    - B0 不可判 -> None
    - B0 == 1 或 R == 1 -> 1
    - B0 == 0 且 R in {0, None} -> 0
    """
    out: list[int | None] = []
    for b0, r in zip(b0_values, r_values, strict=True):
        if b0 is None:
            out.append(None)
        elif b0 == 1 or r == 1:
            out.append(1)
        else:
            out.append(0)
    return out


def replay_b0_then_r(
    b0_values: Iterable[int | None],
    r_values: Iterable[int | None],
) -> tuple[list[int | None], list[str]]:
    """任务卡二.8 `b0_then_r` 真值表（8 行写死）。"""
    internal = "off"
    outputs: list[int | None] = []
    reasons: list[str] = []
    for b0, r in zip(b0_values, r_values, strict=True):
        if b0 is None:
            outputs.append(None)
            reasons.append("不可判")
            continue
        if b0 == 1:
            internal = "b0_red"
            outputs.append(1)
            reasons.append("B0 红灯")
            continue
        if internal == "b0_red":
            if r == 1:
                internal = "cont"
                outputs.append(1)
                reasons.append("长期延续")
            else:
                internal = "off"
                outputs.append(0)
                reasons.append("非红")
        elif internal == "cont":
            if r == 1:
                outputs.append(1)
                reasons.append("长期延续")
            elif r is None:
                outputs.append(1)
                reasons.append("R 缺失")
            else:
                internal = "off"
                outputs.append(0)
                reasons.append("非红")
        else:
            outputs.append(0)
            reasons.append("非红")
    return outputs, reasons


def replay_b0_via_web_build(
    backtest_rows: list[dict],
    rows: list[dict],
    hist_rows: list[dict],
    split: str,
) -> tuple[list[dict], list[dict]]:
    """只读调用 `web_build.build.project_b0`，绝不重复造轮子或改动 B0 规则。"""
    from web_build.build import project_b0

    return project_b0(backtest_rows, rows, hist_rows, split)
