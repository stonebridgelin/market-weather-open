"""T05 阶段 1：总回报、趋势量、温度、β、stale（设计 v1.4 第 3.1 节；第 7 节第 2、9、12 项）。

参照实现：wx.data.load_etf、wx.features.unit_frame / temperature（指向合成 STORE）；β 期望由 numpy 在测试中独立计算。
"""
import math

import numpy as np
import pandas as pd
import pytest

from stocks import data as D
from stocks import features as F
from stocks_synth import bdays, ols_slope, walk, write_group, wx_reference

COMPS = ["dma50", "dma200", "ret22", "dd252"]


@pytest.fixture
def store(tmp_path, monkeypatch):
    s = tmp_path / "store"
    dates = bdays("2022-01-03", "2026-10-30", holidays=["2023-07-04", "2024-12-25"])
    # 人为删掉若干交易日（窗口内部缺日），并含拆股与分红
    drop = set(dates[300:303]) | {dates[700]}
    dd = [d for d in dates if d not in drop]
    c = walk("AAA", len(dd))
    i_split = 500
    c[i_split:] = c[i_split:] / 2.0                          # 未复权：拆股日起价格减半
    write_group(s, "AAA", dd, c, splits=[(dd[i_split], 1, 2)],
                divs=[(dd[100], 0.21), (dd[350], 0.22), (dd[800], 0.11)])
    write_group(s, "SPY", dates, walk("SPY", len(dates)))
    WD, WF = wx_reference(monkeypatch, s)
    return s, WD, WF


# ================================================================ 3.1 总回报：沿用 load_etf，逐位一致
def test_3_1_load_tr_bit_identical_to_wx_load_etf(store):
    s, WD, _ = store
    for t in ("AAA", "SPY"):
        mine = D.load_tr(s, t)
        ref = WD.load_etf(t)
        pd.testing.assert_frame_equal(mine, ref, check_exact=True)


def test_3_1_load_tr_reads_only_given_store(tmp_path, store, monkeypatch):
    """显式路径参数：wx STORE 指向不存在目录时 load_tr 照常（不读 wx STORE / WX_CA）。"""
    s, _, _ = store
    import wx.config as WC
    monkeypatch.setattr(WC, "STORE", tmp_path / "no_such_wx_store")
    monkeypatch.setenv("WX_CA", str(tmp_path / "no_such_ca.csv"))
    assert len(D.load_tr(s, "AAA")) > 1000


def test_3_1_corporate_actions_header_only_accepted_nonempty_rejected():
    ca = D.read_corporate_actions(b"ticker,date,type,ratio,note\n")
    assert len(ca) == 0
    with pytest.raises(D.CorporateActionsError):
        D.read_corporate_actions(b"ticker,date,action,param\n")
    with pytest.raises(D.CorporateActionsError):              # 非空表的语义未经设计确认（问题清单），阶段 1 拒绝
        D.read_corporate_actions(b"ticker,date,type,ratio,note\nAAA,2026-01-02,split,2,x\n")


# ================================================================ 3.1 趋势量：定义同 wx/features.py
def test_3_1_trend_frame_bit_identical_to_wx_unit_frame(store):
    s, WD, WF = store
    mine = F.trend_frame(D.load_tr(s, "AAA"))
    ref = WF.unit_frame("AAA")
    for col in ["r", "px", "tr", "dma50", "dma200", "ret22", "dd252", "pct_ma50", "pct_ma200",
                "above_ma50", "above_ma200", "ret22_pct", "dd252_pct"]:
        pd.testing.assert_series_equal(mine[col], ref[col], check_exact=True, check_names=False)


# ================================================================ 7.2 / 7.12 温度
def _pct_independent(f, window=756, minp=252):
    """独立逐行计数，保留每个分量自己的窗口。"""
    def manual(values):
        result = []
        for i, today in enumerate(values):
            past = [x for x in values[max(0, i - window + 1):i] if math.isfinite(x)]
            if not math.isfinite(today) or len(past) < minp - 1:
                result.append(math.nan)
            else:
                lower = sum(x < today for x in past)
                equal = sum(x == today for x in past)
                result.append(lower / len(past) + 0.5 * (equal / len(past)))
        return result

    return pd.DataFrame({c: manual(f[c].tolist()) for c in COMPS}, index=f.index)


def test_7_2_temperature_bit_identical_when_four_available(store):
    s, WD, WF = store
    f = WF.unit_frame("AAA")
    t_ref, sc_ref = WF.temperature(f)
    t, sc = F.temperature(F.trend_frame(D.load_tr(s, "AAA")))
    pct = _pct_independent(f)
    avail = pct.notna().all(axis=1)
    full = np.isfinite(f[COMPS]).rolling(756).sum().eq(756).all(axis=1)
    assert avail.sum() > 300
    assert full.any()
    pd.testing.assert_series_equal(sc[full], sc_ref[full], check_exact=True, check_names=False)
    pd.testing.assert_series_equal(t[full], t_ref[full], check_exact=True, check_names=False)
    short = avail & ~full
    assert short.any()
    expected = pct.mean(axis=1, skipna=False)
    np.testing.assert_allclose(t[short], expected[short], rtol=0, atol=2e-16)
    np.testing.assert_array_equal(sc[short], np.clip(np.floor(expected[short] * 9) - 4, -4, 4))
    assert sc[~avail].isna().all() and t[~avail].isna().all()


def test_7_12_partial_quantiles_give_null_not_average(store):
    """四项分位不全可用 → null；wx 原式（skipna 平均）在这些日子有值（正对照），说明判定来自可用性而非天数。"""
    s, WD, WF = store
    f = WF.unit_frame("AAA")
    _, sc_ref = WF.temperature(f)
    _, sc = F.temperature(F.trend_frame(D.load_tr(s, "AAA")))
    avail = _pct_independent(f).notna()
    partial = avail.any(axis=1) & ~avail.all(axis=1)
    assert partial.sum() > 50
    old_avail = f[COMPS].rolling(756, min_periods=252).count().ge(252) & f[COMPS].notna()
    old_partial = old_avail.any(axis=1) & ~old_avail.all(axis=1)
    assert old_partial.any() and sc_ref[old_partial].notna().all()
    assert sc[partial].isna().all()


def test_7_9_first_computable_day_before_on_after(store):
    s, WD, WF = store
    f = WF.unit_frame("AAA")
    pct = _pct_independent(f)
    avail = pct.notna().all(axis=1).to_numpy()
    k = int(np.argmax(avail))
    assert avail[k] and not avail[:k].any()
    trend = F.trend_frame(D.load_tr(s, "AAA"))
    t, sc = F.temperature(trend)
    v = sc.to_numpy()
    assert np.isnan(v[k - 1]) and not np.isnan(v[k]) and not np.isnan(v[k + 1:]).any()
    assert F.temp_window_counts(trend).iloc[k - 1:k + 2].tolist() == [251, 252, 253]
    assert math.isnan(t.iloc[k - 1])
    expected = pct.iloc[k:k + 2].mean(axis=1, skipna=False)
    np.testing.assert_allclose(t.iloc[k:k + 2], expected, rtol=0, atol=2e-16)
    np.testing.assert_array_equal(sc.iloc[k:k + 2], np.clip(np.floor(expected * 9) - 4, -4, 4))


def test_7_9_window_internal_missing_component():
    """窗口内部缺失：当日空，随后按各分量有限值分别计算。"""
    rng = np.random.default_rng(7)
    idx = pd.bdate_range("2020-01-01", periods=900)
    f = pd.DataFrame({c: rng.normal(size=900) for c in COMPS}, index=idx)
    p = 600
    f.iloc[p, 0] = np.nan
    import wx.features as WF
    t_ref, sc_ref = WF.temperature(f)
    t, sc = F.temperature(f)
    assert math.isnan(sc.iloc[p]) and not math.isnan(sc_ref.iloc[p])        # wx 原式在缺失日给出数值（正对照）
    assert math.isnan(t.iloc[p])
    expected = _pct_independent(f).mean(axis=1, skipna=False)
    assert F.temp_window_counts(f).iloc[p + 1] == p + 1
    assert t.iloc[p + 1] == pytest.approx(expected.iloc[p + 1], abs=2e-16)
    assert sc.iloc[p + 1] == math.floor(expected.iloc[p + 1] * 9) - 4
    np.testing.assert_allclose(t.iloc[p + 1:], expected.iloc[p + 1:], rtol=0, atol=2e-16)
    np.testing.assert_array_equal(sc.iloc[p + 1:], np.clip(np.floor(expected.iloc[p + 1:] * 9) - 4, -4, 4))
    assert t.iloc[:251].isna().all() and sc.iloc[:251].isna().all()
    for got, ref in ((t, t_ref), (sc, sc_ref)):
        pd.testing.assert_series_equal(got.iloc[251:p], ref.iloc[251:p], check_exact=True, check_names=False)


def test_temperature_finite_window_hand_count():
    # 最近 756 个位置里，各分量有 251 个有限历史值，且缺失位置彼此错开。
    f = pd.DataFrame(np.nan, index=range(757), columns=COMPS)
    for i, c in enumerate(COMPS):
        f.loc[0, c] = -100
        f.loc[1 + i:251 + i, c] = [0] * 125 + [1] + [2] * 125
        f.loc[756, c] = 1
    f.loc[400, COMPS[0]] = np.inf
    f.loc[401, COMPS[1]] = -np.inf
    t, sc = F.temperature(f)
    assert F.temp_window_counts(f).iloc[-1] == 252
    assert t.iloc[-1] == 0.5 and sc.iloc[-1] == 0

    below = f.copy()
    below.loc[1, COMPS[0]] = np.nan
    t, sc = F.temperature(below)
    assert F.temp_window_counts(below).iloc[-1] == 251
    assert math.isnan(t.iloc[-1]) and math.isnan(sc.iloc[-1])

    # 当日分量无效，历史计数达到门槛也不能回退到前值。
    for bad in (np.nan, np.inf, -np.inf):
        missing = f.copy()
        missing.loc[756, COMPS[0]] = bad
        missing.loc[750, COMPS[0]] = 1
        t, sc = F.temperature(missing)
        assert F.temp_window_counts(missing).iloc[-1] == 252
        assert math.isnan(t.iloc[-1]) and math.isnan(sc.iloc[-1])


def test_temperature_today_component_missing_other_windows_full():
    """PM 裁定 C1：四项 756 窗口历史全有效，某一分量当日缺失或非有限 → 温度空、temp_window_n = 755（≤ 755）。"""
    rng = np.random.default_rng(11)
    f = pd.DataFrame(rng.normal(size=(800, 4)), columns=list(COMPS))
    t, sc = F.temperature(f)
    assert F.temp_window_counts(f).iloc[-1] == 756 and not math.isnan(t.iloc[-1]) and not math.isnan(sc.iloc[-1])
    for j in range(len(COMPS)):
        for bad in (np.nan, np.inf, -np.inf):
            g = f.copy()
            g.iloc[-1, j] = bad
            t, sc = F.temperature(g)
            assert F.temp_window_counts(g).iloc[-1] == 755
            assert math.isnan(t.iloc[-1]) and math.isnan(sc.iloc[-1])


def test_7_9_temp_change_5d():
    idx = pd.bdate_range("2026-01-01", periods=10)
    s = pd.Series([0, 1, 2, 3, -1, 2, 3, 4, 1, 3], index=idx, dtype=float)
    assert F.temp_change_5d(s) == 3 - (-1) and isinstance(F.temp_change_5d(s), int)   # 末行 − 第 5 个更早交易日
    s2 = s.copy(); s2.iloc[-6] = np.nan
    assert F.temp_change_5d(s2) is None                                          # 滞后温度缺失 → null
    s3 = s.copy(); s3.iloc[-1] = np.nan
    assert F.temp_change_5d(s3) is None
    assert F.temp_change_5d(s.iloc[:5]) is None                                  # 不足 6 行
    assert F.temp_change_5d(s.iloc[-6:]) == 3 - (-1)


# ================================================================ 7.2 / 7.12 β
def _cal(n=320):
    return pd.bdate_range("2025-01-01", periods=n)


def test_7_2_beta_known_slope_1e9():
    cal = _cal()
    rng = np.random.default_rng(3)
    rb = rng.normal(0, 0.01, len(cal))
    bench = pd.Series(np.expm1(rb), index=cal)
    stock = pd.Series(np.expm1(0.0003 + 1.7 * rb), index=cal)
    b = F.beta(stock, bench, cal, cal[-1])
    assert abs(b - 1.7) < 1e-9


def _ret_from_closes(close: pd.Series) -> pd.Series:
    """与 load_tr 同式：按该序列自身相邻两行计算（缺行后的一行即为跨日收益）。"""
    return close / close.shift(1) - 1


def _q3_expected(stock_close, bench_close, cal, last):
    """手算（独立于被测实现）：只在相邻两个 SPY 交易日双方都有收盘时定义单日对数收益，取窗口内双方都定义的日子做 OLS。"""
    cal = list(pd.DatetimeIndex(cal))
    w = [d for d in cal if d <= pd.Timestamp(last)][-252:]
    def r(close):
        out = {}
        have = set(close.dropna().index)
        for d in w:
            i = cal.index(d)
            if i > 0 and d in have and cal[i - 1] in have:
                out[d] = math.log(close[d] / close[cal[i - 1]])
        return out
    rs, rb = r(stock_close), r(bench_close)
    days = [d for d in w if d in rs and d in rb]
    return ols_slope([rb[d] for d in days], [rs[d] for d in days]), days


def _q3_series(seed=21, beta=0.9):
    cal = _cal()
    rng = np.random.default_rng(seed)
    rb = rng.normal(0, 0.01, len(cal))
    rs = beta * rb + rng.normal(0, 0.006, len(cal))
    bench = pd.Series(100 * np.exp(np.cumsum(rb)), index=cal)
    stock = pd.Series(50 * np.exp(np.cumsum(rs)), index=cal)
    return cal, stock, bench


def test_q3_beta_stock_missing_day_drops_day_and_next():
    """修复 1 测试 1：基准完整、该股缺第 k 日 → 第 k、k+1 日两对都不参与；与显式剔除后的手算斜率 1e−9 一致。"""
    cal, stock, bench = _q3_series()
    w = cal[-252:]
    k = w[100]
    sc = stock.drop([k])
    want, days = _q3_expected(sc, bench, cal, cal[-1])
    assert k not in days and w[101] not in days and len(days) == 250
    got = F.beta(_ret_from_closes(sc), _ret_from_closes(bench), cal, cal[-1])
    assert abs(got - want) < 1e-9


def test_q3_beta_bench_missing_day_drops_day_and_next():
    """修复 1 测试 2：基准缺第 k 日（如 ETF 停牌）→ 第 k、k+1 日两对都不参与。"""
    cal, stock, bench = _q3_series(seed=22, beta=1.4)
    w = cal[-252:]
    k = w[180]
    bc = bench.drop([k])
    want, days = _q3_expected(stock, bc, cal, cal[-1])
    assert k not in days and w[181] not in days and len(days) == 250
    got = F.beta(_ret_from_closes(stock), _ret_from_closes(bc), cal, cal[-1])
    assert abs(got - want) < 1e-9


def test_7_12_beta_uses_pairs_where_both_present():
    """修复 1 测试 3（改写原用例）：多处缺日、缺收盘，按 Q3 规则——缺日及其后一日都不参与；不再按自身相邻两行跨日计算。"""
    cal, stock, bench = _q3_series(seed=5, beta=0.8)
    w = cal[-252:]
    sc = stock.drop(w[3::25])                 # 该股缺日（行不存在）
    bc = bench.drop(w[16::31])                # 基准缺日
    sc[w[-100]] = np.nan                      # 该股某日收盘缺失
    want, days = _q3_expected(sc, bc, cal, cal[-1])
    assert 200 <= len(days) < 252
    got = F.beta(_ret_from_closes(sc), _ret_from_closes(bc), cal, cal[-1])
    assert abs(got - want) < 1e-9


def _check_listing_inside_window():
    """修复 3（W1-1）：该股上市在窗口内。首行 ret_tr 为 NaN 但有收盘 → 首行不参与，第二日参与。"""
    cal, stock, bench = _q3_series(seed=31, beta=1.2)
    w = cal[-252:]
    listed = cal[-240:]                       # 首行 = listed[0]，在窗口内
    sc = stock[listed]
    want, days = _q3_expected(sc, bench, cal, cal[-1])
    assert listed[0] not in days and listed[1] in days and len(days) == len(listed) - 1
    y = F._one_day_log_ret(_ret_from_closes(sc), pd.DatetimeIndex(cal), w)
    assert pd.isna(y[listed[0]]) and pd.notna(y[listed[1]])
    got = F.beta(_ret_from_closes(sc), _ret_from_closes(bench), cal, cal[-1])
    assert abs(got - want) < 1e-9


def test_w1_beta_day_after_listing_participates():
    _check_listing_inside_window()


def test_w1_dropna_variant_fails_pin(monkeypatch):
    """负对照：入口照字面改成 ret_tr.dropna() 的变体必须让上一个用例失败。"""
    orig = F._one_day_log_ret
    monkeypatch.setattr(F, "_one_day_log_ret", lambda r, cal, w: orig(r.dropna(), cal, w))
    with pytest.raises(AssertionError):
        _check_listing_inside_window()


def test_7_12_beta_window_is_last_252_calendar_days_up_to_last():
    cal = _cal(400)
    rng = np.random.default_rng(9)
    rb = rng.normal(0, 0.01, len(cal))
    bench = pd.Series(np.expm1(rb), index=cal)
    stock = pd.Series(np.expm1(1.2 * rb + rng.normal(0, 0.003, len(cal))), index=cal)
    last = cal[-30]
    w = cal[cal <= last][-252:]
    want = ols_slope(np.log1p(bench[w]), np.log1p(stock[w]))
    s2 = stock.copy(); s2[cal[:50]] = s2[cal[:50]] * 5     # 窗口外的旧数据变化不影响
    assert abs(F.beta(s2[s2.index <= last], bench, cal, last) - want) < 1e-12


def test_7_12_beta_min_pairs_and_denominator():
    cal = _cal()
    rng = np.random.default_rng(11)
    rb = rng.normal(0, 0.01, len(cal))
    bench = pd.Series(np.expm1(rb), index=cal)
    stock = pd.Series(np.expm1(rb), index=cal)
    w = cal[-252:]
    # 连续缺 w[:n] → w[n] 的前一日缺、也不参与，有效对为 w[n+1:]（Q3）
    assert F.beta(stock.drop(w[:52]), bench, cal, cal[-1]) is None          # m = 199 < 200
    b200 = F.beta(stock.drop(w[:51]), bench, cal, cal[-1])                  # m = 200
    assert b200 is not None and abs(b200 - 1.0) < 1e-9
    flat = pd.Series(0.0, index=cal)
    assert F.beta(stock, flat, cal, cal[-1]) is None                         # 分母 ≤ 1e−18
    assert F.beta(stock, bench, cal, cal[100]) is None                       # 历史不足 200 对


# ================================================================ 3.1 / 7.12 stale：以 SPY 交易日为基准
SPY_DATES = ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30",
             "2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]


@pytest.mark.parametrize("last,d_ref,lag,stale", [
    ("2026-10-30", "2026-10-30", 0, False),       # 周五收盘后、周末重跑
    ("2026-11-02", "2026-11-09", 5, True),        # 滞后 5 个 SPY 交易日
    ("2026-11-03", "2026-11-09", 4, False),       # 滞后 4
    ("2026-10-29", "2026-11-04", 4, False),       # 跨周末只数 SPY 交易日
    ("2026-10-28", "2026-11-04", 5, True),
    ("2026-11-09", "2026-11-09", 0, False),       # 同日重跑
], ids=["weekend", "lag5", "lag4", "over_weekend4", "over_weekend5", "same_day"])
def test_7_12_stale_by_spy_trading_days(last, d_ref, lag, stale):
    dates = [d for d in SPY_DATES if d <= d_ref]
    assert F.lag_days(last, dates, d_ref) == lag
    assert F.is_stale(last, dates, d_ref) is stale


def test_7_12_stale_holiday_not_counted_and_no_data_is_stale():
    hol = [d for d in SPY_DATES if d != "2026-11-03"]                     # 11-03 休市：SPY 无此日
    assert F.lag_days("2026-10-30", hol, "2026-11-06") == 4
    assert F.is_stale("2026-10-30", hol, "2026-11-06") is False
    assert F.is_stale(None, SPY_DATES, "2026-11-09") is True             # 无本地行情 → stale


# ================================================================ 3.1 最新行：取最后一行，NaN → null，不回退
def test_3_1_value_at_last_nan_is_null_no_fallback():
    s = pd.Series([1.5, 2.5, np.nan], index=pd.bdate_range("2026-01-01", periods=3))
    assert F.value_at(s) is None
    assert F.value_at(s, -2) == 2.5 and isinstance(F.value_at(s, -2), float)
    assert F.value_at(pd.Series([np.inf])) is None
