"""T05 阶段 1：stocks_latest.json 与暂存日志行（设计 v1.4 第 3.1、4.2、4.3 节；第 7 节第 9、10、12 项）。

期望值由 wx 参照实现（指向同一合成 STORE）与测试内独立重算得出；哈希由 hashlib 独立计算。
"""
import csv
import hashlib
import io
import json
import math

import numpy as np
import pandas as pd
import pytest

from stocks import compute as K
from stocks import universe as U
from stocks_synth import bdays, ols_slope, walk, write_group, wx_reference

HEADER = "ticker,name,gics_sector,sector_etf,added_date,status,status_date,approval_ref"
CA_BYTES = b"ticker,date,type,ratio,note\n"
ETFS = ["XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB"]
SECTORS = ["信息技术", "金融", "医疗保健", "可选消费", "工业", "必需消费", "能源", "公用事业", "原材料", "通信服务", "房地产"]
STOCK_KEYS = {"ticker", "name", "gics_sector", "sector_etf", "status", "status_date", "date", "close", "temp_score",
              "temp_window_n", "temp_change_5d", "above_ma50", "above_ma200", "pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d",
              "beta_spy", "beta_sector"}
NULL_KEYS = STOCK_KEYS - {"ticker", "name", "gics_sector", "sector_etf", "status", "status_date"}
D_REF = "2026-10-30"


def sha(b):
    return hashlib.sha256(b).hexdigest()


def pool_line(t, name, sector, etf, status="active", status_date="2026-10-31"):
    return f"{t},{name},{sector},{etf or 'null'},2026-10-31,{status},{status_date},docs/x.md"


def make(tmp_path, lines, writer):
    store = tmp_path / "store"
    writer(store)
    up = tmp_path / "universe_v1.csv"
    up.write_bytes(("\n".join([HEADER] + lines) + "\n").encode("utf-8"))
    ca = tmp_path / "ca.csv"
    ca.write_bytes(CA_BYTES)
    return store, up, ca


DATES = bdays("2022-06-01", D_REF)


def full_store(store):
    spy = walk("SPY", len(DATES))
    write_group(store, "SPY", DATES, spy)
    for e in ETFS:
        if e != "XLY":                                      # XLY 组缺失 → 映射到 XLY 的股票 beta_sector = null
            write_group(store, e, DATES, walk(e, len(DATES), beta_to=spy, beta=1.1))
    xlk = pd.read_csv(store / "aggs" / "XLK.csv")["close"].to_numpy()
    write_group(store, "AAA", DATES, walk("AAA", len(DATES), beta_to=xlk, beta=1.3), divs=[(DATES[400], 0.3)])
    write_group(store, "BBB", DATES[-150:], walk("BBB", 150))                       # 短历史
    write_group(store, "CCC", DATES, walk("CCC", len(DATES), beta_to=spy, beta=0.7))
    write_group(store, "DDD", DATES[:-5], walk("DDD", len(DATES) - 5))             # 滞后 5 → stale
    write_group(store, "EEE", DATES, walk("EEE", len(DATES)))                       # 退市已生效
    write_group(store, "GGG", DATES, walk("GGG", len(DATES)))                       # 未来退市 → ok
    write_group(store, "HHH", DATES, walk("HHH", len(DATES)))                       # XLY 缺 → beta_sector null
    write_group(store, "III", DATES[:-4], walk("III", len(DATES) - 4))             # 滞后 4 → ok


POOL = [pool_line("AAA", "Alpha", "信息技术", "XLK"), pool_line("BBB", "Bravo", "金融", "XLF"),
        pool_line("CCC", "Charlie", "通信服务", None), pool_line("DDD", "Delta", "医疗保健", "XLV"),
        pool_line("EEE", "Echo", "工业", "XLI", "delisted", "2026-10-20"),
        pool_line("FFF", "Fox", "房地产", None),                                     # 无本地行情 → stale
        pool_line("GGG", "Golf", "能源", "XLE", "delisted", "2026-12-01"),
        pool_line("HHH", "Hotel", "可选消费", "XLY"), pool_line("III", "India", "必需消费", "XLP")]


@pytest.fixture
def built(tmp_path, monkeypatch):
    store, up, ca = make(tmp_path, POOL, full_store)
    latest, rows = K.build(store, up, "v1", ca, logged_at="2026-10-30T15:55:00")
    WD, WF = wx_reference(monkeypatch, store)
    return latest, rows, store, up, ca, WD, WF


def by(latest):
    return {s["ticker"]: s for s in latest["stocks"]}


# ================================================================ 顶层
def test_4_top_level(built):
    latest, _, store, up, ca, *_ = built
    assert latest["schema"] == "mw-stocks-latest/2"
    assert latest["d_ref"] == D_REF
    assert latest["universe_version"] == "v1"
    assert latest["universe_sha256"] == sha(up.read_bytes())
    assert latest["corporate_actions_sha256"] == sha(CA_BYTES)
    assert [s["ticker"] for s in latest["stocks"]] == ["AAA", "BBB", "CCC", "DDD", "EEE", "FFF", "GGG", "HHH", "III"]
    assert set(latest) == {"schema", "d_ref", "universe_version", "universe_sha256", "corporate_actions_sha256",
                           "as_of", "summary", "stocks"}


def test_4_2_stock_keys_exact_no_sector_temp(built):
    for s in built[0]["stocks"]:
        assert set(s) == STOCK_KEYS, s["ticker"]
        assert "sector_temp" not in s and "sector_temp_date" not in s


def test_4_2_pool_attributes_copied(built):
    b = by(built[0])
    assert (b["AAA"]["name"], b["AAA"]["gics_sector"], b["AAA"]["sector_etf"]) == ("Alpha", "信息技术", "XLK")
    assert b["CCC"]["sector_etf"] is None and b["FFF"]["sector_etf"] is None


def test_7_10_statuses_and_status_date(built):
    b = by(built[0])
    want = {"AAA": "ok", "BBB": "ok", "CCC": "ok", "DDD": "stale", "EEE": "delisted", "FFF": "stale", "GGG": "ok",
            "HHH": "ok", "III": "ok"}
    assert {t: s["status"] for t, s in b.items()} == want
    assert b["EEE"]["status_date"] == "2026-10-20"                                  # delisted = 池文件生效日
    for t in ("AAA", "DDD", "FFF", "GGG"):
        assert b[t]["status_date"] is None                                           # ok / stale 为 null


def test_4_2_not_ok_all_null(built):
    b = by(built[0])
    for t in ("DDD", "EEE", "FFF"):
        for k in NULL_KEYS:
            assert b[t][k] is None, (t, k)


def test_3_1_ok_values_match_wx_reference(built):
    latest, _, store, *_, WD, WF = built
    b = by(latest)
    for t in ("AAA", "CCC", "GGG", "HHH", "III"):
        f = WF.unit_frame(t)
        d = WD.load_etf(t)
        for pos in (len(f) - 1, len(f) - 6):
            w = f[["dma50", "dma200", "ret22", "dd252"]].iloc[pos - 755:pos + 1]
            assert len(w) == 756 and np.isfinite(w.to_numpy()).all()
        _, sc = WF.temperature(f)
        s = b[t]
        assert s["date"] == f.index[-1].strftime("%Y-%m-%d")
        assert s["close"] == float(d["adj_close"].iloc[-1]) and s["close"] > 0
        assert s["pct_vs_ma50"] == float(f["pct_ma50"].iloc[-1])
        assert s["pct_vs_ma200"] == float(f["pct_ma200"].iloc[-1])
        assert s["ret_22d"] == float(f["ret22_pct"].iloc[-1])
        assert s["drawdown_252d"] == float(f["dd252_pct"].iloc[-1])
        assert s["above_ma50"] is bool(f["above_ma50"].iloc[-1] == 1.0)
        assert s["above_ma200"] is bool(f["above_ma200"].iloc[-1] == 1.0)
        assert s["temp_window_n"] == 756
        assert s["temp_score"] == int(sc.iloc[-1]) and isinstance(s["temp_score"], int)
        assert s["temp_change_5d"] == int(sc.iloc[-1] - sc.iloc[-6])


def q3_logret(r, cal, w):
    """独立重算（Q3 规则）：只有自身上一行恰为前一个 SPY 交易日时，单日对数收益才有定义。"""
    cal = list(cal); idx = list(r.index); out = {}
    for d in w:
        i = cal.index(d)
        if d in r.index and i > 0:
            j = idx.index(d)
            if j > 0 and idx[j - 1] == cal[i - 1]:
                out[d] = float(np.log1p(r[d]))
    return pd.Series(out, dtype=float).reindex(w)


def test_3_1_beta_values_independent(built):
    latest, _, store, *_, WD, WF = built
    b = by(latest)
    cal = WD.load_etf("SPY").index
    for t, etf in (("AAA", "XLK"), ("CCC", None), ("III", "XLP")):
        last = WD.load_etf(t).index[-1]
        w = cal[cal <= last][-252:]
        y = q3_logret(WD.load_etf(t)["ret_tr"], cal, w)
        for key, bm in (("beta_spy", "SPY"), ("beta_sector", etf)):
            if bm is None:
                assert b[t][key] is None
                continue
            x = q3_logret(WD.load_etf(bm)["ret_tr"], cal, w)
            ok = x.notna() & y.notna()
            assert b[t][key] == round(ols_slope(x[ok], y[ok]), 3), (t, key)
    assert abs(b["AAA"]["beta_sector"] - 1.3) < 0.1 and abs(b["CCC"]["beta_spy"] - 0.7) < 0.1


def test_7_12_short_history_nulls_and_missing_etf(built):
    b = by(built[0])
    s = b["BBB"]
    assert s["status"] == "ok" and s["pct_vs_ma50"] is not None and s["above_ma50"] is not None
    for k in ("pct_vs_ma200", "above_ma200", "temp_score", "temp_change_5d", "beta_spy", "beta_sector", "drawdown_252d"):
        assert s[k] is None, k
    assert b["BBB"]["temp_window_n"] == 0
    assert b["HHH"]["beta_sector"] is None and b["HHH"]["beta_spy"] is not None


def test_4_2_pairwise_nullability_holds(built):
    for s in built[0]["stocks"]:
        if s["status"] != "ok":
            continue
        for n in (50, 200):
            a, p = s[f"above_ma{n}"], s[f"pct_vs_ma{n}"]
            assert (a is None) == (p is None)
            if p is not None and p != 0:
                assert a is (p > 0)
        if s["temp_score"] is None:
            assert s["temp_change_5d"] is None
        if s["sector_etf"] is None:
            assert s["beta_sector"] is None


# ================================================================ 4.3 汇总
def _counts(items):
    return {"n_total": len(items), "n_ok": sum(s["status"] == "ok" for s in items),
            "n_above_ma50": sum(s["status"] == "ok" and s["above_ma50"] is True for s in items),
            "n_above_ma200": sum(s["status"] == "ok" and s["above_ma200"] is True for s in items)}


def test_4_3_summary_recomputed(built, tmp_path):
    # 101 只成分股中 62 只单调上涨，其余单调下跌。第 200 个交易日两条线同时齐备。
    pool = [f"X{chr(65+i//26)}{chr(65+i%26)}" for i in range(101)]

    def write_prices(store):
        days = DATES[-202:]
        prices = np.arange(len(days)) + 100
        write_group(store, "SPY", days, prices)
        for i, ticker in enumerate(pool):
            write_group(store, ticker, days, prices if i < 62 else prices[::-1])

    store, up, ca = make(tmp_path / "large", [pool_line(t, t, "信息技术", "XLK") for t in pool], write_prices)
    result, _ = K.build(store, up, "v1", ca)
    assert [r["date"] for r in result["breadth_history"]] == list(DATES[-3:])
    last = result["breadth_history"][-1]
    for n in (50, 200):
        assert last[f"n_valid_ma{n}"] == result["summary"]["n_ok"] == 101
        assert last[f"n_above_ma{n}"] == result["summary"][f"n_above_ma{n}"] == 62

    assert "breadth_history" not in built[0]
    cal = pd.date_range("2026-11-02", periods=4)
    frames = [pd.DataFrame(dict(above_ma50=[1., 1., 1., float(i < 62)],
                                above_ma200=[np.nan, 0., np.nan if i == 0 else 1., float(i < 45)]),
                           index=cal) for i in range(95)]
    latest = dict(as_of="2026-11-05", d_ref="2026-11-05", summary=dict(
        dates_mixed=False, n_ok=95, n_above_ma50=62, n_above_ma200=45))
    assert K.breadth_history(frames, cal, latest) == [
        dict(date="2026-11-03", n_valid_ma50=95, n_above_ma50=95, n_valid_ma200=95, n_above_ma200=0),
        dict(date="2026-11-04", n_valid_ma50=95, n_above_ma50=95, n_valid_ma200=94, n_above_ma200=94),
        dict(date="2026-11-05", n_valid_ma50=95, n_above_ma50=62, n_valid_ma200=95, n_above_ma200=45)]
    latest["summary"]["n_above_ma200"] += 1
    assert not K.breadth_history(frames, cal, latest)

    latest = built[0]
    st = latest["stocks"]
    sm = latest["summary"]
    for k, v in _counts(st).items():
        assert sm[k] == v, k
    ok_dates = {s["date"] for s in st if s["status"] == "ok"}
    assert sm["dates_mixed"] is (len(ok_dates) > 1) and sm["dates_mixed"] is True     # III 滞后 4 日
    assert [x["gics_sector"] for x in sm["by_sector"]] == SECTORS
    for x in sm["by_sector"]:
        assert {k: x[k] for k in ("n_total", "n_ok", "n_above_ma50", "n_above_ma200")} == \
            _counts([s for s in st if s["gics_sector"] == x["gics_sector"]])


def test_4_1_as_of_mode_of_ok_dates(built):
    latest = built[0]
    ds = [s["date"] for s in latest["stocks"] if s["status"] == "ok"]
    top = max(ds.count(d) for d in ds)
    assert latest["as_of"] == max(d for d in ds if ds.count(d) == top)


def test_7_9_two_ok_one_stale_one_delisted(tmp_path):
    dates = bdays("2026-03-02", D_REF)

    def w(store):
        write_group(store, "SPY", dates, walk("SPY", len(dates)))
        write_group(store, "AAA", dates, walk("AAA", len(dates)) * np.linspace(0.5, 2, len(dates)))   # 上行
        write_group(store, "BBB", dates, walk("BBB", len(dates)) * np.linspace(2, 0.5, len(dates)))   # 下行
        write_group(store, "CCC", dates[:-8], walk("CCC", len(dates) - 8))
        write_group(store, "DDD", dates, walk("DDD", len(dates)))
    lines = [pool_line("AAA", "a", "信息技术", "XLK"), pool_line("BBB", "b", "信息技术", "XLK"),
             pool_line("CCC", "c", "金融", "XLF"), pool_line("DDD", "d", "金融", "XLF", "delisted", "2026-10-01")]
    store, up, ca = make(tmp_path, lines, w)
    latest, _ = K.build(store, up, "v1", ca, logged_at="x")
    sm = latest["summary"]
    assert (sm["n_total"], sm["n_ok"], sm["n_above_ma50"], sm["n_above_ma200"]) == (4, 2, 1, 0)
    secs = {x["gics_sector"]: x for x in sm["by_sector"]}
    assert [secs["信息技术"][k] for k in ("n_total", "n_ok", "n_above_ma50", "n_above_ma200")] == [2, 2, 1, 0]
    assert [secs["金融"][k] for k in ("n_total", "n_ok", "n_above_ma50", "n_above_ma200")] == [2, 0, 0, 0]
    assert all(secs[s]["n_total"] == 0 for s in SECTORS if s not in ("信息技术", "金融"))
    assert sm["dates_mixed"] is False and latest["as_of"] == D_REF


def test_4_1_n_ok_zero_as_of_null(tmp_path):
    dates = bdays("2026-06-01", D_REF)

    def w(store):
        write_group(store, "SPY", dates, walk("SPY", len(dates)))
    store, up, ca = make(tmp_path, [pool_line("AAA", "a", "信息技术", "XLK")], w)
    latest, _ = K.build(store, up, "v1", ca, logged_at="x")
    assert latest["summary"]["n_ok"] == 0 and latest["as_of"] is None
    assert latest["summary"]["dates_mixed"] is False


# ================================================================ 输出字节与日志行
def test_json_bytes_strict(built):
    latest = built[0]
    b = K.latest_bytes(latest)
    assert b"NaN" not in b and b"Infinity" not in b
    assert json.loads(b.decode("utf-8")) == latest


def test_3_2_log_rows_correspond(built):
    latest, rows = built[0], built[1]
    text = K.log_bytes(rows).decode("utf-8")
    recs = list(csv.reader(io.StringIO(text, newline="")))
    assert recs[0] == ["logged_at", "date", "ticker", "status", "temp", "above_ma50", "above_ma200", "pct_vs_ma200",
                       "beta_spy", "beta_sector"]
    assert "\r" not in text and text.endswith("\n")
    body = recs[1:]
    assert len(body) == len(latest["stocks"])
    for r, s in zip(body, latest["stocks"]):
        assert r[0] == "2026-10-30T15:55:00"
        assert (r[1], r[2], r[3]) == (s["date"] or "", s["ticker"], s["status"])
        assert r[4] == ("" if s["temp_score"] is None else str(s["temp_score"]))
        for i, k in ((5, "above_ma50"), (6, "above_ma200")):
            assert r[i] == {None: "", True: "true", False: "false"}[s[k]]
        for i, k in ((7, "pct_vs_ma200"), (8, "beta_spy"), (9, "beta_sector")):
            assert (r[i] == "") if s[k] is None else (float(r[i]) == s[k])


# ================================================================ 负对照：池 / 公司行动文件不合规 → 不计算
def test_7_9_duplicate_ticker_raises(tmp_path):
    store, up, ca = make(tmp_path, [pool_line("AAA", "a", "信息技术", "XLK")] * 2, full_store)
    with pytest.raises(U.UniverseError):
        K.build(store, up, "v1", ca, logged_at="x")


def test_nonempty_corporate_actions_raises(tmp_path):
    from stocks import data as D
    store, up, ca = make(tmp_path, POOL, full_store)
    ca.write_bytes(CA_BYTES + b"AAA,2026-01-02,split,2,x\n")
    with pytest.raises(D.CorporateActionsError):
        K.build(store, up, "v1", ca, logged_at="x")


def test_spy_missing_raises(tmp_path):
    store, up, ca = make(tmp_path, POOL, lambda s: write_group(s, "AAA", DATES, walk("AAA", len(DATES))))
    with pytest.raises(Exception):
        K.build(store, up, "v1", ca, logged_at="x")
