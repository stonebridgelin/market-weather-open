"""Downloads from public, key-free sources (no Massive key is ever used or sent here).
  uv run python -m wx.public_download btc 2015-01-01   # BTC-USD hourly candles from Coinbase Exchange public API
  uv run python -m wx.public_download sec_sic          # SIC industry code per CIK from SEC EDGAR (incl. delisted firms)
SEC requires a User-Agent that identifies you, e.g.  $env:WX_SEC_UA = "YourName <contact-address>"
Output under STORE/market/. Resumable; re-running skips finished parts."""
import sys, os, json, time, datetime as dt, urllib.request, urllib.parse, threading
from concurrent.futures import ThreadPoolExecutor, as_completed
import pandas as pd
from . import config as C
from .update import atomic_write, NoRedirect

OUT = C.STORE / "market"
ALLOWED = {"api.exchange.coinbase.com", "data.sec.gov"}
OPENER = urllib.request.build_opener(NoRedirect)

def fetch(url, ua, timeout=60):
    host = urllib.parse.urlsplit(url).hostname
    if host not in ALLOWED: raise RuntimeError(f"拒绝主机 {host}")
    for attempt in range(5):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": ua, "Accept": "application/json"})
            with OPENER.open(req, timeout=timeout) as r: return json.loads(r.read().decode("utf-8"))
        except urllib.error.HTTPError as e:
            if e.code == 404: return None
            if e.code in (429, 500, 502, 503, 504) and attempt < 4: time.sleep(3 * (attempt + 1)); continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, ValueError):
            if attempt < 4: time.sleep(3 * (attempt + 1)); continue
            raise

def btc(start="2015-01-01", product="BTC-USD"):
    """Coinbase Exchange candles: [time, low, high, open, close, volume], <=300 per request, hourly.
    One CSV per month so an interruption loses at most a month. Bar time = start of hour, UTC."""
    ua = "market-weather/1.0"; d = dt.datetime.fromisoformat(start).replace(day=1)
    now = dt.datetime.utcnow(); outdir = OUT / "crypto" / product; n = 0
    while d < now:
        nxt = (d.replace(day=28) + dt.timedelta(days=4)).replace(day=1)
        p = outdir / f"{d:%Y-%m}.csv"
        if not p.exists() or nxt > now:
            rows, a = [], d
            while a < min(nxt, now):
                b = min(a + dt.timedelta(hours=300), nxt, now)
                q = urllib.parse.urlencode({"granularity": 3600, "start": a.isoformat() + "Z", "end": b.isoformat() + "Z"})
                res = fetch(f"https://api.exchange.coinbase.com/products/{product}/candles?{q}", ua) or []
                rows += res; a = b; time.sleep(0.15)
            df = pd.DataFrame(rows, columns=["t", "low", "high", "open", "close", "volume"]).drop_duplicates("t").sort_values("t")
            df["time_utc"] = pd.to_datetime(df.t, unit="s", utc=True).dt.strftime("%Y-%m-%d %H:%M")
            df = df[(df.t >= d.replace(tzinfo=dt.timezone.utc).timestamp()) & (df.t < nxt.replace(tzinfo=dt.timezone.utc).timestamp())]
            atomic_write(p, df[["time_utc", "open", "high", "low", "close", "volume"]].to_csv(index=False))
            n += 1; print(f"{d:%Y-%m} {len(df)} 小时", flush=True)
        d = nxt
    parts = [pd.read_csv(f) for f in sorted(outdir.glob("*.csv"))]
    allr = pd.concat(parts).drop_duplicates("time_utc").sort_values("time_utc")
    atomic_write(OUT / "crypto" / f"{product}_1h.csv", allr.to_csv(index=False))
    print(product, len(allr), "小时", allr.time_utc.iloc[0], "->", allr.time_utc.iloc[-1])

def sec_sic():
    """SIC per CIK from SEC submissions API (covers delisted companies). SEC fair-access: <=10 requests/second
    and a User-Agent naming you (set WX_SEC_UA)."""
    ua = os.environ.get("WX_SEC_UA", "").strip()
    if "@" not in ua: sys.exit('中止：SEC 要求 User-Agent 写明身份。先运行  $env:WX_SEC_UA = "你的名字 你的邮箱"')
    tk = pd.read_csv(OUT / "tickers_all.csv", dtype={"ticker": str, "cik": str}, keep_default_na=False)
    ciks = sorted(set(c.zfill(10) for c in tk.cik[(tk["type"] == "CS") & (tk.cik != "")] if c.isdigit()))
    p = OUT / "sec_sic.jsonl"; done = set()
    if p.exists():
        for line in open(p, encoding="utf-8"): done.add(json.loads(line)["cik"])
    todo = [c for c in ciks if c not in done]; print(f"CIK {len(ciks)}，已有 {len(done)}，本次 {len(todo)}", flush=True)
    lock = threading.Lock(); gate = threading.Semaphore(1); last = [0.0]
    stop = threading.Event()
    def one(c):
        if stop.is_set(): return
        with gate:  # global pacing: 4 requests/second
            w = 0.25 - (time.time() - last[0])
            if w > 0: time.sleep(w)
            last[0] = time.time()
        try: j = fetch(f"https://data.sec.gov/submissions/CIK{c}.json", ua) or {}
        except Exception as e:
            j = {"error": f"{type(e).__name__} {getattr(e, 'code', '')}".strip()}
            print("失败", c, j["error"], flush=True)
            if getattr(e, "code", None) == 403: stop.set()
        rec = {"cik": c, "name": j.get("name"), "sic": j.get("sic"), "sicDescription": j.get("sicDescription"),
               "tickers": j.get("tickers"), "exchanges": j.get("exchanges"), "error": j.get("error")}
        with lock:
            with open(p, "a", encoding="utf-8") as fh: fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    with ThreadPoolExecutor(4) as ex:
        for i, _ in enumerate(as_completed([ex.submit(one, c) for c in todo]), 1):
            if i % 200 == 0: print("sec", i, "/", len(todo), flush=True)
    if stop.is_set(): sys.exit("SEC 返回 403（访问频率或 User-Agent 被拒），已停止。等 10 分钟后重新运行同一命令即可续传")
    print("sec_sic done")

if __name__ == "__main__":
    cmd = sys.argv[1]
    if cmd == "btc": btc(*(sys.argv[2:3]))
    elif cmd == "sec_sic": sec_sic()
    else: sys.exit(__doc__)
