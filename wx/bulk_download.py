"""One-off bulk download for full-market breadth (all US stocks), resumable.
  python -m wx.bulk_download grouped 2008-01-01      # one request per trading day: every US stock's daily bar (unadjusted)
  python -m wx.bulk_download splits                  # all split records (paginated)
  python -m wx.bulk_download dividends               # all cash dividends incl. special (paginated)
  python -m wx.bulk_download tickers_pit 2008-01-01  # point-in-time common-stock lists, monthly (ticker -> FIGI on that date)
  python -m wx.bulk_download crypto X:BTCUSD 2014-01-01   # hourly bars (UTC), to sample BTC exactly at US open/close
  python -m wx.bulk_download tickers                 # all common-stock tickers, active and delisted
  python -m wx.bulk_download details                 # SIC code etc. for tickers that were ever liquid (run after grouped+tickers)
  python -m wx.bulk_download details_pit_fill REQ.csv  # point-in-time details for (ticker, as_of) pairs -> ticker_details_pit_fill.jsonl
Output under STORE/market/. Re-running skips files that already exist. Never writes the merged folder.
Uses the same .env, host allow-list, header auth and no-redirect rules as wx.update."""
import sys, os, json, time, threading, urllib.parse, datetime as dt
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
from . import config as C
from .update import env, Massive, atomic_write

OUT = C.STORE / "market"

def _grouped_day(m, d):
    p = OUT / "grouped" / str(d.year) / f"{d}.csv.gz"
    j = m.js(f"/v2/aggs/grouped/locale/us/market/stocks/{d}?adjusted=false&include_otc=false")
    res = j.get("results") or []
    p.parent.mkdir(parents=True, exist_ok=True)
    if not res:
        (p.parent / f"{d}.holiday").write_text("empty"); return "empty"
    df = pd.DataFrame(res).rename(columns={"T": "ticker", "o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "vw": "vwap", "n": "transactions"})
    keep = [c for c in ["ticker", "open", "high", "low", "close", "volume", "vwap", "transactions"] if c in df.columns]
    tmp = p.with_name(p.name + f".{threading.get_ident()}.tmp"); df[keep].to_csv(tmp, index=False, compression="gzip"); os.replace(tmp, p)
    return "ok"

def grouped(start, workers=None):
    """Parallel, resumable. WX_WORKERS sets concurrency (default 6). A failed day is reported and retried on the next run."""
    workers = int(workers or os.environ.get("WX_WORKERS", "6"))
    m = Massive(env()); d = dt.date.fromisoformat(start); end = dt.date.today() - dt.timedelta(days=1)
    todo = []
    while d <= end:
        if d.weekday() < 5:
            p = OUT / "grouped" / str(d.year) / f"{d}.csv.gz"
            if not p.exists() and not (p.parent / f"{d}.holiday").exists(): todo.append(d)
        d += dt.timedelta(days=1)
    print(f"待下载 {len(todo)} 天，并发 {workers}", flush=True)
    cnt = {"ok": 0, "empty": 0, "fail": 0}; t0 = time.time(); failed = []
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_grouped_day, m, x): x for x in todo}
        for i, f in enumerate(as_completed(futs), 1):
            try: cnt[f.result()] += 1
            except Exception as e: cnt["fail"] += 1; failed.append(futs[f]); print("失败", futs[f], type(e).__name__, flush=True)
            if i % 25 == 0 or i == len(todo):
                el = time.time() - t0; eta = el / i * (len(todo) - i)
                print(f"{i}/{len(todo)}  ok {cnt['ok']} 休市 {cnt['empty']} 失败 {cnt['fail']}  已用 {el/60:.0f} 分  预计还需 {eta/60:.0f} 分", flush=True)
    print("done", cnt)
    if failed: print("有失败的日期，重新运行同一命令即可补齐"); sys.exit(1)

def splits():
    m = Massive(env())
    rows = m.paged("/v3/reference/splits?limit=1000&order=asc&sort=execution_date")
    df = pd.DataFrame(rows)
    atomic_write(OUT / "splits_all.csv", df.to_csv(index=False)); print("splits", len(df))

def _div_year(m, y):
    p = OUT / "dividends" / f"{y}.csv"
    rows = m.paged(f"/v3/reference/dividends?ex_dividend_date.gte={y}-01-01&ex_dividend_date.lte={y}-12-31"
                   f"&limit=1000&order=asc&sort=ex_dividend_date")
    df = pd.DataFrame(rows)
    if len(df) and (df.ex_dividend_date.str[:4] != str(y)).any(): raise RuntimeError(f"{y}: 返回了其他年份的记录")
    atomic_write(p, df.to_csv(index=False)); return len(df)

def dividends(start_year=2007, workers=None):
    """All dividend records, one resumable file per ex-dividend year (a hang only loses one year).
    Needed so large special dividends are not mistaken for MA breaks."""
    workers = int(workers or os.environ.get("WX_WORKERS", "4"))
    m = Massive(env()); years = [y for y in range(int(start_year), dt.date.today().year + 2)
                                 if not (OUT / "dividends" / f"{y}.csv").exists()]
    print(f"待下载 {len(years)} 个年份，并发 {workers}", flush=True); fails = 0
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_div_year, m, y): y for y in years}
        for f in as_completed(futs):
            try: print(f"{futs[f]} 完成 {f.result()} 条", flush=True)
            except Exception as e: fails += 1; print("失败", futs[f], type(e).__name__, str(e)[:80], flush=True)
    if fails: print("有失败的年份，重新运行同一命令即可补齐"); sys.exit(1)
    parts = [pd.read_csv(f) for f in sorted((OUT / "dividends").glob("*.csv"))]
    allr = pd.concat(parts, ignore_index=True)
    atomic_write(OUT / "dividends_all.csv", allr.to_csv(index=False)); print("dividends 合计", len(allr))

def _pit_month(m, d):
    p = OUT / "tickers_pit" / f"{d}.csv"
    rows = m.paged(f"/v3/reference/tickers?market=stocks&type=CS&date={d}&limit=1000")
    cols = ["ticker", "name", "type", "active", "primary_exchange", "composite_figi", "share_class_figi", "cik", "list_date", "delisted_utc"]
    df = pd.DataFrame(rows).reindex(columns=cols)
    if len(df) < 1000: raise RuntimeError(f"{d}: only {len(df)} tickers, refusing to save")
    atomic_write(p, df.to_csv(index=False)); return len(df)

def tickers_pit(start, workers=None):
    """Monthly snapshots of which common stocks existed on that date, with FIGI identity.
    Used to (a) keep only common stocks, (b) link renamed tickers (same FIGI), (c) split reused tickers (FIGI changes)."""
    workers = int(workers or os.environ.get("WX_WORKERS", "6"))
    m = Massive(env()); d = dt.date.fromisoformat(start).replace(day=1); today = dt.date.today(); todo = []
    while d <= today:
        x = d
        while x.weekday() >= 5: x += dt.timedelta(days=1)
        if not (OUT / "tickers_pit" / f"{x}.csv").exists(): todo.append(x)
        d = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
    print(f"待下载 {len(todo)} 个月度快照，并发 {workers}", flush=True); fails = 0
    with ThreadPoolExecutor(workers) as ex:
        futs = {ex.submit(_pit_month, m, x): x for x in todo}
        for i, f in enumerate(as_completed(futs), 1):
            try: n = f.result(); print(f"{i}/{len(todo)} {futs[f]} {n} 只", flush=True)
            except Exception as e: fails += 1; print("失败", futs[f], type(e).__name__, str(e)[:80], flush=True)
    print("done, 失败", fails)
    if fails: sys.exit(1)

def crypto(sym="X:BTCUSD", start="2014-01-01"):
    """Hourly bars, one request per calendar year (< 50000 rows each). Output: market/crypto/<sym>_1h.csv (t = bar start, UTC)."""
    m = Massive(env()); y0 = int(start[:4]); y1 = dt.date.today().year; parts = []
    for y in range(y0, y1 + 1):
        a = max(dt.date(y, 1, 1), dt.date.fromisoformat(start)); b = min(dt.date(y, 12, 31), dt.date.today())
        rows = m.paged(f"/v2/aggs/ticker/{sym}/range/1/hour/{a}/{b}?adjusted=true&sort=asc&limit=50000")
        print(y, len(rows), flush=True)
        if rows: parts.append(pd.DataFrame(rows))
    if not parts: sys.exit(f"{sym}: no data returned (plan may not include crypto)")
    df = pd.concat(parts).drop_duplicates("t").sort_values("t")
    df["time_utc"] = pd.to_datetime(df.t, unit="ms", utc=True).dt.strftime("%Y-%m-%d %H:%M")
    df = df.rename(columns={"o": "open", "h": "high", "l": "low", "c": "close", "v": "volume", "vw": "vwap", "n": "transactions"})
    cols = [c for c in ["time_utc", "open", "high", "low", "close", "volume", "vwap", "transactions"] if c in df.columns]
    atomic_write(OUT / "crypto" / f"{sym.replace(':', '_')}_1h.csv", df[cols].to_csv(index=False)); print(sym, len(df), "hours", df.time_utc.iloc[0], "->", df.time_utc.iloc[-1])

def _read_codes(path, **kw):
    """Ticker codes must stay strings: 'NA' (Nano Labs), 'TRUE' (TrueCar), 'NAN' are real tickers."""
    return pd.read_csv(path, dtype={"ticker": str}, keep_default_na=False, na_values=[""], **kw)

def tickers():
    """All stock-market tickers of every type (CS, ETF, ADRC, PFD, WARRANT, UNIT, ...), active and delisted.
    Non-CS types are used to EXCLUDE funds/ADRs/preferreds from the universe; the point-in-time snapshots
    are incomplete before ~2016 (e.g. AAPL missing in 2012), so they cannot be the only filter."""
    m = Massive(env()); allr = []
    for active in ("true", "false"):
        rows = m.paged(f"/v3/reference/tickers?market=stocks&active={active}&limit=1000")
        allr += rows; print("active", active, len(rows), flush=True)
    df = pd.DataFrame(allr)
    atomic_write(OUT / "tickers_all.csv", df.to_csv(index=False))
    print("tickers", len(df), df["type"].value_counts().head(12).to_dict())
    atomic_write(OUT / "tickers_cs.csv", df[df["type"] == "CS"].to_csv(index=False))

def details(min_dollar_vol=5e6):
    """SIC codes for tickers that were ever liquid and are not a known non-common-stock type."""
    m = Massive(env())
    src = OUT / ("tickers_all.csv" if (OUT / "tickers_all.csv").exists() else "tickers_cs.csv")
    tk = _read_codes(src)
    noncs = set(tk.ticker[tk["type"] != "CS"]) - set(tk.ticker[tk["type"] == "CS"]) if "type" in tk else set()
    files = sorted((OUT / "grouped").rglob("*.csv.gz"))
    liquid = set()
    for f in files[::5]:  # sample every 5th day is enough to find ever-liquid names
        g = _read_codes(f, usecols=["ticker", "close", "volume"])
        liquid |= set(g.ticker[(g.close * g.volume) >= min_dollar_vol].dropna())
    want = sorted(t for t in liquid - noncs if isinstance(t, str) and not any(c.islower() for c in t) and not t.endswith((".WS", ".U", ".W")))
    print(f"曾有流动性的代码 {len(liquid)}，排除已知非普通股后待查 {len(want)}", flush=True)
    p = OUT / "ticker_details.jsonl"; done = set()
    if p.exists():
        for line in open(p, encoding="utf-8"): done.add(json.loads(line)["ticker_query"])
    todo = [t for t in want if t not in done]; print(f"已有 {len(done)}，本次 {len(todo)}", flush=True)
    lock = threading.Lock()
    def one(t):
        try: j = m.js(f"/v3/reference/tickers/{urllib.parse.quote(t, safe='')}").get("results") or {}
        except Exception as ex: j = {"error": type(ex).__name__}
        keep = {k: j.get(k) for k in ["ticker", "name", "sic_code", "sic_description", "primary_exchange", "list_date", "delisted_utc", "composite_figi", "share_class_figi", "type", "active", "error"]}
        keep["ticker_query"] = t
        with lock:
            with open(p, "a", encoding="utf-8") as fh: fh.write(json.dumps(keep, ensure_ascii=False) + "\n")
    with ThreadPoolExecutor(int(os.environ.get("WX_WORKERS", "6"))) as ex:
        for i, _ in enumerate(as_completed([ex.submit(one, t) for t in todo]), 1):
            if i % 200 == 0: print("details", i, "/", len(todo), flush=True)
    print("details done", len(want))

def details_pit_fill(request_csv):
    """Point-in-time ticker details for (ticker, as_of) pairs listed in request_csv (columns ticker, as_of).
    Writes market/ticker_details_pit_fill.jsonl (new file, append-only, resumable); the original
    ticker_details_pit.jsonl is never modified. Same record fields as ticker_details_pit.jsonl."""
    import urllib.parse
    m = Massive(env())
    req = pd.read_csv(request_csv, dtype=str, keep_default_na=False)[["ticker", "as_of"]].drop_duplicates()
    p = OUT / "ticker_details_pit_fill.jsonl"; done = set()
    if p.exists():
        for line in open(p, encoding="utf-8"):
            r = json.loads(line); done.add((r["ticker_query"], r["as_of"]))
    fields = ["ticker", "name", "sic_code", "sic_description", "cik", "composite_figi", "type", "active",
              "list_date", "delisted_utc"]
    n = 0
    with open(p, "a", encoding="utf-8") as fh:
        for t, d in req.itertuples(index=False):
            if (t, d) in done: continue
            try:
                j = m.js(f"/v3/reference/tickers/{urllib.parse.quote(t, safe='')}?date={d}").get("results") or {}
                err = None
            except Exception as ex:
                j, err = {}, type(ex).__name__
            keep = {k: j.get(k) for k in fields}
            keep.update(error=err, ticker_query=t, as_of=d, source="fill:segment_end")
            fh.write(json.dumps(keep, ensure_ascii=False) + "\n"); fh.flush()
            n += 1; time.sleep(0.2)
            if n % 50 == 0: print("details_pit_fill", n, "/", len(req), flush=True)
    print("details_pit_fill done", n, "new;", len(req), "requested")

def details_pit():
    """Retry tickers whose current details failed (mostly delisted), asking for details AS OF the last day
    the ticker traded (Ticker Overview supports ?date=). Gives SIC for many delisted companies."""
    m = Massive(env()); p = OUT / "ticker_details.jsonl"
    rows = [json.loads(l) for l in open(p, encoding="utf-8")]
    failed = sorted({r["ticker_query"] for r in rows if r.get("error") or not r.get("sic_code")})
    lastp = OUT / "last_seen.csv"
    if lastp.exists(): last = _read_codes(lastp).set_index("ticker").last_date.to_dict()
    else:
        last = {}
        for f in sorted((OUT / "grouped").rglob("*.csv.gz")):
            d = f.name[:10]
            for t in _read_codes(f, usecols=["ticker"]).ticker.dropna(): last[t] = d
        atomic_write(lastp, pd.DataFrame({"ticker": list(last), "last_date": list(last.values())}).to_csv(index=False))
    q = OUT / "ticker_details_pit.jsonl"; done = set()
    if q.exists():
        for line in open(q, encoding="utf-8"): done.add(json.loads(line)["ticker_query"])
    todo = [t for t in failed if t in last and t not in done]
    print(f"无行业代码的 {len(failed)} 个，本次按最后交易日查询 {len(todo)} 个", flush=True)
    lock = threading.Lock()
    def one(t):
        d = last[t]
        try: j = m.js(f"/v3/reference/tickers/{urllib.parse.quote(t, safe='')}?date={d}").get("results") or {}
        except Exception as ex: j = {"error": f"{type(ex).__name__} {getattr(ex, 'code', '')}".strip()}
        keep = {k: j.get(k) for k in ["ticker", "name", "sic_code", "sic_description", "cik", "composite_figi", "type", "active", "list_date", "delisted_utc", "error"]}
        keep["ticker_query"] = t; keep["as_of"] = d
        with lock:
            with open(q, "a", encoding="utf-8") as fh: fh.write(json.dumps(keep, ensure_ascii=False) + "\n")
    with ThreadPoolExecutor(int(os.environ.get("WX_WORKERS", "6"))) as ex:
        for i, _ in enumerate(as_completed([ex.submit(one, t) for t in todo]), 1):
            if i % 200 == 0: print("details_pit", i, "/", len(todo), flush=True)
    rr = [json.loads(l) for l in open(q, encoding="utf-8")]
    print("details_pit done，有行业代码", sum(1 for r in rr if r.get("sic_code")), "/", len(rr))

if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "details_pit_fill": details_pit_fill(sys.argv[2]); sys.exit(0)
    if cmd == "grouped": grouped(sys.argv[2] if len(sys.argv) > 2 else "2008-01-01")
    elif cmd == "splits": splits()
    elif cmd == "dividends": dividends()
    elif cmd == "tickers_pit": tickers_pit(sys.argv[2] if len(sys.argv) > 2 else "2008-01-01")
    elif cmd == "crypto": crypto(*(sys.argv[2:4]))
    elif cmd == "tickers": tickers()
    elif cmd == "details": details()
    elif cmd == "details_pit": details_pit()
