"""上线前验收 10–12。"""
import copy, datetime as dt, json, os, subprocess
import numpy as np
import pandas as pd
import pytest
from fwd.timeutil import UTC, at_et
from fwd import evaluate as EV, sm as SM, ontime, tsa as TS, publish as PB, attest as AT, payload as PL
from fwd import config as CF
from fwd.tests.tsa_factory import CA, TSA


P0 = CF.load_params()


def _engine():
    return CF.import_engine(P0)


# ---------------------------------------------------------------- 10 中等回调
def test_10_medium_fixture_and_boundaries():
    engine, run_mod = _engine()
    RP = run_mod.PARAMS
    P5 = dict(RP, ep_on=P0["medium"]["ep_on"], ep_off=P0["medium"]["ep_off"])
    warm = [100.0] * 252
    vals = [100, 95, 97.5] + [95.01] * 250 + [92.625]          # D0, D1, D2, D3–D252, D253
    C = pd.Series(warm + vals, index=pd.bdate_range("2000-01-03", periods=252 + len(vals)), dtype=float)
    e = engine.episodes(C, P5)
    assert len(e) == 1 and abs(e.maxdd[0] - 0.07375) < 1e-12     # 2.5% 处不关闭（严格 <）
    # 若 D2 = 97.51（dd < 2.5%）则关闭，D253 另起一个事件
    v2 = list(vals); v2[2] = 97.51
    C2 = pd.Series(warm + v2, index=C.index, dtype=float)
    assert len(engine.episodes(C2, P5)) == 2
    # E5 窗口：t+1 … t+60，等号算出事；第 61 日不算
    idx = pd.bdate_range("2030-01-01", periods=130)
    base = [100.0] + [99.0] * 59 + [95.0] + [99.0] * 69
    E5 = EV.safe_labels(engine, pd.Series(base, index=idx), 60, 0.05)
    assert E5.iloc[0] == 1.0
    base2 = [100.0] + [99.0] * 60 + [95.0] + [99.0] * 68
    assert EV.safe_labels(engine, pd.Series(base2, index=idx), 60, 0.05).iloc[0] == 0.0
    assert np.isnan(E5.iloc[-1])                                   # 不足 60 个后续日 → 缺失
    # 窗口含缺失 → 缺失（不当作未出事）
    b3 = list(base); b3[10] = np.nan
    assert np.isnan(EV.safe_labels(engine, pd.Series(b3, index=idx), 60, 0.05).iloc[0])


def test_10b_exact_10pct_grouping():
    engine, run_mod = _engine()
    RP = run_mod.PARAMS
    P = copy.deepcopy(P0)
    idx = pd.bdate_range("2030-01-01", periods=400)
    vals = [100.0] * 260 + [94.0] * 5 + [90.0] * 5 + [100.0] * 130          # 恰好 10%
    C = pd.Series(vals, index=idx)
    P5 = dict(RP, ep_on=0.05, ep_off=0.025)
    eps5 = EV._eps_positions(engine.episodes(C, P5), idx)
    assert len(eps5) == 1 and round(eps5.maxdd[0], 9) == 0.10
    X = pd.Series(0.0, index=idx); X.iloc[262] = 1.0
    E5 = EV.safe_labels(engine, C, 60, 0.05)
    S = idx[(idx >= idx[255]) & E5.notna().values]
    r = EV.medium_eval(engine, X, E5, S, C, eps5, idx[255], idx[300], C * 0 + 20, P, RP, [idx[262]])
    assert r["groups"][">=10"]["n"] == 1 and r["groups"]["5-10"]["n"] == 0


# ---------------------------------------------------------------- 11 状态机
def _frame(n, start="2026-10-01", **cols):
    idx = pd.bdate_range(start, periods=n)
    base = dict(W=0.0, n_lit=1.0, n_available=4.0, vix_avail=20.0, oas_avail=3.0, C=100.0, sma200=100.0)
    base.update(cols)
    return pd.DataFrame({k: (v if isinstance(v, list) else [v] * n) for k, v in base.items()}, index=idx, dtype=float)


def test_11_transitions():
    P = P0
    n = 12
    # SM-3：C > SMA200 × 1.02 连续 3 日；行：0 灭、1 开启(W=1)、2–4 满足 → 4 熄灯；4 当日 W=1 不重开；5 W=1 重开
    C = [100, 100, 103, 103, 103, 100, 100, 103, 100, 103, 103, 103]
    W = [0, 1, 1, 1, 1, 1, 0, 1, 0, 0, 0, 0]
    df = _frame(n, C=C, W=W)
    on = pd.Series(True, index=df.index)
    st = SM.run_sm(df, on, "2000-01-03", P)["SM3"]
    assert list(st.state) == [0, 1, 1, 1, 0, 1, 1, 1, 1, 1, 1, 0]
    assert list(st.counter) == [0, 0, 1, 2, 0, 0, 0, 1, 0, 1, 2, 0]
    assert list(st.event) == ["", "open", "", "", "close", "open", "", "", "", "", "", "close"]
    # 开启当日不累计：第 1 天 C 已满足条件也不计数（行 1 C=100 不满足，换一个例子）
    df2 = _frame(5, C=[103] * 5, W=[1, 0, 0, 0, 0])
    s2 = SM.run_sm(df2, pd.Series(True, index=df2.index), "2000-01-03", P)["SM3"]
    assert list(s2.counter) == [0, 1, 2, 0, 0] and list(s2.state) == [1, 1, 1, 0, 0]
    # 不按时：灭时不开启；亮时计数器清零
    df3 = _frame(6, C=[100, 103, 103, 103, 103, 103], W=[1, 1, 0, 0, 0, 0], start="2027-01-04")
    on3 = pd.Series([False, True, True, False, True, True], index=df3.index)
    s3 = SM.run_sm(df3, on3, "2027-01-04", P)["SM3"]
    assert list(s3.event)[:2] == ["", "open"]
    assert list(s3.counter) == [0, 0, 1, 0, 1, 2]
    # 输入缺失：亮时清零；灭时不影响开启（解除输入缺失时照样开启）
    df4 = _frame(4, C=[np.nan, 103, np.nan, 103], W=[1, 0, 0, 0])
    s4 = SM.run_sm(df4, pd.Series(True, index=df4.index), "2000-01-03", P)["SM3"]
    assert list(s4.state) == [1, 1, 1, 1] and list(s4.counter) == [0, 1, 0, 1]
    # 亮时 W 缺失不影响解除
    df5 = _frame(4, C=[100, 103, 103, 103], W=[1, np.nan, np.nan, np.nan])
    s5 = SM.run_sm(df5, pd.Series(True, index=df5.index), "2000-01-03", P)["SM3"]
    assert list(s5.event) == ["open", "", "", "close"]


def test_11b_cross_T0_continuity():
    """D−2 开启、D−1 满足 1 日、T0 与 T0+1 满足 → T0+1 熄灯（暖机不要求收据）。"""
    df = _frame(6, start="2026-10-28", C=[100, 100, 103, 103, 103, 100], W=[0, 1, 0, 0, 0, 0])
    T0 = df.index[3]
    on = pd.Series(False, index=df.index); on[df.index >= T0] = True     # 暖机日没有收据也照常
    st = SM.run_sm(df, on, T0, P0)["SM3"]
    assert st.event.iloc[1] == "open" and st.counter.iloc[2] == 1 and st.counter.iloc[3] == 2
    assert st.event.iloc[4] == "close"
    assert st.state.iloc[0] == 0 and st.counter.iloc[0] == 0           # 初始灭、计数 0


def test_11c_sm2_window_and_oas_endpoint():
    n = 300
    v = [20.0] * 252 + [10.0] * 48
    o = [3.0] * n
    df = _frame(n, vix_avail=v, oas_avail=o)
    ok, cond = SM.release_inputs(df, P0)["SM2"]
    assert not ok.iloc[250] and ok.iloc[251] and ok.iloc[260]
    assert cond.iloc[260]                                  # 10 < 中位数 20，OAS 差 0 ≤ 0
    v2 = list(v); v2[280] = np.nan                         # 窗内 1 日缺失 → 含该日的 252 日窗全部输入缺失
    ok2, _ = SM.release_inputs(_frame(n, vix_avail=v2, oas_avail=o), P0)["SM2"]
    assert ok2.iloc[279] and not ok2.iloc[280] and not ok2.iloc[299]
    o3 = list(o); o3[240] = np.nan                         # OAS 端点缺失：t−20 = 240 → t = 260 缺失
    ok3, _ = SM.release_inputs(_frame(n, vix_avail=v, oas_avail=o3), P0)["SM2"]
    assert not ok3.iloc[260] and not ok3.iloc[240] and ok3.iloc[261]
    o4 = list(o); o4[262] = 3.01                           # OAS 走阔 → 条件假
    _, c4 = SM.release_inputs(_frame(n, vix_avail=v, oas_avail=o4), P0)["SM2"]
    assert not c4.iloc[262] and c4.iloc[263]


def test_11d_cycles():
    P = P0
    B = 260                                              # 前置 260 日，使开启时的 252 日窗完整
    idx = pd.bdate_range("2026-01-05", periods=B + 40)
    st = pd.DataFrame(dict(state=0, counter=0, event=""), index=idx)
    C = pd.Series(100.0, index=idx)

    def cyc(o, c):
        o += B
        st.loc[idx[o]:idx[c + B - 1] if c else idx[-1], "state"] = 1
        st.loc[idx[o], "event"] = "open"
        if c:
            st.loc[idx[c + B], "event"] = "close"
    cyc(0, 3)            # 开启早于 T0 → 左截尾（T0 = idx[B+2]）
    cyc(5, 20)           # 纳入：长度 15
    cyc(22, 25)          # 闪烁：长度 3
    cyc(26, 27)          # 记录期内开启并熄灯（长度 1，闪烁）
    cyc(28, None)        # 记录期内开启（28 ≤ T_R = 30）、到 T_M 仍未熄灯 → 右截尾
    C[idx[B + 5]] = 95; C[idx[B + 10]] = 90; C[idx[B + 20]] = 99
    T0, T_R, T_M = idx[B + 2], idx[B + 30], idx[B + 38]
    out = SM.cycles(st, C, T0, T_R, T_M, P)
    kinds = [x["kind"] for x in out]
    assert kinds[0] == "左截尾"
    inc = [x for x in out if x["kind"] == "纳入"]
    assert inc[0]["length"] == 15 and not inc[0]["flicker"] and inc[1]["flicker"]
    assert abs(inc[0]["cycle_low"] - 90) < 1e-12 and abs(inc[0]["rebound_at_close"] - 0.1) < 1e-12
    assert abs(inc[0]["dd_at_open"] - 0.05) < 1e-12
    assert inc[0]["post_maxdd"] == "未成熟或缺价"           # 熄灯后不足 60 日
    rc = [x for x in out if x["kind"] == "右截尾"]
    assert len(rc) == 1 and rc[0]["open"] == str(idx[B + 28].date()) and rc[0]["days_so_far"] == 2
    # 记录期后解除：开启在 T_R 之前、熄灯在 (T_R, T_M]
    st2 = pd.DataFrame(dict(state=0, counter=0, event=""), index=idx)
    st2.loc[idx[B + 29]:idx[B + 32], "state"] = 1; st2.loc[idx[B + 29], "event"] = "open"; st2.loc[idx[B + 33], "event"] = "close"
    o2 = SM.cycles(st2, C, T0, T_R, T_M, P)
    assert [x["kind"] for x in o2] == ["记录期后解除"] and o2[0]["length"] == 4
    # 开启时 252 日窗不完整 → 不可确认
    C4 = C.copy(); C4[idx[B]] = np.nan
    assert [x for x in SM.cycles(st, C4, T0, T_R, T_M, P) if x["kind"] == "纳入"][0]["dd_at_open"] == "不可确认"


def test_11e_cycle_post_metrics():
    idx = pd.bdate_range("2027-01-04", periods=120)
    st = pd.DataFrame(dict(state=0, counter=0, event=""), index=idx)
    st.loc[idx[1]:idx[9], "state"] = 1; st.loc[idx[1], "event"] = "open"; st.loc[idx[10], "event"] = "close"
    C = pd.Series(100.0, index=idx); C[idx[5]] = 90; C[idx[10]] = 99; C[idx[30]] = 89.1; C[idx[40]] = 110
    out = SM.cycles(st, C, idx[0], idx[100], idx[119], P0)
    r = [x for x in out if x["kind"] == "纳入"][0]
    assert abs(r["post_maxdd"] - (1 - 89.1 / 99)) < 1e-12
    assert r["new_low_after_close"] is True                  # 89.1 < 循环最低 90（严格小于）
    C[idx[30]] = 90.0
    r = [x for x in SM.cycles(st, C, idx[0], idx[100], idx[119], P0) if x["kind"] == "纳入"][0]
    assert r["new_low_after_close"] is False                 # 等于循环最低不算创新低
    # 峰谷回撤只在熄灯后第 1–60 日：熄灯价 100、之后 60 日全为 90 → 锚定回撤 10%，窗内峰谷 0
    C2 = pd.Series(100.0, index=idx); C2[idx[11]:idx[70]] = 90.0
    r = [x for x in SM.cycles(st, C2, idx[0], idx[100], idx[119], P0) if x["kind"] == "纳入"][0]
    assert abs(r["post_maxdd"] - 0.10) < 1e-12 and r["post_peak_to_trough"] == 0.0
    # 循环内缺价 → 低点与反弹不可确认
    C3 = C2.copy(); C3[idx[4]] = np.nan
    r = [x for x in SM.cycles(st, C3, idx[0], idx[100], idx[119], P0) if x["kind"] == "纳入"][0]
    assert str(r["cycle_low"]).startswith("不可确认") and str(r["rebound_at_close"]).startswith("不可确认")


# ---------------------------------------------------------------- 12 TSA
def _save_token(data_dir, date, tag, body, req):
    """按记录器的保存方式写入：请求 .tsq 与令牌 .tsr（到期核验以 .tsq 为准）。"""
    d = os.path.join(data_dir, "tsa", date); os.makedirs(d, exist_ok=True)
    open(os.path.join(d, tag + ".tsr"), "wb").write(body)
    open(os.path.join(d, tag + ".tsq"), "wb").write(req)


def _nonce(req):
    from asn1crypto import tsp
    return tsp.TimeStampReq.load(req)["nonce"].native


def _tok(t, digest, gen, acc=(1, None, None), **kw):
    """返回 (令牌, 请求)。"""
    req, nonce = TS.make_request(digest)
    return t.respond(req, gen, accuracy=acc, **kw), req


def test_12_accuracy_policy_and_deadline(tmp_path):
    root = CA(); t = TSA(root)
    roots = {"globalsign": [root.cert], "sslcom": [root.cert]}; inter = {"globalsign": [], "sslcom": []}
    P = copy.deepcopy(P0)
    date, dig = "2026-11-02", b"\x22" * 32
    dl = at_et(date, "19:00:00")
    cases = [
        ("acc 1s 跨过 19:00", dl - dt.timedelta(seconds=0.5), (1, None, None), None, False),
        ("acc 0.5s 正好 19:00", dl - dt.timedelta(seconds=0.5), (None, 500, None), None, True),
        ("acc = 0 不当作缺失", dl, (0, None, None), None, True),
        ("无 acc、有登记 1 秒策略", dl - dt.timedelta(seconds=1), None, 1.0, True),
        ("无 acc、有登记 5 秒策略", dl - dt.timedelta(seconds=1.5), None, 5.0, False),
        ("无 acc、无策略 → 证据不足", dl - dt.timedelta(hours=1), None, None, False),
    ]
    for i, (name, gen, acc, pol, expect) in enumerate(cases):
        dd = str(tmp_path / f"c{i}")
        P["tsa"] = [dict(name="globalsign", url="x", policy_accuracy_seconds=pol), dict(name="sslcom", url="y", policy_accuracy_seconds=None)]
        body, nonce = _tok(t, dig, gen, acc)
        _save_token(dd, date, "globalsign_1", body, nonce)
        q, c = ontime.token_qualified(dd, date, dig.hex(), P, roots, inter)
        assert q == expect, (name, c)
        if pol is None and acc is None:
            assert c[0]["evidence"] == "证据不足"


def test_12b_primary_invalid_backup_valid_and_cert_expiry(tmp_path):
    root = CA(); prim = TSA(root, "P"); back = TSA(root, "B")
    roots = {"globalsign": [root.cert], "sslcom": [root.cert]}; inter = {"globalsign": [], "sslcom": []}
    date, dig = "2026-11-02", b"\x33" * 32
    gen = at_et(date, "18:10:00")
    dd = str(tmp_path / "d")
    b1, n1 = _tok(prim, dig, gen, tamper_sig=True)
    b2, n2 = _tok(back, dig, gen + dt.timedelta(seconds=5))
    _save_token(dd, date, "globalsign_1", b1, n1); _save_token(dd, date, "sslcom_2", b2, n2)
    q, c = ontime.token_qualified(dd, date, dig.hex(), P0, roots, inter)
    assert q and [x["tag"] for x in c if x["ok"]] == ["sslcom_2"]
    # 错摘要的令牌只记日志，不影响备服务的合格令牌
    b3, n3 = _tok(prim, dig, gen, override_digest=b"\x44" * 32)
    _save_token(dd, date, "globalsign_3", b3, n3)
    assert ontime.token_qualified(dd, date, dig.hex(), P0, roots, inter)[0]
    # 证书在 genTime 之后到期：按 genTime 核验仍有效；按"现在"建链则失败
    short = TSA(root, "Short", nb=dt.datetime(2026, 1, 1, tzinfo=UTC), na=dt.datetime(2026, 11, 3, tzinfo=UTC))
    b4, n4 = _tok(short, dig, gen)
    v = TS.verify_response(b4, dig, _nonce(n4), [root.cert])
    assert v["valid"]
    ch, err = TS.build_chain(short.cert, [], [root.cert], dt.datetime(2027, 1, 1, tzinfo=UTC))
    assert err is not None
    # genTime 晚于证书有效期 → 无效
    b5, n5 = _tok(short, dig, dt.datetime(2026, 11, 4, tzinfo=UTC))
    assert not TS.verify_response(b5, dig, _nonce(n5), [root.cert])["valid"]
    # 不登记的根（响应附带也不信任）
    other = CA("Other"); t6 = TSA(other)
    b6, n6 = _tok(t6, dig, gen)
    assert not TS.verify_response(b6, dig, _nonce(n6), [root.cert])["valid"]
    # 签名者证书没有 timeStamping 用途 → 无效
    t7 = TSA(root, "NoEKU", eku=False)
    b7, n7 = _tok(t7, dig, gen)
    assert not TS.verify_response(b7, dig, _nonce(n7), [root.cert])["valid"]


def test_12c_tsa_key_compromise(tmp_path):
    root = CA(); t = TSA(root)
    date, dig = "2026-11-02", b"\x55" * 32
    gen = at_et(date, "18:10:00")
    dd = str(tmp_path / "d")
    b, n = _tok(t, dig, gen)
    _save_token(dd, date, "globalsign_1", b, n)
    roots = {"globalsign": [root.cert]}; inter = {"globalsign": []}
    assert ontime.token_qualified(dd, date, dig.hex(), P0, roots, inter)[0]
    assert not ontime.token_qualified(dd, date, dig.hex(), P0, roots, inter,
                                      compromised={"globalsign": "2026-11-01T00:00:00+00:00"})[0]
    assert ontime.token_qualified(dd, date, dig.hex(), P0, roots, inter,
                                  compromised={"globalsign": "2026-12-01T00:00:00+00:00"})[0]
