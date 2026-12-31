"""T05 修复 5：wx.source_yahoo.unsplit 的成交量列类型（设计 docs/design/T05_修复5_unsplit成交量列类型_v2.md 第 5 节）。

合成数据，不联网。期望值在测试内独立重算，不调用被测函数推导期望。
"""
import numpy as np
import pandas as pd
import pytest

from wx import source_yahoo as Y

DATES = ["2026-10-19", "2026-10-20", "2026-10-21", "2026-10-22", "2026-10-23",
         "2026-10-26", "2026-10-27", "2026-10-28"]


def _bars():
    n = len(DATES)
    c = np.array([10.0, 11.0, 12.0, 13.0, 14.0, 15.0, 16.0, 17.0])
    return pd.DataFrame({"date": DATES, "open": c, "high": c + 0.5, "low": c - 0.5, "close": c,
                         "volume": np.array([1001 + 2 * i for i in range(n)], dtype="int64"),   # 全部为奇数
                         "vwap": np.nan, "transactions": np.nan})


def _splits(events):
    return pd.DataFrame(events, columns=["execution_date", "ratio"])


@pytest.mark.parametrize("ratio", [2.0, 0.9535], ids=["odd_volume_ratio_2", "ratio_0_9535"])
def test_single_split_no_error_and_restored(ratio):
    """奇数 int64 成交量 ÷ 2.0、÷ 0.9535 都不能无损写回 int64：不抛错；拆股前各行 = 原值 / 比例，拆股当日及之后不还原。"""
    bars = _bars()
    k = 4                                                      # 拆股执行日 = DATES[4]
    out = Y.unsplit(bars, _splits([(DATES[k], ratio)]))
    assert out["volume"].dtype == np.float64
    v0 = bars["volume"].to_numpy()
    want = np.concatenate([v0[:k] / ratio, v0[k:].astype("float64")])
    assert np.array_equal(out["volume"].to_numpy(), want)      # 不取整：与 float64 除法结果逐位相同
    assert not np.array_equal(want[:k], np.round(want[:k]))    # 确实产生非整数商（旧实现在此失败）
    for col in ("open", "high", "low", "close"):
        p0 = bars[col].to_numpy()
        assert np.array_equal(out[col].to_numpy(), np.concatenate([p0[:k] * ratio, p0[k:]]))
    # 拆股当日及之后逐值不变
    pd.testing.assert_frame_equal(out.iloc[k:].assign(volume=out["volume"].iloc[k:].astype("int64")),
                                  bars.iloc[k:])


def test_multiple_splits_restored_cumulatively():
    """两次拆股（DATES[3] 的 2:1、DATES[6] 的 3:1）：第一段 ÷ 6，第二段 ÷ 3，DATES[6] 及之后不变。"""
    bars = _bars()
    out = Y.unsplit(bars, _splits([(DATES[3], 2.0), (DATES[6], 3.0)]))
    v0 = bars["volume"].to_numpy().astype("float64")
    c0 = bars["close"].to_numpy()
    want_v = np.concatenate([v0[:3] / 2.0 / 3.0, v0[3:6] / 3.0, v0[6:]])
    want_c = np.concatenate([c0[:3] * 2.0 * 3.0, c0[3:6] * 3.0, c0[6:]])
    assert out["volume"].dtype == np.float64
    assert np.allclose(out["volume"].to_numpy(), want_v, rtol=0, atol=1e-9)
    assert np.allclose(out["close"].to_numpy(), want_c, rtol=0, atol=1e-12)
    assert np.array_equal(out["volume"].to_numpy()[6:], v0[6:])


def test_inputs_not_modified():
    bars, splits = _bars(), _splits([(DATES[4], 2.0)])
    before_b, before_s = bars.copy(deep=True), splits.copy(deep=True)
    out = Y.unsplit(bars, splits)
    pd.testing.assert_frame_equal(bars, before_b)
    pd.testing.assert_frame_equal(splits, before_s)
    assert bars["volume"].dtype == np.int64
    assert out is not bars


def test_no_split_keeps_int64():
    """窗口内无拆股：列类型保持 int64，整表与输入相同。"""
    bars = _bars()
    out = Y.unsplit(bars, _splits([]))
    assert out["volume"].dtype == np.int64
    pd.testing.assert_frame_equal(out, bars)
    assert out is not bars
