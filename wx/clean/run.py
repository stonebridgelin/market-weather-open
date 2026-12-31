"""T01 v1.2 全量运行：读取原始文件（只读）→ build → 写出规格第 6 节的全部文件与清单。

运行：
  uv run python -m wx.clean.run                              # 全量，输出 WX_STORE/clean/v1_2/
  uv run python -m wx.clean.run --out DIR --tickers F.csv    # 只用部分代码（前缀检验用）
  uv run python -m wx.clean.run --out DIR --tickers F.csv --cutoff 2014-06-06 --rat-fixed R.csv --id-fixed I.csv
    截断运行：只用 ≤ 截断日的行情、公开日（类型为观察日）≤ 截断日的参考证据；重建分支以 R.csv（全量导出的
    每个身份段最早一条证据）为固定输入（规格 2.6、H2）；两个分支都以 I.csv（全量导出的身份段，RA-ID）为固定输入（1.3、H2）。

运行代次（处置 A1 I02）：开跑时在输出目录写 _RUNNING.json 并删除旧 _COMPLETE.json；manifest 登记 run_id 与每个输出的 SHA-256；
全部写完后原子写入 _COMPLETE.json（run_id、manifest 的 SHA-256）并删除 _RUNNING.json。中途终止时目录里没有完成标记，
下游（验收、T02）须先核对完成标记与输出哈希。

单写者锁（处置 A2 I02，T01c）：开跑前在输出目录独占创建 _WRITER.lock（与验收共用），已存在即拒绝启动（退出码 5），
不动旧完成标记；正常与异常路径都释放；残留锁不自动删除。同一输出目录只允许串行运行。
"""
import argparse
import contextlib
import ctypes
import hashlib
import json
import os
import platform
import subprocess
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from wx import config as C
from wx.clean import build as B
from wx.clean.inventory import approved_tables

MKT = C.STORE / "market"
ROOT = C.ROOT
NUM = ["open", "high", "low", "close", "volume", "vwap"]
SPEC = "docs/design/T01-v1.2_设计_v5.9.md"
# 规格 1.3、2.6（v5.7 R9-I03）：两个面板的文件元数据与验收报告首页同样写入
NOTE_REBUILD = "重建分支（主面板）：证券类型依赖回顾重建假设 RA-T，身份段依赖回顾身份重建 RA-ID，不满足严格无前视；H2 只证明给定输入下的程序一致性"
NOTE_STRICT = "严格分支（诊断，不作正式输出）：仅类型证据按严格时点处理，身份段仍依赖 RA-ID，不是全面严格时点数据；H2 只证明给定输入下的程序一致性"
RAT_NOTE = NOTE_REBUILD
REGRESSION = [("LEH", "2008-09-12"), ("LEH", "2008-09-15"), ("LEH", "2008-09-16"), ("LEH", "2008-09-17"),
              ("FDX", "2019-12-17"), ("CLDR", "2018-04-03")]


def read_codes(p, **kw):
    return pd.read_csv(p, dtype=str, keep_default_na=False, **kw)


def sha256(p, chunk=1 << 20):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while b := f.read(chunk):
            h.update(b)
    return h.hexdigest()


def peak_memory_gb():
    try:
        class PMC(ctypes.Structure):
            _fields_ = [("cb", wintypes.DWORD), ("PageFaultCount", wintypes.DWORD),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("a", ctypes.c_size_t), ("b", ctypes.c_size_t), ("c", ctypes.c_size_t),
                        ("d", ctypes.c_size_t), ("e", ctypes.c_size_t), ("f", ctypes.c_size_t)]
        pmc = PMC(); pmc.cb = ctypes.sizeof(PMC)
        k32 = ctypes.WinDLL("kernel32")
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.K32GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(PMC), wintypes.DWORD]
        if not k32.K32GetProcessMemoryInfo(k32.GetCurrentProcess(), ctypes.byref(pmc), pmc.cb):
            return None
        return round(pmc.PeakWorkingSetSize / 2**30, 2)
    except Exception:
        return None


# ---------------------------------------------------------------- 日线：2.1 基础有效行与 3.5 登记
def _day(args):
    i, p, want = args
    na = {c: ["", "NaN", "nan"] for c in NUM}
    x = pd.read_csv(p, dtype={"ticker": str}, keep_default_na=False, na_values=na)
    if want is not None:
        x = x[x.ticker.isin(want)]
    for c in NUM:
        if c not in x:
            x[c] = np.nan
    x["src_row"] = np.arange(len(x))
    o, h, l, c, v, w = (x[k].to_numpy(float) for k in NUM)
    fin = np.isfinite(o) & np.isfinite(h) & np.isfinite(l) & np.isfinite(c) & np.isfinite(v)
    ok = fin & (o > 0) & (h > 0) & (l > 0) & (c > 0) & (v >= 0)
    ok &= (l <= o) & (o <= h) & (l <= c) & (c <= h)
    ok &= v > 0
    reasons = {"非有限数或价格≤0": int((~(fin & (o > 0) & (h > 0) & (l > 0) & (c > 0) & (v >= 0))).sum()),
               "高低价不一致": 0, "成交量为0": int((fin & (v == 0)).sum())}
    wv = np.isfinite(w) & (w > 0)
    sus = []
    bad_w = ok & wv & ~((l * 0.995 <= w) & (w <= h * 1.005))
    for r in x[bad_w].itertuples(index=False):
        sus.append(("VWAP越界", r.ticker, i, r.close, r.vwap, r.low, r.high))
    dev = ok & wv & ((c / np.where(wv, w, 1) > 2) | (c / np.where(wv, w, 1) < 0.5))
    for r in x[dev].itertuples(index=False):
        sus.append(("收盘与VWAP偏离超过2倍", r.ticker, i, r.close, r.vwap, r.low, r.high))
    xs = x[ok].assign(dv=lambda d: d.close * d.volume)
    dup = []
    if xs.ticker.duplicated().any():
        d = xs.sort_values(["ticker", "dv", "volume", "src_row"], ascending=[True, False, False, True])
        drop = set()
        for tk, g in d[d.ticker.duplicated(keep=False)].groupby("ticker"):
            a, b = g.iloc[0], g.iloc[1]
            if a.dv == b.dv and a.volume == b.volume and tuple(a[["open", "high", "low", "close"]]) != tuple(b[["open", "high", "low", "close"]]):
                drop.add(tk)
            dup.append((tk, i, len(g) - 1, tk in drop))
        xs = d.drop_duplicates("ticker", keep="first")
        xs = xs[~xs.ticker.isin(drop)]
    reasons["行数"] = len(x); reasons["基础有效行"] = len(xs)
    return i, xs[["ticker", "open", "high", "low", "close", "volume"]], reasons, sus, dup


def load_grouped(dates_files, want=None, log=print, cutoff=None):
    """按年份分块读取（每年一批文件，线程池），返回基础有效行与登记。"""
    files = dates_files
    if cutoff:
        files = [f for f in files if f.name[:10] <= cutoff]
    dates = np.array([f.name[:10] for f in files])
    years = sorted({d[:4] for d in dates})
    parts, counts, sus, dups = [], [], [], []
    t0 = time.time()
    for y in years:
        idx = [i for i, d in enumerate(dates) if d[:4] == y]
        with ThreadPoolExecutor(8) as ex:
            for i, df, cnt, s_, d_ in ex.map(_day, [(i, files[i], want) for i in idx]):
                df = df.assign(di=np.int32(i)).rename(columns={"ticker": "tk"})
                parts.append(df); counts.append({"di": i, **cnt}); sus += s_; dups += d_
        log(f"  {y} 读完 {time.time() - t0:.0f}s")
    px = pd.concat(parts, ignore_index=True)
    px["tk"] = px.tk.astype("category")
    return dates, px, pd.DataFrame(counts), pd.DataFrame(sus, columns=["kind", "ticker", "di", "close", "vwap", "low", "high"]), \
        pd.DataFrame(dups, columns=["ticker", "di", "n_extra", "conflict_dropped"])


def load_refs(dates, cutoff=None):
    return _load_refs(dates, cutoff, approved_tables(ROOT))


def _load_refs(dates, cutoff, tables):
    lo = dates[0]
    sp = read_codes(MKT / "splits_all.csv")
    dv = read_codes(MKT / "dividends_all.csv")
    dv = dv[dv.currency == "USD"]
    ta = read_codes(MKT / "tickers_all.csv")
    pit = []
    for f in sorted((MKT / "tickers_pit").glob("*.csv")):
        x = read_codes(f, usecols=["ticker", "composite_figi"]); x["snap"] = f.stem; pit.append(x)
    pit = pd.concat(pit, ignore_index=True)

    def jl(p):
        return [json.loads(l) for l in open(p, encoding="utf-8") if l.strip()]
    dp = pd.DataFrame(jl(MKT / "ticker_details_pit.jsonl") + (jl(MKT / "ticker_details_pit_fill.jsonl")
                                                               if (MKT / "ticker_details_pit_fill.jsonl").exists() else []))
    ca = tables["research/ca/corporate_actions.csv"].read()
    # 人工身份清单：identity_start（param 不用）；identity_end（date = 登记的段末日 e，param = 公开日，空则按 DA-3 取 e）
    ident = ca[ca.action.isin(["identity_start", "identity_end"])][["ticker", "date", "action", "param"]].rename(
        columns={"param": "public_date"})
    ident.loc[ident.action == "identity_start", "public_date"] = ""
    ident = ident.assign(new_ticker="", new_date="")
    # v1.2 人工身份清单（澄清 C2 Q3、Q7）：identity_end、identity_link（旧代码、旧代码末日、新代码、新代码首日、公开日、官方证据）
    iv = tables["research/ca/identity_v1_2.csv"].read()
    ident = pd.concat([ident, iv[["ticker", "date", "action", "public_date", "new_ticker", "new_date"]]], ignore_index=True)
    man = tables["research/ca/manual_actions_v1_2.csv"].read()
    exc = tables["research/ca/excluded_tickers.csv"].read()
    refs = dict(splits=sp, divs=dv, tall=ta, pit=pit, dpit=dp[["ticker_query", "as_of", "type", "name"]].copy(),
                identity=ident, manual=man, excluded=exc)
    if cutoff:   # 截断：只用公开日（类型为观察日）≤ 截断日的参考证据
        refs["splits"] = sp[sp.execution_date <= cutoff]
        decl = dv.declaration_date.where(dv.declaration_date != "", dv.ex_dividend_date)
        refs["divs"] = dv[decl <= cutoff]
        refs["pit"] = pit[pit.snap <= cutoff]
        refs["dpit"] = refs["dpit"][refs["dpit"].as_of.astype(str) <= cutoff]
        refs["identity"] = ident[ident.public_date.where(ident.public_date != "", ident.date) <= cutoff]
        refs["manual"] = man[man.public_date <= cutoff] if len(man) else man
        # tickers_all 保留：它也是月度快照证据的 FIGI → 类型查找表（快照观察日 ≤ 截断日）；
        # 今日清单证据的观察日是参考日（全量末日之后），截断运行中本来就不可见
    return refs


def suspects_from_cols(cols, vocab, sus_rows, dates, dpit):
    """3.5：跳变反转、高价未知类型、类型证据名称矛盾（只登记，不影响计算）。"""
    tick = np.asarray(vocab["ticker"], dtype=object)
    out = [sus_rows.assign(date=lambda x: dates[x.di.astype(int)]).drop(columns=["di"])]
    seg = cols["id_seg"]; cl = cols["close"]; di = cols["di"]
    same = np.r_[False, seg[1:] == seg[:-1]]
    r = np.full(len(cl), np.nan); r[same] = cl[1:][same[1:]] / cl[:-1][same[1:]] - 1
    rn = np.r_[r[1:], np.nan]; nsame = np.r_[same[1:], False]
    rn = np.where(nsame, rn, np.nan)
    rev = (np.abs(r) > 0.3) & (np.sign(rn) == -np.sign(r)) & (np.abs(rn) >= 0.7 * np.abs(r))
    out.append(pd.DataFrame({"kind": "次日反转", "ticker": tick[cols["ticker"][rev]], "date": dates[di[rev]], "close": cl[rev]}))
    unk = cols["type_strict"] == 0
    hp = (cl >= 100000) & unk
    out.append(pd.DataFrame({"kind": "原始价≥100000且类型未知", "ticker": tick[cols["ticker"][hp]], "date": dates[di[hp]],
                             "close": cl[hp]}))
    nm = dpit.name.fillna("").astype(str).str.upper()
    ty = dpit.type.fillna("").astype(str)
    fund_like = ty.isin(["ETF", "ETN", "FUND"]) & ~nm.str.contains("ETF|ETN|FUND|TRUST|SHARES|INDEX")
    cs_like = (ty == "CS") & nm.str.contains(r"\bETF\b|\bETN\b")
    bad = dpit[fund_like | cs_like]
    out.append(pd.DataFrame({"kind": "类型证据名称矛盾", "ticker": bad.ticker_query, "date": bad.as_of,
                             "note": bad.type.astype(str) + " / " + bad.name.fillna("").astype(str)}))
    return pd.concat(out, ignore_index=True)



def git_commit():
    try:
        h = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
        dirty = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=ROOT, capture_output=True,
                               text=True).stdout.strip()
        return h + (" (工作区有未提交改动)" if dirty else "")
    except Exception:
        return "unknown"


# 运行代次标记（处置 I02）：开跑写 RUNNING 并删除旧完成标记；全部输出与 manifest（含每个输出的 SHA-256）写完后，
# 原子写入完成标记（run_id、manifest 的 SHA-256），再删除 RUNNING。下游须先核对完成标记与输出哈希。
RUNNING = "_RUNNING.json"
COMPLETE = "_COMPLETE.json"

# 单写者锁（处置 A2 I02，T01c）：预处理与验收共用同一锁文件，同一输出目录只允许串行运行。
# 锁存在即拒绝启动；正常结束与异常路径都释放；残留锁（进程被强杀）不自动删除，须人工确认后删除。
# 验收脚本按同一文件名与格式独立实现（不导入本模块）。
WRITER_LOCK = "_WRITER.lock"
EXIT_LOCKED = 5


class LockError(RuntimeError):
    pass


@contextlib.contextmanager
def writer_lock(out, owner):
    p = Path(out) / WRITER_LOCK
    token = uuid.uuid4().hex
    try:
        fd = os.open(p, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        try:
            held = p.read_text(encoding="utf-8")
        except OSError:
            held = ""
        raise LockError(f"{p} 已存在（{held[:300]}）：另一写入者正在运行，或上次运行被强杀后残留；"
                        "确认没有进程在写该目录后由人工删除，本程序不自动删除") from None
    try:   # 元数据写入失败（处置 A3 S01）：关闭句柄、删除本次刚建的锁，再抛出
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(json.dumps({"owner": owner, "pid": os.getpid(), "token": token,
                                "started": time.strftime("%Y-%m-%d %H:%M:%S")}, ensure_ascii=False))
    except BaseException:
        try:
            os.close(fd)
        except OSError:
            pass
        p.unlink(missing_ok=True)
        raise
    try:
        yield token
    finally:
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("token") == token:
                p.unlink()
        except (OSError, ValueError):
            pass


def begin_run(out, run_id):
    out = Path(out)
    out.mkdir(parents=True, exist_ok=True)
    (out / COMPLETE).unlink(missing_ok=True)          # 旧一代的完成标记先失效，再写任何输出
    (out / RUNNING).write_text(json.dumps({"run_id": run_id, "started": time.strftime("%Y-%m-%d %H:%M:%S"),
                                           "pid": os.getpid()}, ensure_ascii=False), encoding="utf-8")


def finish_run(out, run_id):
    out = Path(out)
    mp = out / "manifest_v1_2.json"
    man = json.loads(mp.read_text(encoding="utf-8"))
    if man.get("run_id") != run_id:
        raise RuntimeError(f"manifest 的 run_id {man.get('run_id')} 与本次运行 {run_id} 不同")
    rec = {"run_id": run_id, "manifest_sha256": sha256(mp), "n_outputs": len(man.get("outputs") or {}),
           "finished": time.strftime("%Y-%m-%d %H:%M:%S")}
    tmp = out / (COMPLETE + ".tmp")
    tmp.write_text(json.dumps(rec, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, out / COMPLETE)                  # 原子发布
    (out / RUNNING).unlink(missing_ok=True)


def write_panel(cols, vocab, out, br):
    """按分支写面板：共用列 + 本分支列（去掉分支后缀）；分类列写成字典编码；文件元数据写分支名与声明。
    4.4 缺失日记录（valid_row = False）：除代码、日期、valid_row、原因集合与主要原因外，数值与分类字段写为空值（身份段号为空）；
    布尔字段（池成员、站上均线）为假。"""
    arrays, names = [], []
    miss = ~np.asarray(cols["valid_row"], bool)
    keep_full = {"ticker", "di", "valid_row"}
    for k, v in cols.items():
        other = [b for b in B.BRANCHES if b != br]
        if any(k.endswith(f"_{b}") for b in other):
            continue
        name = k[: -len(br) - 1] if k.endswith(f"_{br}") else k
        v = np.asarray(v)
        mask = miss if (miss.any() and k not in keep_full and not k.startswith("reason") and v.dtype != bool) else None
        if k in vocab:
            idx = pa.array(np.where(miss, 0, v).astype(np.int32) if mask is not None else v.astype(np.int32), mask=mask)
            arr = pa.DictionaryArray.from_arrays(idx, pa.array(list(vocab[k]), type=pa.string()))
        else:
            arr = pa.array(v, mask=mask)
        arrays.append(arr); names.append(name)
        if k == "di":
            arrays.append(pa.DictionaryArray.from_arrays(pa.array(np.asarray(v, dtype=np.int32)),
                                                         pa.array(list(vocab["date"]), type=pa.string())))
            names.append("date")
    t = pa.table(arrays, names=names)
    meta = {b"branch": ("rebuild_RA-T" if br == "rebuild" else "strict").encode(),
            b"note": (NOTE_REBUILD if br == "rebuild" else NOTE_STRICT).encode("utf-8"), b"spec": SPEC.encode()}
    name = "panel_rebuild_RA-T.parquet" if br == "rebuild" else "panel_strict.parquet"
    pq.write_table(t.replace_schema_metadata(meta), out / name)
    return name, t.num_rows



def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(C.STORE / "clean" / "v1_2"))
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--cutoff", default=None)
    ap.add_argument("--rat-fixed", default=None)
    ap.add_argument("--id-fixed", default=None, help="身份段固定输入（全量导出的 identity_fixed_inputs.csv，RA-ID）")
    ap.add_argument("--light", action="store_true", help="只写面板与事件（前缀检验用）")
    ap.add_argument("--px-cache", default=None, help="基础有效行缓存（parquet）：不存在则读取原始日线并写入；存在则直接读取后按截断日截取（前缀检验用）")
    a = ap.parse_args()
    tables = approved_tables(ROOT)
    out = Path(a.out); out.mkdir(parents=True, exist_ok=True)
    try:
        lock = writer_lock(out, "预处理 wx.clean.run")
        lock.__enter__()
    except LockError as ex:                          # 在 begin_run 之前拒绝：不动旧的完成标记
        print(f"拒绝启动：{ex}", flush=True)
        sys.exit(EXIT_LOCKED)
    try:
        _main(a, out, tables)
    finally:
        lock.__exit__(None, None, None)


def _main(a, out, tables):
    run_id = time.strftime("%Y%m%dT%H%M%S") + "-" + uuid.uuid4().hex[:8]
    begin_run(out, run_id)
    t_all = time.time(); timing = {}
    want = set(read_codes(a.tickers).ticker) if a.tickers else None
    files = sorted((MKT / "grouped").rglob("*.csv.gz"))
    print("读取日线", flush=True)
    t = time.time()
    if a.px_cache and Path(a.px_cache).exists():
        cache = pd.read_parquet(a.px_cache)
        all_dates = np.array([f.name[:10] for f in files])
        dates = all_dates[all_dates <= a.cutoff] if a.cutoff else all_dates
        px = cache[cache.di < len(dates)].reset_index(drop=True)
        px["tk"] = px.tk.astype(str).astype("category")
        counts = pd.DataFrame(columns=["di"]); sus = pd.DataFrame(columns=["kind", "ticker", "di", "close", "vwap", "low", "high"])
        dups = pd.DataFrame(columns=["ticker", "di", "n_extra", "conflict_dropped"])
    else:
        dates, px, counts, sus, dups = load_grouped(files, want, cutoff=a.cutoff)
        if a.px_cache:
            px.assign(tk=px.tk.astype(str)).to_parquet(a.px_cache, index=False)
    timing["读取日线"] = time.time() - t
    full_last = files[-1].name[:10]
    refs = _load_refs(dates, a.cutoff, tables)
    rat = pd.read_csv(a.rat_fixed, dtype=str, keep_default_na=False) if a.rat_fixed else None
    idf = pd.read_csv(a.id_fixed, dtype=str, keep_default_na=False) if a.id_fixed else None
    print(f"日线 {len(px):,} 行；构建", flush=True)
    res = B.build(px, refs, dates, log=lambda m: print(m, flush=True), ref_date=full_last, rat_fixed=rat, id_fixed=idf)
    del px
    timing["构建"] = res["stats"]["seconds"]
    t = time.time()
    files_out = {}

    def save(df, name):
        p_ = out / name
        df.to_csv(p_, index=False, encoding="utf-8")
        files_out[name] = {"rows": int(len(df)), "sha256": sha256(p_)}
    cols, vocab = res["cols"], res["vocab"]
    for br in B.BRANCHES:
        nm, nrow = write_panel(cols, vocab, out, br)
        files_out[nm] = {"rows": int(nrow), "sha256": sha256(out / nm)}
    save(res["events"], "events.csv")
    save(res["rat_fixed"], "rat_fixed_inputs.csv")
    save(res["id_fixed"], "identity_fixed_inputs.csv")
    dq = res["daily_quality"].assign(date=lambda x: np.where(x.di < len(dates), dates[np.clip(x.di, 0, len(dates) - 1)], ""))
    save(dq, "daily_quality.csv")
    if not a.light:
        save(res["bindings"], "splits_binding.csv")
        save(refs["manual"], "manual_actions_v1_2.csv")
        save(suspects_from_cols(cols, vocab, sus, dates, refs["dpit"]), "suspects.csv")
        reg = []
        tick = np.asarray(vocab["ticker"], dtype=object)
        sel = np.isin(tick[cols["ticker"]], [t for t, _ in REGRESSION]) & np.asarray(cols["valid_row"], bool)   # 只看基础有效行
        keys = set(zip(tick[cols["ticker"]][sel], dates[cols["di"][sel]]))
        for tk, dt in REGRESSION:
            present = (tk, dt) in keys
            reg.append(dict(ticker=tk, date=dt, in_panel=present, valid_row=present,
                            note="人工核实真实行情（LEH）" if tk == "LEH" else "OHLCV 合法、只有 VWAP 越界；外部成交真值未核实"))
        save(pd.DataFrame(reg), "regression_days.csv")
        save(res["joins"], "identity_joins.csv")
        save(res["h4"], "h4_conflicts.csv")
        save(dups, "duplicate_rows.csv")
        save(counts.assign(date=lambda x: dates[x.di]), "basic_validity_by_day.csv")
    timing["写出"] = time.time() - t
    st = res["stats"]
    manifest = {
        "run_id": run_id, "spec": SPEC, "git": git_commit(),
        "command": "uv run python -m wx.clean.run" + (f" --tickers {a.tickers}" if a.tickers else "") +
                   (f" --cutoff {a.cutoff}" if a.cutoff else "") + (f" --rat-fixed {a.rat_fixed}" if a.rat_fixed else "") +
                   (f" --id-fixed {a.id_fixed}" if a.id_fixed else ""),
        "created": time.strftime("%Y-%m-%d %H:%M:%S"), "python": platform.python_version(), "pandas": pd.__version__,
        "store": str(C.STORE), "input_manifest": "input_manifest.csv（盘点脚本生成，含每个输入文件的 SHA-256）",
        "excluded_tickers": {"file": "research/ca/excluded_tickers.csv", "rows": int(len(refs["excluded"])),
                             "sha256": tables["research/ca/excluded_tickers.csv"].digest,
                             "note": "测试代码清单为对全历史生效的固定输入（澄清 C2 Q6），截断与全量共用"},
        "identity_manual": {"file": "research/ca/identity_v1_2.csv",
                            "sha256": tables["research/ca/identity_v1_2.csv"].digest,
                            "note": "人工身份清单 identity_end / identity_link（澄清 C2 Q3、Q7）；身份段结果导出为 identity_fixed_inputs.csv，截断运行共用"},
        "params": {k: (list(v) if isinstance(v, tuple) else v) for k, v in B.P.items()},
        "calendar": {"first": str(dates[0]), "last": str(dates[-1]), "days": int(len(dates))},
        "stats": st, "panel_rows": int(len(cols["di"])), "valid_rows": int(np.asarray(cols["valid_row"], bool).sum()), "rat_note": NOTE_REBUILD, "strict_note": NOTE_STRICT, "outputs": files_out,
        "timing_seconds": {k: round(v, 1) for k, v in timing.items()}, "total_seconds": round(time.time() - t_all, 1),
        "peak_memory_gb": peak_memory_gb(),
    }
    (out / "manifest_v1_2.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    finish_run(out, run_id)
    print(json.dumps(manifest["timing_seconds"], ensure_ascii=False), "总计", manifest["total_seconds"],
          "内存峰值", manifest["peak_memory_gb"], "run_id", run_id, flush=True)


if __name__ == "__main__":
    main()
