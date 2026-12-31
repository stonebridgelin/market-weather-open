"""C-HYΔ20（阈值 0.20）公式与 R1 回场参考提示状态机。

严格依据两份冻结文件：
- 公式与对齐：`reviews/选择段筛选/第二批预登记_v6_③棒解除卡_20261206.md` §1.6、§2.2、§3.3
- 提示状态机：`reviews/选择段筛选/冻结3_修订R1_回场参考提示_20261207.md` §2
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Iterable

import numpy as np
import pandas as pd

HY_DELTA_LAG = 20
HY_QUANTILE_WINDOW = 252
HY_QUANTILE_Q = 0.20
OAS_LAG = 1
OAS_MAX_AGE = 3

STATE_OUTSIDE = "段外"
STATE_STANDBY = "待命"
STATE_READY = "已具备"
STATE_PROMPTING = "提示中"
STATE_LOCKED = "已失效锁定"
STOP_REASON_CLOSE_MISSING = "本段停发：收盘缺失"


def round_half_up_9(value: float | Decimal | None) -> Decimal | None:
    """按十进制 half-up 舍入到小数点后 9 位（冻结 3 §1.1）。"""
    if value is None:
        return None
    if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
        return None
    d = value if isinstance(value, Decimal) else Decimal(str(value))
    return d.quantize(Decimal("0.000000001"), rounding=ROUND_HALF_UP)


def align_oas_series(
    oas_obs: pd.Series,
    master_dates: pd.DatetimeIndex,
    lag: int = OAS_LAG,
    max_age: int = OAS_MAX_AGE,
) -> pd.Series:
    """冻结 3 §1.6 OAS 对齐：
    第 t 日使用的 OAS = 观测日 <= 主交易日历第 t-1 个交易日的最近一条观测；
    若该观测早于第 t-1 个交易日再往前 3 个交易日（ci - pos > max_age）-> 缺失（NaN）。
    """
    obs = oas_obs.dropna().sort_index()
    out = np.full(len(master_dates), np.nan, dtype=float)
    if obs.empty:
        return pd.Series(out, index=master_dates, dtype=float)
    obs_dates = obs.index
    obs_vals = obs.to_numpy(dtype=float)
    for i in range(len(master_dates)):
        ci = i - lag
        if ci < 0:
            continue
        cutoff_date = master_dates[ci]
        idx = int(obs_dates.searchsorted(cutoff_date, side="right")) - 1
        if idx < 0:
            continue
        od = obs_dates[idx]
        pos = int(master_dates.searchsorted(od, side="right")) - 1
        if ci - pos <= max_age:
            out[i] = obs_vals[idx]
    return pd.Series(out, index=master_dates, dtype=float)


def compute_hy_release_series(
    oas_aligned: pd.Series,
    delta_lag: int = HY_DELTA_LAG,
    window: int = HY_QUANTILE_WINDOW,
    q: float = HY_QUANTILE_Q,
) -> pd.DataFrame:
    """按冻结 3 §1.6 与 §2.2 计算逐日 Δ_t、q_t 与解除位（0 / 1 / None）。

    - Δ_t = H_t - H_{t-20}（按主交易日历往前第 20 个交易日，任一缺失则 Δ_t 缺失）
    - q_t = 截至当日（含）最近 252 个有效 Δ 的 0.20 分位数（numpy linear）
    - 解除位 = 1 <=> round_half_up_9(Δ_t) <= round_half_up_9(q_t)（含等号）
    """
    vals = oas_aligned.to_numpy(dtype=float)
    n = len(vals)
    valid_deltas: list[float] = []
    rows = []
    for i in range(n):
        h_curr = vals[i]
        h_prev = vals[i - delta_lag] if i >= delta_lag else np.nan
        if math.isnan(h_curr) or math.isnan(h_prev):
            rows.append(dict(oas_aligned=None if math.isnan(h_curr) else float(h_curr),
                             hy_delta20=None, hy_q20=None, hy_release_bit=None))
            continue
        delta = float(h_curr - h_prev)
        valid_deltas.append(delta)
        if len(valid_deltas) < window:
            rows.append(dict(oas_aligned=float(h_curr), hy_delta20=delta,
                             hy_q20=None, hy_release_bit=None))
            continue
        win = valid_deltas[-window:]
        q_val = float(np.quantile(win, q, method="linear"))
        bit = int(round_half_up_9(delta) <= round_half_up_9(q_val))
        rows.append(dict(oas_aligned=float(h_curr), hy_delta20=delta,
                         hy_q20=q_val, hy_release_bit=bit))
    return pd.DataFrame(rows, index=oas_aligned.index, dtype=object)


def compute_hy_day_from_history(
    oas_history_aligned: list[float | None],
    prior_valid_deltas: list[float],
    today_oas_aligned: float | None,
    delta_lag: int = HY_DELTA_LAG,
    window: int = HY_QUANTILE_WINDOW,
    q: float = HY_QUANTILE_Q,
) -> dict:
    """单日增量计算（使用已封存的历史对齐值与有效 Δ 列表，不改写过去）。"""
    if today_oas_aligned is None or (isinstance(today_oas_aligned, float) and math.isnan(today_oas_aligned)):
        return dict(hy_oas_aligned=None, hy_delta20=None, hy_q20=None, hy_release_bit=None)
    if len(oas_history_aligned) < delta_lag:
        return dict(hy_oas_aligned=float(today_oas_aligned), hy_delta20=None, hy_q20=None, hy_release_bit=None)
    prev_oas = oas_history_aligned[-delta_lag]
    if prev_oas is None or (isinstance(prev_oas, float) and math.isnan(prev_oas)):
        return dict(hy_oas_aligned=float(today_oas_aligned), hy_delta20=None, hy_q20=None, hy_release_bit=None)
    delta = float(today_oas_aligned) - float(prev_oas)
    all_valid = list(prior_valid_deltas) + [delta]
    if len(all_valid) < window:
        return dict(hy_oas_aligned=float(today_oas_aligned), hy_delta20=delta, hy_q20=None, hy_release_bit=None)
    q_val = float(np.quantile(all_valid[-window:], q, method="linear"))
    bit = int(round_half_up_9(delta) <= round_half_up_9(q_val))
    return dict(hy_oas_aligned=float(today_oas_aligned), hy_delta20=delta, hy_q20=q_val, hy_release_bit=bit)


@dataclass
class PromptDayResult:
    date: str
    hy_state: str
    hy_prompt_new: bool
    hy_prompt_date: str | None
    hy_prompt_low: float | None
    hy_invalid_reason: str | None


def replay_hy_prompt_state(
    records: Iterable[dict],
) -> list[PromptDayResult]:
    """冻结 3 修订 R1 §2 提示状态机（无状态历史重放）。

    每条 record 需含：
    - date: str
    - base10_red: int (0 或 1，比较线红灯段状态；只跟随 base10_red，不随 B0 重置)
    - w_prime: int | None (原始 W′：0 / 1 / None)
    - hy_release_bit: int | None (卡当日解除位：0 / 1 / None)
    - spx_close: float | None (当日 SPX 收盘)
    """
    in_segment = False
    state = STATE_OUTSIDE
    seg_close_missing = False
    seg_min_close: float | None = None
    prompt_date: str | None = None
    prompt_low: float | None = None
    seen_wprime_zero_since_p = False
    locked_reason: str | None = None

    results: list[PromptDayResult] = []
    for rec in records:
        day = str(rec["date"])
        comp_red = int(rec["base10_red"]) == 1
        w_prime = rec.get("w_prime")
        card_bit = rec.get("hy_release_bit")
        close_raw = rec.get("spx_close")
        close = None if close_raw is None or (isinstance(close_raw, float) and math.isnan(close_raw)) else float(close_raw)

        prompt_new = False
        day_reason: str | None = None

        # 第 1 行：比较线当日不在红灯段内 -> 段外（若昨日为提示中，随基准解除收起，不记失效锁定）
        if not comp_red:
            in_segment = False
            state = STATE_OUTSIDE
            seg_close_missing = False
            seg_min_close = None
            prompt_date = None
            prompt_low = None
            seen_wprime_zero_since_p = False
            locked_reason = None
            results.append(PromptDayResult(day, state, False, None, None, None))
            continue

        # 比较线当日开段：先置待命，重置段内变量，再于当日执行转移表
        if not in_segment:
            in_segment = True
            state = STATE_STANDBY
            seg_close_missing = False
            seg_min_close = None
            prompt_date = None
            prompt_low = None
            seen_wprime_zero_since_p = False
            locked_reason = None

        # 追踪 [s, 当日] 内的收盘缺失与最低收盘（用于计算 m_p）
        if close is None:
            seg_close_missing = True
        else:
            seg_min_close = close if seg_min_close is None else min(seg_min_close, close)

        if state == STATE_STANDBY:
            if card_bit == 0:
                state = STATE_READY
        elif state == STATE_READY:
            if card_bit == 1:
                if seg_close_missing or seg_min_close is None:
                    # 前瞻 §2.1：[s, p] 内任一交易日收盘缺失 -> 本段不发提示
                    day_reason = STOP_REASON_CLOSE_MISSING
                else:
                    state = STATE_PROMPTING
                    prompt_new = True
                    prompt_date = day
                    prompt_low = seg_min_close
                    seen_wprime_zero_since_p = (w_prime == 0)
        elif state == STATE_PROMPTING:
            # 分别取证：
            # ① 自 p（含）以来 W′ 出现过至少 1 个有效 0，且当日 W′ == 1
            # ② 当日 SPX 收盘有效且 < m_p
            reasons = []
            if seen_wprime_zero_since_p and w_prime == 1:
                reasons.append("W′ 重亮")
            if close is not None and prompt_low is not None and close < prompt_low:
                reasons.append("跌破前低")
            if reasons:
                state = STATE_LOCKED
                locked_reason = "+".join(reasons)
                day_reason = locked_reason
            else:
                if w_prime == 0:
                    seen_wprime_zero_since_p = True
        elif state == STATE_LOCKED:
            day_reason = locked_reason

        results.append(
            PromptDayResult(
                date=day,
                hy_state=state,
                hy_prompt_new=prompt_new,
                hy_prompt_date=prompt_date,
                hy_prompt_low=prompt_low,
                hy_invalid_reason=day_reason,
            )
        )
    return results
