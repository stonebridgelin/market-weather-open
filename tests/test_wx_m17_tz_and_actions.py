"""M17 离线验收。日期、价格、成交量及现金预期由合成输入手算。"""
import csv
import datetime as dt
import hashlib
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest
import yfinance as yf

from stocks import update as stocks
from stocks_synth import write_group
from wx import config, source_yahoo as yahoo, update
from test_stocks_job import SProj
from test_wx_job import Proj

ROOT = Path(__file__).resolve().parents[1]
ET = ZoneInfo("America/New_York")
DAYS = ["2026-05-04", "2026-05-05"]
NOW = dt.datetime(2026, 5, 5, 17, tzinfo=ET)


@pytest.fixture
def history(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "STORE", tmp_path / "store")
    monkeypatch.setattr(config, "SEED_MERGED", tmp_path / "seed")
    rows = pd.DataFrame({"Open": [10., 10.], "High": [11., 11.], "Low": [9., 9.], "Close": [10., 10.],
                         "Volume": [300., 300.], "Dividends": [.5, .5], "Stock Splits": [0., 2.]},
                        index=pd.DatetimeIndex(DAYS, tz=ET))
    calls = []

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def history(self, **kwargs):
            calls.append(kwargs)
            return rows.copy()

    monkeypatch.setattr(yf, "Ticker", Ticker)
    return rows, calls


def read(kind):
    with (config.STORE / kind / "SPY.csv").open(encoding="utf-8") as stream:
        return list(csv.DictReader(stream))


def snapshot():
    return {p: p.read_bytes() for p in config.STORE.rglob("*") if p.is_file()}


@pytest.mark.parametrize("utc, end, count", [
    ("2026-05-05T19:00:00+00:00", "2026-05-06", 1),
    ("2026-05-05T21:00:00+00:00", "2026-05-06", 2),
    ("2026-05-06T03:59:59+00:00", "2026-05-06", 2),
    ("2026-05-06T04:00:00+00:00", "2026-05-07", 2),
])
def test_et_exclusive_end_and_gate(history, monkeypatch, utc, end, count):
    rows, calls = history
    rows["Stock Splits"] = 0.
    with monkeypatch.context() as patch:
        patch.setenv("TZ", "Etc/GMT+7")
        time.tzset()
        try:
            bars, _, cash = yahoo.fetch("SPY", DAYS[0], now=dt.datetime.fromisoformat(utc))
        finally:
            patch.undo()
            time.tzset()
    assert calls[0]["end"] == end
    assert bars.date.tolist() == cash.ex_dividend_date.tolist() == DAYS[:count]


@pytest.mark.parametrize("value", [None, "2026-05-01"])
def test_invalid_request_before_download(history, value):
    with pytest.raises(ValueError):
        yahoo.fetch("SPY", DAYS[0], end=value, now=NOW if value else NOW.replace(tzinfo=None))
    assert not history[1]


@pytest.mark.parametrize("when, closed", [("14:00:00", False), ("16:14:59", False), ("16:15:00", True)])
@pytest.mark.parametrize("mode", ["init", "incremental", "etf"])
def test_today_split_restored_before_trimming(history, when, closed, mode):
    now = dt.datetime.combine(NOW.date(), dt.time.fromisoformat(when), ET)
    log = {}
    if mode == "init":
        stocks.init_download(config.STORE, "SPY", DAYS[0], yahoo.fetch, log, now=now)
    else:
        write_group(config.STORE, "SPY", ["2026-05-01"], [20.])
        rows, _ = history
        rows.loc[pd.Timestamp("2026-05-01", tz=ET)] = [10., 11., 9., 10., 300., 0., 0.]
        if mode == "incremental":
            stocks.incremental_update(config.STORE, "SPY", yahoo.fetch, log, now=now)
        else:
            update.update_etf_yahoo("SPY", log, now=now)
    bars = [row for row in read("aggs") if row["date"] >= DAYS[0]]
    assert [row["date"] for row in bars] == (DAYS if closed else DAYS[:1])
    assert float(bars[0]["close"]) == 20 and float(bars[0]["volume"]) == 150
    assert [float(d["cash_amount"]) for d in read("dividends")] == ([1., .5] if closed else [1.])
    assert [s["execution_date"] for s in read("splits")] == ([DAYS[1]] if closed else [])
    if closed:
        assert float(bars[1]["close"]) == 10 and float(bars[1]["volume"]) == 300


@pytest.mark.parametrize("field,value", [
    ("Close", 0.), ("Close", -1.), ("Close", 12.), ("Low", float("nan")), ("High", float("inf")),
    ("High", 8.), ("Volume", -1.), ("Volume", float("inf")), ("Open", 12.), ("Dividends", float("nan")),
    ("Stock Splits", -1.), ("Stock Splits", float("inf")), ("date", "2026-05-06"), ("date", None),
    ("date", DAYS[0]),
])
def test_bad_row_even_before_close_does_not_copy_seed(history, field, value):
    write_group(config.SEED_MERGED, "SPY", DAYS[:1], [20.])
    rows, _ = history
    if field == "date":
        rows.index = pd.DatetimeIndex([DAYS[0], value], tz=ET)
    else:
        rows.iloc[1, rows.columns.get_loc(field)] = value
    with pytest.raises(ValueError):
        update.update_etf_yahoo("SPY", {}, NOW.replace(hour=14))
    assert not snapshot()


@pytest.mark.parametrize("opening,low,high,close", [
    pytest.param(100.65, 90., 100., 100., id="above-065"),
    pytest.param(101., 90., 100., 95., id="above-100"),
    pytest.param(99.58, 100., 110., 100., id="below-042"),
    pytest.param(99., 100., 110., 105., id="below-100"),
    pytest.param(10.5545, 10.30, 10.45, 10.40, id="float-upper"),
    pytest.param(10.197, 10.30, 10.45, 10.40, id="float-lower"),
    pytest.param(101.0000001005, 100., 100., 100., id="relative-margin"),
    pytest.param(.4949999991, .5, .5, .5, id="absolute-margin"),
])
def test_m17_open_accepted(opening, low, high, close):
    bars = pd.DataFrame([dict(open=opening, low=low, high=high, close=close, volume=0.)])
    yahoo._check_bars(bars)
    assert bars.open.tolist() == [opening]


@pytest.mark.parametrize("changes,message", [
    pytest.param({"open": 101.01}, "开盘价超出高低价容差", id="above-101"),
    pytest.param({"open": 98.99}, "开盘价超出高低价容差", id="below-101"),
    pytest.param({"open": 101.000000102}, "开盘价超出高低价容差", id="upper-past-margin"),
    pytest.param({"open": 98.9999999005}, "开盘价超出高低价容差", id="lower-past-margin"),
    pytest.param({"close": 100.01}, "收盘价超出高低价范围", id="close-above"),
    pytest.param({"close": 99.99}, "收盘价超出高低价范围", id="close-below"),
    pytest.param({"close": 100.000000001, "open": 102.}, "收盘价超出高低价范围", id="close-first"),
    pytest.param({"close": 99.999999999}, "收盘价超出高低价范围", id="close-strict"),
    pytest.param({"high": 99.999999999, "open": 102.}, "最高价低于最低价", id="high-low-first"),
    pytest.param({"open": 0.}, "open 数值无效", id="zero-price"),
    pytest.param({"close": -1.}, "close 数值无效", id="negative-price"),
    pytest.param({"volume": -1.}, "volume 数值无效", id="negative-volume"),
])
def test_m17_bar_rejected(changes, message):
    row = dict(open=100., low=100., high=100., close=100., volume=1.)
    with pytest.raises(ValueError) as error:
        yahoo._check_bars(pd.DataFrame([row | changes]))
    assert str(error.value) == message


def test_m17_append_preserves_historical_open(history):
    write_group(config.STORE, "SPY", DAYS[:1], [20.])
    path = config.STORE / "aggs/SPY.csv"
    path.write_text("date,open,high,low,close,volume,vwap,transactions\n"
                    "2026-05-04,20.2,20,19,20,300,,\n", encoding="utf-8")
    update.update_etf_yahoo("SPY", {}, NOW)
    assert [(r["date"], float(r["open"])) for r in read("aggs")] == [
        ("2026-05-04", 20.2), ("2026-05-05", 10.)]


def test_m17_download_preserves_open_through_reverse_split(history):
    rows, _ = history
    rows["Open"] = [101., 10.5545]
    rows["High"] = [100., 10.45]
    rows["Low"] = [90., 10.]
    rows["Close"] = [95., 10.]
    rows["Stock Splits"] = [0., .1]
    stocks.init_download(config.STORE, "SPY", DAYS[0], yahoo.fetch, {}, now=NOW)
    assert [(r["date"], float(r["open"]), float(r["high"])) for r in read("aggs")] == [
        ("2026-05-04", pytest.approx(10.1, abs=2e-15), 10.), ("2026-05-05", 10.5545, 10.45)]
    assert float(read("splits")[0]["split_from"]) == 10.


def test_m17_bad_download_skips_all_writes_and_continues(history, tmp_path, monkeypatch):
    rows, _ = history
    pool = tmp_path / "pool.csv"
    pool.write_text("ticker,name,gics_sector,sector_etf,added_date,status,status_date,approval_ref\n"
                    "BAD,Bad,金融,XLF,2026-05-01,active,2026-05-01,test\n"
                    "GOOD,Good,金融,XLF,2026-05-01,active,2026-05-01,test\n", encoding="utf-8")
    for ticker in ("SPY", "BAD", "GOOD"):
        write_group(config.STORE, ticker, DAYS[:1], [20.])
    before = snapshot()
    writes = []
    write = stocks._atomic_write

    def record_write(path, text):
        writes.append(path)
        write(path, text)

    def download(self, **kwargs):
        if self.symbol == "BAD":
            return rows.assign(Open=[10., 101.01], High=[11., 100.])
        return rows.copy()

    monkeypatch.setattr(yf.Ticker, "history", download)
    monkeypatch.setattr(stocks, "_atomic_write", record_write)
    log = stocks.run({"mode": "incremental", "store": config.STORE, "universe": pool,
                      "skip": stocks.C.BENCHMARKS}, now=NOW)
    assert log["BAD"] == "失败：ValueError 开盘价超出高低价容差"
    assert not any(p.name == "BAD.csv" for p in writes)
    assert all(p.read_bytes() == data for p, data in before.items() if p.name == "BAD.csv")
    assert log["GOOD"].startswith("至 2026-05-05")
    assert pd.read_csv(config.STORE / "aggs/GOOD.csv").date.tolist() == DAYS


def test_identical_duplicate_is_idempotent(history):
    rows, _ = history
    rows.iloc[1] = rows.iloc[0]
    rows.index = pd.DatetimeIndex([DAYS[0]] * 2, tz=ET)
    bars, splits, cash = yahoo.fetch("SPY", DAYS[0], now=NOW)
    assert len(bars) == len(cash) == 1 and splits.empty


@pytest.mark.parametrize("ratio", [0., -2., float("nan"), float("inf"), 2.])
def test_invalid_or_duplicate_split(history, ratio):
    bars, splits, cash = yahoo.fetch("SPY", DAYS[0], now=NOW)
    splits["ratio"] = ratio
    if ratio == 2.:
        splits = pd.concat([splits, splits])
    with pytest.raises(ValueError):
        yahoo.unsplit(bars, splits, now=NOW)
    with pytest.raises(ValueError):
        yahoo.restore_dividend_units(cash, splits, now=NOW)


@pytest.mark.parametrize("amount", [0., -1., float("nan"), float("inf"), .5])
def test_bad_dividends(history, amount):
    _, splits, cash = yahoo.fetch("SPY", DAYS[0], now=NOW)
    cash.loc[1, "cash_amount"] = amount
    if amount == .5:
        cash.loc[1, "ex_dividend_date"] = DAYS[0]
    with pytest.raises(ValueError):
        yahoo.restore_dividend_units(cash, splits, now=NOW)


@pytest.mark.parametrize("delta,accepted", [(1e-9, True), (.05, False)])
def test_legacy_dividend_core_values_and_preserved_close(history, delta, accepted):
    write_group(config.STORE, "SPY", DAYS[:1], [20.005])
    path = config.STORE / "dividends/SPY.csv"
    path.write_text(f"ex_dividend_date,cash_amount,currency,dividend_type\n{DAYS[0]},{1 + delta},USD,CD\n")
    before = snapshot()
    if accepted:
        update.update_etf_yahoo("SPY", {}, NOW)
        assert float(read("dividends")[0]["cash_amount"]) == 1 + delta
        assert read("dividends")[0]["source"] == ""
        assert float(read("aggs")[0]["close"]) == 20.005
    else:
        with pytest.raises(ValueError):
            update.update_etf_yahoo("SPY", {}, NOW)
        assert snapshot() == before


def test_action_cannot_be_inserted_before_last_record(history):
    write_group(config.STORE, "SPY", DAYS, [20., 10.], splits=[(DAYS[1], 1., 2.)], divs=[(DAYS[1], .5)])
    before = snapshot()
    with pytest.raises(ValueError, match="只追加"):
        update.update_etf_yahoo("SPY", {}, NOW)
    assert snapshot() == before


def test_reverse_split_unit_and_volume(history):
    history[0]["Stock Splits"] = [0., .25]
    stocks.init_download(config.STORE, "SPY", DAYS[0], yahoo.fetch, {}, now=NOW)
    assert [float(r["close"]) for r in read("aggs")] == [2.5, 10.]
    assert [float(r["volume"]) for r in read("aggs")] == [1200., 300.]
    assert [float(r["cash_amount"]) for r in read("dividends")] == [.125, .5]
    assert float(read("splits")[0]["split_from"]) == 4.


def test_missing_actions_cannot_confirm_units(history):
    del history[0]["Stock Splits"]
    with pytest.raises(ValueError, match="缩放"):
        stocks.init_download(config.STORE, "SPY", DAYS[0], yahoo.fetch, {}, now=NOW)
    assert not snapshot()


def test_split_overlap_mismatch_before_writes(history):
    write_group(config.STORE, "SPY", DAYS, [20., 10.], splits=[(DAYS[1], 1., 3.)])
    before = snapshot()
    with pytest.raises(ValueError):
        update.update_etf_yahoo("SPY", {}, NOW)
    assert snapshot() == before


def test_bad_close_isolated_before_any_write(history, monkeypatch):
    write_group(config.STORE, "SPY", DAYS[:1], [21.])
    write_group(config.STORE, "QQQ", DAYS[:1], [20.])
    before = snapshot()
    monkeypatch.setattr(config, "UNITS", ["SPY", "QQQ"])
    monkeypatch.setattr(config, "EXT", {})
    monkeypatch.setenv("WX_PRICE_SOURCE", "yahoo")
    clock = yahoo.et_now
    monkeypatch.setattr(yahoo, "et_now", lambda now=None: clock(now or NOW))
    update.main()
    log = json.loads((config.STORE / "update_log.json").read_bytes())
    assert not log["SPY"].startswith("至 ") and log["QQQ"].startswith("至 ")
    assert all(p.read_bytes() == data for p, data in before.items() if p.name == "SPY.csv")


@pytest.mark.parametrize("kind", ["splits", "dividends", "aggs"])
def test_write_failure_escapes_stock_loop(history, monkeypatch, kind):
    writes = []

    def fail(path, text):
        writes.append(path.parent.name)
        if writes[-1] == kind:
            raise OSError("写入失败")

    monkeypatch.setattr(stocks, "_atomic_write", fail)
    log = {}
    with pytest.raises(OSError, match=kind):
        stocks._one(config.STORE, "SPY", "init", {"init_start": DAYS[0]}, yahoo.fetch, log, NOW)
    order = ["splits", "dividends", "aggs"]
    assert writes == order[:order.index(kind) + 1] and not log


@pytest.mark.parametrize("job", ["wx", "stocks"])
@pytest.mark.parametrize("fault", ["first_split", "same_split", "new_split"])
def test_child_write_failure_restores_group_and_keeps_evidence(tmp_path, capsys, job, fault):
    """B17-01：两个真实更新入口分别在第一次写入、同字节替换、新内容替换时失败。"""
    if job == "wx":
        project = Proj(tmp_path)
        for filename in ("source_yahoo.py", "fs_primitives.py"):
            shutil.copyfile(ROOT / "wx" / filename, project.wx / filename)
    else:
        project = SProj(tmp_path).ready()
        project.diag_file.unlink()
        write_group(project.store, "SPY", ["2026-10-29"], [10.5])
    package = project.root / job
    shutil.copyfile(ROOT / job / "update.py", package / "production.py")
    (package / "update.py").write_text("""
from . import production as update
from wx import source_yahoo, fs_primitives
import pandas as pd

fault = @FAULT@

def synthetic(symbol, start):
    previous = 5.25 if fault == "new_split" else 10.5
    prices = [previous, 5.5]
    bars = pd.DataFrame({"date": ["2026-10-29", "2026-10-30"], "open": prices, "high": prices,
                         "low": prices, "close": prices, "volume": [100, 100]})
    split = pd.DataFrame({"execution_date": ["2026-10-30"], "ratio": [2.]})
    return bars, split if fault == "new_split" else pd.DataFrame(), pd.DataFrame()

def inject(path, data):
    assert path.name == "SPY.csv"
    if path.parent.name == "splits":
        if fault == "first_split":
            raise OSError("注入首次拆股写失败")
        old = path.read_bytes()
        write(path, data)
        assert path.read_bytes() == data
        print("拆股写入同字节" if old == data else "拆股写入新内容", flush=True)
    elif path.parent.name == "dividends":
        raise OSError("注入分红写失败")
    else:
        raise AssertionError("写入顺序错误")

write = fs_primitives.atomic_write_bytes
fs_primitives.atomic_write_bytes = inject
source_yahoo.fetch = synthetic
update.update_ext = lambda *args: None
update.main()
""".replace("@FAULT@", repr(fault)), encoding="utf-8")
    old, formal = project.managed(), project.formal()
    (project.store / "update_log.json").unlink()
    capsys.readouterr()
    assert project.run() == (25 if job == "wx" else 22)
    err = capsys.readouterr().err
    assert project.managed() == old
    run = project.last_run()
    rows = [r for r in project.runs_rows() if r["run_id"] == run.name]
    output = (run / "update_output.txt").read_text(encoding="utf-8")
    if fault == "first_split":
        assert "写入 splits 失败" in output and "注入首次拆股写失败" in output
        assert "拆股写入" not in output
    else:
        assert "写入 dividends 失败" in output and "注入分红写失败" in output
        assert ("拆股写入同字节" if fault == "same_split" else "拆股写入新内容") in output
    judge, = [r for r in rows if r["step"] == "judge"]
    assert json.loads(judge["detail"])["update_exit"] == 1
    assert not (project.store / "update_log.json").exists()
    assert project.txn()["state"] == "closed"
    evidence = run / "restore_evidence/splits/SPY.csv"
    if fault == "new_split":
        assert "2026-10-30,1,2" in evidence.read_text()
        assert hashlib.sha256(evidence.read_bytes()).hexdigest() == json.loads(
            evidence.with_suffix(".csv.json").read_text())["sha256"]
        assert "splits/SPY.csv" in err
    else:
        assert not (run / "restore_evidence").exists()
    if job == "wx":
        assert project.diag()["reads"] == {k: hashlib.sha256(v).hexdigest()
                                           for k, v in old.items() if k.startswith("aggs/")}
        assert any(r["step"] == "infer" and r["result"] == "ok" for r in rows)
    else:
        assert not project.diag_file.exists() and not (run / "staging").exists()
        assert project.formal() == formal and "spy_unavailable" in err
    alarms = [r["detail"] for r in rows if r["result"] == "alarm" and "更新失败" in r["detail"]]
    assert len(alarms) == 1 and err.count(alarms[0]) == 1
    assert all(word in alarms[0] for word in ("退出码 1", "已恢复", "使用旧数据"))
    if job == "stocks":
        assert "不计算" in alarms[0]


@pytest.mark.parametrize("with_placeholder", [False, True])
def test_massive_refused_at_entry(tmp_path, with_placeholder):
    env = {"WX_PRICE_SOURCE": "massive", "WX_STORE": str(tmp_path), "WX_ENV_FILE": str(tmp_path / "absent")}
    if with_placeholder:
        env["MASSIVE_API_KEY"] = "synthetic"
    proc = subprocess.run([sys.executable, "-B", "-m", "wx.update"], cwd=ROOT, env=env,
                          text=True, capture_output=True, timeout=20)
    assert proc.returncode != 0 and "暂停使用" in proc.stderr
    assert not list(tmp_path.iterdir())
    with pytest.raises(RuntimeError, match="暂停使用"):
        update.update_etf_massive(None, "SPY", {})
