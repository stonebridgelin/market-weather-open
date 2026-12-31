"""Acceptance check for the Yahoo source (run once before relying on it):
  uv run python -m wx.check_yahoo 2020-01-01
Compares Yahoo against the stored Massive raw data for the 13 units: closes, volumes, dividends, splits.
Writes STORE/yahoo_check/report.md and per-ticker difference tables. Does not modify any data."""
import sys, json, datetime as dt
import pandas as pd
from . import config as C, source_yahoo as Y
from .update import atomic_write

def load(kind, t):
    for base in (C.STORE / kind, C.SEED_MERGED / kind):
        p = base / f"{t}.csv"
        if p.exists(): return pd.read_csv(p)
    return pd.DataFrame()

def main(start="2020-01-01"):
    out = C.STORE / "yahoo_check"; rows = []; lines = [f"# 雅虎数据源验收（{dt.date.today()}，自 {start} 起）", ""]
    for t in C.UNITS:
        ref = load("aggs", t); ref = ref[ref.date >= start]
        bars, splits, divs = Y.fetch(t, start)
        if bars.empty: rows.append(dict(ticker=t, status="雅虎无数据")); continue
        raw = Y.unsplit(bars, splits)
        m = ref.merge(raw, on="date", how="outer", suffixes=("_m", "_y"), indicator=True)
        both = m[m._merge == "both"].copy()
        both["dclose"] = both.close_y - both.close_m.astype(float)
        both["bad"] = [abs(d) > Y.close_tol(c) for d, c in zip(both.dclose, both.close_m.astype(float))]
        both["vol_ratio"] = both.volume_y / both.volume_m.astype(float)
        atomic_write(out / f"{t}_diff.csv", both[["date", "close_m", "close_y", "dclose", "volume_m", "volume_y", "vol_ratio", "bad"]].to_csv(index=False))
        # dividends: Yahoo amounts are split-adjusted; undo splits after each ex-date
        rd = load("dividends", t); rd = rd[rd.ex_dividend_date >= start] if len(rd) else rd
        yd = divs.copy()
        for _, s in splits.iterrows(): yd.loc[yd.ex_dividend_date < s.execution_date, "cash_amount"] *= s.ratio
        dm = rd.merge(yd, on="ex_dividend_date", how="outer", suffixes=("_m", "_y"), indicator=True) if len(rd) else yd.assign(_merge="right_only")
        div_match = int(((dm._merge == "both") & ((dm.cash_amount_m - dm.cash_amount_y).abs() <= 0.002)).sum()) if len(rd) else 0
        rows.append(dict(ticker=t, days_both=len(both), only_massive=int((m._merge == "left_only").sum()),
                         only_yahoo=int((m._merge == "right_only").sum()), close_mismatch=int(both.bad.sum()),
                         max_abs_dclose=round(float(both.dclose.abs().max()), 4), median_vol_ratio=round(float(both.vol_ratio.median()), 4),
                         div_massive=len(rd), div_yahoo=len(yd), div_match=div_match, splits_yahoo=len(splits)))
        print(t, rows[-1], flush=True)
    R = pd.DataFrame(rows); atomic_write(out / "summary.csv", R.to_csv(index=False))
    lines += ["| " + " | ".join(R.columns) + " |", "|" + "---|" * len(R.columns)]
    lines += ["| " + " | ".join(str(v) for v in r) + " |" for r in R.itertuples(index=False)]
    lines += ["", "通过标准：close_mismatch = 0（收盘差 ≤ max(0.011, 0.02%)）；only_massive/only_yahoo 只出现在数据末端；",
              "div_match = div_massive；median_vol_ratio 在 0.95–1.05（雅虎成交量口径可能不同，只作参考）。"]
    atomic_write(out / "report.md", "\n".join(lines)); print("写入", out / "report.md")

if __name__ == "__main__":
    main(*(sys.argv[1:2]))
