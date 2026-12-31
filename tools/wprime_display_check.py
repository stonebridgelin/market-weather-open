"""两级预警展示独立核对（展示设计 v9 §D；CLAUDE.md 第 7 条：不导入 `wprime`、`web_build`）。

两层：
① 先核验冻结文件 display_backtest.json 清单的完整性与全部身份（参数、代码、日历与休市登记、种子文件、快照条目
   及其原文字节的 SHA-256；截点前已用而不在清单内的快照报问题），再只用清单所列快照条目构造固定输入，
   重算回测公开字段，逐字段比较（合并审查 R1 M01）；
② 由 W′ 主记录、盐、存证摘要与冻结文件重建 data/wprime_display.json 的内容（version 与 switch_record_date 除外，
   二者只核对类型），与给定的已发布文件逐字段比较。

复用边界（v9 §D）：只复用数据加载与日历——fwd 的 Store、Calendar、非计划休市与证据加载（同 tools/wprime_check.py 的
`load_calendar`），以及 L1–L3 的冻结 `engine.lights` 输出（验证边界，不声称独立重算 L1–L3）。
必须独立重写的部分全部在本文件：OAS 主日历映射与 G2（预登记 §2）、四灯组合（A′、n′、W′；L5 一律缺失）、
缺失投影（按 status 的公开投影与固定原因文案）、`tier` 真值表与公开字段映射、承诺复算。
用法：python tools/wprime_display_check.py --fwd-dir <data/forward 或副本> [--wdir <wprime 目录>] [--display <wprime_display.json>]
      python tools/wprime_display_check.py --calendar-gate <wprime 目录>
        日历门（合并审查 R1 M03）：只读记录器 Calendar 与有效非计划休市登记，核定回测日期全集 =
        [backtest_start, prev_session(D_launch)] 的全部交易日、末行 = prev_session(D_launch)；网站生成器发布前必经。
"""
from __future__ import annotations
import argparse, bisect, datetime as dt, hashlib, json, math, os, sys

LAG, MAX_AGE = 1, 3
L_PRIME = "2026-11-12"
BT_KEYS = ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"]   # 补充 A：spx_close
ROW_KEYS = ["a_prime", "commit", "date", "g2", "n_prime", "phase", "reason", "reason_text", "status", "tier", "w_prime"]
REASONS = {("sealed_missing", "prelaunch_backfill"): ("prelaunch_no_source", "上线前补算：当日无源载荷"),
           ("sealed_missing", "live"): ("deadline_sealed", "当日未在截止前计算，已封存"),
           ("selfcheck_fail", "prelaunch_backfill"): ("selfcheck_fail", "当日自检未通过"),
           ("selfcheck_fail", "live"): ("selfcheck_fail", "当日自检未通过")}


def canon_bytes(o) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _num(x):
    return x is not None and not (isinstance(x, float) and math.isnan(x))


# ---------------------------------------------------------------- 独立重写：映射、G2、组合、层级
def map_oas(obs: dict, master: list) -> list:
    """第 i 日值 = 观测日 ≤ master[i−1] 的最近一个有值观测，且该观测在主日历上的位置距 i−1 不超过 3。"""
    od = sorted(d for d, v in obs.items() if _num(v))
    out = []
    for i in range(len(master)):
        ci = i - LAG
        if ci < 0:
            out.append(None); continue
        k = bisect.bisect_right(od, master[ci]) - 1
        if k < 0:
            out.append(None); continue
        pos = bisect.bisect_right(master, od[k]) - 1
        out.append(float(obs[od[k]]) if ci - pos <= MAX_AGE else None)
    return out


def g2_series(H: list) -> list:
    out = []
    for i in range(len(H)):
        w60 = H[i - 59:i + 1] if i >= 59 else []
        reb = None
        if len(w60) == 60 and None not in w60 and min(w60) > 0:
            reb = round((H[i] - min(w60)) / min(w60), 9)
        mom = None
        if i >= 20 and H[i] is not None and H[i - 20] is not None and H[i - 20] > 0:
            mom = round((H[i] - H[i - 20]) / H[i - 20], 9)
        w10 = H[i - 9:i + 1] if i >= 9 else []
        pull = round(max(w10) - H[i], 9) if len(w10) == 10 and None not in w10 else None
        parts = [None if reb is None else reb >= 0.15, None if mom is None else mom >= 0.075,
                 None if pull is None else pull <= 0.15]
        out.append(0 if False in parts else None if None in parts else 1)
    return out


def four_light(L1, L2, L3, G2) -> tuple:
    vals = [x for x in (L1, L2, L3, G2, None) if x is not None]       # 第五盏 L5 一律缺失
    A = len(vals)
    if A < 4:
        return A, None, None
    n = sum(1 for x in vals if x == 1)
    return A, n, (1 if n >= 2 else 0)


def tier(w, g) -> str:
    table = {(1, 1): "red", (1, 0): "red", (1, None): "red", (0, 1): "yellow", (0, 0): "none", (0, None): "missing",
             (None, 1): "yellow_red_unknown", (None, 0): "missing", (None, None): "missing"}
    return table[(w, g)]


# ---------------------------------------------------------------- 第①层：回测
def flag(x):
    if x is None or (isinstance(x, float) and math.isnan(x)):
        return None
    return int(x)


def backtest_problems(frozen: dict, store, cal, engine, RP, seed_end: str) -> list[str]:
    import pandas as pd
    from fwd.cal import master_calendar
    m, rows = frozen["manifest"], frozen["rows"]
    probs = []
    D = m["D_launch"]
    end = str(cal.prev(D).date())
    if m["end"] != end:
        probs.append(f"回测终点 {m['end']} ≠ 主日历 prev_session({D}) = {end}")
    upto = dt.datetime.fromisoformat(m["upto"])
    master_ts = master_calendar(store.seed["spx"].index, cal, seed_end, end)
    master = [str(x.date()) for x in master_ts]
    want_dates = [d for d in master if m.get("start_requested", m["start"]) <= d <= end]
    if [r["date"] for r in rows] != want_dates:
        probs.append("回测日期集合与主日历 [start, end] 全部交易日不符")
    if m.get("master_dates") != want_dates + [D] or not cal.is_session(D):
        probs.append("清单 master_dates 与记录器主日历不符")
    spx, vix, oas = (store.obs(n, upto) for n in ("spx", "vix", "oas"))
    C = spx.reindex(master_ts)
    v = engine.map_external(vix, master_ts, 0, RP["max_age"])
    o = engine.map_external(oas, master_ts, RP["L4_lag"], RP["max_age"])
    L = engine.lights(C, v, o, pd.Series(float("nan"), index=master_ts), RP)     # 复用：L1–L3 的冻结 engine.lights
    H = map_oas({str(k.date()): float(x) for k, x in oas.items()}, master)
    G = g2_series(H)
    idx = {d: i for i, d in enumerate(master)}
    spx_obs = {str(k.date()): float(x) for k, x in spx.items() if _num(x)}     # 补充 A：独立取 SPX 收盘（同一截点视图）
    for r in rows:
        i = idx.get(r["date"])
        if i is None:
            continue
        L1, L2, L3 = (flag(L.iloc[i][k]) for k in ("L1", "L2", "L3"))
        A, n, w = four_light(L1, L2, L3, G[i])
        exp = dict(date=r["date"], w_prime=w, g2=G[i], a_prime=A, n_prime=n, tier=tier(w, G[i]), source="backtest",
                   spx_close=round(spx_obs[r["date"]], 6) if r["date"] in spx_obs else None)
        if sorted(r) != BT_KEYS:
            probs.append(f"{r['date']} 回测行字段不符")
        for k, x in exp.items():
            if r.get(k) != x:
                probs.append(f"{r['date']} 回测 {k}：冻结 {r.get(k)!r} ≠ 独立重算 {x!r}")
    if sha(canon_bytes(rows)) != frozen["rows_sha256"]:
        probs.append("冻结文件 rows_sha256 不符")
    return probs


# ---------------------------------------------------------------- 第①层前置：清单完整性与输入身份（合并审查 R1 M01）
REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
MANIFEST_KEYS = ["D_launch", "calendar", "code", "designs", "end", "inputs", "master_dates", "n_rows", "params", "schema",
                 "start", "start_requested", "upto"]
DESIGNS = {"display_v6": "0298fb6d6d9037b862237af8379099fe9c87d5486972f678c5b2da6be95c7d05",
           "display_v9": "817d2cdb81b971fa6a5d1e21ea891648a6a50db28c2629ac9fd4b1f4414c3fa2",
           "wp_v7": "d0dab5f3a3af446ed4eeb981dcefaf67ab27808fb2f9c6c2261e2b2243b76a78",
           "sa_v4": "41a44544431893d9e4b5f5cb4a82f0973a32842441d8f72dc22ca2548301549f"}
WPRIME_CODE = ["backtest.py", "calc.py", "constants.py"]
SERIES = ("spx", "vix", "oas")


def file_sha(p):
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as f:
        return sha(f.read())


def _entry_key(e):
    return (e.get("source"), e.get("kind"), e.get("file"), e.get("sha256"), e.get("received_at"))


def identity_problems(m: dict, P: dict, RP: dict, fwd_dir: str, cal, live_index=None) -> tuple[list[str], list[str]]:
    """清单完整性与全部身份绑定。返回 (问题, 快照条目问题)。只读；按文件实际字节核验，不导入 wprime。
    live_index：当前快照索引（fwd.store.SnapshotIndex）；有则报告截点前已用、却不在清单内的快照（清单外输入）。"""
    from fwd import canon, config as CF, cal as FC, closures as CL
    probs, snap = [], []
    miss = [k for k in MANIFEST_KEYS if k not in m]
    if miss:
        return [f"清单缺字段：{miss}"], []
    if m["schema"] != "mw-wprime-display-backtest/1":
        probs.append("清单 schema 不符")
    pm = m["params"] or {}
    if pm.get("fwd_params_sha256") != canon.hash_obj(P):
        probs.append("清单 params：记录器参数 SHA-256 与当前不符")
    if pm.get("rwarn_params_sha256") != canon.hash_obj(RP):
        probs.append("清单 params：R-warn 参数 SHA-256 与当前不符")
    if pm.get("engine_sha256") != P.get("engine_sha256"):
        probs.append("清单 params：engine 登记 SHA-256 不符")
    want_code = {f"wprime/{f}": file_sha(os.path.join(REPO, "wprime", f)) for f in WPRIME_CODE}
    want_code.update({f"fwd/{f}": h for f, h in CF.code_hashes().items()})
    want_code["engine"] = file_sha(os.path.join(CF.ROOT, P["engine_file"]))
    if m["code"] != want_code:
        bad = sorted(k for k in set(want_code) | set(m["code"] or {}) if (m["code"] or {}).get(k) != want_code.get(k))
        probs.append(f"清单 code：代码 SHA-256 与当前不符 {bad}")
    want_cal = dict(sessions_file_sha256=file_sha(FC._F), closures_file_sha256=file_sha(CL.FILE),
                    sessions_sha256=canon.hash_obj([str(d.date()) for d in cal.idx]))
    if m["calendar"] != want_cal:
        probs.append("清单 calendar：日历、非计划休市登记或有效交易日集合与当前不符")
    if m["designs"] != DESIGNS:
        probs.append("清单 designs：设计 SHA-256 不符")
    inp = m["inputs"] or {}
    sm = os.path.join(fwd_dir, "seed", "seed_manifest.json")
    seed = inp.get("seed")
    if seed is None:
        if os.path.exists(sm):
            probs.append("清单未列种子，而种子清单存在")
    else:
        if file_sha(sm) != seed.get("seed_manifest_sha256"):
            probs.append("清单 inputs：种子清单 SHA-256 不符")
        probs += seed_set_problems(seed, sm, os.path.join(fwd_dir, "seed"))
    entries = inp.get("snapshots")
    if not isinstance(entries, list):
        return probs + ["清单 inputs.snapshots 缺失或不是列表"], ["快照条目缺失"]
    for e in entries:
        p = os.path.join(fwd_dir, "snapshots", str(e.get("file")))
        got = file_sha(p)
        if got is None:
            snap.append(f"清单快照条目不存在：{e.get('file')}")
        elif got != e.get("sha256"):
            snap.append(f"清单快照条目原文 SHA-256 不符：{e.get('file')}")
        if e.get("source") not in SERIES:
            snap.append(f"清单快照条目来源不符：{e.get('source')}")
    if live_index is not None:
        upto = dt.datetime.fromisoformat(m["upto"])
        listed = {_entry_key(e) for e in entries}
        for r in live_index.records():
            if r.get("used") and r.get("source") in SERIES and dt.datetime.fromisoformat(r["received_at"]) <= upto:
                if _entry_key(r) not in listed:
                    snap.append(f"清单外的已用快照（取得时刻不晚于 upto）：{r.get('file')}")
    return probs, snap


def seed_set_problems(seed: dict, seed_manifest_path: str, seed_dir: str) -> list[str]:
    """合并审查 R2 M01-R：独立读取已绑定的 seed_manifest.json（其 SHA-256 已与冻结清单核对），冻结清单 inputs.seed.files
    的文件集合必须与之完全一致（缺失、多余、空集合均拒绝），逐文件哈希与种子清单登记值及实际文件字节一致；种子清单所列
    文件集合还须等于记录器 load_seed 实际读取的文件集合（fwd.store.SEED_FILES）。不复用生产冻结指纹函数。"""
    from fwd.store import SEED_FILES
    probs = []
    files = seed.get("files")
    if not isinstance(files, dict) or not files:
        return ["清单 inputs：种子文件集合为空或不是对象"]
    try:
        with open(seed_manifest_path, encoding="utf-8") as f:
            man = json.load(f)
        bound = {m["file"]: m["sha256"] for m in man.values()}
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        return [f"清单 inputs：种子清单无法读取或结构不符（{type(e).__name__}）"]
    miss, extra = sorted(set(bound) - set(files)), sorted(set(files) - set(bound))
    if miss:
        probs.append(f"清单 inputs：种子文件集合缺少种子清单所列的 {miss}")
    if extra:
        probs.append(f"清单 inputs：种子文件集合多出种子清单未列的 {extra}")
    for fn in sorted(set(files) & set(bound)):
        if files[fn] != bound[fn]:
            probs.append(f"清单 inputs：种子文件 {fn} 的 SHA-256 与种子清单登记值不符")
        elif file_sha(os.path.join(seed_dir, fn)) != files[fn]:
            probs.append(f"清单 inputs：种子文件 {fn} 的 SHA-256 与实际文件不符")
    loaded = set(SEED_FILES.values())
    if set(bound) != loaded:
        probs.append(f"种子清单所列文件与记录器实际加载的文件集合不一致（缺 {sorted(loaded - set(bound))}，多 {sorted(set(bound) - loaded)}）")
    return probs


class FixedIndex:
    """只含清单所列快照条目的只读索引（与 fwd.store.SnapshotIndex 同接口子集）；原文按 SHA-256 核验后解析。"""

    def __init__(self, fwd_dir: str, entries: list):
        self.dir = os.path.join(fwd_dir, "snapshots")
        self._recs = [dict(e, used=True) for e in entries]
        self._cache = {}

    def records(self):
        return [dict(r) for r in self._recs]

    def parsed(self, rec):
        from fwd.sources import parse_body
        k = (rec["source"], rec["sha256"])
        if k not in self._cache:
            with open(os.path.join(self.dir, rec["file"]), "rb") as f:
                b = f.read()
            if sha(b) != rec["sha256"]:
                raise ValueError(f"快照 {rec['file']} 原文 SHA-256 不符")
            self._cache[k] = parse_body(rec["kind"], b, rec["source"])
        return self._cache[k]


# ---------------------------------------------------------------- 第②层：显示文件
def read_lines(p) -> list[bytes]:
    if not os.path.exists(p):
        return []
    with open(p, "rb") as f:
        b = f.read()
    parts = b.split(b"\n")
    if parts[-1]:
        raise ValueError(f"{p}：末尾有不完整残尾")
    return parts[:-1]


def rebuild_b0(backtest, rows, payload_dates, split):
    """按最近一次触发与连续零段复核 /4，独立于生成器的状态机。"""
    by_day = {row["date"]: row for row in backtest + rows}
    dates = [row["date"] for row in backtest] + sorted(day for day in payload_dates if day >= split)
    previous_trigger = previous_exit = -1
    zero_start = 0
    out = {}
    for i, day in enumerate(dates):
        row = by_day.get(day)
        raw = row and row["w_prime"]
        streak = 0
        if raw == 0:
            streak = i - zero_start + 1 if previous_trigger > previous_exit else 0
            if streak == 3:
                previous_exit = i
        else:
            zero_start = i + 1
            if raw == 1:
                previous_trigger = i
        if row is not None:
            shown = None if raw is None else int(previous_trigger > previous_exit)
            out[day] = dict(row, red_display=shown, red_off_streak=streak, tier_display=tier(shown, row["g2"]))
    return [out[r["date"]] for r in backtest], [out[r["date"]] for r in rows]


def rebuild_display(wdir: str, frozen: dict, payload_hash: dict, rebase: bytes | None = None,
                    effective_date: str | None = None) -> dict:
    """由主记录、盐、摘要与冻结文件重建（不含 version、switch_record_date）。payload_hash：{date: 记录器载荷行哈希}。
    rebase：补充 B 重设件字节；给出时按 /3 重建。另给出生效日时按 /4 重建。"""
    D = frozen["manifest"]["D_launch"]
    doc = json.loads(rebase) if rebase is not None else None
    split = doc["forward_start"] if doc else D
    salts = {json.loads(l)["date"]: json.loads(l) for l in read_lines(os.path.join(wdir, "wprime_salts.jsonl"))}
    rows, prev = [], "0" * 64
    for l in read_lines(os.path.join(wdir, "wprime_forward.jsonl")):
        o = json.loads(l)
        if canon_bytes(o) != l or sha(canon_bytes({k: x for k, x in o.items() if k != "row_hash"})) != o["row_hash"] \
                or o["prev_hash"] != prev:
            raise ValueError(f"{o.get('date')} 主记录链不可信")
        prev = o["row_hash"]
        if o["date"] < split:
            continue
        s = salts[o["date"]]
        commit = sha(bytes.fromhex(s["salt_hex"]) + bytes.fromhex(o["row_hash"]))
        with open(os.path.join(wdir, "attest", f"{o['date']}.json"), "rb") as f:
            if json.loads(f.read()).get("commit") != commit:
                raise ValueError(f"{o['date']} 摘要承诺与盐复算不符")
        if o["status"] == "computed":
            if payload_hash.get(o["date"]) != o["source_payload_hash"]:
                raise ValueError(f"{o['date']} 源载荷哈希不符")
            w, g = o["W_prime"], o["G2"]
            row = dict(status="computed", phase=o["phase"], reason=None, reason_text=None, w_prime=w, g2=g,
                       a_prime=o["A_prime"], n_prime=o["n_prime"], tier=tier(w, g))
        else:
            reason, text = REASONS[(o["status"], o["phase"])]
            row = dict(status=o["status"], phase=o["phase"], reason=reason, reason_text=text, w_prime=None, g2=None,
                       a_prime=None, n_prime=None, tier="missing")
        rows.append(dict(row, date=o["date"], commit=commit))
    bt = frozen["rows"]
    if doc:
        bt = bt + doc["extension_rows"]
        disp = dict(schema="mw-wprime-display/3", launch_date=D, backtest_start=bt[0]["date"], backtest_end=bt[-1]["date"],
                    backtest_rows=bt, rows=rows, forward_start=split, display_rebase_sha256=sha(rebase))
        if effective_date is not None:
            import datetime as dt
            if dt.date.fromisoformat(effective_date).isoformat() != effective_date:
                raise ValueError("显示规则生效日格式不符")
            if any(r["date"] not in payload_hash for r in rows):
                raise ValueError("逐日行不在记录器交易日历中")
            bt, rows = rebuild_b0(bt, rows, payload_hash, split)
            disp.update(schema="mw-wprime-display/4", effective_date=effective_date, backtest_rows=bt, rows=rows)
        return disp
    return dict(schema="mw-wprime-display/2", launch_date=D, backtest_start=bt[0]["date"], backtest_end=bt[-1]["date"],
                backtest_rows=bt, rows=rows)


def display_problems(published: dict, rebuilt: dict) -> list[str]:
    probs = []
    extra = ("forward_start", "display_rebase_sha256", "effective_date")
    for k in ("schema", "launch_date", "backtest_start", "backtest_end") + tuple(x for x in extra if x in rebuilt):
        if published.get(k) != rebuilt[k]:
            probs.append(f"显示文件 {k}：{published.get(k)!r} ≠ 重建 {rebuilt[k]!r}")
    for k in extra:
        if k not in rebuilt and k in published:
            probs.append(f"显示文件 {rebuilt['schema']} 不得含 {k}")
    for k in ("version", "switch_record_date"):
        if not isinstance(published.get(k), str):
            probs.append(f"显示文件 {k} 类型不符")
    for name in ("backtest_rows", "rows"):
        got, want = published.get(name) or [], rebuilt[name]
        if len(got) != len(want):
            probs.append(f"显示文件 {name} 行数 {len(got)} ≠ 重建 {len(want)}")
        for a, b in zip(got, want):
            for k in sorted(set(a) | set(b)):
                if k not in a or k not in b or a[k] != b[k]:
                    probs.append(f"显示文件 {name} {b.get('date')} {k}：{a.get(k)!r} ≠ 重建 {b.get(k)!r}")
    return probs


def payload_hashes(fwd_dir: str) -> dict:
    out = {}
    for l in read_lines(os.path.join(fwd_dir, "rwarn_forward_payloads.jsonl")):
        out.setdefault(json.loads(l)["date"], sha(l))
    return out


# ---------------------------------------------------------------- 日历门（合并审查 R1 M03）
def calendar_problems(frozen: dict, cal) -> list[str]:
    """记录器主日历（含有效非计划休市登记）核定：回测日期全集 = [backtest_start, prev_session(D_launch)] 的全部
    交易日，backtest_start 为不早于请求起点的首个交易日，末行与清单终点 = prev_session(D_launch)，清单 master_dates 一致。"""
    probs = []
    m, rows = frozen.get("manifest") or {}, frozen.get("rows") or []
    D = m.get("D_launch")
    if not rows or not isinstance(D, str):
        return ["冻结文件没有回测行或 D_launch"]
    if not cal.is_session(D):
        return [f"D_launch {D} 不是记录器主日历的交易日"]
    prev = str(cal.prev(D).date())
    sess = [str(x.date()) for x in cal.idx]
    req = m.get("start_requested") or rows[0]["date"]
    start = next((x for x in sess if x >= req), None)
    want = [x for x in sess if start is not None and start <= x <= prev]
    got = [r.get("date") for r in rows]
    if got != want:
        miss, extra = sorted(set(want) - set(got)), sorted(set(got) - set(want))
        probs.append(f"回测日期集合与主日历 [{start}, {prev}] 不符：缺 {miss[:10]}（共 {len(miss)}），多 {extra[:10]}（共 {len(extra)}）")
    if got and got[-1] != prev:
        probs.append(f"回测末行 {got[-1]} ≠ prev_session({D}) = {prev}")
    if m.get("end") != prev:
        probs.append(f"清单终点 {m.get('end')} ≠ prev_session({D}) = {prev}")
    if m.get("master_dates") != want + [D]:
        probs.append("清单 master_dates 与记录器主日历不符")
    return probs


def calendar_gate(wdir: str) -> int:
    """`--calendar-gate <wprime 目录>`：只读该目录下的 display_backtest.json，用记录器 Calendar 与有效非计划休市登记核定。
    通过 → 0；不通过或无法核定 → 1（stdout 一行 JSON 写明原因）。供网站生成器在发布前以子进程调用。"""
    sys.path.insert(0, REPO)
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    try:
        with open(os.path.join(wdir, "display_backtest.json"), "rb") as f:
            frozen = json.loads(f.read())
        from fwd.config import load_params
        from wprime_check import load_calendar                    # tools/：记录器日历与有效休市登记（不导入 wprime）
        P = load_params()
        cal, shut, bad = load_calendar(P, os.path.dirname(os.path.abspath(wdir)))
        probs = calendar_problems(frozen, cal)
    except Exception as e:                                        # 无法核定即不通过
        probs, shut, bad = [f"日历门无法核定：{type(e).__name__}: {e}"], [], []
    print(json.dumps(dict(gate="calendar", ok=not probs, problems=probs, closures=sorted(shut), closures_invalid=bad),
                     ensure_ascii=False))
    return 0 if not probs else 1


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fwd-dir")
    ap.add_argument("--wdir")
    ap.add_argument("--display")
    ap.add_argument("--effective-date", help="独立核对 /4 的部署日（YYYY-MM-DD）")
    ap.add_argument("--calendar-gate", metavar="WPRIME_DIR")
    a = ap.parse_args(argv)
    if a.calendar_gate:
        return calendar_gate(a.calendar_gate)
    if not a.fwd_dir:
        ap.error("需要 --fwd-dir（或 --calendar-gate）")
    wdir = a.wdir or os.path.join(a.fwd_dir, "wprime")
    with open(os.path.join(wdir, "display_backtest.json"), "rb") as f:
        frozen = json.loads(f.read())
    sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
    sys.path.insert(0, os.path.abspath(os.path.dirname(__file__)))
    from fwd.config import load_params, import_engine
    from fwd.store import Store, SnapshotIndex, load_seed
    from wprime_check import load_calendar                    # tools/：数据加载与日历（不导入 wprime）
    P = load_params()
    engine, run_mod = import_engine(P)
    cal, shut, bad = load_calendar(P, a.fwd_dir)
    # M01：先核验清单完整性与全部身份；只用清单所列快照条目（核验原文字节）构造固定输入，清单外输入不进入重算
    probs, snap = identity_problems(frozen.get("manifest") or {}, P, run_mod.PARAMS, a.fwd_dir, cal, SnapshotIndex(a.fwd_dir))
    probs += snap
    if not snap and not any(x.startswith("清单缺字段") for x in probs):
        store = Store(load_seed(a.fwd_dir, P["seed_end"]), FixedIndex(a.fwd_dir, frozen["manifest"]["inputs"]["snapshots"]),
                      P["seed_end"])
        probs += backtest_problems(frozen, store, cal, engine, run_mod.PARAMS, P["seed_end"])
    probs += calendar_problems(frozen, cal)
    if a.display:
        with open(a.display, encoding="utf-8") as f:
            pub = json.load(f)
        try:
            rb = None
            schema = pub.get("schema")
            if schema in ("mw-wprime-display/3", "mw-wprime-display/4"):
                with open(os.path.join(wdir, "display_rebase.json"), "rb") as f:
                    rb = f.read()
            effective_date = None
            if schema == "mw-wprime-display/4":
                effective_date = a.effective_date or pub.get("effective_date")
                if not isinstance(effective_date, str):
                    raise ValueError("/4 缺少有效的 effective_date")
            probs += display_problems(pub, rebuild_display(wdir, frozen, payload_hashes(a.fwd_dir), rb, effective_date))
        except (ValueError, KeyError, OSError) as e:
            probs.append(f"重建失败：{e}")
    print(json.dumps(dict(backtest_rows=len(frozen["rows"]), problems=probs, closures=shut, closures_invalid=bad),
                     ensure_ascii=False, indent=1))
    return 0 if not probs else 1


if __name__ == "__main__":
    sys.exit(main())
