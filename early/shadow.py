"""P3 影子记录字段计算、一次性预热生成、研究输入封存与无状态重放。

遵循任务卡第 2.1 稿与修复第 1 轮（R4、R5、R6）：
- 提供生产预热生成入口 `generate_research_init()`（CLI：`python -m early.shadow init-warmup ...`），
  用锚点日 F 的冻结视图生成 `research_init.json` 与 `research_init.sha256`（含 R 220 日预热、C-HYΔ20 对齐与 252 个有效 Δ、
  以及截至 F（含 F）的组合状态与 HY 提示状态恢复段）；预热覆盖到 F（含 F），部署后首次自动运行在 F 的下一交易日，
  中间不留缺口（部署前修复：预热含锚点日，schema `mw-research-init/2`）；
- `extract_research_day_inputs()` 直接从当日冻结 OAS 视图调用 `hy_prompt.align_oas_series()`（t-1、有效期限、最近合格观测），
  并与已核准载荷的 `spx_close` / `oas_avail` 交叉校验；
- `seal_research_input_day()` 与 `replay_shadow_rows()` 按主交易日历补齐缺行（显式 NA），禁止向最新已封存日期之前插入，
  计算失败当日封存明确的研究缺失记录；冲突、重复、无法恢复时立即抛错报告；
- 缺预热件或研究失败时记 `record_status="研究功能异常"` 并追加事故记录 `research_incidents.jsonl`，绝不写成正常、绝不覆盖已封存记录。
"""
from __future__ import annotations

import argparse
import csv
import io
import datetime as dt
from hashlib import sha256
import json
import math
from pathlib import Path

import pandas as pd

from . import hy_prompt, state

SHADOW_LOG_FIELDS = [
    "date",
    "recorded_at",
    "record_status",
    "source",
    "spx_close",
    "w_prime",
    "b0_red",
    "b0_off_streak",
    "base10_red",
    "g2",
    "r_trend",
    "b0_or_r",
    "b0_then_r",
    "combo_reason",
    "hy_state",
    "hy_prompt_new",
    "hy_prompt_low",
    "hy_invalid_reason",
]

MIN_SPX_WARMUP = 220
RESEARCH_INIT_SCHEMA = "mw-research-init/2"
# 锚点日 F 当晚 22:40 网站任务（mw-web.service，TimeoutStartSec=1h 含等锁）的最晚结束时刻（美东）
LATE_RUN_START_ET = dt.time(22, 40)
LATE_RUN_MAX_DURATION = dt.timedelta(hours=1)
# 生成上限：F 的下一交易日 W 当天记录器 18:05 运行之前（美东）
NEXT_DAY_RECORDER_ET = dt.time(18, 5)
# W 首日计算 MA200（W 及之前 199 日）与 20 日前 MA200（W-20 及之前 199 日）所需的预热收盘个数：
# 预热末 219 个收盘（即 W-219 … F）必须全部存在（trend() 的 valid==200 规则）
FIRST_DAY_REQUIRED_WARMUP_CLOSES = 219
MIN_OAS_WARMUP = hy_prompt.HY_DELTA_LAG
MIN_HY_DELTAS_WARMUP = hy_prompt.HY_QUANTILE_WINDOW


def _fmt(val) -> str:
    if val is None:
        return ""
    if isinstance(val, bool):
        return "true" if val else "false"
    if isinstance(val, float) and math.isnan(val):
        return ""
    return str(val)


def _clean_float(val) -> float | None:
    if val is None:
        return None
    f = float(val)
    if math.isnan(f) or math.isinf(f):
        return None
    return f


def validate_research_init_payload(payload: object) -> None:
    """校验 research_init.json 的完整性、日期范围、字段类型与预热长度（N03）。"""
    if not isinstance(payload, dict):
        raise ValueError("research_init.json 不是 JSON 对象")
    if payload.get("schema") != RESEARCH_INIT_SCHEMA:
        raise ValueError(
            f"research_init.json schema 非法：{payload.get('schema')!r}（须为 {RESEARCH_INIT_SCHEMA}，"
            "旧语义预热件不含锚点日，须按新语义重新生成）"
        )

    spx_w = payload.get("spx_warmup")
    oas_w = payload.get("oas_aligned_warmup")
    deltas_w = payload.get("hy_valid_deltas_warmup")
    if not isinstance(spx_w, list) or len(spx_w) < MIN_SPX_WARMUP:
        raise ValueError(f"research_init.json 的 spx_warmup 长度不足 {MIN_SPX_WARMUP}")
    if not isinstance(oas_w, list) or len(oas_w) < MIN_OAS_WARMUP:
        raise ValueError(f"research_init.json 的 oas_aligned_warmup 长度不足 {MIN_OAS_WARMUP}")
    if not isinstance(deltas_w, list) or len(deltas_w) < MIN_HY_DELTAS_WARMUP:
        raise ValueError(f"research_init.json 的 hy_valid_deltas_warmup 长度不足 {MIN_HY_DELTAS_WARMUP}")

    prev_d: str | None = None
    for item in spx_w:
        if not isinstance(item, dict) or not state.is_valid_iso_date(item.get("date")) or "close" not in item:
            raise ValueError("research_init.json 的 spx_warmup 含非法日期或缺失 close 字段")
        c = item["close"]
        if c is not None and (isinstance(c, bool) or not isinstance(c, (int, float)) or math.isnan(c) or math.isinf(c) or c <= 0):
            raise ValueError(f"research_init.json 的 spx_warmup 含非法收盘价：{c!r}")
        d = item["date"]
        if prev_d is not None and d <= prev_d:
            raise ValueError(f"research_init.json 的 spx_warmup 日期非严格递增：{prev_d} -> {d}")
        prev_d = d

    # N04：W 首日 MA200 与 20 日前 MA200 所需的预热收盘（末 219 个）必须完整（生成、加载、核验、重放统一执行）
    first_day_missing = _first_day_missing_closes(spx_w)
    if first_day_missing:
        raise ValueError(
            f"research_init.json 预热收盘缺失，下一交易日无法计算 MA200 与 20 日前 MA200，缺失日期 {first_day_missing}"
        )

    for v in oas_w:
        if v is not None and (isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v)):
            raise ValueError(f"research_init.json 的 oas_aligned_warmup 含非法数值：{v!r}")
    for v in deltas_w:
        if isinstance(v, bool) or not isinstance(v, (int, float)) or math.isnan(v) or math.isinf(v):
            raise ValueError(f"research_init.json 的 hy_valid_deltas_warmup 含非法数值：{v!r}")

    warmup_end = payload.get("warmup_end_date")
    if not state.is_valid_iso_date(warmup_end) or warmup_end != prev_d:
        raise ValueError(f"research_init.json 的 warmup_end_date ({warmup_end}) 与 spx_warmup 末日 ({prev_d}) 不符")

    # 新语义：预热覆盖到锚点日 F（含 F），init_date 必须等于 warmup_end_date
    init_date = payload.get("init_date")
    if not state.is_valid_iso_date(init_date) or init_date != warmup_end:
        raise ValueError(f"research_init.json 的 init_date ({init_date}) 非法或不等于 warmup_end_date ({warmup_end})")

    spx_range = payload.get("spx_date_range")
    if spx_range is not None:
        if not isinstance(spx_range, list) or len(spx_range) != 2 or spx_range != [spx_w[0]["date"], spx_w[-1]["date"]]:
            raise ValueError(f"research_init.json 的 spx_date_range 与 spx_warmup 实际范围不符：{spx_range!r}")

    oas_range = payload.get("oas_date_range")
    if oas_range is not None:
        if (
            not isinstance(oas_range, list)
            or len(oas_range) != 2
            or not state.is_valid_iso_date(oas_range[0])
            or not state.is_valid_iso_date(oas_range[1])
            or oas_range[0] > oas_range[1]
            or oas_range[1] != warmup_end
        ):
            raise ValueError(f"research_init.json 的 oas_date_range 非法：{oas_range!r}")

    state_warm = payload.get("state_warmup_rows")
    if state_warm is not None:
        if not isinstance(state_warm, list):
            raise ValueError("research_init.json 的 state_warmup_rows 不是列表")
        req_sw_keys = ("date", "w_prime", "b0_red", "b0_off_streak", "g2", "spx_close", "r_trend", "hy_release_bit")
        prev_sw: str | None = None
        for row in state_warm:
            if not isinstance(row, dict) or not state.is_valid_iso_date(row.get("date")):
                raise ValueError("research_init.json 的 state_warmup_rows 含非法日期项")
            miss_sw = [k for k in req_sw_keys if k not in row]
            if miss_sw:
                raise ValueError(f"research_init.json 的 state_warmup_rows 缺少必要状态字段：{miss_sw}")
            for bk in ("w_prime", "b0_red", "g2", "r_trend", "hy_release_bit"):
                bv = row[bk]
                if bv is not None and (isinstance(bv, bool) or not isinstance(bv, int) or bv not in (0, 1)):
                    raise ValueError(f"state_warmup_rows 字段 {bk} 取值非法：{bv!r}")
            st_val = row["b0_off_streak"]
            if isinstance(st_val, bool) or not isinstance(st_val, int) or st_val < 0:
                raise ValueError(f"state_warmup_rows 字段 b0_off_streak 取值非法：{st_val!r}")
            sc = row["spx_close"]
            if sc is not None and (isinstance(sc, bool) or not isinstance(sc, (int, float)) or math.isnan(sc) or math.isinf(sc) or sc <= 0):
                raise ValueError(f"state_warmup_rows 字段 spx_close 取值非法：{sc!r}")
            sd = row["date"]
            if sd > warmup_end:
                raise ValueError(f"state_warmup_rows 日期 {sd} 超过预热截止日 {warmup_end}")
            if prev_sw is not None and sd <= prev_sw:
                raise ValueError(f"state_warmup_rows 日期非严格递增：{prev_sw} -> {sd}")
            prev_sw = sd
        if state_warm and prev_sw != warmup_end:
            raise ValueError(f"state_warmup_rows 末日 ({prev_sw}) 与预热截止日 ({warmup_end}) 存在缺口")


NON_FROZEN_INIT_KEYS = frozenset({"generated_at"})


class RecordFileIntegrityError(RuntimeError):
    """研究记录文件（research_inputs.jsonl / shadow_log.csv）完整性不合规：不得在其后追加。"""


def check_trailing_newline(path: Path) -> None:
    """B04：非空文件末尾必须是换行符；读取失败同样视为不合规。文件不存在或为零字节时通过。"""
    if not path.exists():
        return
    try:
        size = path.stat().st_size
        if size == 0:
            return
        with path.open("rb") as fh:
            fh.seek(size - 1)
            last = fh.read(1)
    except OSError as exc:
        raise RecordFileIntegrityError(f"{path.name} 读取失败（{type(exc).__name__}）") from exc
    if last != b"\n":
        raise RecordFileIntegrityError(f"{path.name} 末尾缺少换行符（末行不完整），拒绝在其后追加")


def read_shadow_log_strict(path: Path) -> list[dict]:
    """B05：严格读取 shadow_log.csv。

    非空文件必须以换行结尾；表头必须与 SHADOW_LOG_FIELDS 字段和顺序完全一致（拒绝重复列、缺列、多列）；
    每行列数必须与表头一致；date 必须是合法 ISO 日期。文件不存在或零字节返回空列表。
    """
    if not path.exists():
        return []
    check_trailing_newline(path)
    try:
        raw = path.read_bytes().decode("utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RecordFileIntegrityError(f"{path.name} 读取或解码失败（{type(exc).__name__}）") from exc
    if not raw:
        return []
    try:
        rows = list(csv.reader(io.StringIO(raw, newline=""), strict=True))
    except csv.Error as exc:
        raise RecordFileIntegrityError(f"{path.name} CSV 解析失败（{exc}）") from exc
    if not rows or rows[0] != SHADOW_LOG_FIELDS:
        raise RecordFileIntegrityError(
            f"{path.name} 表头与规定字段及顺序不一致：{rows[0] if rows else None!r}"
        )
    out: list[dict] = []
    for line_no, cells in enumerate(rows[1:], 2):
        if len(cells) != len(SHADOW_LOG_FIELDS):
            raise RecordFileIntegrityError(
                f"{path.name} 第 {line_no} 行列数 {len(cells)} 与表头 {len(SHADOW_LOG_FIELDS)} 不一致"
            )
        rec = dict(zip(SHADOW_LOG_FIELDS, cells))
        if not state.is_valid_iso_date(rec["date"]):
            raise RecordFileIntegrityError(f"{path.name} 第 {line_no} 行日期为空或格式非法（{rec['date']!r}）")
        out.append(rec)
    return out


def save_research_init(shadow_dir: Path, payload: dict) -> str:
    """一次性写入 research_init.json 并登记 SHA-256；若已存在则校验哈希且比较全部冻结内容（排除时间戳），不一致拒绝继续（N03）。"""
    validate_research_init_payload(payload)
    shadow_dir.mkdir(parents=True, exist_ok=True)
    init_path = shadow_dir / "research_init.json"
    sha_path = shadow_dir / "research_init.sha256"
    if init_path.exists():
        if not sha_path.exists():
            raise RuntimeError("research_init.json 已存在但缺少 research_init.sha256")
        expected = sha_path.read_text(encoding="utf-8").strip().split()[0]
        raw_existing = init_path.read_bytes()
        actual = sha256(raw_existing).hexdigest()
        if actual != expected:
            raise RuntimeError(f"research_init.json SHA-256 校验失败（期望 {expected}，实际 {actual}）")
        existing_obj = json.loads(raw_existing.decode("utf-8"))
        validate_research_init_payload(existing_obj)
        existing_frozen = {k: v for k, v in existing_obj.items() if k not in NON_FROZEN_INIT_KEYS}
        requested_frozen = {k: v for k, v in payload.items() if k not in NON_FROZEN_INIT_KEYS}
        if existing_frozen != requested_frozen:
            diff_keys = sorted(
                k for k in (set(existing_frozen) | set(requested_frozen))
                if existing_frozen.get(k) != requested_frozen.get(k)
            )
            raise RuntimeError(
                f"已有预热件冻结内容与本次初始化要求不一致（差异键 {diff_keys}），拒绝继续且禁止覆盖"
            )
        return actual
    raw = (json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = sha256(raw).hexdigest()
    init_path.write_bytes(raw)
    sha_path.write_text(f"{digest}  research_init.json\n", encoding="utf-8")
    return digest


def load_research_init(shadow_dir: Path) -> dict:
    """加载并严格校验 research_init.json 与 research_init.sha256。"""
    init_path = shadow_dir / "research_init.json"
    sha_path = shadow_dir / "research_init.sha256"
    if not init_path.exists() or not sha_path.exists():
        raise FileNotFoundError("缺少预热文件 research_init.json 或 research_init.sha256")
    try:
        expected_tokens = sha_path.read_text(encoding="utf-8").strip().split()
        if not expected_tokens:
            raise RuntimeError("research_init.sha256 为空")
        expected = expected_tokens[0]
        raw = init_path.read_bytes()
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"预热文件读取或解码失败：{type(exc).__name__}") from exc
    actual = sha256(raw).hexdigest()
    if actual != expected:
        raise RuntimeError(f"research_init.json SHA-256 校验失败（期望 {expected}，实际 {actual}）")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"research_init.json 解析失败：{type(exc).__name__}") from exc
    validate_research_init_payload(data)
    return data


def _warmup_end_date(init_data: dict) -> str:
    if init_data.get("warmup_end_date"):
        return str(init_data["warmup_end_date"])
    return str(init_data["spx_warmup"][-1]["date"])


def _check_generation_window(init_date: str, now: dt.datetime | None, cal) -> str:
    """生成时间窗口（N02）：F 当天美东 23:40 < 当前时间 < W 当天美东 18:05，W 为记录器日历上 F 的下一交易日。

    返回 W。--verify-only 不调用本检查。
    """
    from fwd.timeutil import ET

    now_utc = now or dt.datetime.now(dt.timezone.utc)
    if now_utc.tzinfo is None:
        raise ValueError("预热时刻必须带时区")
    now_et = now_utc.astimezone(ET)
    f_day = dt.date.fromisoformat(init_date)
    lower = dt.datetime.combine(f_day, LATE_RUN_START_ET, tzinfo=ET) + LATE_RUN_MAX_DURATION
    w_day = cal.next_after(init_date).date()
    upper = dt.datetime.combine(w_day, NEXT_DAY_RECORDER_ET, tzinfo=ET)
    if now_et <= lower:
        raise RuntimeError(
            f"当前美东时间 {now_et.isoformat(timespec='minutes')} 未晚于锚点日 {init_date} "
            f"22:40 运行的最晚结束时刻 {lower.isoformat(timespec='minutes')}，拒绝生成预热件"
        )
    if now_et >= upper:
        raise RuntimeError(
            f"当前美东时间 {now_et.isoformat(timespec='minutes')} 已到或晚于锚点日 {init_date} 的下一交易日 {w_day} "
            f"18:05（{upper.isoformat(timespec='minutes')}），超出生成窗口，拒绝生成预热件"
        )
    return str(w_day)


def _check_no_research_records_from(shadow_dir: Path, init_date: str) -> None:
    """目标目录不能已有 F 或 F 之后的研究记录（只读检查，不创建目录；N01/B04/B05：无法确认即拒绝）。

    - research_inputs.jsonl：非空时末尾必须有换行，并经 load_research_inputs 严格读取；
    - shadow_log.csv：经 read_shadow_log_strict 严格读取（末尾换行、表头与 SHADOW_LOG_FIELDS 完全一致、
      行列数一致、日期合法）。零字节文件视为无记录。
    """
    ri_path = shadow_dir / "research_inputs.jsonl"
    if ri_path.exists():
        try:
            check_trailing_newline(ri_path)
            existing = load_research_inputs(shadow_dir)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"目标目录 research_inputs.jsonl 无法确认（{exc}），拒绝生成预热件") from exc
        late = sorted(d for d in existing if d >= init_date)
        if late:
            raise RuntimeError(f"目标目录已有锚点日 {init_date} 或之后的研究记录 {late}，拒绝生成预热件")
    log_path = shadow_dir / "shadow_log.csv"
    try:
        log_rows = read_shadow_log_strict(log_path)
    except RecordFileIntegrityError as exc:
        raise RuntimeError(f"目标目录 shadow_log.csv 无法确认（{exc}），拒绝生成预热件") from exc
    late_log = sorted({r["date"] for r in log_rows if r["date"] >= init_date})
    if late_log:
        raise RuntimeError(f"目标目录 shadow_log.csv 已有锚点日 {init_date} 或之后的记录 {late_log}，拒绝生成预热件")


def _verify_frozen_view(fwd_data_dir: Path, init_date: str, target_pl: dict) -> None:
    """F 的冻结视图完整：存证文件必须存在且清单哈希一致（A1），载荷引用的每个快照在索引中存在且可解析。"""
    from fwd import attest as fwd_attest
    from fwd.store import SnapshotIndex

    manifest_hash = fwd_attest.snapshot_manifest_from_payload(target_pl)
    att = fwd_attest.read(str(fwd_data_dir), init_date)
    if att is None:
        raise RuntimeError(f"锚点日 {init_date} 缺少存证文件，冻结视图不完整")
    try:
        att_obj = json.loads(att[1].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise RuntimeError(f"锚点日 {init_date} 存证文件无法解析，冻结视图不完整") from exc
    if not isinstance(att_obj, dict) or att_obj.get("snapshot_manifest_hash") != manifest_hash:
        raise RuntimeError(f"锚点日 {init_date} 存证清单哈希与载荷不一致，冻结视图不完整")
    index = SnapshotIndex(str(fwd_data_dir))
    by_key = {(r["source"], r["sha256"]): r for r in index.records()}
    inputs = target_pl.get("inputs") or {}
    for src_name in sorted(inputs):
        sha = (inputs[src_name] or {}).get("snapshot_sha256")
        if sha is None:
            continue
        rec = by_key.get((src_name, sha))
        if rec is None:
            raise RuntimeError(f"锚点日 {init_date} 快照索引缺少 {src_name}，冻结视图不完整")
        try:
            index.parsed(rec)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"锚点日 {init_date} 快照 {src_name} 无法解析（{type(exc).__name__}），冻结视图不完整") from exc


def _cross_check_anchor_inputs(init_date: str, target_pl: dict, spx_reindexed, oas_aligned_full) -> None:
    """F 当日冻结视图 SPX 收盘与对齐 OAS 必须与已核准载荷 spx_close / oas_avail 一致（与逐日封存同口径）。"""
    ts = pd.Timestamp(init_date)
    spx_val = _clean_float(spx_reindexed.loc[ts])
    oas_val = _clean_float(oas_aligned_full.loc[ts])
    pl_spx = _clean_float(target_pl.get("spx_close"))
    pl_oas = _clean_float(target_pl.get("oas_avail"))
    # B03：F 的 SPX 收盘必须存在、为有限值且大于 0，并与冻结载荷一致（_clean_float 已把 NaN/inf 记为 None）
    if spx_val is None or spx_val <= 0:
        raise RuntimeError(f"锚点日 {init_date} 冻结视图 SPX 收盘缺失或非法（{spx_val}），拒绝生成预热件")
    if pl_spx is None or pl_spx <= 0 or abs(spx_val - pl_spx) > 1e-6:
        raise RuntimeError(f"锚点日 {init_date} 冻结视图 spx_close ({spx_val}) 与载荷 ({pl_spx}) 不一致或载荷值非法")
    # OAS 仍按原有缺失规则：两侧同为缺失允许，否则必须一致
    if (oas_val is None) != (pl_oas is None) or (oas_val is not None and abs(oas_val - pl_oas) > 1e-6):
        raise RuntimeError(f"锚点日 {init_date} 对齐 OAS ({oas_val}) 与载荷 oas_avail ({pl_oas}) 不一致")


def _first_day_missing_closes(spx_warmup: list[dict]) -> list[str]:
    """返回预热末 219 个收盘中缺失项的日期（调用方已保证长度足够）。"""
    return [item["date"] for item in spx_warmup[-FIRST_DAY_REQUIRED_WARMUP_CLOSES:] if item.get("close") is None]


def _check_first_day_closes_complete(init_date: str, spx_warmup: list[dict]) -> None:
    """B03：W 首日 MA200 与 20 日前 MA200 所需的预热收盘（末 219 个）必须完整；不足时报告缺失日期，不补值。"""
    need = spx_warmup[-FIRST_DAY_REQUIRED_WARMUP_CLOSES:]
    if len(need) < FIRST_DAY_REQUIRED_WARMUP_CLOSES:
        raise RuntimeError(
            f"锚点日 {init_date} 预热收盘不足 {FIRST_DAY_REQUIRED_WARMUP_CLOSES} 个（实际 {len(need)}），拒绝生成预热件"
        )
    missing = _first_day_missing_closes(spx_warmup)
    if missing:
        raise RuntimeError(
            f"锚点日 {init_date} 预热收盘缺失，下一交易日无法计算 MA200 与 20 日前 MA200，"
            f"缺失日期 {missing}；不补值、不回填，拒绝生成预热件"
        )


def _check_anchor_main_row(chain, init_date: str) -> None:
    """C2：F 必须已有正式 W′ 主行（主链完整且含 F）。"""
    if chain.state == "corrupt":
        raise RuntimeError(f"正式主记录链损坏，停止预热初始化：{chain.reason}")
    if chain.state != "ok" or not any(str(r.get("date")) == init_date for r in chain.rows):
        raise RuntimeError(f"锚点日 {init_date} 尚无正式 W′ 主行，拒绝生成预热件")


def generate_research_init(
    fwd_data_dir: Path,
    shadow_dir: Path,
    init_date: str,
    *,
    config: dict | None = None,
    env=None,
    now: dt.datetime | None = None,
) -> dict:
    """一次性生成锚点日 F（init_date）预热件 research_init.json 并登记 SHA-256（R4、R5、R6；部署前修复：预热含锚点日）。

    只使用 F 已核准载荷的 snapshot_frozen_at 冻结视图，预热覆盖到 F（含 F），绝不引入 F 之后的信息。
    写入前依次核验，任一不满足即拒绝且不写入任何文件：
    1. F 是记录器主日历上的交易日；
    2. F 的冻结视图完整（载荷已冻结、存证清单一致、快照索引齐全可解析、SPX/OAS 与载荷交叉一致）；
    3. 目标目录中没有 F 或 F 之后的研究记录（research_inputs.jsonl、shadow_log.csv），已有记录无法确认即拒绝；
       严格早于 F 的记录允许存在，不参与新预热段之后的计算与重放；
    4. F 当天美东 23:40 < 当前时间 < W（F 的下一交易日）当天美东 18:05；
    5. F 存证文件存在且一致、F 已有正式 W′ 主行、F 的 SPX 收盘存在且为正、W 首日 MA200 所需预热收盘完整。
    """
    from fwd import payload as fwd_payload
    from fwd.cal import master_calendar
    from fwd.store import SnapshotIndex, Store, load_seed
    from fwd.timeutil import parse_iso

    if not state.is_valid_iso_date(init_date):
        raise ValueError(f"init_date 格式非法：{init_date!r}")
    # N03：必须配置 project_b0_inputs（先于各项数据检查拒绝，避免无效配置下做任何读取判断）
    if not isinstance(config, dict) or not config.get("project_b0_inputs"):
        raise state.ConfigError("预热初始化缺少有效的 config.project_b0_inputs，拒绝跳过状态历史与主链检查")

    resolved_env = state.resolve_default_env(fwd_data_dir, env=env)
    cal = state.load_recorder_calendar(fwd_data_dir, env=resolved_env)
    if not cal.is_session(init_date):
        raise ValueError(f"init_date {init_date} 不是合法 NYSE 交易日")

    # 检查 4：生成时间窗口（F 当天 23:40 < 当前 < W 当天 18:05）
    _check_generation_window(init_date, now, cal)
    # 检查 3：目标目录不能已有 F 或 F 之后的研究记录
    _check_no_research_records_from(shadow_dir, init_date)

    pl_lines = fwd_payload.read_lines(str(fwd_data_dir))
    target_pl = None
    target_pl_hash = None
    for line in pl_lines:
        obj = json.loads(line)
        if str(obj.get("date")) == init_date:
            target_pl = obj
            target_pl_hash = sha256(line).hexdigest()
            break
    if target_pl is None or not target_pl.get("snapshot_frozen_at"):
        raise RuntimeError(f"缺少锚点日 {init_date} 的已冻结记录器载荷，无法生成预热件")
    # 检查 2：F 的冻结视图完整（存证文件与清单、快照索引）
    _verify_frozen_view(fwd_data_dir, init_date, target_pl)
    # 检查 5（C2）：F 必须已有正式 W′ 主行
    _check_anchor_main_row(state.read_wprime_main_chain(fwd_data_dir / "wprime"), init_date)

    P = resolved_env.params
    upto = parse_iso(target_pl["snapshot_frozen_at"])
    store = Store(load_seed(str(fwd_data_dir), P["seed_end"]), SnapshotIndex(str(fwd_data_dir)), P["seed_end"])
    master_ts = master_calendar(store.seed["spx"].index, cal, P["seed_end"], init_date)
    # 新语义：预热覆盖到 F（含 F）
    warmup_ts = master_ts[master_ts <= pd.Timestamp(init_date)]
    if len(warmup_ts) == 0 or warmup_ts[-1] != pd.Timestamp(init_date):
        raise RuntimeError(f"锚点日 {init_date} 不在记录器主交易日历预热轴上")
    if len(warmup_ts) < MIN_SPX_WARMUP:
        raise RuntimeError(f"主交易日历预热长度不足：{len(warmup_ts)} < {MIN_SPX_WARMUP}")

    spx_obs = store.obs("spx", upto)
    oas_obs = store.obs("oas", upto)
    spx_reindexed = spx_obs.reindex(warmup_ts)
    oas_aligned_full = hy_prompt.align_oas_series(
        oas_obs, warmup_ts, lag=hy_prompt.OAS_LAG, max_age=hy_prompt.OAS_MAX_AGE
    )
    hy_df = hy_prompt.compute_hy_release_series(oas_aligned_full)

    # 检查 2（续）：F 当日冻结视图的 SPX 与对齐 OAS 必须与已核准载荷一致
    _cross_check_anchor_inputs(init_date, target_pl, spx_reindexed, oas_aligned_full)

    valid_deltas = [float(x) for x in hy_df["hy_delta20"].tolist() if x is not None and not (isinstance(x, float) and math.isnan(x))]
    if len(valid_deltas) < MIN_HY_DELTAS_WARMUP:
        raise RuntimeError(
            f"锚点日 {init_date}（含）前有效 20 日 OAS 变化量不足 {MIN_HY_DELTAS_WARMUP}（实际 {len(valid_deltas)}），停下报 PM"
        )

    spx_tail_ts = warmup_ts[-MIN_SPX_WARMUP:]
    spx_warmup = [
        {"date": str(ts.date()), "close": _clean_float(spx_reindexed.loc[ts])}
        for ts in spx_tail_ts
    ]
    # B03：W 首日 MA200 与 20 日前 MA200 所需预热收盘完整
    _check_first_day_closes_complete(init_date, spx_warmup)
    oas_tail_ts = warmup_ts[-MIN_OAS_WARMUP:]
    oas_aligned_warmup = [_clean_float(oas_aligned_full.loc[ts]) for ts in oas_tail_ts]
    hy_valid_deltas_warmup = valid_deltas[-MIN_HY_DELTAS_WARMUP:]

    # 恢复启动时组合状态与 HY 提示状态所需的预热历史段（N03：必须配置 project_b0_inputs，正式主链损坏时停止初始化，不得跳过）
    if not isinstance(config, dict) or not config.get("project_b0_inputs"):
        raise state.ConfigError("预热初始化缺少有效的 config.project_b0_inputs，拒绝跳过状态历史与主链检查")
    b0_inputs = state.load_project_b0_inputs(config, fwd_data_dir)
    wdir = fwd_data_dir / "wprime"
    chain = state.read_wprime_main_chain(wdir)
    if chain.state == "corrupt":
        raise RuntimeError(f"正式主记录链损坏，停止预热初始化：{chain.reason}")
    pre_main = [r for r in chain.rows if str(r["date"]) <= init_date] if chain.state == "ok" else []
    pre_fwd_b0 = state.project_b0_from_main_rows(pre_main, b0_inputs) if pre_main else []
    bt_b0, _ = state.replay_b0_via_web_build(
        b0_inputs.backtest_rows,
        [{"date": r["date"], "w_prime": r["w_prime"], "g2": r["g2"]} for r in pre_fwd_b0],
        [r for r in b0_inputs.hist_rows if r["date"] <= init_date],
        b0_inputs.split,
    )
    # 计算预热全段 R（用于启动前组合状态恢复）
    all_spx = [_clean_float(spx_reindexed.loc[ts]) for ts in warmup_ts]
    _, r_full = state.compute_trend_r(all_spx)
    r_by_date = {str(ts.date()): r_val for ts, r_val in zip(warmup_ts, r_full, strict=True)}
    spx_by_date = {str(ts.date()): _clean_float(spx_reindexed.loc[ts]) for ts in warmup_ts}
    hy_bit_by_date = {str(ts.date()): hy_df.loc[ts, "hy_release_bit"] for ts in warmup_ts}

    combined_pre: dict[str, dict] = {}
    for r in bt_b0:
        d = str(r["date"])
        if d <= init_date:
            combined_pre[d] = {
                "date": d,
                "w_prime": r.get("w_prime"),
                "b0_red": r.get("red_display"),
                "b0_off_streak": r.get("red_off_streak", 0),
                "g2": r.get("g2"),
                "spx_close": spx_by_date.get(d),
                "r_trend": r_by_date.get(d),
                "hy_release_bit": hy_bit_by_date.get(d),
            }
    for r in pre_fwd_b0:
        d = str(r["date"])
        if d <= init_date:
            combined_pre[d] = {
                "date": d,
                "w_prime": r.get("w_prime"),
                "b0_red": r.get("b0_red"),
                "b0_off_streak": r.get("b0_off_streak", 0),
                "g2": r.get("g2"),
                "spx_close": spx_by_date.get(d),
                "r_trend": r_by_date.get(d),
                "hy_release_bit": hy_bit_by_date.get(d),
            }
    state_warmup_rows = [combined_pre[d] for d in sorted(combined_pre)]

    payload = {
        "schema": RESEARCH_INIT_SCHEMA,
        "init_date": init_date,
        "warmup_end_date": str(warmup_ts[-1].date()),
        "generated_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
        "source_payload_hash": target_pl_hash,
        "snapshot_frozen_at": target_pl["snapshot_frozen_at"],
        "spx_date_range": [spx_warmup[0]["date"], spx_warmup[-1]["date"]],
        "oas_date_range": [str(oas_tail_ts[0].date()), str(oas_tail_ts[-1].date())],
        "spx_warmup": spx_warmup,
        "oas_aligned_warmup": oas_aligned_warmup,
        "hy_valid_deltas_warmup": hy_valid_deltas_warmup,
        "state_warmup_rows": state_warmup_rows,
    }
    digest = save_research_init(shadow_dir, payload)
    return {"init_date": init_date, "warmup_end_date": payload["warmup_end_date"], "sha256": digest}


def extract_research_day_inputs(
    fwd_data_dir: Path,
    target_date: str,
    payload: dict | None,
    *,
    env=None,
    cal: state.RunCalendar | None = None,
) -> tuple[float | None, float | None]:
    """从目标日已核准冻结视图提取 spx_close 与按冻结规则对齐的 OAS（R4、R5）。

    直接调用 `hy_prompt.align_oas_series()`（t-1、有效期限 3 交易日、最近合格观测），
    并与已核准载荷的 `spx_close` / `oas_avail` 交叉校验，禁止使用未验证标量。
    """
    from fwd.cal import master_calendar
    from fwd.store import SnapshotIndex, Store, load_seed
    from fwd.timeutil import parse_iso

    if not isinstance(payload, dict) or str(payload.get("date")) != target_date:
        raise ValueError(f"目标日 {target_date} 缺少匹配的已核准载荷")
    frozen_at = payload.get("snapshot_frozen_at")
    if not isinstance(frozen_at, str) or not frozen_at:
        raise ValueError(f"目标日 {target_date} 载荷缺少 snapshot_frozen_at")

    resolved_env = state.resolve_default_env(fwd_data_dir, env=env)
    run_calendar = cal or state.RunCalendar(fwd_data_dir, env=resolved_env)
    master_cal = run_calendar.load()
    P = resolved_env.params
    upto = parse_iso(frozen_at)

    store = Store(load_seed(str(fwd_data_dir), P["seed_end"]), SnapshotIndex(str(fwd_data_dir)), P["seed_end"])
    master_ts = master_calendar(store.seed["spx"].index, master_cal, P["seed_end"], target_date)
    ts_target = pd.Timestamp(target_date)
    if ts_target not in master_ts:
        raise ValueError(f"目标日 {target_date} 不在记录器主交易日历中")

    spx_obs = store.obs("spx", upto)
    oas_obs = store.obs("oas", upto)

    spx_val = _clean_float(spx_obs.loc[ts_target]) if ts_target in spx_obs.index else None
    oas_aligned = hy_prompt.align_oas_series(
        oas_obs, master_ts, lag=hy_prompt.OAS_LAG, max_age=hy_prompt.OAS_MAX_AGE
    )
    oas_val = _clean_float(oas_aligned.loc[ts_target])

    # 与已核准载荷交叉校验（保持冻结滞后口径一致）
    pl_spx = _clean_float(payload.get("spx_close"))
    pl_oas = _clean_float(payload.get("oas_avail"))
    if (spx_val is None) != (pl_spx is None) or (spx_val is not None and abs(spx_val - pl_spx) > 1e-6):
        raise RuntimeError(f"目标日 {target_date} 冻结视图 spx_close ({spx_val}) 与载荷 ({pl_spx}) 不一致")
    if (oas_val is None) != (pl_oas is None) or (oas_val is not None and abs(oas_val - pl_oas) > 1e-6):
        raise RuntimeError(f"目标日 {target_date} 对齐 OAS ({oas_val}) 与载荷 oas_avail ({pl_oas}) 不一致")

    return spx_val, oas_val


def load_research_inputs(shadow_dir: Path) -> dict[str, dict]:
    """读取已封存的逐日研究输入；检测损坏行、重复日期或非递增日期并立即报错（R6）。"""
    path = shadow_dir / "research_inputs.jsonl"
    if not path.exists():
        return {}
    try:
        raw_lines = path.read_bytes().decode("utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"research_inputs.jsonl 读取或解码失败：{type(exc).__name__}") from exc

    by_date: dict[str, dict] = {}
    last_date: str | None = None
    for line_no, line in enumerate(raw_lines, 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"research_inputs.jsonl 第 {line_no} 行 JSON 损坏") from exc
        if not isinstance(rec, dict) or not state.is_valid_iso_date(rec.get("date")):
            raise RuntimeError(f"research_inputs.jsonl 第 {line_no} 行缺少合法日期")
        day = rec["date"]
        if day in by_date:
            raise RuntimeError(f"research_inputs.jsonl 存在重复日期：{day}")
        if last_date is not None and day <= last_date:
            raise RuntimeError(f"research_inputs.jsonl 日期非严格递增：{last_date} -> {day}")
        by_date[day] = rec
        last_date = day
    return by_date


def _guard_record_file(path: Path, incident_dir: Path, date: str, action: str, now: dt.datetime | None) -> None:
    """B04：追加前检查记录文件末尾换行；不合规时登记研究事故并抛出 RecordFileIntegrityError（不追加）。"""
    try:
        check_trailing_newline(path)
    except RecordFileIntegrityError as exc:
        append_research_incident(incident_dir, date, f"{action}前文件完整性不合规，停止追加：{exc}", now=now)
        raise


def warmup_blocked_end(shadow_dir: Path, date: str) -> str | None:
    """B01：目录已有有效预热件且 date <= warmup_end_date 时返回预热截止日（禁止写入该日研究输入与影子行）。

    预热件缺失或损坏时返回 None，交由原有故障隔离处理（不在此处改变行为）。
    """
    try:
        init_data = load_research_init(shadow_dir)
    except Exception:  # noqa: BLE001
        return None
    warmup_end = _warmup_end_date(init_data)
    return warmup_end if str(date) <= warmup_end else None


def append_research_incident(
    shadow_dir: Path,
    date: str,
    reason: str,
    *,
    now: dt.datetime | None = None,
) -> dict:
    """只追加研究事故记录（research_incidents.jsonl），绝不覆盖已封存记录（R4）。"""
    path = shadow_dir / "research_incidents.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    rec = {
        "date": date,
        "recorded_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
        "reason": reason,
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def seal_research_input_day(
    shadow_dir: Path,
    date: str,
    spx_close: float | None,
    oas_aligned_today: float | None,
    *,
    master_dates: list[str] | None = None,
    now: dt.datetime | None = None,
) -> dict:
    """只用当日冻结视图计算一次 R 与 C-HYΔ20 逐日输入，并追加封存到 research_inputs.jsonl（R6）。

    - 若 `date` 已存在，直接原样返回既有记录（写后不改）；
    - 禁止插入早于最新已封存日期的迟到记录（抛出 ValueError）；
    - 按主交易日历（master_dates）在 warmup_end_date 与 date 之间补齐缺行（显式 None），
      使 MA200 窗口内缺行正确产出 R=NA、OAS 20 日窗口正确对齐。
    """
    if not state.is_valid_iso_date(date):
        raise ValueError(f"日期格式非法：{date!r}")
    # B04：末尾缺换行时停止追加并登记事故
    _guard_record_file(shadow_dir / "research_inputs.jsonl", shadow_dir, date, "正常封存", now)
    existing = load_research_inputs(shadow_dir)

    # N03：先加载预热件、检查目标日期边界与 F 重叠，再做幂等返回
    init_data = load_research_init(shadow_dir)
    warmup_end = _warmup_end_date(init_data)
    if date <= warmup_end:
        raise ValueError(f"禁止向预热截止日 {warmup_end} 及之前写入记录：{date}")
    # B02：F 当天的既有记录与预热段重叠，拒绝
    if warmup_end in existing:
        raise RuntimeError(f"research_inputs.jsonl 含预热截止日 {warmup_end} 当天的记录，与预热段重叠")
    if date in existing:
        return existing[date]
    if existing:
        latest_sealed = max(existing)
        if date < latest_sealed:
            raise ValueError(f"禁止向最新已封存日期 {latest_sealed} 之前插入迟到记录：{date}")

    # 构造 (warmup_end, date) 之间的完整交易日轴（缺行显式补 None）
    if master_dates is not None:
        if date not in master_dates:
            raise ValueError(f"目标日期 {date} 不在主交易日历中")
        master_set = set(master_dates)
        # B02：严格早于预热截止日 F 的既有记录允许存在且不参与计算
        unknown = sorted(d for d in existing if d > warmup_end and d not in master_set)
        if unknown:
            raise RuntimeError(f"research_inputs.jsonl 含不在主交易日历中的冲突日期：{unknown}")
        prior_axis = [d for d in sorted(master_set) if warmup_end < d < date]
    else:
        prior_axis = sorted(d for d in existing if warmup_end < d < date)

    spx_series: list[float | None] = [_clean_float(item["close"]) for item in init_data["spx_warmup"]]
    oas_hist: list[float | None] = [_clean_float(x) for x in init_data["oas_aligned_warmup"]]
    valid_deltas: list[float] = [float(x) for x in init_data["hy_valid_deltas_warmup"]]

    for d in prior_axis:
        rec = existing.get(d)
        if rec is None or rec.get("status") == "missing":
            spx_series.append(None)
            oas_hist.append(None)
        else:
            spx_series.append(_clean_float(rec.get("spx_close")))
            oas_hist.append(_clean_float(rec.get("hy_oas_aligned")))
            if rec.get("hy_delta20") is not None:
                valid_deltas.append(float(rec["hy_delta20"]))

    clean_close = _clean_float(spx_close)
    clean_oas = _clean_float(oas_aligned_today)
    spx_series.append(clean_close)

    ma_list, r_list = state.compute_trend_r(spx_series)
    ma_today = ma_list[-1]
    ma_lag20 = ma_list[-21] if len(ma_list) >= 21 else None
    r_today = r_list[-1]

    hy_day = hy_prompt.compute_hy_day_from_history(oas_hist, valid_deltas, clean_oas)

    ts = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    entry = {
        "date": date,
        "sealed_at": ts,
        "status": "ok",
        "spx_close": clean_close,
        "ma200": None if ma_today is None else str(ma_today),
        "ma200_lag20": None if ma_lag20 is None else str(ma_lag20),
        "r_trend": r_today,
        "hy_oas_aligned": hy_day["hy_oas_aligned"],
        "hy_delta20": hy_day["hy_delta20"],
        "hy_q20": hy_day["hy_q20"],
        "hy_release_bit": hy_day["hy_release_bit"],
    }
    path = shadow_dir / "research_inputs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return entry


def seal_research_missing_day(
    shadow_dir: Path,
    date: str,
    reason: str,
    *,
    now: dt.datetime | None = None,
) -> dict:
    """计算失败当日封存明确的研究缺失记录（R6），绝不覆盖已封存记录。

    B01：已有有效预热件且 date <= warmup_end_date 时不写研究输入，只登记事故并返回 blocked_by_warmup。
    """
    if not state.is_valid_iso_date(date):
        raise ValueError(f"日期格式非法：{date!r}")
    blocked = warmup_blocked_end(shadow_dir, date)
    if blocked is not None:
        append_research_incident(
            shadow_dir, date, f"日期不晚于预热截止日 {blocked}，禁止写入研究缺失记录：{reason}", now=now
        )
        return {"date": date, "status": "blocked_by_warmup", "warmup_end_date": blocked}
    # B04：末尾缺换行时停止追加，只登记事故
    try:
        _guard_record_file(shadow_dir / "research_inputs.jsonl", shadow_dir, date, f"缺失封存（{reason}）", now)
    except RecordFileIntegrityError:
        return {"date": date, "status": "blocked_by_file_integrity"}
    existing = load_research_inputs(shadow_dir)
    if date in existing:
        append_research_incident(shadow_dir, date, f"已封存日期再次遇到研究异常：{reason}", now=now)
        return existing[date]
    if existing:
        latest_sealed = max(existing)
        if date < latest_sealed:
            raise ValueError(f"禁止向最新已封存日期 {latest_sealed} 之前插入缺失记录：{date}")

    ts = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    entry = {
        "date": date,
        "sealed_at": ts,
        "status": "missing",
        "missing_reason": reason,
        "spx_close": None,
        "ma200": None,
        "ma200_lag20": None,
        "r_trend": None,
        "hy_oas_aligned": None,
        "hy_delta20": None,
        "hy_q20": None,
        "hy_release_bit": None,
    }
    path = shadow_dir / "research_inputs.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
    append_research_incident(shadow_dir, date, reason, now=now)
    return entry


def replay_shadow_rows(
    wprime_b0_rows: list[dict],
    research_inputs_by_date: dict[str, dict],
    *,
    master_dates: list[str] | None = None,
    init_data: dict | None = None,
) -> list[dict]:
    """在「预热状态段 + W′/B0 主记录链 + 已封存 research_inputs」上按主交易日历无状态重放全部影子列（R6）。"""
    if not wprime_b0_rows:
        return []

    # 校验前瞻行无重复、日期严格递增
    fwd_by_date: dict[str, dict] = {}
    last_d: str | None = None
    for row in wprime_b0_rows:
        d = str(row["date"])
        if d in fwd_by_date:
            raise RuntimeError(f"wprime_b0_rows 存在重复日期：{d}")
        if last_d is not None and d <= last_d:
            raise RuntimeError(f"wprime_b0_rows 日期非严格递增：{last_d} -> {d}")
        fwd_by_date[d] = row
        last_d = d

    warmup_rows: list[dict] = []
    warmup_end: str | None = None
    if init_data is not None:
        # N04：重放同样执行预热件公共校验
        validate_research_init_payload(init_data)
        warmup_end = _warmup_end_date(init_data)
        raw_warm = init_data.get("state_warmup_rows") or []
        prev_w: str | None = None
        for wr in raw_warm:
            wd = str(wr["date"])
            if wd > warmup_end:
                raise RuntimeError(f"预热段日期 {wd} 超过预热截止日 {warmup_end}")
            if prev_w is not None and wd <= prev_w:
                raise RuntimeError(f"state_warmup_rows 日期非严格递增：{prev_w} -> {wd}")
            warmup_rows.append(wr)
            prev_w = wd
        if warmup_rows and prev_w != warmup_end:
            raise RuntimeError(f"预热段末日 {prev_w} 与预热截止日 {warmup_end} 之间存在缺口")
        # B01：以预热截止日严格划分两段——正式记录必须严格晚于 warmup_end，重叠一律报错
        overlap = sorted(d for d in fwd_by_date if d <= warmup_end)
        if overlap:
            raise RuntimeError(f"正式记录与预热截止日 {warmup_end} 日期重叠：{overlap[:5]}")

    first_fwd = min(fwd_by_date)
    last_fwd = max(fwd_by_date)
    if master_dates is not None:
        sorted_master = sorted(set(master_dates))
        if warmup_end is not None:
            if warmup_end not in sorted_master:
                raise RuntimeError(f"主交易日历缺少预热截止日 {warmup_end}，无法核验两段衔接无缺口")
            fwd_axis = [d for d in sorted_master if warmup_end < d <= last_fwd]
            if not fwd_axis:
                raise RuntimeError(f"预热截止日 {warmup_end} 之后主交易日历无正式交易日")
            idx_we = sorted_master.index(warmup_end)
            if idx_we + 1 >= len(sorted_master):
                raise RuntimeError(f"主交易日历在预热截止日 {warmup_end} 之后无交易日")
            expected_first_fwd = sorted_master[idx_we + 1]
            # 新语义（预热含锚点日）：init_date 即锚点日 F，必须等于预热截止日；正式首日为 F 后首个交易日
            init_date_declared = init_data.get("init_date") if init_data is not None else None
            if init_date_declared is not None and init_date_declared != warmup_end:
                raise RuntimeError(
                    f"预热 init_date ({init_date_declared}) 与预热截止日 {warmup_end} 不符（锚点日须含在预热内）"
                )
            # B01：拿实际第一条正式记录日 first_fwd 与预热截止日后首个交易日比较，启动边界缺口一律报错
            if first_fwd != expected_first_fwd:
                raise RuntimeError(
                    f"启动边界缺口：预热截止日 {warmup_end} 后正式首日应为 {expected_first_fwd}，实际首条正式记录为 {first_fwd}"
                )
        else:
            fwd_axis = [d for d in sorted_master if first_fwd <= d <= last_fwd]
        unknown_fwd = sorted(d for d in fwd_by_date if d not in set(fwd_axis))
        if unknown_fwd:
            raise RuntimeError(f"wprime_b0_rows 含不在主交易日历中的日期：{unknown_fwd}")
    else:
        fwd_axis = sorted(set(fwd_by_date) | {d for d in research_inputs_by_date if first_fwd <= d <= last_fwd})

    # 拼接完整重放序列：预热状态段 + 补齐缺行的前瞻主日历轴
    full_rows: list[dict] = []
    full_ri: list[dict] = []
    for wr in warmup_rows:
        full_rows.append(wr)
        full_ri.append({
            "spx_close": wr.get("spx_close"),
            "r_trend": wr.get("r_trend"),
            "hy_release_bit": wr.get("hy_release_bit"),
            "status": "ok",
        })
    warm_count = len(full_rows)

    for d in fwd_axis:
        row = fwd_by_date.get(d)
        if row is None:
            full_rows.append({
                "date": d,
                "w_prime": None,
                "b0_red": None,
                "b0_off_streak": 0,
                "g2": None,
            })
        else:
            full_rows.append(row)
        full_ri.append(research_inputs_by_date.get(d, {}))

    w_vals = [r.get("w_prime") for r in full_rows]
    b0_vals = [r.get("b0_red") for r in full_rows]
    r_vals = [ri.get("r_trend") for ri in full_ri]

    base10_vals = state.replay_base10(w_vals)
    b0_or_r_vals = state.replay_b0_or_r(b0_vals, r_vals)
    b0_then_r_vals, combo_reasons = state.replay_b0_then_r(b0_vals, r_vals)

    hy_input_records = [
        {
            "date": row["date"],
            "base10_red": b10,
            "w_prime": row.get("w_prime"),
            "hy_release_bit": ri.get("hy_release_bit"),
            "spx_close": ri.get("spx_close"),
        }
        for row, b10, ri in zip(full_rows, base10_vals, full_ri, strict=True)
    ]
    hy_results = hy_prompt.replay_hy_prompt_state(hy_input_records)

    out: list[dict] = []
    for idx in range(warm_count, len(full_rows)):
        row = full_rows[idx]
        ri = full_ri[idx]
        b10 = base10_vals[idx]
        r_val = r_vals[idx]
        bor = b0_or_r_vals[idx]
        btr = b0_then_r_vals[idx]
        reason = combo_reasons[idx]
        hy = hy_results[idx]
        wp = row.get("w_prime")
        b0 = row.get("b0_red")
        if ri.get("status") == "missing":
            record_status = "研究功能异常"
        elif wp is not None and b0 is not None:
            record_status = "正常"
        else:
            record_status = "缺失"
        out.append({
            "date": row["date"],
            "record_status": record_status,
            "spx_close": ri.get("spx_close"),
            "w_prime": wp,
            "b0_red": b0,
            "b0_off_streak": row.get("b0_off_streak"),
            "base10_red": b10,
            "g2": row.get("g2"),
            "r_trend": r_val,
            "b0_or_r": bor,
            "b0_then_r": btr,
            "combo_reason": reason,
            "hy_state": hy.hy_state,
            "hy_prompt_new": hy.hy_prompt_new,
            "hy_prompt_low": hy.hy_prompt_low,
            "hy_invalid_reason": hy.hy_invalid_reason,
        })
    return out


def shadow_log_dates(shadow_log_path: Path) -> set[str]:
    if not shadow_log_path.exists():
        return set()
    dates: set[str] = set()
    with shadow_log_path.open("r", encoding="utf-8", newline="") as fh:
        for row in csv.DictReader(fh):
            if row.get("date"):
                dates.add(row["date"])
    return dates


def append_shadow_log_once(
    shadow_log_path: Path,
    row: dict,
    source: str,
    now: dt.datetime | None = None,
) -> bool:
    """向 shadow_log.csv 追加一条记录；若该交易日已存在则跳过（每日最多一条）。

    B01：同目录已有有效预热件且该日不晚于预热截止日时不写影子行，只登记事故。
    """
    day = str(row["date"])
    blocked = warmup_blocked_end(shadow_log_path.parent, day)
    if blocked is not None:
        append_research_incident(
            shadow_log_path.parent,
            day,
            f"日期不晚于预热截止日 {blocked}，禁止写入影子行（{row.get('record_status') or '正常'}）",
            now=now,
        )
        return False
    # B04/B05：严格读取既有文件（末尾换行、表头字段与顺序、行列数）；不合规停止追加并登记事故
    try:
        existing_rows = read_shadow_log_strict(shadow_log_path)
    except RecordFileIntegrityError as exc:
        append_research_incident(
            shadow_log_path.parent, day, f"影子行追加前文件完整性不合规，停止追加：{exc}", now=now
        )
        return False
    if any(r["date"] == day for r in existing_rows):
        return False
    shadow_log_path.parent.mkdir(parents=True, exist_ok=True)
    exists = shadow_log_path.exists() and shadow_log_path.stat().st_size > 0
    ts = (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds")
    payload = {field: _fmt(row.get(field)) for field in SHADOW_LOG_FIELDS}
    payload["recorded_at"] = ts
    payload["source"] = source
    with shadow_log_path.open("a", encoding="utf-8", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=SHADOW_LOG_FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow(payload)
    return True


def make_failed_shadow_row(date: str) -> dict:
    return {
        "date": date,
        "record_status": "任务失败",
        "spx_close": None,
        "w_prime": None,
        "b0_red": None,
        "b0_off_streak": None,
        "base10_red": None,
        "g2": None,
        "r_trend": None,
        "b0_or_r": None,
        "b0_then_r": None,
        "combo_reason": None,
        "hy_state": None,
        "hy_prompt_new": None,
        "hy_prompt_low": None,
        "hy_invalid_reason": None,
    }


def make_research_error_shadow_row(date: str, b0_row: dict | None = None) -> dict:
    """研究预热缺失或研究计算异常时写入明确状态"研究功能异常"，绝不写成正常（R4）。"""
    return {
        "date": date,
        "record_status": "研究功能异常",
        "spx_close": None,
        "w_prime": None if b0_row is None else b0_row.get("w_prime"),
        "b0_red": None if b0_row is None else b0_row.get("b0_red"),
        "b0_off_streak": None if b0_row is None else b0_row.get("b0_off_streak"),
        "base10_red": None,
        "g2": None if b0_row is None else b0_row.get("g2"),
        "r_trend": None,
        "b0_or_r": None,
        "b0_then_r": None,
        "combo_reason": None,
        "hy_state": None,
        "hy_prompt_new": None,
        "hy_prompt_low": None,
        "hy_invalid_reason": None,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="P3 影子研究工具：一次性预热生成与核验")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_init = sub.add_parser("init-warmup", help="使用锚点日 F 冻结视图一次性生成覆盖到 F（含 F）的 research_init.json 并登记 SHA-256")
    p_init.add_argument("--fwd-data-dir", default="data/forward", help="记录器 data/forward 目录")
    p_init.add_argument("--shadow-dir", default="data/shadow", help="目标目录（影子目录或正式目录各自独立初始化）")
    p_init.add_argument("--init-date", required=True, help="锚点交易日 F（YYYY-MM-DD）：预热覆盖到 F（含 F），首次自动运行在 F 的下一交易日")
    p_init.add_argument("--config", required=True, help="early_local.json 路径（必填，用于恢复启动前组合/HY 状态）")
    p_init.add_argument("--verify-only", action="store_true", help="仅核验已有预热件的 SHA-256、init-date、日期范围与内容，不生成")
    args = parser.parse_args(argv)

    cfg_path = Path(args.config)
    if not cfg_path.is_file():
        raise state.ConfigError(f"配置文件不存在：{cfg_path}")
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        raise state.ConfigError(f"配置文件无法解析：{type(exc).__name__}") from exc
    if not isinstance(cfg, dict):
        raise state.ConfigError("配置文件必须是 JSON 对象")
    # N03：--verify-only 与生成路径均强制校验 project_b0_inputs 有效
    state.load_project_b0_inputs(cfg, Path(args.fwd_data_dir))

    if args.verify_only:
        data = load_research_init(Path(args.shadow_dir))
        if data.get("init_date") != args.init_date:
            raise RuntimeError(
                f"预热件 init_date ({data.get('init_date')!r}) 与命令行 --init-date ({args.init_date!r}) 不一致"
            )
        if data.get("warmup_end_date") != args.init_date:
            raise RuntimeError(
                f"预热件 warmup_end_date ({data.get('warmup_end_date')!r}) 未覆盖到锚点日 --init-date ({args.init_date!r})"
            )
        sha_val = (Path(args.shadow_dir) / "research_init.sha256").read_text(encoding="utf-8").strip().split()[0]
        print(json.dumps({
            "verified": True,
            "init_date": data["init_date"],
            "warmup_end_date": data["warmup_end_date"],
            "sha256": sha_val,
        }, ensure_ascii=False))
        return 0

    res = generate_research_init(
        Path(args.fwd_data_dir),
        Path(args.shadow_dir),
        args.init_date,
        config=cfg,
    )
    # 生成后立即回读核验（N03）
    loaded = load_research_init(Path(args.shadow_dir))
    if loaded.get("init_date") != args.init_date or loaded.get("warmup_end_date") != args.init_date:
        raise RuntimeError(
            f"生成的预热件 init_date/warmup_end_date ({loaded.get('init_date')!r}/{loaded.get('warmup_end_date')!r}) "
            f"与 --init-date ({args.init_date!r}) 不一致"
        )
    sha_file = (Path(args.shadow_dir) / "research_init.sha256").read_text(encoding="utf-8").strip().split()[0]
    if sha_file != res.get("sha256"):
        raise RuntimeError("生成后回读的 research_init.sha256 与生成结果不一致")
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
