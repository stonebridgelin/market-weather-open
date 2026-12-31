import numpy as np
import pandas as pd
from fwd import config as CF


def test_B05_no_calendar_compression_counterexample():
    """ChatGPT 反例：[100, 95×250, 缺失, 89]。完整日历上最后一天的 252 日窗不含首日 100，
    已知窗内高点 95，回撤 6.32% < 10%，不能确认 11% 事件。"""
    from fwd import evaluate as EV
    engine, run_mod = CF.import_engine(CF.load_params())
    RP = run_mod.PARAMS
    idx = pd.bdate_range("2030-01-01", periods=253)
    C = pd.Series([100.0] + [95.0] * 250 + [np.nan, 89.0], index=idx)
    comp = engine.episodes(C.dropna(), RP)
    assert len(comp) == 1 and abs(comp.maxdd[0] - 0.11) < 1e-12       # 压缩日历会错误确认（原实现的做法）
    assert C.isna().any()
