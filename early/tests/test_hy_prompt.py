"""C-HYΔ20 冻结公式与冻结 3 修订 R1 附录 E 纸面验收测试。"""
from __future__ import annotations

from decimal import Decimal
import numpy as np
import pandas as pd

from early import hy_prompt as hp


def test_oas_alignment_t_minus_1_and_max_age_3():
    master = pd.bdate_range("2020-01-01", periods=10)
    # 观测落在第 0 天（10.0）与第 6 天（20.0）
    oas = pd.Series({master[0]: 10.0, master[6]: 20.0})
    aligned = hp.align_oas_series(oas, master, lag=1, max_age=3)
    # i=0: ci=-1 -> NaN
    # i=1: ci=0, pos=0, ci-pos=0 <= 3 -> 10.0
    # i=2..4: ci=1..3, pos=0, ci-pos=1..3 <= 3 -> 10.0
    # i=5: ci=4, pos=0, ci-pos=4 > 3 -> NaN（过期）
    # i=6: ci=5, pos=0, ci-pos=5 > 3 -> NaN（第 6 天观测不能在第 6 天用，须 t-1）
    # i=7: ci=6, pos=6, ci-pos=0 <= 3 -> 20.0
    assert np.isnan(aligned.iloc[0])
    assert list(aligned.iloc[1:5]) == [10.0, 10.0, 10.0, 10.0]
    assert np.isnan(aligned.iloc[5])
    assert np.isnan(aligned.iloc[6])
    assert aligned.iloc[7] == 20.0


def test_hy_delta20_all_equal_and_exact_9dp_threshold():
    # 冻结 3 §2.4：窗口内 252 个 Δ 全部相等 -> 解除位 = 1
    dates = pd.bdate_range("2018-01-01", periods=280)
    oas = pd.Series([5.0] * len(dates), index=dates)
    df = hp.compute_hy_release_series(oas)
    assert df["hy_release_bit"].iloc[20 + 251] == 1
    assert df["hy_release_bit"].iloc[-1] == 1

    # 9 位 half-up 边界：恰等于门槛 -> 解除位 = 1
    assert hp.round_half_up_9(Decimal("0.1234567895")) == Decimal("0.123456790")
    assert hp.round_half_up_9(Decimal("0.1234567894")) == Decimal("0.123456789")


def test_r1_appendix_e1_wprime_relight_and_missing():
    # 冻结 3 修订 R1 附录 E1
    records = [
        {"date": "2020-01-01", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 100.0},
        {"date": "2020-01-02", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": 96.0},
        {"date": "2020-01-03", "base10_red": 1, "w_prime": 1, "hy_release_bit": None, "spx_close": 95.0},
        {"date": "2020-01-04", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 98.0},
        {"date": "2020-01-05", "base10_red": 1, "w_prime": 0, "hy_release_bit": 1, "spx_close": 99.0},
        {"date": "2020-01-06", "base10_red": 1, "w_prime": None, "hy_release_bit": 0, "spx_close": 97.0},
        {"date": "2020-01-07", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 96.0},
        {"date": "2020-01-08", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": 94.0},
        {"date": "2020-01-09", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 97.0},
    ]
    res = hp.replay_hy_prompt_state(records)
    assert [r.hy_state for r in res] == [
        hp.STATE_STANDBY,
        hp.STATE_READY,
        hp.STATE_READY,
        hp.STATE_PROMPTING,
        hp.STATE_PROMPTING,
        hp.STATE_PROMPTING,
        hp.STATE_LOCKED,
        hp.STATE_LOCKED,
        hp.STATE_LOCKED,
    ]
    assert res[3].hy_prompt_new is True
    assert res[3].hy_prompt_low == 95.0
    assert res[6].hy_invalid_reason == "W′ 重亮"


def test_r1_appendix_e2_break_low_and_equal_not_break():
    records = [
        {"date": "2020-01-01", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": 100.0},
        {"date": "2020-01-02", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 97.0},
        {"date": "2020-01-03", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 97.0},
        {"date": "2020-01-04", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 96.5},
    ]
    res = hp.replay_hy_prompt_state(records)
    assert [r.hy_state for r in res] == [
        hp.STATE_READY,
        hp.STATE_PROMPTING,
        hp.STATE_PROMPTING,
        hp.STATE_LOCKED,
    ]
    assert res[1].hy_prompt_low == 97.0
    assert res[3].hy_invalid_reason == "跌破前低"


def test_r1_appendix_e3_e5_e6_and_forward_close_missing():
    # E3: 解除日不提示，新段重置，随基准解除收起不记锁定
    e3 = [
        {"date": "2020-01-01", "base10_red": 1, "w_prime": 0, "hy_release_bit": 0, "spx_close": 105.0},
        {"date": "2020-01-02", "base10_red": 0, "w_prime": 0, "hy_release_bit": 1, "spx_close": 106.0},
        {"date": "2020-01-03", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 103.0},
        {"date": "2020-01-04", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": 101.0},
        {"date": "2020-01-05", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 102.0},
        {"date": "2020-01-06", "base10_red": 0, "w_prime": 0, "hy_release_bit": 1, "spx_close": 104.0},
    ]
    r3 = hp.replay_hy_prompt_state(e3)
    assert r3[1].hy_state == hp.STATE_OUTSIDE
    assert r3[2].hy_state == hp.STATE_STANDBY
    assert r3[4].hy_state == hp.STATE_PROMPTING and r3[4].hy_prompt_low == 101.0
    assert r3[5].hy_state == hp.STATE_OUTSIDE and r3[5].hy_invalid_reason is None

    # E5 + E6: p 当日 W′=0，次日 W′=1 且收盘跌破前低 -> 同日双失效记全部原因
    e6 = [
        {"date": "2020-01-01", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": 100.0},
        {"date": "2020-01-02", "base10_red": 1, "w_prime": 0, "hy_release_bit": 1, "spx_close": 101.0},
        {"date": "2020-01-03", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 99.0},
    ]
    r6 = hp.replay_hy_prompt_state(e6)
    assert r6[1].hy_state == hp.STATE_PROMPTING
    assert r6[2].hy_state == hp.STATE_LOCKED
    assert r6[2].hy_invalid_reason == "W′ 重亮+跌破前低"

    # 前瞻 [s, p] 内收盘缺失 -> 本段停发
    missing_close = [
        {"date": "2020-01-01", "base10_red": 1, "w_prime": 1, "hy_release_bit": 0, "spx_close": None},
        {"date": "2020-01-02", "base10_red": 1, "w_prime": 1, "hy_release_bit": 1, "spx_close": 101.0},
    ]
    rm = hp.replay_hy_prompt_state(missing_close)
    assert rm[1].hy_state == hp.STATE_READY
    assert rm[1].hy_prompt_new is False
    assert rm[1].hy_invalid_reason == hp.STOP_REASON_CLOSE_MISSING


def test_oas_alignment_cross_year_and_stale_expiry():
    """R5/第二节：OAS 对齐跨年（年末 -> 次年初）与超过 3 交易日过期。"""
    master = pd.DatetimeIndex([
        "2025-12-29",
        "2025-12-30",
        "2025-12-31",
        "2026-01-02",
        "2026-01-05",
        "2026-01-06",
        "2026-01-07",
    ])
    oas = pd.Series({pd.Timestamp("2025-12-30"): 3.80})
    aligned = hp.align_oas_series(oas, master)
    assert pd.isna(aligned.loc["2025-12-30"])
    assert aligned.loc["2025-12-31"] == 3.80
    assert aligned.loc["2026-01-02"] == 3.80
    assert aligned.loc["2026-01-05"] == 3.80
    assert aligned.loc["2026-01-06"] == 3.80
    assert pd.isna(aligned.loc["2026-01-07"])

