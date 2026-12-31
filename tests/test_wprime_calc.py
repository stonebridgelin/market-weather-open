"""W′ 计算：G2 边界与舍入、三值 AND、窗口与缺失、W′ 组合、L4 自检、时点视图（设计 §3、§9；预登记 §2）。"""
import numpy as np
import pandas as pd
import pytest

from fwd.timeutil import at_et
from wprime.calc import and3, combine_prime, compute_from_payload, g2_components
from wprime_synth import World


def H_of(vals):
    idx = pd.bdate_range("2020-01-01", periods=len(vals))
    return pd.Series([np.nan if v is None else v for v in vals], index=idx, dtype=float)


def test_and3_truth_table():
    assert and3([0, None, 1]) == 0
    assert and3([1, None, 1]) is None
    assert and3([1, 1, 1]) == 1
    assert and3([None, None, 0]) == 0
    assert and3([None, None, None]) is None


def _series(reb_target=None, mom_target=None, pull=0.0):
    """构造 70 个值：前 60 个最低值为 m=2.0，末值使 reb60 / mom20 / pull10 到指定值。"""
    v = [2.0] * 70
    end = 2.0 * (1 + reb_target)
    v[-1] = end
    if mom_target is not None:
        v[-21] = end / (1 + mom_target)
    if pull:
        v[-2] = end + pull
    return v


def test_g2_boundaries_inclusive():
    g = g2_components(H_of(_series(0.15, 0.075, 0.15))).iloc[-1]
    assert (g.reb60, g.mom20, g.pull10) == (0.15, 0.075, 0.15)
    assert g.G2 == 1


def test_g2_rounding_to_9_digits():
    # 0.1499999999996 舍入后为 0.15 → 判亮；0.149999998 舍入后仍小于 0.15 → 不亮
    v = [2.0] * 70
    v[-1] = 2.0 * 1.1499999999996
    v[-21] = v[-1] / 1.1
    g = g2_components(H_of(v)).iloc[-1]
    assert g.reb60 == 0.15 and g.G2 == 1
    v[-1] = 2.0 * 1.149999998
    v[-21] = v[-1] / 1.1
    g = g2_components(H_of(v)).iloc[-1]
    assert g.reb60 == 0.149999998 and g.G2 == 0


def test_g2_pull_just_above_threshold_is_zero():
    v = _series(0.30, 0.20, 0.150000001)
    g = g2_components(H_of(v)).iloc[-1]
    assert g.pull10 == 0.150000001 and g.G2 == 0


def test_g2_missing_and_three_valued():
    v = _series(0.30, 0.20)
    v[-45] = None                                  # 60 日窗口内缺一个值 → reb60 缺失
    g = g2_components(H_of(v)).iloc[-1]
    assert g.reb60 is None and g.mom20 is not None and g.pull10 == 0.0
    assert g.G2 is None                            # [缺失, 1, 1] → 缺失
    v2 = _series(0.30, 0.01)                       # mom20 不达标
    v2[-45] = None
    g = g2_components(H_of(v2)).iloc[-1]
    assert g.reb60 is None and g.G2 == 0           # [缺失, 0, 1] → 0
    short = g2_components(H_of([2.0] * 59)).iloc[-1]
    assert short.reb60 is None                     # 不足 60 个值
    neg = [0.0] * 70; neg[-1] = 1.0
    assert g2_components(H_of(neg)).iloc[-1].reb60 is None   # m ≤ 0
    zero_lag = [1.0] * 70; zero_lag[-21] = 0.0
    assert g2_components(H_of(zero_lag)).iloc[-1].mom20 is None  # 分母 ≤ 0


@pytest.fixture(scope="module")
def world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("wcalc"))


@pytest.mark.parametrize("ls,exp", [
    ((1, 1, 0, 0, 0), dict(A_prime=5, n_prime=2, W_prime=1)),
    ((1, 0, 0, 0, 0), dict(A_prime=5, n_prime=1, W_prime=0)),
    ((1, 1, 0, 0, None), dict(A_prime=4, n_prime=2, W_prime=1)),
    ((0, 0, 1, None, None), dict(A_prime=3, n_prime=None, W_prime=None)),
    ((None, 1, 1, 1, None), dict(A_prime=3, n_prime=None, W_prime=None)),
    ((0, 0, 0, 1, None), dict(A_prime=4, n_prime=1, W_prime=0)),
])
def test_w_prime_combine(world, ls, exp):
    assert combine_prime(world.ctx(), *ls) == exp


def test_l4_selfcheck_equal_and_fail(world):
    p = world.payload("2026-11-16")
    c = compute_from_payload(world.ctx(), p)
    assert c["status"] == "computed" and c["L4_recomputed"] == p["L4"] and c["W_prime"] is not None
    bad = world.payload("2026-11-16", L4_override=1 - p["L4"])
    c2 = compute_from_payload(world.ctx(), bad)
    assert c2["status"] == "selfcheck_fail" and c2["W_prime"] is None and c2["L4_payload"] != c2["L4_recomputed"]


def test_view_has_no_hindsight(world):
    """upto = snapshot_frozen_at：截点之后才首次取得的 OAS 观测不进入计算。"""
    d = "2026-11-17"
    early = world.payload(d, frozen_at=at_et("2026-11-17", "07:00:00"))     # 前一日 OAS 尚未发布
    late = world.payload(d)
    a, b = compute_from_payload(world.ctx(), early), compute_from_payload(world.ctx(), late)
    assert a["upto"] != b["upto"]
    assert a["hy_obs_date"] == "2026-11-13" and b["hy_obs_date"] == "2026-11-16"
