"""P3 初版季度诊断（任务卡二.9）。

依据冻结条文（`reviews/指标普查/第一批预登记_v6.md` 引用的原方案 §3.2 定义）：
- 红灯段清单（W′、B0、base10、b0_or_r、b0_then_r 各一份）：
  开段日、解除日、段内 SPX 最大回撤、解除后 60 个交易日内是否跌破 [开段日, 解除日] 内最低收盘；
  未解除或未满 60 日标右截尾。
- 新亮后 60 日跌幅分层：
  跨 NA 重亮：0->NA->1 计新亮，1->NA->1 不计；
  恰好第 60 日为成熟；不足 60 日单列右截尾；
  分层：<5%、>=5% 且 <10%、>=10%（half-up 到 9 位比较）。
"""
from __future__ import annotations

from decimal import Decimal
import math

from .hy_prompt import round_half_up_9

DIAG_COLUMNS = ("w_prime", "b0_red", "base10_red", "b0_or_r", "b0_then_r")
FOLLOW_DAYS = 60
THRESH_5 = Decimal("0.050000000")
THRESH_10 = Decimal("0.100000000")


def _clean_flag(val) -> int | None:
    if val is None or val == "":
        return None
    if isinstance(val, float) and math.isnan(val):
        return None
    return int(val)


def _clean_close(val) -> float | None:
    if val is None or val == "":
        return None
    f = float(val)
    return None if math.isnan(f) else f


def _max_drawdown_in_segment(closes: list[float | None]) -> float | None:
    valid = [c for c in closes if c is not None]
    if not valid:
        return None
    peak = valid[0]
    mdd = 0.0
    for c in valid:
        if c > peak:
            peak = c
        dd = 1.0 - c / peak
        if dd > mdd:
            mdd = dd
    return mdd


def red_segments(rows: list[dict], signal_col: str) -> list[dict]:
    """生成单条红灯线的红灯段清单。

    跨 NA 规则：
    - 0 -> NA -> 1 视为新开段；
    - 1 -> NA -> 1 视为同一段延续（不重新开段）；
    - 段内出现 0 时，该 0 所在日为解除日（段结束）；解除后 60 日窗口为 [release_idx + 1, release_idx + 60]，
      检查是否跌破 [start_idx, release_idx] 内最低收盘。
    """
    n = len(rows)
    dates = [str(r["date"]) for r in rows]
    closes = [_clean_close(r.get("spx_close")) for r in rows]
    flags = [_clean_flag(r.get(signal_col)) for r in rows]

    segments: list[dict] = []
    in_seg = False
    start_idx = -1

    for i, flag in enumerate(flags):
        if flag is None:
            continue
        if not in_seg and flag == 1:
            in_seg = True
            start_idx = i
        elif in_seg and flag == 0:
            release_idx = i
            seg_closes = closes[start_idx : release_idx + 1]
            mdd = _max_drawdown_in_segment(seg_closes)
            valid_seg = [c for c in seg_closes if c is not None]
            min_seg_close = min(valid_seg) if valid_seg else None

            if release_idx + FOLLOW_DAYS >= n:
                broke_low = None
                right_censored = True
            else:
                after_closes = closes[release_idx + 1 : release_idx + 1 + FOLLOW_DAYS]
                if min_seg_close is None or any(c is None for c in after_closes):
                    broke_low = None
                    right_censored = False
                else:
                    broke_low = any(c < min_seg_close for c in after_closes)
                    right_censored = False

            segments.append({
                "signal": signal_col,
                "start_date": dates[start_idx],
                "release_date": dates[release_idx],
                "segment_mdd": mdd,
                "segment_min_close": min_seg_close,
                "broke_low_60d": broke_low,
                "right_censored": right_censored,
            })
            in_seg = False
            start_idx = -1

    if in_seg:
        seg_closes = closes[start_idx:]
        valid_seg = [c for c in seg_closes if c is not None]
        segments.append({
            "signal": signal_col,
            "start_date": dates[start_idx],
            "release_date": None,
            "segment_mdd": _max_drawdown_in_segment(seg_closes),
            "segment_min_close": min(valid_seg) if valid_seg else None,
            "broke_low_60d": None,
            "right_censored": True,
        })
    return segments


def new_light_drop_tiers(rows: list[dict], signal_col: str) -> dict:
    """新亮后 60 日跌幅分层（跨 NA：0->NA->1 计新亮，1->NA->1 不计）。"""
    n = len(rows)
    dates = [str(r["date"]) for r in rows]
    closes = [_clean_close(r.get("spx_close")) for r in rows]
    flags = [_clean_flag(r.get(signal_col)) for r in rows]

    prev_valid: int | None = None
    tiers = {"lt_5pct": 0, "pct_5_to_10": 0, "ge_10pct": 0}
    right_censored = 0
    missing_price = 0
    details: list[dict] = []

    for i, flag in enumerate(flags):
        if flag is None:
            continue
        is_new_light = (prev_valid == 0 and flag == 1)
        prev_valid = flag
        if not is_new_light:
            continue

        if i + FOLLOW_DAYS >= n:
            right_censored += 1
            details.append({"date": dates[i], "status": "right_censored", "max_drop_60d": None, "tier": None})
            continue

        base = closes[i]
        window = closes[i + 1 : i + 1 + FOLLOW_DAYS]
        if base is None or base <= 0 or any(c is None for c in window):
            missing_price += 1
            details.append({"date": dates[i], "status": "missing_price", "max_drop_60d": None, "tier": None})
            continue

        min_future = min(window)
        drop = max(0.0, 1.0 - min_future / base)
        drop_d = round_half_up_9(drop)
        if drop_d < THRESH_5:
            tier = "lt_5pct"
        elif drop_d < THRESH_10:
            tier = "pct_5_to_10"
        else:
            tier = "ge_10pct"
        tiers[tier] += 1
        details.append({"date": dates[i], "status": "mature", "max_drop_60d": drop, "tier": tier})

    return {
        "signal": signal_col,
        "mature_count": sum(tiers.values()),
        "tiers": tiers,
        "right_censored": right_censored,
        "missing_price": missing_price,
        "details": details,
    }


def quarterly_diagnosis(rows: list[dict], columns: tuple[str, ...] = DIAG_COLUMNS) -> dict:
    """对五条红灯线生成初版季度诊断摘要。"""
    return {
        col: {
            "segments": red_segments(rows, col),
            "new_light_60d": new_light_drop_tiers(rows, col),
        }
        for col in columns
    }
