"""T05 阶段 1：stocks.update（设计 v1.4 第 3.1 节；第 7 节第 9、10、11 项）。进程内运行，雅虎用替身，不联网。"""
import json

import numpy as np
import pandas as pd
import pytest

from stocks import update as UP
from stocks_synth import bdays, walk, write_group

HEADER = "ticker,name,gics_sector,sector_etf,added_date,status,status_date,approval_ref"
BENCH = ["SPY", "XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB"]


def line(t, sector="信息技术", etf="XLK", status="active", sd="2026-10-31"):
    return f"{t},{t} Inc.,{sector},{etf or 'null'},2026-10-31,{status},{sd},docs/x.md"


class FakeYahoo:
    """替身 fetch：与 wx.source_yahoo.fetch 同形输出；记录调用顺序。"""
    def __init__(self, end="2026-10-30", start="2026-03-02"):
        self.end, self.start = end, start
        self.calls = []
        self.empty, self.raise_, self.shift, self.ends = set(), set(), {}, {}
        self.splits, self.divs = {}, {}

    def __call__(self, sym, start, end=None):
        self.calls.append((sym, str(start)))
        if sym in self.raise_:
            raise RuntimeError("替身失败")
        if sym in self.empty:
            return pd.DataFrame(), pd.DataFrame(columns=["execution_date", "ratio"]), \
                pd.DataFrame(columns=["ex_dividend_date", "cash_amount"])
        dates = bdays(self.start, self.ends.get(sym, self.end))
        c = walk(sym, len(dates)) + self.shift.get(sym, 0.0)
        bars = pd.DataFrame({"date": dates, "open": c, "high": c, "low": c, "close": c, "volume": 1000.0,
                             "vwap": np.nan, "transactions": np.nan})
        bars = bars[bars.date >= str(start)].reset_index(drop=True)
        sp = pd.DataFrame(self.splits.get(sym, []), columns=["execution_date", "ratio"])
        dv = pd.DataFrame(self.divs.get(sym, []), columns=["ex_dividend_date", "cash_amount"])
        sp = sp[sp.execution_date >= str(start)].reset_index(drop=True)
        dv = dv[dv.ex_dividend_date >= str(start)].reset_index(drop=True)
        return bars, sp, dv


@pytest.fixture
def env(tmp_path):
    store = tmp_path / "store"
    store.mkdir()
    pool = tmp_path / "universe.csv"

    def setpool(lines):
        pool.write_bytes(("\n".join([HEADER] + lines) + "\n").encode("utf-8"))
    setpool([line("AAA"), line("BRK.B", "金融", "XLF"), line("CCC", "通信服务", None)])

    def plan(mode="init", skip=()):
        return {"mode": mode, "store": str(store), "universe": str(pool), "skip": list(skip), "init_start": "2021-10-31"}
    return store, setpool, plan


def log_of(store):
    return json.loads((store / "update_log.json").read_text(encoding="utf-8"))


def syms(fake):
    return [s for s, _ in fake.calls]


# ================================================================ 7.11 初始化分支
def test_7_11_empty_init_spy_first_then_rest_same_round(env):
    store, _, plan = env
    fake = FakeYahoo()
    log = UP.run(plan(), fetch=fake)
    assert syms(fake)[0] == "SPY"
    assert set(syms(fake)) == set(BENCH) | {"AAA", "BRK-B", "CCC"} and len(fake.calls) == 13
    assert log == log_of(store)
    for t in BENCH + ["AAA", "BRK.B", "CCC"]:
        assert log[t].startswith("至 2026-10-30，"), t
        for k, h in (("aggs", "date,open,high,low,close,volume,vwap,transactions"),
                     ("splits", "execution_date,split_from,split_to"),
                     ("dividends", "ex_dividend_date,cash_amount,currency,dividend_type,source")):
            assert (store / k / f"{t}.csv").read_text(encoding="utf-8").splitlines()[0] == h
    assert log["_mode"] == "init" and log["_d_ref_prev"] == "2026-10-30"
    assert log["_update_list"] == BENCH + ["AAA", "BRK.B", "CCC"]
    assert all(s == "2021-10-31" for _, s in fake.calls)                          # 5 年起点由计划给出


def test_7_11_first_spy_failure_stops_without_other_downloads(env):
    store, _, plan = env
    for how in ("empty", "raise_"):
        fake = FakeYahoo()
        getattr(fake, how).add("SPY")
        log = UP.run(plan(), fetch=fake)
        assert syms(fake) == ["SPY"]
        assert log["_stop"] == "spy_unavailable"
        assert not (store / "aggs" / "AAA.csv").exists()
        assert not log["SPY"].startswith("至 ")


def test_7_11_delisted_marker_judged_after_spy_obtained(env):
    store, setpool, plan = env
    setpool([line("AAA", status="delisted", sd="2026-10-29"),           # ≤ SPY 最新日 → 不更新
             line("BBB", status="delisted", sd="2026-11-02")])          # 未生效 → 更新
    fake = FakeYahoo()
    log = UP.run(plan(), fetch=fake)
    assert "AAA" not in syms(fake) and "BBB" in syms(fake)
    assert log["_update_list"] == BENCH + ["BBB"]


def test_7_9_init_resume_skips_completed_groups(env):
    store, _, plan = env
    fake = FakeYahoo()
    fake.raise_.add("AAA")
    UP.run(plan(), fetch=fake)
    assert log_of(store)["AAA"].startswith("失败")
    before = {p: p.read_bytes() for p in store.rglob("*.csv")}
    fake2 = FakeYahoo()
    skip = BENCH + ["BRK.B", "CCC"]
    log = UP.run(plan(skip=skip), fetch=fake2)
    assert syms(fake2) == ["AAA"]
    for t in skip:
        assert log[t].startswith("跳过")
    for p, b in before.items():
        assert p.read_bytes() == b


def test_init_unsplits_prices_and_dividends(env):
    """雅虎 Close 与分红都按其后拆股调整；初始化写入时还原为未复权（load_etf 的输入约定）。"""
    store, setpool, plan = env
    setpool([line("AAA")])
    fake = FakeYahoo()
    dates = bdays(fake.start, fake.end)
    fake.splits["AAA"] = [(dates[50], 2.0)]
    fake.divs["AAA"] = [(dates[10], 0.25), (dates[80], 0.30)]
    UP.run(plan(), fetch=fake)
    a = pd.read_csv(store / "aggs" / "AAA.csv")
    adj = walk("AAA", len(dates))
    assert np.allclose(a.close[:50], adj[:50] * 2.0) and np.allclose(a.close[50:], adj[50:])
    dv = pd.read_csv(store / "dividends" / "AAA.csv")
    assert list(dv.cash_amount) == [0.5, 0.30]
    sp = pd.read_csv(store / "splits" / "AAA.csv")
    assert (sp.execution_date[0], sp.split_from[0], sp.split_to[0]) == (dates[50], 1, 2.0)


def test_yahoo_symbol_mapping(env):
    store, _, plan = env
    fake = FakeYahoo()
    UP.run(plan(), fetch=fake)
    assert "BRK-B" in syms(fake) and "BRK.B" not in syms(fake)
    assert (store / "aggs" / "BRK.B.csv").exists() and not (store / "aggs" / "BRK-B.csv").exists()


def test_fetch_exception_recorded_and_continues(env):
    store, _, plan = env
    fake = FakeYahoo()
    fake.raise_.add("XLF")
    log = UP.run(plan(), fetch=fake)
    assert log["XLF"].startswith("失败") and log["AAA"].startswith("至 ")


# ================================================================ 日常增量：14 日重叠核对（口径同 wx/update.py）
def seed(store, tickers, end="2026-10-23"):
    dates = bdays("2026-03-02", end)
    for t in tickers:
        write_group(store, t, dates, walk(t, len(dates)))


def test_incremental_appends_after_overlap_agrees(env):
    store, _, plan = env
    seed(store, BENCH + ["AAA", "BRK.B", "CCC"])
    old = (store / "aggs" / "AAA.csv").read_text(encoding="utf-8")
    fake = FakeYahoo()
    log = UP.run(plan("incremental"), fetch=fake)
    assert log["_d_ref_prev"] == "2026-10-23"
    assert dict(fake.calls)["AAA"] == "2026-10-09"                                 # 最后一日前 14 天
    new = (store / "aggs" / "AAA.csv").read_text(encoding="utf-8")
    assert new.startswith(old.splitlines()[0]) and pd.read_csv(store / "aggs" / "AAA.csv").date.iloc[-1] == "2026-10-30"
    assert log["AAA"].startswith("至 2026-10-30，新增 5 行")
    old_df = pd.read_csv(io_of(old))
    assert pd.read_csv(store / "aggs" / "AAA.csv").iloc[:len(old_df)].close.tolist() == old_df.close.tolist()


def io_of(text):
    import io
    return io.StringIO(text)


def test_incremental_overlap_mismatch_aborts_without_write(env):
    store, _, plan = env
    seed(store, BENCH + ["AAA", "BRK.B", "CCC"])
    before = (store / "aggs" / "AAA.csv").read_bytes()
    fake = FakeYahoo()
    fake.shift["AAA"] = 0.5
    log = UP.run(plan("incremental"), fetch=fake)
    assert log["AAA"].startswith("中止") and (store / "aggs" / "AAA.csv").read_bytes() == before


def test_incremental_no_local_history_and_empty(env):
    store, _, plan = env
    seed(store, BENCH + ["AAA"])
    fake = FakeYahoo()
    fake.empty.add("AAA")
    log = UP.run(plan("incremental"), fetch=fake)
    assert log["CCC"].startswith("失败") and "CCC" not in [s for s, _ in fake.calls]
    assert log["AAA"] == "雅虎无数据"


def test_incremental_new_dividend_appended(env):
    store, _, plan = env
    seed(store, BENCH + ["AAA", "BRK.B", "CCC"])
    fake = FakeYahoo()
    fake.divs["AAA"] = [("2026-10-28", 0.4)]
    log = UP.run(plan("incremental"), fetch=fake)
    dv = pd.read_csv(store / "dividends" / "AAA.csv")
    assert list(dv.ex_dividend_date) == ["2026-10-28"] and log["AAA_dividends"].startswith("新增 1 条")
    assert (store / "dividends" / "AAA.csv").read_text(encoding="utf-8").splitlines()[0] == \
        "ex_dividend_date,cash_amount,currency,dividend_type,source"


def test_7_10_crossing_round_updated_once(env):
    """退市生效日落在 (D_ref_prev, D_ref] 的那一轮：仍被更新一次（是否更新按更新前 SPY 最新日）。"""
    store, setpool, plan = env
    setpool([line("AAA", status="delisted", sd="2026-10-28")])
    seed(store, BENCH + ["AAA"])
    fake = FakeYahoo()
    log = UP.run(plan("incremental"), fetch=fake)
    assert "AAA" in syms(fake) and log["AAA"].startswith("至 2026-10-30")


def test_incremental_without_spy_stops(env):
    store, _, plan = env
    seed(store, ["AAA"])
    fake = FakeYahoo()
    log = UP.run(plan("incremental"), fetch=fake)
    assert fake.calls == [] and log["_stop"] == "spy_unavailable"


# ================================================================ 修复 4（ChatGPT W2 B01）：分红拆股单位还原，初始化与增量共用
# 做法：同一替身输入先走 --init 得到"初始化结果"；再把它截断到 D（每个文件只保留日期 ≤ D 的行，按字节截断）
# 作为"已有历史"，走日常增量。正确实现下两者三文件逐字节一致、load_tr 总回报逐日一致。
import shutil

from stocks import data as SD


def _truncate_group_files(store, cut):
    for kind in ("aggs", "splits", "dividends"):
        for p in (store / kind).glob("*.csv"):
            lines = p.read_text(encoding="utf-8").splitlines()
            keep = [lines[0]] + [l for l in lines[1:] if l.split(",", 1)[0] <= cut]
            p.write_text("\n".join(keep) + "\n", encoding="utf-8", newline="\n")
    (store / "update_log.json").unlink()


def _init_vs_incremental(env, fake, cut):
    """返回 (初始化 STORE, 截断后增量 STORE)。"""
    store, setpool, plan = env
    setpool([line("AAA")])
    UP.run(plan(), fetch=fake)
    init_store = store.parent / "store_init"
    shutil.copytree(store, init_store)
    _truncate_group_files(store, cut)
    log = UP.run(plan("incremental"), fetch=fake)
    assert log["AAA"].startswith("至 "), log["AAA"]
    return init_store, store


def _dividends(store, t="AAA"):
    return pd.read_csv(store / "dividends" / f"{t}.csv", dtype={"ex_dividend_date": str})


def _same_groups(a, b, tickers):
    for t in tickers:
        for kind in ("aggs", "splits", "dividends"):
            assert (a / kind / f"{t}.csv").read_bytes() == (b / kind / f"{t}.csv").read_bytes(), (t, kind)
        ra, rb = SD.load_tr(a, t)["ret_tr"], SD.load_tr(b, t)["ret_tr"]
        assert ra.index.equals(rb.index) and np.array_equal(ra.to_numpy(), rb.to_numpy(), equal_nan=True), t


def test_w2_b01_dividend_before_forward_split_incremental(env):
    """已有历史到 D；窗口含 D+1 分红（雅虎 1.0）与 D+2 的 2:1 拆股 → 增量写入 2.0，与初始化相同；总回报逐日一致。"""
    fake = FakeYahoo()
    dates = bdays(fake.start, fake.end)
    D = dates[-10]
    fake.splits["AAA"] = [(dates[-8], 2.0)]
    fake.divs["AAA"] = [(dates[-9], 1.0)]
    a, b = _init_vs_incremental(env, fake, D)
    assert _dividends(b).cash_amount.tolist() == [2.0] and _dividends(a).cash_amount.tolist() == [2.0]
    _same_groups(a, b, ["AAA"])


@pytest.mark.parametrize("splits_off, want", [([2], 0.25), ([2, 3], 6.0)], ids=["reverse_1_for_4", "two_splits_2_then_3"])
def test_w2_b01_reverse_and_multiple_splits(env, splits_off, want):
    """窗口内 1:4 反向拆股（比例 0.25）、两次拆股（2:1 后 3:1，累计 6）；初始化与增量相同。"""
    fake = FakeYahoo()
    dates = bdays(fake.start, fake.end)
    D = dates[-10]
    ratios = [0.25] if want == 0.25 else [2.0, 3.0]
    fake.splits["AAA"] = [(dates[-10 + o], r) for o, r in zip(splits_off, ratios)]
    fake.divs["AAA"] = [(dates[-9], 1.0)]
    a, b = _init_vs_incremental(env, fake, D)
    assert _dividends(b).cash_amount.tolist() == [want] and _dividends(a).cash_amount.tolist() == [want]
    _same_groups(a, b, ["AAA"])


def test_w2_b01_existing_dividends_not_readjusted(env):
    """STORE 已有分红（未复权单位）；窗口再出现其后的拆股 → 已有记录字节不变，只追加新日期（新增的按规则还原）。"""
    store, setpool, plan = env
    seed(store, BENCH + ["AAA"])
    setpool([line("AAA")])
    old_div = "ex_dividend_date,cash_amount,currency,dividend_type,source\n2026-10-20,0.5,USD,CD,yahoo\n"
    (store / "dividends" / "AAA.csv").write_text(old_div, encoding="utf-8", newline="\n")
    fake = FakeYahoo()
    # 替身行情与 seed 同一随机游走；10-28 的 2:1 拆股使替身在其前的收盘减半，unsplit 后与 seed 一致
    fake.splits["AAA"] = [("2026-10-28", 2.0)]
    fake.divs["AAA"] = [("2026-10-20", 0.25), ("2026-10-26", 0.3)]    # 10-20 已存在（雅虎已按拆股调整为 0.25）
    orig = fake.__call__

    def halved(sym, start, end=None):
        bars, sp, dv = orig(sym, start, end)
        if sym == "AAA":
            m = bars.date < "2026-10-28"
            for k in ("open", "high", "low", "close"):
                bars.loc[m, k] = bars.loc[m, k] / 2.0
        return bars, sp, dv
    log = UP.run(plan("incremental"), fetch=halved)
    assert log["AAA"].startswith("至 "), log["AAA"]
    lines = (store / "dividends" / "AAA.csv").read_text(encoding="utf-8").splitlines()
    assert lines[:2] == old_div.splitlines()                         # 已有记录逐字节不变
    assert _dividends(store).cash_amount.tolist() == [0.5, 0.6]      # 新增 10-26：0.3 × 2


def test_w2_b01_init_and_incremental_identical(env):
    """同一合成雅虎输入：--init 与"首日历史 + 增量"三文件逐字节一致，load_tr 总回报逐日一致。"""
    fake = FakeYahoo()
    dates = bdays(fake.start, fake.end)
    fake.splits["AAA"] = [(dates[50], 2.0), (dates[120], 0.25), (dates[150], 3.0)]
    fake.divs["AAA"] = [(dates[10], 0.25), (dates[60], 0.30), (dates[130], 0.20), (dates[160], 0.10)]
    a, b = _init_vs_incremental(env, fake, dates[0])
    assert _dividends(b).cash_amount.tolist() == _dividends(a).cash_amount.tolist()
    _same_groups(a, b, BENCH + ["AAA"])


@pytest.mark.parametrize("events, want", [([], [1.0, 2.0, 3.0]),
    ([("2026-10-28", 2.0)], [2.0, 2.0, 3.0])], ids=["no_split", "strict_date_boundary"])
def test_w2_b01_restore_boundaries_and_preserves_inputs(events, want):
    """仅严格晚于分红日的拆股参与；无拆股金额不变，两个输入都不被修改。"""
    divs = pd.DataFrame({"ex_dividend_date": ["2026-10-27", "2026-10-28", "2026-10-29"],
                         "cash_amount": [1.0, 2.0, 3.0]})
    splits = pd.DataFrame(events, columns=["execution_date", "ratio"])
    before_divs, before_splits = divs.copy(deep=True), splits.copy(deep=True)
    restored = UP.restore_dividend_units(divs, splits)
    assert restored.cash_amount.tolist() == want
    pd.testing.assert_frame_equal(divs, before_divs)
    pd.testing.assert_frame_equal(splits, before_splits)
    assert restored is not divs


# ================================================================ T05 修复 5：unsplit 成交量列类型经 stocks.update 写回与重读
class IntVolumeYahoo(FakeYahoo):
    """成交量为真实 int64 奇数（雅虎原样口径）；价格按其后拆股调整（拆股前 ÷ 累计比例），unsplit 后还原为随机游走。"""
    def __call__(self, sym, start, end=None):
        bars, sp, dv = super().__call__(sym, start, end)
        if bars.empty:
            return bars, sp, dv
        dates = bdays(self.start, self.ends.get(sym, self.end))
        pos = {d: i for i, d in enumerate(dates)}
        bars["volume"] = np.array([1001 + 2 * pos[d] for d in bars.date], dtype="int64")
        for r in sp.itertuples():
            m = bars.date < r.execution_date
            for k in ("open", "high", "low", "close"):
                bars.loc[m, k] = bars.loc[m, k] / r.ratio
        return bars, sp, dv


def _want_volume(dates, splits):
    """独立重算：每行 = 原始 int 成交量 ÷ 该行之后全部拆股比例之积。"""
    out = []
    for i, d in enumerate(dates):
        v = float(1001 + 2 * i)
        for ex, r in splits:
            if d < ex:
                v = v / r
        out.append(v)
    return np.array(out)


def test_fix5_init_int64_volume_odd_split_written_and_reread(env):
    """--init：int64 奇数成交量 + 2:1 与 0.9535 两次拆股 → 不失败；CSV 重读的成交量 = 原值 ÷ 其后拆股比例；收盘为未复权。"""
    store, setpool, plan = env
    setpool([line("AAA")])
    fake = IntVolumeYahoo()
    dates = bdays(fake.start, fake.end)
    splits = [(dates[50], 2.0), (dates[120], 0.9535)]
    fake.splits["AAA"] = splits
    log = UP.run(plan(), fetch=fake)
    assert log["AAA"].startswith("至 "), log["AAA"]
    a = pd.read_csv(store / "aggs" / "AAA.csv", dtype={"date": str})
    assert list(a.date) == dates
    assert np.allclose(a.volume.to_numpy(), _want_volume(dates, splits), rtol=0, atol=1e-6)
    assert np.allclose(a.close.to_numpy(), walk("AAA", len(dates)), rtol=0, atol=1e-9)
    assert np.allclose(SD.load_tr(store, "AAA")["volume"].to_numpy(), _want_volume(dates, splits), rtol=0, atol=1e-6)
    # 无拆股的组：成交量仍写成整数文本
    spy = (store / "aggs" / "SPY.csv").read_text(encoding="utf-8").splitlines()
    assert spy[1].split(",")[5] == "1001"


def test_fix5_incremental_split_in_window_old_int_rows_unchanged_values(env):
    """已有 int 成交量历史；增量窗口内出现 2:1 拆股 → 不失败；整表重写后旧行数值不变（文本可能变为 1001.0），新行按规则还原。"""
    store, setpool, plan = env
    setpool([line("AAA")])
    fake = IntVolumeYahoo()
    dates = bdays(fake.start, fake.end)
    UP.run(plan(), fetch=fake)                                   # 无拆股的初始化：成交量为整数文本
    cut = dates[-10]
    _truncate_group_files(store, cut)
    old = pd.read_csv(store / "aggs" / "AAA.csv", dtype={"date": str})
    assert old.volume.dtype == np.int64
    splits = [(dates[-5], 2.0)]
    fake.splits["AAA"] = splits
    log = UP.run(plan("incremental"), fetch=fake)
    assert log["AAA"].startswith("至 "), log["AAA"]
    a = pd.read_csv(store / "aggs" / "AAA.csv", dtype={"date": str})
    assert list(a.date) == dates
    n_old = len(old)
    assert np.array_equal(a.volume.to_numpy()[:n_old], old.volume.to_numpy().astype("float64"))   # 旧行数值不变
    want_new = np.array([float(1001 + 2 * i) / (2.0 if d < dates[-5] else 1.0)
                         for i, d in enumerate(dates)])[n_old:]
    assert np.allclose(a.volume.to_numpy()[n_old:], want_new, rtol=0, atol=1e-9)
    assert np.allclose(a.close.to_numpy(), walk("AAA", len(dates)), rtol=0, atol=1e-9)
    sp = pd.read_csv(store / "splits" / "AAA.csv", dtype={"execution_date": str})
    assert (sp.execution_date[0], sp.split_from[0], sp.split_to[0]) == (dates[-5], 1, 2.0)
