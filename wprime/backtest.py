"""W′ 展示回测与启用（两级预警展示设计 v6 §4 ＋ v9 §A；实现卡第 1、2 项）。

回测（v9 §A.1–§A.3）：对 [起点, prev_session(D_launch)] 内每个主日历交易日 d，在统一截点 upto（冻结时刻）下
调用 `calc.frame_at`（即 `fwd.daily.compute_day`，与主行同一路径）取当日灯帧；G2 按预登记 §3（舍入 9 位），
L5 一律缺失（四灯口径），W′、A′、n′ 由冻结 `engine.combine` 按可用灯规则给出，`tier` 按 v6 §1 真值表。
逐字段缺失，不整行清空；任何非预期异常（输入或快照 SHA-256 不符、读取或解析失败、函数异常）→ 冻结失败，
不得记为缺失。同一观测日多个版本沿用记录器 `Store` 的既有规则（Store.obs 的首次取值）。

固定输入视图（合并审查 R1 M02）：冻结开始时一次性读取快照索引中截点前已用的条目并核验原文字节（FrozenIndex），
指纹与逐日计算都只用这份列表；提升冻结文件前重新收集输入身份，与开始时不同 → 失败、不提升、不写标志。
冻结（v9 §A.4）：回测行与清单写在同一个文件 `display_backtest.json`（顶层 manifest、rows、rows_sha256），
一次原子写（临时文件 → 回读校验 → os.replace）。随后写启用标志 `display_switch.json`。
恢复：冻结文件已在而标志缺失 → 核对 rows_sha256、清单中的参数／代码／输入／快照／日历／设计 SHA 与当前一致，
再按清单的 upto 与快照条目重算核验，字节相同才写标志；任何不同 → 拒绝并保留现场（不用当前代码重新解释旧输入）。
标志已在：只比绑定字段（设计 SHA-256、冻结文件 SHA-256、D_launch、launch.json SHA-256，忽略 enabled_at；
Gemini S01）——相同 → 无操作；不同 → 拒绝。

不改 `pre_t0_series`、正式暖机、主行与 `fwd/`；只读 `fwd`。
"""
from __future__ import annotations
import datetime as dt
import json, os, traceback
import pandas as pd
from fwd import canon
from . import constants as K, records as R, launch as LA
from .calc import Ctx, combine_prime, frame_at
from .chain import verify_chain

SCHEMA = "mw-wprime-display-backtest/1"
SWITCH_SCHEMA = "mw-wprime-display-switch/1"
BACKTEST_START = "2024-01-02"            # 现行历史页旧 W 序列首日（历史回算归档 historical-replay-20261030-v2 首日）
ROW_KEYS = ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"]   # 补充 A：spx_close
SWITCH_KEYS = ["D_launch", "backtest_sha256", "design_sha256s", "enabled_at", "launch_sha256", "schema"]
BOUND_KEYS = ["D_launch", "backtest_sha256", "design_sha256s", "launch_sha256"]
TIERS = ("red", "yellow", "yellow_red_unknown", "none", "missing")
# 四份设计（v9 §A.4 清单）：展示 v6、展示 v9、WP v7、SA v4
DESIGNS = {"display_v6": K.DISPLAY_DESIGN_SHA256S[0], "display_v9": K.DISPLAY_DESIGN_SHA256S[1],
           "wp_v7": K.DESIGN_SHA256, "sa_v4": K.SUPPLEMENT_A_SHA256}
WPRIME_CODE = ["backtest.py", "calc.py", "constants.py"]     # 回测调用的 wprime 文件


class FreezeError(RuntimeError):
    """冻结失败（非预期异常）：不写回测与标志，保留诊断。"""


def tier_of(w, g) -> str:
    """v6 §1 层级真值表（主记录 computed 或回测行）。"""
    if w == 1:
        return "red"
    if w == 0:
        return {1: "yellow", 0: "none"}.get(g, "missing")
    return "yellow_red_unknown" if g == 1 else "missing"


# ---------------------------------------------------------------- 回测行
def backtest_rows(ctx: Ctx, start: str, end: str, upto: dt.datetime) -> tuple[list[dict], list[str]]:
    """返回 (回测行, 主日历中 [start, end] 的日期)。主日历取自 end 当日的灯帧索引（与 compute_day 同一主日历）。"""
    df_end, _, _ = frame_at(ctx, end, upto)
    master = [str(d.date()) for d in df_end.index]
    if end not in master:
        raise FreezeError(f"回测终点 {end} 不在主日历中")
    dates = [d for d in master if start <= d <= end]
    rows = []
    for d in dates:
        df, g, _ = frame_at(ctx, d, upto)
        ts = pd.Timestamp(d)
        L1, L2, L3 = (canon.flag(df.loc[ts, k]) for k in ("L1", "L2", "L3"))
        G2 = canon.clean(g.loc[ts, "G2"])
        if G2 not in (0, 1, None):
            raise FreezeError(f"{d} G2 取值非法：{G2!r}")
        c = combine_prime(ctx, L1, L2, L3, G2, None)            # 四灯口径：L5 一律缺失
        C = df.loc[ts, "C"]                                     # 补充 A：该日回测所用 SPX 收盘（同一帧），缺则 null
        spx = None if C is None or pd.isna(C) else round(float(C), 6)
        rows.append(dict(date=d, w_prime=c["W_prime"], g2=G2, a_prime=c["A_prime"], n_prime=c["n_prime"],
                         tier=tier_of(c["W_prime"], G2), source="backtest", spx_close=spx))
    return rows, dates


# ---------------------------------------------------------------- 清单（指纹）
def _sha(p):
    return K.sha256_file(p) if os.path.exists(p) else None


SERIES = ("spx", "vix", "oas")
ENTRY_KEYS = ("source", "kind", "file", "sha256", "received_at")


class FrozenIndex:
    """冻结开始时一次性读取的快照视图（合并审查 R1 M02；W′ 侧只读包装，不改 fwd/）：截点前已用的 spx、vix、oas 条目
    及其已核验的原文字节。与 fwd.store.SnapshotIndex 同接口子集（records、parsed、dir），之后索引的任何追加都不可见。"""

    def __init__(self, base_dir: str, recs: list, bodies: dict):
        self.dir = base_dir
        self._recs = [dict(r) for r in recs]
        self._bodies = dict(bodies)
        self._cache = {}

    def records(self):
        return [dict(r) for r in self._recs]

    def parsed(self, rec):
        from fwd.sources import parse_body
        from fwd.config import sha256_bytes
        k = (rec["source"], rec["sha256"])
        if k not in self._cache:
            b = self._bodies[rec["file"]]
            if sha256_bytes(b) != rec["sha256"]:
                raise FreezeError(f"快照 {rec['file']} 的原文 SHA-256 与索引不符")
            self._cache[k] = parse_body(rec["kind"], b, rec["source"])
        return self._cache[k]


def snapshot_view(store, upto: dt.datetime) -> tuple[list[dict], "FrozenIndex | None"]:
    """一次性读取快照索引：截点前已用的条目（按来源、取得时刻排序，与 Store.used_records 同序）并核验原文字节。
    返回 (清单条目, 固定索引)；存储没有快照索引（测试注入的合成存储）→ ([], None)。"""
    if not hasattr(store, "index"):
        return [], None
    from fwd.config import sha256_bytes
    from fwd.timeutil import parse_iso
    recs = [r for r in store.index.records() if r.get("used") and r.get("source") in SERIES
            and parse_iso(r["received_at"]) <= upto]
    recs = sorted(recs, key=lambda r: (SERIES.index(r["source"]), parse_iso(r["received_at"])))
    bodies = {}
    for r in recs:
        p = os.path.join(store.index.dir, r["file"])
        try:
            with open(p, "rb") as f:
                b = f.read()
        except OSError as e:
            raise FreezeError(f"快照 {r['file']} 无法读取：{e}")
        if sha256_bytes(b) != r["sha256"]:
            raise FreezeError(f"快照 {r['file']} 的原文 SHA-256 与索引不符")
        bodies[r["file"]] = b
    return [{k: r.get(k) for k in ENTRY_KEYS} for r in recs], FrozenIndex(store.index.dir, recs, bodies)


def fixed_ctx(ctx: Ctx, upto: dt.datetime) -> tuple[Ctx, list[dict]]:
    """用一次性读取的固定快照视图构造计算上下文（种子、日历、参数、引擎不变）。"""
    entries, idx = snapshot_view(ctx.store, upto)
    if idx is None:
        return ctx, []
    from fwd.store import Store
    return Ctx(P=ctx.P, engine=ctx.engine, RP=ctx.RP, store=Store(ctx.store.seed, idx, ctx.store.seed_end),
               cal=ctx.cal), entries


def collect_inputs(ctx: Ctx, fwd_dir: str, upto: dt.datetime, entries: list | None = None) -> dict:
    """种子清单及其所列文件、截点前已用快照条目及原文的 SHA-256。不符 → FreezeError。
    entries：冻结开始时一次性读取的快照条目（M02）；None → 现在读取一次（恢复与提升前复核用）。"""
    seed = None
    sm = os.path.join(fwd_dir, "seed", "seed_manifest.json")
    if os.path.exists(sm):
        with open(sm, encoding="utf-8") as f:
            man = json.load(f)
        files = {}
        for k, m in sorted(man.items()):
            got = _sha(os.path.join(fwd_dir, "seed", m["file"]))
            if got != m["sha256"]:
                raise FreezeError(f"种子文件 {m['file']} 的 SHA-256 与种子清单不符")
            files[m["file"]] = got
        seed = dict(seed_manifest_sha256=K.sha256_file(sm), files=files)
    if entries is None:
        entries, _ = snapshot_view(ctx.store, upto)
    return dict(seed=seed, snapshots=[dict(e) for e in entries])


def fingerprint(ctx: Ctx, fwd_dir: str, upto: dt.datetime, entries: list | None = None) -> dict:
    """清单中用于恢复核对的部分：参数、代码、输入、快照、日历文件、设计。"""
    from fwd import cal as FC, closures as CL, config as CF
    eng = os.path.join(CF.ROOT, ctx.P["engine_file"])
    code = {f"wprime/{f}": _sha(os.path.join(K.HERE, f)) for f in WPRIME_CODE}
    code.update({f"fwd/{f}": h for f, h in CF.code_hashes().items()})
    code["engine"] = _sha(eng)
    return dict(params=dict(fwd_params_sha256=canon.hash_obj(ctx.P), rwarn_params_sha256=canon.hash_obj(ctx.RP),
                            engine_sha256=ctx.P.get("engine_sha256")),
                code=code, inputs=collect_inputs(ctx, fwd_dir, upto, entries),
                calendar=dict(sessions_file_sha256=_sha(FC._F), closures_file_sha256=_sha(CL.FILE),
                              sessions_sha256=canon.hash_obj([str(d.date()) for d in ctx.cal.idx])),
                designs=dict(DESIGNS))


def freeze(ctx: Ctx, fwd_dir: str, D_launch: str, upto: dt.datetime, start: str = BACKTEST_START) -> tuple[bytes, dict]:
    """计算回测，返回 (冻结文件的规范字节, 输入身份)；不写盘。upto 为 UTC 时刻。
    M02：开始时一次性读取快照条目并核验原文字节，指纹与逐日计算都只用这份固定视图。"""
    upto = upto.astimezone(dt.timezone.utc)
    end = str(ctx.cal.prev(D_launch).date())
    fctx, entries = fixed_ctx(ctx, upto)
    fp = fingerprint(fctx, fwd_dir, upto, entries)
    rows, dates = backtest_rows(fctx, start, end, upto)
    if not rows:
        raise FreezeError("回测范围内没有主日历交易日")
    man = dict(schema=SCHEMA, upto=upto.isoformat(), D_launch=D_launch, start=rows[0]["date"], end=end,
               start_requested=start, n_rows=len(rows), master_dates=dates + [D_launch], **fp)
    return canon.line_bytes(dict(manifest=man, rows=rows, rows_sha256=canon.hash_obj(rows))), fp["inputs"]


def freeze_bytes(ctx: Ctx, fwd_dir: str, D_launch: str, upto: dt.datetime, start: str = BACKTEST_START) -> bytes:
    return freeze(ctx, fwd_dir, D_launch, upto, start)[0]


def recheck_inputs(ctx: Ctx, fwd_dir: str, upto: dt.datetime, inputs: dict):
    """M02：提升冻结文件前重新收集输入身份（种子与截点前已用快照条目及原文字节），与冻结开始时不同 → FreezeError。"""
    now = collect_inputs(ctx, fwd_dir, upto.astimezone(dt.timezone.utc))
    if now != inputs:
        raise FreezeError("冻结期间输入身份发生变化（快照索引或种子被追加／改动）：不提升冻结文件、不写标志")


def freeze_and_promote(paths: R.Paths, ctx: Ctx, fwd_dir: str, D_launch: str, now: dt.datetime,
                       start: str = BACKTEST_START) -> bytes:
    """新冻结：计算 → 提升前复核输入身份 → 原子写冻结文件。返回冻结文件字节。"""
    bb, inputs = freeze(ctx, fwd_dir, D_launch, now, start)
    recheck_inputs(ctx, fwd_dir, now, inputs)
    R.atomic_write(paths.display_backtest, bb, what="冻结回测文件")
    return bb


def check_frozen(b: bytes) -> tuple[dict | None, list[str]]:
    """冻结文件自身结构与 rows_sha256。返回 (内容, 问题)。"""
    try:
        o = json.loads(b)
    except ValueError:
        return None, ["冻结文件无法解析"]
    if not isinstance(o, dict) or sorted(o) != ["manifest", "rows", "rows_sha256"] or not canon.is_canonical_line(b):
        return None, ["冻结文件不是规范的 {manifest, rows, rows_sha256}"]
    m, rows = o["manifest"], o["rows"]
    probs = []
    if not isinstance(m, dict) or m.get("schema") != SCHEMA:
        probs.append("冻结文件清单 schema 不符")
    if not isinstance(rows, list) or canon.hash_obj(rows) != o["rows_sha256"]:
        probs.append("冻结文件 rows_sha256 与回测行不符")
    elif not all(isinstance(r, dict) and sorted(r) == ROW_KEYS for r in rows):
        probs.append("冻结文件回测行字段不符")
    return o, probs


# ---------------------------------------------------------------- 标志
def switch_bytes(D_launch: str, launch_sha: str, backtest_sha: str, now: dt.datetime) -> bytes:
    return canon.line_bytes(dict(schema=SWITCH_SCHEMA, D_launch=D_launch, launch_sha256=launch_sha,
                                 design_sha256s=list(K.DISPLAY_DESIGN_SHA256S), backtest_sha256=backtest_sha,
                                 enabled_at=now.astimezone(dt.timezone.utc).isoformat()))


def read_switch(paths: R.Paths) -> tuple[dict | None, list[str]]:
    if not os.path.exists(paths.display_switch):
        return None, []
    with open(paths.display_switch, "rb") as f:
        b = f.read()
    try:
        o = json.loads(b)
    except ValueError:
        return None, ["启用标志无法解析"]
    if not isinstance(o, dict) or sorted(o) != SWITCH_KEYS or o.get("schema") != SWITCH_SCHEMA \
            or not canon.is_canonical_line(b):
        return None, ["启用标志格式不符"]
    return o, []


# ---------------------------------------------------------------- enable-display
def _result(status, reason=None, **kw):
    return dict(status=status, reason=reason, **kw)


def preconditions(paths: R.Paths, token_check: dict) -> tuple[dict | None, str | None]:
    """v9 §A.4 第 1 步。返回 (launch.json 内容, 拒绝原因)。只读。"""
    if not token_check or not token_check.get("ok"):
        return None, "补充登记 A 令牌核验未通过"
    if not os.path.exists(paths.launch):
        return None, "launch.json 不存在（W′ 尚未上线）"
    probs = LA.check_launch(paths)
    if probs:
        return None, "launch.json 绑定核对未通过：" + "；".join(probs)
    L = LA.read_launch(paths)
    chk = verify_chain(R.main_lines(paths))
    if chk["first_break"] is not None:
        return None, f"主记录链第 {chk['first_break'] + 1} 行起不可信：{chk['reason']}"
    row = {r["date"]: r for r in chk["rows"]}.get(L["D_launch"])
    if row is None or row.get("status") != "computed":
        return None, f"D_launch（{L['D_launch']}）当日主行不存在或不是 computed"
    return L, None


def enable_display(paths: R.Paths, ctx: Ctx, fwd_dir: str, now: dt.datetime, token_check: dict, log=print,
                   start: str = BACKTEST_START) -> dict:
    """`python -m wprime enable-display` 的主体（调用方持有 W′ 写锁）。返回 dict(status=enabled|noop|refused|failed)。"""
    try:
        L, why = preconditions(paths, token_check)
    except Exception as e:                                 # 主记录末行不完整等：拒绝，不写任何文件
        return _result("refused", f"前提核对失败：{type(e).__name__}: {e}")
    if why:
        return _result("refused", why)
    D = L["D_launch"]
    launch_sha = K.sha256_file(paths.launch)
    sw, sw_probs = read_switch(paths)
    if sw_probs:
        return _result("refused", "；".join(sw_probs))
    have_bt = os.path.exists(paths.display_backtest)
    # 标志已在：只比绑定字段（忽略 enabled_at）
    if sw is not None:
        if not have_bt:
            return _result("refused", "启用标志存在而冻结文件缺失：保留现场")
        with open(paths.display_backtest, "rb") as f:
            bb = f.read()
        o, probs = check_frozen(bb)
        if probs:
            return _result("refused", "冻结文件核对未通过：" + "；".join(probs))
        want = dict(D_launch=D, backtest_sha256=K.sha256_file(paths.display_backtest),
                    design_sha256s=list(K.DISPLAY_DESIGN_SHA256S), launch_sha256=launch_sha)
        if {k: sw[k] for k in BOUND_KEYS} == want and o["manifest"].get("D_launch") == D:
            return _result("noop", "启用标志已存在且绑定字段相同")
        return _result("refused", "启用标志已存在且绑定字段不同：标志不可改写")
    try:
        if have_bt:                                        # 恢复：冻结文件已提升而标志缺失
            with open(paths.display_backtest, "rb") as f:
                bb = f.read()
            o, probs = check_frozen(bb)
            if probs:
                return _result("refused", "冻结文件核对未通过（保留现场）：" + "；".join(probs))
            m = o["manifest"]
            if m.get("D_launch") != D:
                return _result("refused", "冻结文件的 D_launch 与 launch.json 不符（保留现场）")
            upto = dt.datetime.fromisoformat(m["upto"])
            cur = fingerprint(ctx, fwd_dir, upto)
            diff = sorted(k for k in cur if m.get(k) != cur[k])
            if diff:
                return _result("refused", f"冻结清单与当前不一致（{'、'.join(diff)}）：拒绝，不用当前代码重新解释旧输入")
            again, ins = freeze(ctx, fwd_dir, D, upto, m.get("start_requested", start))
            recheck_inputs(ctx, fwd_dir, upto, ins)
            if again != bb:
                return _result("refused", "按清单截点与快照条目重算的冻结文件与已有文件不同：拒绝并保留现场")
            log("冻结文件已存在：按清单重算核验一致，续写启用标志")
            recovered = True
        else:
            if os.path.exists(paths.display_backtest + ".tmp"):
                os.remove(paths.display_backtest + ".tmp")  # 未完成冻结：不得从临时文件启用，重新冻结
                log("发现未完成冻结的临时文件：已删除，重新冻结")
            bb = freeze_and_promote(paths, ctx, fwd_dir, D, now, start)
            recovered = False
        R.atomic_write(paths.display_switch, switch_bytes(D, launch_sha, K.sha256_file(paths.display_backtest), now),
                       what="启用标志")
    except Exception as e:
        return _result("failed", f"{type(e).__name__}: {e}", diagnostics=traceback.format_exc())
    o = json.loads(bb)
    return _result("enabled", None, recovered=recovered, D_launch=D, backtest_start=o["manifest"]["start"],
                   backtest_end=o["manifest"]["end"], backtest_rows=o["manifest"]["n_rows"],
                   backtest_sha256=K.sha256_file(paths.display_backtest))
