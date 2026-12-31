"""两级预警展示：W′ 回测、冻结、启用与恢复（展示设计 v9 §A、§D；实现卡第 1、2、6 项）。

合成世界见 tests/wprime_synth.py（不联网、模拟 TSA）。期望值在本文件独立写出（真值表、逐字段缺失的结论），
回测公开字段另由独立核对脚本 tools/wprime_display_check.py（不导入 wprime）重算比较（CLAUDE.md 第 7 条）。
"""
import copy, datetime as dt, json, os, shutil, sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from fwd.timeutil import at_et
from wprime import backtest as BT, constants as K, launch as LA, records as R

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(REPO / "tools"))
from wprime_synth import World, ensure_git  # noqa: E402
import wprime_display_check as DC  # noqa: E402

# v6 §1 层级真值表（独立写出）：(W′, G2) → tier
TRUTH = {(1, 1): "red", (1, 0): "red", (1, None): "red",
         (0, 1): "yellow", (0, 0): "none", (0, None): "missing",
         (None, 1): "yellow_red_unknown", (None, 0): "missing", (None, None): "missing"}
START = "2026-10-01"


def test_truth_table_nine_cells():
    for (w, g), t in TRUTH.items():
        assert BT.tier_of(w, g) == t, (w, g)
        assert DC.tier(w, g) == t, (w, g)


# ---------------------------------------------------------------- 回测：四灯口径、逐字段缺失（不整行清空）
def _drop(w: World, name: str, dates):
    """从 seed_end 之后的观测中删去这些日期（模拟当日观测缺失）。"""
    s = w.store.after[name]
    w.store.after[name] = s.drop([pd.Timestamp(d) for d in dates])


def _set_oas(w: World, fn):
    s = w.store.after["oas"]
    w.store.after["oas"] = pd.Series([fn(d, x) for d, x in s.items()], index=s.index)


def _rise(d, x):
    """9-28 起每个日历日 +0.04（至 10-23 封顶），使 10 月中起 G2 = 1。"""
    k = min(max((d - pd.Timestamp("2026-09-27")).days, 0), 26)
    return round(3.0 + 0.04 * k, 4)


def _layer1(w, rows, dates_end="2026-11-11", D="2026-11-12", upto=None):
    frozen = dict(manifest=dict(D_launch=D, end=dates_end, start=rows[0]["date"], start_requested=START,
                                upto=upto.isoformat(), master_dates=[r["date"] for r in rows] + [D]),
                  rows=rows, rows_sha256=__import__("fwd").canon.hash_obj(rows))
    return DC.backtest_problems(frozen, w.store, w.cal, w.engine, w.RP, w.P["seed_end"])


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _rows(w, end="2026-11-11"):
    upto = at_et("2026-11-13", "08:00:00").astimezone(dt.timezone.utc)
    rows, dates = BT.backtest_rows(w.ctx(), START, end, upto)
    return rows, dates, upto


def test_backtest_four_light_rows_every_master_day(world):
    w = world
    _set_oas(w, _rise)
    rows, dates, upto = _rows(w)
    master = [str(x.date()) for x in w.cal.sessions(START, "2026-11-11")]
    assert [r["date"] for r in rows] == master == dates                  # 主日历每个交易日一行
    for r in rows:
        assert sorted(r) == ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"]
        t = w.truth["spx"].get(pd.Timestamp(r["date"]))
        assert r["spx_close"] == (None if t is None else round(float(t), 6))       # 补充 A：回测所用 SPX 收盘
        assert r["source"] == "backtest" and r["a_prime"] <= 4           # 四灯口径：L5 恒缺失
        assert r["tier"] == TRUTH[(r["w_prime"], r["g2"])]
    assert any(r["g2"] == 1 for r in rows) and any(r["g2"] == 0 for r in rows)
    assert _layer1(w, rows, upto=upto) == []                             # 独立重算一致


def test_spx_missing_keeps_g2_and_gives_yellow_red_unknown(world):
    w = world
    _set_oas(w, _rise)
    _drop(w, "spx", ["2026-10-20"])
    rows, _, upto = _rows(w)
    r = {x["date"]: x for x in rows}["2026-10-20"]
    # SPX 缺失：L1、L3 缺失；L2（VIX）与 G2（OAS）照常 → 可用 2 盏，W′ 不可判，G2 = 1 保留
    assert r == dict(date="2026-10-20", w_prime=None, g2=1, a_prime=2, n_prime=None, tier="yellow_red_unknown",
                     source="backtest", spx_close=None)
    assert _layer1(w, rows, upto=upto) == []


def test_g2_missing_with_l1_l3_complete(world):
    w = world
    _drop(w, "oas", w.cal.sessions("2026-09-28", "2026-10-02"))           # 只缺 OAS（龄 > 3 后 H 缺失）
    rows, _, upto = _rows(w)
    r = {x["date"]: x for x in rows}["2026-10-02"]
    assert r == dict(date="2026-10-02", w_prime=None, g2=None, a_prime=3, n_prime=None, tier="missing",
                     source="backtest", spx_close=round(float(w.truth["spx"][pd.Timestamp("2026-10-02")]), 6))
    assert _layer1(w, rows, upto=upto) == []


def test_all_inputs_missing_row_kept_with_all_fields_null(world):
    w = world
    gap = w.cal.sessions("2026-09-28", "2026-10-02")
    for n in ("spx", "vix", "oas"):
        _drop(w, n, gap)
    rows, _, upto = _rows(w)
    r = {x["date"]: x for x in rows}["2026-10-02"]
    assert r == dict(date="2026-10-02", w_prime=None, g2=None, a_prime=0, n_prime=None, tier="missing",
                     source="backtest", spx_close=None)
    assert _layer1(w, rows, upto=upto) == []


def test_supplement_a_recorder_missing_price_filled_by_backtest_view(world):
    """补充 A：记录器当日取数时 SPX 尚未取得（载荷 spx_close 缺失，如 11-03、11-10 断网），冻结截点更晚的回测取得同日收盘。"""
    w = world
    p = w.payload("2026-11-10", frozen_at=at_et("2026-11-10", "12:00:00"))   # SPX 合成可得时刻为 16:30
    assert p["spx_close"] is None
    rows, _, upto = _rows(w)
    r = {x["date"]: x for x in rows}["2026-11-10"]
    assert r["spx_close"] == round(float(w.truth["spx"][pd.Timestamp("2026-11-10")]), 6)
    assert _layer1(w, rows, upto=upto) == []                             # 独立核对按同一截点重算 spx_close 一致


@pytest.mark.parametrize("bug", ["combine", "missing", "tier", "spx"])
def test_layer1_detects_mutations(world, monkeypatch, bug):
    """变异负例：错误组合、错误缺失投影、错误 tier → 独立核对必须报差异。"""
    w = world
    _set_oas(w, _rise)
    _drop(w, "spx", ["2026-10-20"])
    if bug == "combine":                                                 # 错误组合：亮 ≥ 1 盏即亮
        real = BT.combine_prime

        def wrong(ctx, *L):
            c = real(ctx, *L)
            return dict(c, W_prime=None if c["n_prime"] is None else int(c["n_prime"] >= 1))
        monkeypatch.setattr(BT, "combine_prime", wrong)
    elif bug == "missing":
        real = BT.combine_prime
        monkeypatch.setattr(BT, "combine_prime", lambda ctx, L1, L2, L3, G2, L5: real(ctx, L1 if L1 is not None else 0, L2, L3, G2, L5))
    elif bug == "tier":
        monkeypatch.setattr(BT, "tier_of", lambda w_, g: "none" if (w_, g) == (None, 1) else TRUTH[(w_, g)])
    else:                                                                # 补充 A：收盘取错（舍入到整数）
        real_rows = BT.backtest_rows

        def wrong_spx(*a):
            rs, ds = real_rows(*a)
            return [dict(r, spx_close=None if r["spx_close"] is None else float(round(r["spx_close"]))) for r in rs], ds
        monkeypatch.setattr(BT, "backtest_rows", wrong_spx)
    rows, _, upto = _rows(w)
    assert _layer1(w, rows, upto=upto), bug


# ---------------------------------------------------------------- 冻结与启用（需已上线的合成世界）
@pytest.fixture(scope="module")
def launched(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("wpd")
    if shutil.which("git") is None and os.path.isdir(r"C:\Execute\Git\bin"):
        os.environ["PATH"] = r"C:\Execute\Git\bin" + os.pathsep + os.environ.get("PATH", "")
    w = World(tmp)
    for d in ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12"]:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp)
    r = w.run(at_et("2026-11-12", "23:40:00"))
    assert r["status"] == "ok", r
    return w


@pytest.fixture
def env(launched, tmp_path):
    """每个测试一份独立的 W′ 目录副本（世界的存储与日历共用，只读）。"""
    w = launched
    fwd = tmp_path / "forward"
    shutil.copytree(w.fwd_dir, fwd)
    paths = R.Paths(str(fwd / "wprime"))
    now = at_et("2026-11-13", "08:00:00")
    tok = LA.check_supplement_token(w.P, w.roots, w.inter, now, w.token_dir, {})
    assert tok["ok"]
    return w, paths, str(fwd), now, tok


def _enable(w, paths, fwd, now, tok, ctx=None, **kw):
    return BT.enable_display(paths, ctx or w.ctx(), fwd, now, tok, log=lambda m: None, start=START, **kw)


def _files(paths):
    return {n: os.path.exists(p) for n, p in (("bt", paths.display_backtest), ("sw", paths.display_switch),
                                               ("tmp", paths.display_backtest + ".tmp"))}


def test_enable_writes_frozen_then_flag(env):
    w, paths, fwd, now, tok = env
    r = _enable(w, paths, fwd, now, tok)
    assert r["status"] == "enabled" and not r["recovered"], r
    assert r["backtest_end"] == "2026-11-11" and r["D_launch"] == "2026-11-12"
    o = json.loads(Path(paths.display_backtest).read_bytes())
    assert sorted(o) == ["manifest", "rows", "rows_sha256"]
    m = o["manifest"]
    for k in ("upto", "D_launch", "start", "end", "n_rows", "inputs", "calendar", "params", "code", "designs", "master_dates"):
        assert k in m, k
    assert m["designs"] == {"display_v6": K.DISPLAY_DESIGN_SHA256S[0], "display_v9": K.DISPLAY_DESIGN_SHA256S[1],
                            "wp_v7": K.DESIGN_SHA256, "sa_v4": K.SUPPLEMENT_A_SHA256}
    assert "wprime/backtest.py" in m["code"] and "engine" in m["code"] and any(k.startswith("fwd/") for k in m["code"])
    sw = json.loads(Path(paths.display_switch).read_bytes())
    assert sw["backtest_sha256"] == K.sha256_file(paths.display_backtest)
    assert sw["launch_sha256"] == K.sha256_file(paths.launch) and sw["D_launch"] == "2026-11-12"
    assert sw["design_sha256s"] == K.DISPLAY_DESIGN_SHA256S
    # 独立核对第①层
    assert DC.backtest_problems(o, w.store, w.cal, w.engine, w.RP, w.P["seed_end"]) == []


def test_preconditions_refuse_and_write_nothing(env, tmp_path):
    w, paths, fwd, now, tok = env
    bad = dict(tok, ok=False)
    assert _enable(w, paths, fwd, now, bad)["status"] == "refused"
    assert not any(_files(paths).values())
    os.remove(paths.launch)
    r = _enable(w, paths, fwd, now, tok)
    assert r["status"] == "refused" and "launch.json" in r["reason"]
    assert not any(_files(paths).values())


def test_refuse_when_d_launch_row_missing(tmp_path):
    ensure_git(pytest.MonkeyPatch())
    w = World(tmp_path)
    for d in ["2026-11-09", "2026-11-10", "2026-11-11"]:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp_path)
    assert w.run(at_et("2026-11-12", "23:40:00"))["status"] == "ok"     # 上线日 11-12 无载荷：无当日主行
    paths = R.Paths(w.wdir)
    now = at_et("2026-11-13", "08:00:00")
    tok = LA.check_supplement_token(w.P, w.roots, w.inter, now, w.token_dir, {})
    r = BT.enable_display(paths, w.ctx(), w.fwd_dir, now, tok, log=lambda m: None, start=START)
    assert r["status"] == "refused" and "D_launch" in r["reason"]
    assert not os.path.exists(paths.display_backtest) and not os.path.exists(paths.display_switch)


def test_interrupt_after_tmp_before_replace_refreezes(env, monkeypatch):
    w, paths, fwd, now, tok = env
    real = os.replace

    def boom(a, b):
        if str(b) == paths.display_backtest:
            raise OSError("模拟中断：临时文件已写、替换前")
        return real(a, b)
    monkeypatch.setattr(os, "replace", boom)
    assert _enable(w, paths, fwd, now, tok)["status"] == "failed"
    assert _files(paths) == dict(bt=False, sw=False, tmp=True)            # 只有临时文件：不得从它启用
    monkeypatch.setattr(os, "replace", real)
    later = now + dt.timedelta(hours=1)
    r = _enable(w, paths, fwd, later, tok)
    assert r["status"] == "enabled" and not r["recovered"]
    assert _files(paths) == dict(bt=True, sw=True, tmp=False)
    assert json.loads(Path(paths.display_backtest).read_bytes())["manifest"]["upto"] == later.astimezone(dt.timezone.utc).isoformat()


def _crash_before_flag(env, monkeypatch):
    w, paths, fwd, now, tok = env
    real = R.atomic_write

    def boom(path, b, tmp=None, what=""):
        if path == paths.display_switch:
            raise OSError("模拟中断：冻结文件已提升、标志前")
        return real(path, b, tmp, what)
    monkeypatch.setattr(R, "atomic_write", boom)
    assert _enable(w, paths, fwd, now, tok)["status"] == "failed"
    monkeypatch.setattr(R, "atomic_write", real)
    assert _files(paths) == dict(bt=True, sw=False, tmp=False)


def test_interrupt_after_replace_before_flag_recovers(env, monkeypatch):
    w, paths, fwd, now, tok = env
    _crash_before_flag(env, monkeypatch)
    before = Path(paths.display_backtest).read_bytes()
    r = _enable(w, paths, fwd, now + dt.timedelta(days=3), tok)             # 跨日后续写：回测不变
    assert r["status"] == "enabled" and r["recovered"], r
    assert Path(paths.display_backtest).read_bytes() == before
    assert json.loads(before)["manifest"]["end"] == "2026-11-11"


@pytest.mark.parametrize("what", ["params", "code", "inputs"])
def test_interrupt_after_replace_then_binding_differs_refuses(env, monkeypatch, what):
    w, paths, fwd, now, tok = env
    seed = Path(fwd) / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "x.csv").write_text("a\n1\n")
    (seed / "seed_manifest.json").write_text(json.dumps({"x": dict(file="x.csv", sha256=K.sha256_file(seed / "x.csv"))}))
    _crash_before_flag(env, monkeypatch)
    before = Path(paths.display_backtest).read_bytes()
    ctx = w.ctx()
    if what == "params":
        ctx.P = dict(ctx.P, extra_param=1)
    elif what == "code":
        from fwd import config as CF
        real = CF.code_hashes
        monkeypatch.setattr(CF, "code_hashes", lambda: dict(real(), **{"daily.py": "0" * 64}))
    else:
        (seed / "x.csv").write_text("a\n2\n")
        (seed / "seed_manifest.json").write_text(json.dumps({"x": dict(file="x.csv", sha256=K.sha256_file(seed / "x.csv"))}))
    r = _enable(w, paths, fwd, now, tok, ctx=ctx)
    assert r["status"] == "refused" and what in r["reason"], r
    assert Path(paths.display_backtest).read_bytes() == before and not os.path.exists(paths.display_switch)


def test_recompute_differs_refuses(env, monkeypatch):
    w, paths, fwd, now, tok = env
    _crash_before_flag(env, monkeypatch)
    ctx = copy.copy(w.ctx())
    st = copy.copy(w.store)
    st.after = dict(w.store.after, oas=w.store.after["oas"] + 0.5)          # 同一截点下的观测被改（快照条目不变）
    ctx.store = st
    r = _enable(w, paths, fwd, now, tok, ctx=ctx)
    assert r["status"] == "refused" and "重算" in r["reason"], r
    assert not os.path.exists(paths.display_switch)


def test_input_sha_mismatch_is_failure_not_missing(env):
    w, paths, fwd, now, tok = env
    seed = Path(fwd) / "seed"
    seed.mkdir(exist_ok=True)
    (seed / "x.csv").write_text("a\n1\n")
    (seed / "seed_manifest.json").write_text(json.dumps({"x": dict(file="x.csv", sha256="0" * 64)}))
    r = _enable(w, paths, fwd, now, tok)
    assert r["status"] == "failed" and "FreezeError" in r["reason"]
    assert not any(_files(paths).values())


@pytest.mark.parametrize("where", ["frame", "store"])
def test_injected_exception_fails_freeze(env, monkeypatch, where):
    w, paths, fwd, now, tok = env
    ctx = w.ctx()
    if where == "frame":
        real = BT.frame_at
        monkeypatch.setattr(BT, "frame_at", lambda c, d, u: (_ for _ in ()).throw(RuntimeError("注入异常")) if d == "2026-10-15" else real(c, d, u))
    else:
        class Bad:
            seed = ctx.store.seed

            def obs(self, name, upto=None):
                raise OSError("读取异常")
        ctx.store = Bad()
    r = _enable(w, paths, fwd, now, tok, ctx=ctx)
    assert r["status"] == "failed" and r["diagnostics"], r
    assert not any(_files(paths).values())


def test_flag_idempotent_ignores_enabled_at_and_refuses_changes(env):
    w, paths, fwd, now, tok = env
    assert _enable(w, paths, fwd, now, tok)["status"] == "enabled"
    assert _enable(w, paths, fwd, now + dt.timedelta(days=2), tok)["status"] == "noop"
    o = json.loads(Path(paths.display_switch).read_bytes())
    from fwd import canon
    Path(paths.display_switch).write_bytes(canon.line_bytes(dict(o, enabled_at="2030-01-01T00:00:00+00:00")))
    assert _enable(w, paths, fwd, now, tok)["status"] == "noop"            # Gemini S01：只比绑定字段
    Path(paths.display_switch).write_bytes(canon.line_bytes(dict(o, D_launch="2026-11-13")))
    assert _enable(w, paths, fwd, now, tok)["status"] == "refused"
    Path(paths.display_switch).write_bytes(canon.line_bytes(o))
    b = json.loads(Path(paths.display_backtest).read_bytes())
    b["rows"][0]["g2"] = 1 - (b["rows"][0]["g2"] or 0)
    b["rows_sha256"] = canon.hash_obj(b["rows"])
    Path(paths.display_backtest).write_bytes(canon.line_bytes(b))
    assert _enable(w, paths, fwd, now, tok)["status"] == "refused"         # 冻结文件被改：绑定 SHA 不符
    Path(paths.display_switch).write_text("{bad")
    assert _enable(w, paths, fwd, now, tok)["status"] == "refused"


def test_cli_subcommand_registered():
    import argparse
    from wprime import __main__ as M
    src = Path(M.__file__).read_text(encoding="utf-8")
    assert '"enable-display": cmd_enable_display' in src and 'sp.add_parser("enable-display")' in src
    assert "backtest.py" in K.CODE_FILES
