"""仅用合成行情验证公开版从原始序列到 W′ 的计算。"""
import pandas as pd

from fwd import config
from fwd.compute import compute_frame
from wprime.calc import Ctx, combine_prime, g2_components


def test_public_engine():
    params = config.load_params()
    engine, run = config.import_engine(params)
    ctx = Ctx(params, engine, run.PARAMS, None, None)
    days = pd.bdate_range("2000-01-03", periods=300)
    spx = pd.Series(100.0, index=days)
    vix = pd.Series(12.0, index=days)
    credit = pd.Series(2.0, index=days)
    # 倒数第二日仅波动率和信用灯亮，末日再触发趋势和已实现波动率。
    vix.iloc[-2:] = 30.0
    credit.iloc[-3:-1] = 2.8
    spx.iloc[-1] = 85.0
    frame = compute_frame(engine, run.PARAMS, days, spx, vix, credit)
    g2 = g2_components(frame.oas_avail)
    assert frame.oas_avail.iloc[-1] == credit.iloc[-2]
    for date, expected, warning in zip(days[-3:], [(0, 0, 0, 0), (0, 1, 0, 1), (1, 1, 1, 1)], [0, 1, 1]):
        lights = (*frame.loc[date, ["L1", "L2", "L3"]], g2.at[date, "G2"])
        assert lights == expected
        assert combine_prime(ctx, *lights, None) == {
            "A_prime": 4, "n_prime": sum(expected), "W_prime": warning,
        }
