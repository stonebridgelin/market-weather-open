"""M10 V1–V5。合成响应，按手定日期、字节与首值核对真实快照及索引。"""
import datetime as dt
import hashlib
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pandas as pd
import pytest

from fwd import daily, sources
from fwd.cal import Calendar
from fwd.config import load_params
from fwd.store import SnapshotIndex, Store
from fwd.timeutil import FakeClock, at_et

HEAD = b"observation_date,BAMLH0A0HYM2\n"
DAY = "2026-12-10"
T = int(dt.datetime(2026, 12, 10, 15, tzinfo=dt.timezone.utc).timestamp())


def yahoo(ts, close, name="spx", rmt=T + 7 * 3600):
    meta = {"symbol": "^GSPC" if name == "spx" else "^VIX", "regularMarketTime": rmt}
    return json.dumps({"chart": {"result": [{"meta": meta, "timestamp": ts,
                       "indicators": {"quote": [{"close": close}]}}]}}).encode()


def freeze(name, bodies, day=DAY):
    params = load_params()
    params["sources"] = {name: params["sources"][name]}
    env = SimpleNamespace(params=params)
    clock = FakeClock(at_et(day, f"18:{30-len(bodies)}:00"))
    responses = iter(bodies)

    def get(url, timeout):
        header = clock.now().astimezone(dt.timezone.utc).strftime("%a, %d %b %Y %H:%M:%S GMT")
        return 200, {"date": header}, next(responses)

    return env, daily.freeze_snapshot(env, clock, get, Calendar.load(), day, lambda msg: None)


def old(name):
    if name == "oas":
        return HEAD + b"2026-12-07,3\n2026-12-08,4\n"
    return yahoo([T-172800, T-86400], [6000, 6050] if name == "spx" else [16, 17], name)


def kept(tmp_path, name, bad, result="bad_content"):
    first = old(name)
    env, snap = freeze(name, [first, bad])
    assert [e["result"] for e in snap["events"]] == ["ok", result]
    assert not snap["done"]
    item = snap["cand"][name]
    assert item["body"] == first
    assert item["received_at"] == item["http_date"] == at_et(DAY, "18:28:00")
    assert (item["received_mono"], item["received_seq"]) == (1000, 1)
    assert item["series"].tolist() == {"oas": [3, 4], "spx": [6000, 6050], "vix": [16, 17]}[name]
    idx = SnapshotIndex(tmp_path)
    daily.save_snapshot(env, idx, DAY, snap)
    rec, = [json.loads(line) for line in Path(idx.path).read_bytes().splitlines()]
    assert rec["sha256"] == hashlib.sha256(first).hexdigest()
    assert rec["received_at"] == "2026-12-10T18:28:00.000000-05:00"
    assert (Path(idx.dir)/rec["file"]).read_bytes() == first
    assert len(list((Path(idx.dir)/DAY).iterdir())) == 1
    return snap, idx


def fred_bad():
    yield from [b"", HEAD, HEAD+b"2026-12-08,.\n2026-12-09,\n", HEAD+b"2026-09-25,3\n",
                b"\n"+HEAD, b"date,X\n", HEAD.strip()+b",x\n", b"date,date\n", b"\xff"]
    good = HEAD + b"2026-12-08,4\n"
    for row in ['2026-12-09,"3.10', '2026-12-09,"3.10\n2026-12-10,4',
                '2026-12-09,"3.10\n"', '2026-12-09,"3.10"abc', '\n2026-12-09,3',
                '2026-12-09', '2026-12-09,.,', ',', '2026-12-08,5']:
        yield good + row.encode()
    for day in ("2026-1-5", "20260105", "2026-02-29", "2026-04-31", "2026-13-01"):
        for value in (".", "3"):
            yield good + f"{day},{value}".encode()
    for day in ("2026-09-24", "2026-12-09"):
        for value in ("NaN", "Inf", "-Inf", "abc"):
            yield good + f"{day},{value}".encode()
    for a, b in [(".", "3"), ("3", "."), ("", "3"), ("3", "")]:
        yield good + f"2026-12-09,{a}\n2026-12-09,{b}".encode()


@pytest.mark.parametrize("bad", list(fred_bad()))
def test_fred_reject(tmp_path, bad):
    kept(tmp_path, "oas", bad)
    with pytest.raises(sources.SourceError):
        sources.sanity("oas", sources.parse_fred(bad), since="2026-09-25")


@pytest.mark.parametrize("bom", [b"", b"\xef\xbb\xbf"])
def test_fred_sorted_missing_and_duplicate(bom):
    data = bom + HEAD + b'2026-12-10,.\n"2026-12-09","3.10"\n2026-12-09,3.1\n2026-12-10,.\n2026-12-08,4\n\n \t\n'
    series = sources.parse_fred(data)
    assert list(series.items()) == [(pd.Timestamp("2026-12-08"), 4), (pd.Timestamp("2026-12-09"), 3.1)]
    assert sources.parse_fred(b"BAMLH0A0HYM2, DaTE \n3,2026-12-09").tolist() == [3]


@pytest.mark.parametrize("name", ["spx", "vix"])
@pytest.mark.parametrize("ts,close", [
    ([], []), ([T], [None]), ([T], []), ([T], "3"), (None, []), ({}, []),
    ([T, T], [1, 2]), ([T, T], [1, None]), ([True], [None]), (["1"], [2]),
    ([10**400], [None]), ([1e30], [None]), ([float("inf")], [2]),
    ([T], [float("nan")]), ([T], [float("inf")]), ([T], [True]), ([T], ["6000"]),
])
def test_yahoo_reject(tmp_path, name, ts, close):
    bad = yahoo(ts, close, name)
    kept(tmp_path, name, bad)
    with pytest.raises(sources.SourceError):
        sources.sanity(name, sources.parse_yahoo(bad, name))


@pytest.mark.parametrize("bad", [b"\xff", b"{", b"[]", b'{"chart":1}', b'{"chart":{"result":[1]}}'])
def test_bad_structure(tmp_path, bad):
    kept(tmp_path, "spx", bad)
    with pytest.raises(sources.SourceError):
        sources.parse_yahoo(bad, "spx")


@pytest.mark.parametrize("suffix,want", [([], 6000), ([(T+2, None)], 6000), ([(T+1, 6050)], 6050)])
def test_spx_order(suffix, want):
    ts, close = zip(*([(T+1, 6050), (T, 6000)] + suffix))
    assert sources.parse_yahoo(yahoo(ts, close), "spx").tolist() == [want]


@pytest.mark.parametrize("row", [b'12/10/2026,"17', b"12/10/2026,inf", b"12/09/2026,18", b"13/30/2026,18"])
def test_archived_cboe(row):
    with pytest.raises(sources.SourceError):
        sources.parse_cboe(b"DATE,CLOSE\n12/09/2026,17\n" + row)


@pytest.mark.parametrize("body", [b"2026-12-09,5", b"2026-12-07,3", b"2026-12-07,3\n2026-12-09,5"])
def test_degraded(tmp_path, body):
    snap, _ = kept(tmp_path, "oas", HEAD + body, "degraded_kept_prev")
    assert snap["events"][-1]["missing_count"] >= 1 and snap["events"][-1]["missing_sample"]


def test_upgrade_and_no_candidate(tmp_path):
    full = old("oas") + b"2026-12-09,5"
    _, snap = freeze("oas", [old("oas"), HEAD+b"2026-12-09,5", full])
    assert [e["result"] for e in snap["events"]] == ["ok", "degraded_kept_prev", "ok"]
    assert snap["done"] == {"oas"} and snap["cand"]["oas"]["body"] == full
    env, snap = freeze("oas", [HEAD])
    idx = SnapshotIndex(tmp_path)
    assert not snap["cand"] and not snap["done"]
    assert daily.save_snapshot(env, idx, DAY, snap) == [] and not Path(idx.path).exists()


@pytest.mark.parametrize("name,value", [("spx", 6100), ("vix", 18), ("oas", 5)])
def test_future_never_first(tmp_path, name, value):
    def response(last):
        if name == "oas":
            return old(name) + f"2026-12-09,4\n2026-12-10,4\n2026-12-11,{last}".encode()
        return yahoo([T-172800, T-86400, T, T+86400],
                     [value-2, value-1, value, last], name, T+86400+25200)
    _, idx = kept(tmp_path, name, response(value))
    env, snap = freeze(name, [response(value+1)], "2026-12-11")
    daily.save_snapshot(env, idx, "2026-12-11", snap)
    series, _ = Store({}, idx, "2026-09-25").first_seen(name)
    assert series[pd.Timestamp("2026-12-11")] == value+1


def test_programming_error_propagates():
    proc = subprocess.run([sys.executable, "-B", "-c", """
from fwd.tests.test_m10_sources_guard import freeze, daily
def broken(*args):
    raise TypeError("m10-program")
daily.parse_body = broken
freeze("oas", [b"bad"])
"""], capture_output=True)
    assert proc.returncode != 0 and b"TypeError: m10-program" in proc.stderr


@pytest.mark.parametrize("name,low,high", [("spx", 500, 50000), ("vix", 5, 150), ("oas", .5, 30)])
def test_limits(name, low, high):
    series = pd.Series([0., low, high], index=pd.to_datetime(["2026-09-25", "2026-09-28", "2026-09-29"]))
    sources.sanity(name, series, since="2026-09-25")
    with pytest.raises(sources.SourceError):
        sources.sanity(name, series)
    for value in (low-.1, high+.1):
        series.iloc[1] = value
        with pytest.raises(sources.SourceError):
            sources.sanity(name, series, since="2026-09-25")
