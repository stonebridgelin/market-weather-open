"""计算 stocks_latest.json 与暂存日志行（设计 v1.4 第 3.1、4.2、4.3 节；不含 sector_temp，无模型、无参数）。

用法（只由 tools/stocks_job_launch_compute.py 以 python -I -B 调用）：环境变量
    STOCKS_STORE（STORE 目录）、STOCKS_OUT（暂存目录）、STOCKS_UNIVERSE（池文件）、
    STOCKS_UNIVERSE_VERSION（池版本号）、STOCKS_CA（受控公司行动文件）
写出 STOCKS_OUT/stocks_latest.json 与 STOCKS_OUT/stocks_log.csv。读源只有这三处。
"""
import csv
import datetime as dt
import hashlib
import io
import json
import os
import sys
from pathlib import Path

import pandas as pd

from . import config as C
from . import data as D
from . import features as F
from . import universe as U


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _round(v, nd):
    return None if v is None else round(v, nd)


def _bool(v):
    return None if v is None else bool(v == 1.0)


def _stock_ok(row, d, f, score, cal, bench):
    last = d.index[-1]
    out = {"date": last.strftime("%Y-%m-%d"), "close": F.value_at(d["adj_close"]),
           "temp_score": None if F.value_at(score) is None else int(F.value_at(score)),
           "temp_window_n": int(F.temp_window_counts(f).iloc[-1]),
           "temp_change_5d": F.temp_change_5d(score),
           "above_ma50": _bool(F.value_at(f["above_ma50"])), "above_ma200": _bool(F.value_at(f["above_ma200"])),
           "pct_vs_ma50": F.value_at(f["pct_ma50"]), "pct_vs_ma200": F.value_at(f["pct_ma200"]),
           "ret_22d": F.value_at(f["ret22_pct"]), "drawdown_252d": F.value_at(f["dd252_pct"])}
    spy = bench.get(C.SPY)
    out["beta_spy"] = _round(F.beta(d["ret_tr"], spy["ret_tr"], cal, last), C.BETA_DIGITS) if spy is not None else None
    etf = row["sector_etf"]
    eb = bench.get(etf) if etf else None
    out["beta_sector"] = _round(F.beta(d["ret_tr"], eb["ret_tr"], cal, last), C.BETA_DIGITS) if eb is not None else None
    return out


def summarize(stocks) -> dict:
    def counts(items):
        ok = [s for s in items if s["status"] == "ok"]
        return {"n_total": len(items), "n_ok": len(ok),
                "n_above_ma50": sum(s["above_ma50"] is True for s in ok),
                "n_above_ma200": sum(s["above_ma200"] is True for s in ok)}
    sm = counts(stocks)
    sm["dates_mixed"] = len({s["date"] for s in stocks if s["status"] == "ok"}) > 1
    sm["by_sector"] = [dict({"gics_sector": g}, **counts([s for s in stocks if s["gics_sector"] == g]))
                       for g in C.SECTOR_ORDER]
    return sm


def as_of(stocks):
    ds = [s["date"] for s in stocks if s["status"] == "ok"]
    if not ds:
        return None
    top = max(ds.count(d) for d in ds)
    return max(d for d in set(ds) if ds.count(d) == top)


def breadth_history(frames, cal, latest):
    """按交易日对齐，不沿用停牌日的值。每条均线单独统计有效数。"""
    sm = latest["summary"]
    if len(frames) < 95 or sm["dates_mixed"] or latest["as_of"] != latest["d_ref"]:
        return []
    counts = pd.DataFrame(index=cal)
    for n in (50, 200):
        flags = pd.concat([f[f"above_ma{n}"] for f in frames], axis=1).reindex(cal)
        counts[f"n_valid_ma{n}"] = flags.count(axis=1)
        counts[f"n_above_ma{n}"] = flags.sum(axis=1).astype(int)
        if (counts.iloc[-1][f"n_valid_ma{n}"] != sm["n_ok"]
                or counts.iloc[-1][f"n_above_ma{n}"] != sm[f"n_above_ma{n}"]):
            return []
    ready = counts.index[(counts.n_valid_ma50 >= 95) & (counts.n_valid_ma200 >= 95)]
    if ready.empty:
        return []
    counts = counts.loc[ready[0]:].copy()
    counts["date"] = counts.index.strftime("%Y-%m-%d")
    return counts.to_dict("records")


def build(store, universe_path, universe_version: str, ca_path, logged_at=None):
    """返回 (stocks_latest 对象, 日志行列表)。池或公司行动文件不合规、SPY 组无效 → 抛异常（不写半成品）。"""
    store = Path(store)
    ub = Path(universe_path).read_bytes()
    rows = U.read_universe(ub)
    cab = Path(ca_path).read_bytes()
    ca = D.read_corporate_actions(cab)
    spy_ok, d_ref = D.group_status(store, C.SPY)
    if not spy_ok:
        raise RuntimeError("SPY 组不是有效组：d_ref 无定义，不计算")
    spy_dates = D.spy_dates(store)
    cal = pd.DatetimeIndex(pd.to_datetime(spy_dates))
    bench = {}
    for b in C.BENCHMARKS:
        if D.group_status(store, b)[0]:
            bench[b] = D.load_tr(store, b, ca)
    stocks, frames = [], []
    for r in rows:
        s = {k: None for k in C.STOCK_FIELDS}
        s.update(ticker=r["ticker"], name=r["name"], gics_sector=r["gics_sector"], sector_etf=r["sector_etf"])
        ok, last = D.group_status(store, r["ticker"])
        if U.delisted_effective(r, d_ref):                     # delisted 优先于 stale
            s["status"], s["status_date"] = "delisted", r["status_date"]
        elif not ok or F.is_stale(last, spy_dates, d_ref):
            s["status"] = "stale"
        else:
            d = D.load_tr(store, r["ticker"], ca)
            f = F.trend_frame(d)
            _, score = F.temperature(f)
            s["status"] = "ok"
            s.update(_stock_ok(r, d, f, score, cal, bench))
        stocks.append(s)
        if s["status"] == "ok":
            frames.append(f[["above_ma50", "above_ma200"]])
        elif ok and s["status"] == "stale":
            # 当前滞后不抹掉过去的有效观测。
            try:
                frames.append(F.trend_frame(D.load_tr(store, r["ticker"], ca))[["above_ma50", "above_ma200"]])
            except Exception:
                pass
    latest = {"schema": C.LATEST_SCHEMA, "d_ref": d_ref, "universe_version": universe_version,
              "universe_sha256": _sha(ub), "corporate_actions_sha256": _sha(cab), "as_of": as_of(stocks),
              "summary": summarize(stocks), "stocks": stocks}
    try:
        history = breadth_history(frames, cal, latest)
        if history:
            latest["breadth_history"] = history
    except Exception as exc:
        print(f"省略个股广度历史：{type(exc).__name__}", file=sys.stderr)
    logged_at = logged_at or dt.datetime.now().isoformat(timespec="seconds")
    return latest, [log_row(logged_at, s) for s in stocks]


def _cell(v):
    if v is None:
        return ""
    if v is True:
        return "true"
    if v is False:
        return "false"
    return repr(v) if isinstance(v, float) else str(v)


def log_row(logged_at, s) -> list:
    return [logged_at, s["date"] or "", s["ticker"], s["status"], _cell(s["temp_score"]), _cell(s["above_ma50"]),
            _cell(s["above_ma200"]), _cell(s["pct_vs_ma200"]), _cell(s["beta_spy"]), _cell(s["beta_sector"])]


def latest_bytes(latest) -> bytes:
    return json.dumps(latest, ensure_ascii=False, indent=1, allow_nan=False).encode("utf-8")


def log_bytes(rows) -> bytes:
    buf = io.StringIO(newline="")
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(C.LOG_FIELDS)
    w.writerows(rows)
    return buf.getvalue().encode("utf-8")


def main() -> int:
    e = os.environ
    out = Path(e["STOCKS_OUT"])
    latest, rows = build(e["STOCKS_STORE"], e["STOCKS_UNIVERSE"], e["STOCKS_UNIVERSE_VERSION"], e["STOCKS_CA"])
    out.mkdir(parents=True, exist_ok=True)
    (out / C.LATEST_NAME).write_bytes(latest_bytes(latest))
    (out / C.LOG_NAME).write_bytes(log_bytes(rows))
    s = latest["summary"]
    print(f"d_ref {latest['d_ref']}：{s['n_total']} 只，ok {s['n_ok']}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
