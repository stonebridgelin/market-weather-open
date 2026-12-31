"""补充 B 合并版 §10 的 A（延伸计算与独立复算）、B（授权与跨平台字节）、E（制备与封存）。期望值在本文件独立写出。"""
import datetime as dt, json, os, shutil, subprocess, sys, threading
from pathlib import Path

import pytest

from fwd.store import SnapshotIndex
from fwd.timeutil import at_et

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "tools"))
import rebase_world as RW  # noqa: E402
from rebase_world import D_LAUNCH, L2, EXT_DAYS, UPTO, LATER, canon, sha  # noqa: E402


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    from wprime_synth import World
    from wprime import backtest as BT, launch as LA, records as R
    tmp = tmp_path_factory.mktemp("rebase")
    if shutil.which("git") is None and os.path.isdir(r"C:\Execute\Git\bin"):
        os.environ["PATH"] = r"C:\Execute\Git\bin" + os.pathsep + os.environ.get("PATH", "")
    w = World(tmp)
    for d in RW.DAYS:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp)
    for d in RW.DAYS[3:]:
        assert w.run(at_et(d, "23:40:00"))["status"] == "ok"
    now = at_et("2026-11-20", "23:50:00")
    tok = LA.check_supplement_token(w.P, w.roots, w.inter, now, w.token_dir, {})
    r = BT.enable_display(R.Paths(w.wdir), w.ctx(), w.fwd_dir, now, tok, log=lambda m: None, start="2026-10-01")
    assert r["status"] == "enabled", r
    RW.write_snapshots(w)
    return w


@pytest.fixture
def world(base, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    w = RW.copy_world(base, tmp_path)
    w.repo = RW.make_code_repo(tmp_path / "code")
    return w


def _paths(w):
    from wprime import records as R
    return R.Paths(w.wdir)


def _prep(w, now=UPTO, gate=lambda: None, ctx=None):
    from wprime import rebase as RB
    return RB.prepare(_paths(w), ctx or RW.real_ctx(w), RB.GitView(w.repo["root"]), w.fwd_dir, now, seal_gate=gate,
                      published_gate=lambda: None, log=lambda m: None)


def _staged(w, seq=1):
    return Path(w.wdir) / "rebase_staging" / f"display_rebase_seq{seq}.json"


def _active(w):
    return Path(w.wdir) / "display_rebase.json"


def _verify(w, path=None, ctx=None):
    import verify_display_rebase as VD
    c = ctx or RW.real_ctx(w)
    return VD.verify(w.wdir, w.fwd_dir, w.repo["root"], str(path or _staged(w)),
                     deps=dict(P=w.P, engine=w.engine, RP=w.RP, store=c.store, cal=w.cal, index=c.store.index))


# ================================================================ A. 延伸计算与独立复算
def test_a_extension_rows_cover_exactly_d_launch_to_prev_l2(world):
    r = _prep(world)
    assert r["status"] == "created"
    o = json.loads(_staged(world).read_bytes())
    assert [x["date"] for x in o["extension_rows"]] == EXT_DAYS and o["row_count"] == 6
    assert o["old_switch_record_date"] == D_LAUNCH and o["forward_start"] == L2 and o["seq"] == 1
    assert all(sorted(x) == ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"]
               and x["source"] == "backtest" for x in o["extension_rows"])
    assert o["row_sha256s"] == [sha(canon(x)) for x in o["extension_rows"]]
    wd = Path(world.wdir)
    for k, f in (("launch_sha256", "launch.json"), ("display_backtest_sha256", "display_backtest.json"),
                 ("display_switch_sha256", "display_switch.json")):
        assert o[k] == sha((wd / f).read_bytes())


def test_a_spx_missing_with_g2_lit_is_field_level(base, tmp_path, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    w = RW.copy_world(base, tmp_path)
    w.repo = RW.make_code_repo(tmp_path / "code")
    shutil.rmtree(Path(w.fwd_dir) / "snapshots")
    full = RW.real_ctx(base)
    from wprime.backtest import backtest_rows
    rows, _ = backtest_rows(full, D_LAUNCH, EXT_DAYS[-1], UPTO)
    lit = [r["date"] for r in rows if r["g2"] == 1]
    assert lit, "合成世界须有 G2 = 1 的延伸日"
    d = lit[-1]
    RW.write_snapshots(w, skip={"spx": {d}})
    assert _prep(w)["status"] == "created"
    row = {x["date"]: x for x in json.loads(_staged(w).read_bytes())["extension_rows"]}[d]
    assert row["spx_close"] is None and row["g2"] == 1 and row["w_prime"] is None
    assert row["tier"] == "yellow_red_unknown"
    assert _verify(w)["problems"] == []


def test_a_independent_verify_passes_on_good_file(world):
    _prep(world)
    out = _verify(world)
    assert out["problems"] == [] and out["rows"] == 6 and len(out["output_sha256"]) == 64


def _rewrite(path, fn, rehash=False):
    o = json.loads(path.read_bytes())
    fn(o)
    if rehash:
        o["row_sha256s"] = [sha(canon(x)) for x in o["extension_rows"]]
    path.write_bytes(canon(o))


@pytest.mark.parametrize("rehash", [False, True])
def test_a_tampered_row_rejected(world, rehash):
    _prep(world)
    _rewrite(_staged(world), lambda o: o["extension_rows"][2].update(g2=1 - (o["extension_rows"][2]["g2"] or 0)), rehash)
    assert _verify(world)["problems"]


def _index_lines(w):
    p = Path(w.fwd_dir) / "snapshots" / "index.jsonl"
    return p, p.read_bytes().split(b"\n")[:-1]


def test_a_deleted_qualified_snapshot_rejected(world):
    _prep(world)
    p, lines = _index_lines(world)
    keep = [l for l in lines if not (json.loads(l)["source"] == "oas" and json.loads(l)["run_date"] == "2026-11-10")]
    assert len(keep) == len(lines) - 1
    p.write_bytes(b"".join(l + b"\n" for l in keep))
    assert any("快照" in x for x in _verify(world)["problems"])


@pytest.mark.parametrize("used,delta", [(True, -1), (False, -1)])
def test_a_extra_snapshot_in_manifest_rejected(world, used, delta):
    """重设件清单多列一条截点后或未使用的快照 → 双向比对拒绝。"""
    _prep(world)
    o = json.loads(_staged(world).read_bytes())
    extra = dict(o["inputs"]["snapshots"][0])
    if used:
        extra["received_at"] = (UPTO + dt.timedelta(hours=1)).isoformat()
    else:
        extra["used"] = False
    o["inputs"]["snapshots"].append(extra)
    _staged(world).write_bytes(canon(o))
    assert any("快照" in x for x in _verify(world)["problems"])


def test_a_snapshot_appended_during_compute_rejected(world, monkeypatch):
    """计算中追加一条截点前的快照：提升前复核输入身份 → 拒绝，不写 staging。"""
    from wprime import rebase as RB, backtest as BT
    real = BT.backtest_rows

    def inject(*a, **k):
        out = real(*a, **k)
        idx = SnapshotIndex(world.fwd_dir)
        idx.save("2026-11-02", "vix", "cboe_csv", b"DATE,CLOSE\n11/02/2026,17.5\n",
                 (UPTO - dt.timedelta(days=1)).isoformat(), None, True, tag="late")
        return out
    monkeypatch.setattr(RB.BT, "backtest_rows", inject)
    with pytest.raises(RB.RebaseRefused):
        _prep(world)
    assert not _staged(world).exists()


def test_a_cross_check_matches_backtest_path_on_boundary_days(world):
    import verify_display_rebase as VD
    from wprime.backtest import backtest_rows
    c = RW.real_ctx(world)
    got = VD.recompute_rows(c, D_LAUNCH, EXT_DAYS[-1], UPTO)
    want, _ = backtest_rows(c, D_LAUNCH, EXT_DAYS[-1], UPTO)
    assert [canon(x) for x in got] == [canon(x) for x in want]


@pytest.mark.parametrize("skip", [{"spx": {"2026-11-13"}}, {"oas": {"2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10",
                                                                     "2026-11-11", "2026-11-12"}}])
def test_a_cross_check_on_missing_value_days(base, tmp_path, skip):
    import verify_display_rebase as VD
    from wprime.backtest import backtest_rows
    w = RW.copy_world(base, tmp_path)
    shutil.rmtree(Path(w.fwd_dir) / "snapshots")
    RW.write_snapshots(w, skip=skip)
    c = RW.real_ctx(w)
    got = VD.recompute_rows(c, D_LAUNCH, EXT_DAYS[-1], UPTO)
    want, _ = backtest_rows(c, D_LAUNCH, EXT_DAYS[-1], UPTO)
    assert [canon(x) for x in got] == [canon(x) for x in want]
    if "oas" in skip:
        assert any(x["g2"] is None for x in got)                 # OAS 龄超限：G2 缺失


def test_a_verify_import_boundary():
    import ast
    tree = ast.parse((REPO / "tools" / "verify_display_rebase.py").read_text(encoding="utf-8"))
    names = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.Import):
            names |= {a.name for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            names |= {f"{n.module}.{a.name}" for a in n.names} | {n.module or ""}
    banned = ("wprime.rebase", "wprime.backtest", "wprime.publish", "wprime.records", "wprime.daily", "web_build")
    assert not [x for x in names if x.startswith(banned)], names


# ================================================================ B. 授权与跨平台字节
def _reg(w):
    from wprime import rebase as RB
    return RB.check_registration(RB.GitView(w.repo["root"]), w.cal)


def test_b_valid_registration(world):
    r = _reg(world)
    assert (r["seq"], r["forward_start"]) == (1, L2)


def test_b_registration_alone_prepares_but_cannot_activate(world):
    from wprime import rebase as RB
    _prep(world)
    with pytest.raises(RB.RebaseRefused, match="批准"):
        RB.activate(_paths(world), RW.real_ctx(world), RB.GitView(world.repo["root"]), log=lambda m: None)
    assert not _active(world).exists()


def test_b_registration_disagrees_with_signed_prereg(world):
    from wprime import rebase as RB
    root = world.repo["root"]
    RW.write(root, RW.PREREG_REL, RW.prereg_text("2026-11-23"))
    RW.commit(root, "改预登记")
    with pytest.raises(RB.RebaseRefused, match="预登记"):
        _reg(world)


def test_b_csv_legal_append_keeps_registration(world):
    root = world.repo["root"]
    old = RW.git(root, "show", f"HEAD:{RW.CSV_REL}").stdout
    RW.write(root, RW.CSV_REL, old + "2026-11-21,其他无关登记,104\n".encode("utf-8"))
    RW.commit(root, "普通追加")
    assert _reg(world)["forward_start"] == L2


def test_b_duplicate_seq_rejected(world):
    from wprime import rebase as RB
    root = world.repo["root"]
    old = RW.git(root, "show", f"HEAD:{RW.CSV_REL}").stdout
    RW.write(root, RW.CSV_REL, old + (RW.auth_line(1, "2026-11-23") + "\n").encode("utf-8"))
    RW.commit(root, "重复 seq")
    with pytest.raises(RB.RebaseRefused, match="seq"):
        _reg(world)


def test_b_unprefixed_row_does_not_authorize(tmp_path, base):
    from wprime import rebase as RB
    root = tmp_path / "code"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    RW.write(root, RW.CSV_REL, RW.CSV_HEAD + f"2026-11-19,L″={L2}；无前缀,104\n")
    RW.write(root, RW.PREREG_REL, RW.prereg_text())
    e = RW.commit(root, "E")
    reg = RW.registration(root, e, f"2026-11-19,L″={L2}；无前缀,104")
    RW.write(root, RW.REG_REL, canon(reg) + b"\n")
    RW.commit(root, "R")
    with pytest.raises(RB.RebaseRefused, match="授权行"):
        RB.check_registration(RB.GitView(str(root)), base.cal)


def test_b_two_assignments_rejected(world):
    from wprime import rebase as RB
    root = world.repo["root"]
    old = RW.git(root, "show", f"HEAD:{RW.CSV_REL}").stdout
    RW.write(root, RW.CSV_REL, old + ("2026-11-21,【W′前瞻起点登记 seq=2】L″=2026-11-23；又写 L″=2026-11-24,104\n").encode("utf-8"))
    RW.commit(root, "两个赋值")
    with pytest.raises(RB.RebaseRefused, match="赋值"):
        _reg(world)


def test_b_deferral_invalidates_old_registration_and_approval(world):
    from wprime import rebase as RB
    _prep(world)
    RW.approve(world.repo, sha(_staged(world).read_bytes()))
    root = world.repo["root"]
    old = RW.git(root, "show", f"HEAD:{RW.CSV_REL}").stdout
    RW.write(root, RW.CSV_REL, old + (RW.auth_line(2, "2026-11-23") + "\n").encode("utf-8"))
    RW.commit(root, "新授权行但机器登记未更新")
    with pytest.raises(RB.RebaseRefused):
        _reg(world)                                                  # 旧机器登记不再是最大 seq
    world.repo = RW.re_register(world.repo, 2, "2026-11-23")
    assert _reg(world)["seq"] == 2
    with pytest.raises(RB.RebaseRefused, match="批准"):
        RB.activate(_paths(world), RW.real_ctx(world), RB.GitView(root), log=lambda m: None)   # seq 小的批准失效


def test_b_self_referencing_commit_rejected(world):
    from wprime import rebase as RB
    root = world.repo["root"]
    reg = dict(world.repo["reg"], registered_commit=world.repo["r"])     # 指向修改机器登记的提交 R 本身
    RW.write(root, RW.REG_REL, canon(reg) + b"\n")
    RW.commit(root, "自引用")
    with pytest.raises(RB.RebaseRefused, match="registered_commit"):
        _reg(world)


def test_b_non_session_rejected(world):
    from wprime import rebase as RB
    root = tmp = Path(world.repo["root"]).parent / "code2"
    repo = RW.make_code_repo(tmp, date="2026-11-22")                     # 周日
    with pytest.raises(RB.RebaseRefused, match="交易日"):
        RB.check_registration(RB.GitView(str(root)), world.cal)
    assert repo["reg"]["forward_start"] == "2026-11-22"


@pytest.mark.parametrize("crlf", ["true", "false"])
def test_b_reads_git_objects_regardless_of_checkout_eol(base, tmp_path, monkeypatch, crlf):
    from wprime import rebase as RB
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    repo = RW.make_code_repo(tmp_path / "src")
    clone = tmp_path / "clone"
    subprocess.run(["git", "-c", f"core.autocrlf={crlf}", "clone", "-q", str(tmp_path / "src"), str(clone)], check=True)
    RW.git(clone, "config", "core.autocrlf", crlf)
    disk = (clone / RW.CSV_REL).read_bytes()
    assert (b"\r\n" in disk) == (crlf == "true")
    r = RB.check_registration(RB.GitView(str(clone)), base.cal)
    assert r["forward_start"] == L2 and r["reg"]["csv_row"] == repo["line"]


def test_b_csv_committed_with_crlf_normalizes(base, tmp_path, monkeypatch):
    from wprime import rebase as RB
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    root = tmp_path / "code"
    root.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    RW.git(root, "config", "core.autocrlf", "false")
    line = RW.auth_line()
    RW.write(root, RW.CSV_REL, (RW.CSV_HEAD + line + "\n").replace("\n", "\r\n"))
    RW.write(root, RW.PREREG_REL, RW.prereg_text())
    e = RW.commit(root, "E")
    RW.write(root, RW.REG_REL, canon(RW.registration(root, e, line)) + b"\n")
    RW.commit(root, "R")
    assert RB.check_registration(RB.GitView(str(root)), base.cal)["seq"] == 1


# ================================================================ E. 制备与封存
def test_e_idempotent_returns_original_bytes_after_clock_and_new_snapshot(world):
    _prep(world)
    b = _staged(world).read_bytes()
    SnapshotIndex(world.fwd_dir).save("2026-11-22", "spx", "cboe_csv", b"DATE,CLOSE\n11/20/2026,1.0\n",
                                      (LATER + dt.timedelta(hours=1)).isoformat(), None, True, tag="after")
    r = _prep(world, now=LATER + dt.timedelta(days=2))
    assert r["status"] == "unchanged" and _staged(world).read_bytes() == b


def test_e_different_inputs_refused(world):
    from wprime import rebase as RB
    _prep(world)
    b = _staged(world).read_bytes()
    p = Path(world.wdir) / "display_backtest.json"
    o = json.loads(p.read_bytes()); o["manifest"]["x"] = 1
    p.write_bytes(canon(o))
    with pytest.raises(RB.RebaseRefused):
        _prep(world, now=LATER)
    assert _staged(world).read_bytes() == b


def test_e_corrupt_staged_refused(world):
    from wprime import rebase as RB
    _prep(world)
    _staged(world).write_bytes(b"{broken")
    with pytest.raises(RB.RebaseRefused):
        _prep(world, now=LATER)
    assert _staged(world).read_bytes() == b"{broken"


def test_e_two_concurrent_only_one_wins(tmp_path):
    from wprime import rebase as RB
    dst = tmp_path / "x.json"
    res = []

    def go(i):
        try:
            RB.exclusive_write(str(dst), f"body{i}".encode())
            res.append(i)
        except FileExistsError:
            pass
    ts = [threading.Thread(target=go, args=(i,)) for i in range(2)]
    [t.start() for t in ts]; [t.join() for t in ts]
    assert len(res) == 1 and dst.read_bytes() == f"body{res[0]}".encode()
    assert [p.name for p in tmp_path.iterdir()] == ["x.json"]


def test_e_interrupted_temp_cleaned_next_start(world):
    d = _staged(world).parent
    d.mkdir(parents=True)
    (d / ".display_rebase_seq1.123.tmp").write_bytes(b"partial")
    assert _prep(world)["status"] == "created"
    assert not list(d.glob("*.tmp"))


def _activate(w):
    from wprime import rebase as RB
    return RB.activate(_paths(w), RW.real_ctx(w), RB.GitView(w.repo["root"]), log=lambda m: None)


def test_e_activate_then_rerun_is_idempotent(world):
    _prep(world)
    b = _staged(world).read_bytes()
    RW.approve(world.repo, sha(b))
    assert _activate(world)["status"] == "activated" and _active(world).read_bytes() == b
    assert _activate(world)["status"] == "unchanged"
    assert _prep(world, now=LATER)["status"] == "unchanged"


def test_e_interrupted_activation_both_paths_same_hash(world):
    _prep(world)
    shutil.copyfile(_staged(world), _active(world))
    assert _prep(world, now=LATER)["status"] == "unchanged"


def test_e_two_paths_different_hash_refused(world):
    from wprime import rebase as RB
    _prep(world)
    o = json.loads(_staged(world).read_bytes()); o["created_at"] = "2000-01-01T00:00:00+00:00"
    _active(world).write_bytes(canon(o))
    with pytest.raises(RB.RebaseRefused, match="哈希"):
        _prep(world, now=LATER)


def test_e_activation_refuses_wrong_hash_and_existing_different_target(world):
    from wprime import rebase as RB
    _prep(world)
    RW.approve(world.repo, "b" * 64)
    with pytest.raises(RB.RebaseRefused, match="批准"):
        _activate(world)
    RW.approve(world.repo, sha(_staged(world).read_bytes()))
    _active(world).write_bytes(b"other")
    with pytest.raises(RB.RebaseRefused):
        _activate(world)
    assert _active(world).read_bytes() == b"other"


def _deferred(world):
    _prep(world)
    old = _staged(world).read_bytes()
    world.repo = RW.re_register(world.repo, 2, "2026-11-23")
    return old


def _archive_files(w):
    return sorted((Path(w.wdir) / "rebase_staging" / "_old").glob("display_rebase_*.json"))


def _archive_log(w):
    p = Path(w.wdir) / "rebase_staging" / "_old" / "archive_log.jsonl"
    return [json.loads(l) for l in p.read_bytes().split(b"\n") if l.strip()]


def _with_day(world, d="2026-11-23"):
    """顺延后的 L″ 当日须有主行：追加载荷并运行 W′。"""
    world.add_payload(d)
    assert world.run(at_et(d, "23:40:00"))["status"] == "ok"


def test_e_old_seq_sealed_first_then_prepared(world):
    old = _deferred(world)
    _with_day(world)
    calls = []
    r = _prep(world, now=at_et("2026-11-23", "23:50:00"), gate=lambda: calls.append(1))
    assert r["status"] == "created" and calls == [1] and r["seq"] == 2
    assert not _staged(world, 1).exists() and _staged(world, 2).exists()
    files = _archive_files(world)
    assert len(files) == 1 and files[0].read_bytes() == old and "_staging_seq1_" in files[0].name
    assert [x["status"] for x in _archive_log(world)] == ["started", "done"]


def test_e_seal_gate_refusal_changes_nothing(world):
    from wprime import rebase as RB
    old = _deferred(world)
    with pytest.raises(RB.RebaseRefused, match="封存"):
        _prep(world, now=LATER, gate=lambda: "远端已有 /3")
    assert _staged(world, 1).read_bytes() == old and not _archive_files(world)


def test_e_same_second_same_seq_both_kept(world, monkeypatch):
    from wprime import rebase as RB
    d = _staged(world).parent
    d.mkdir(parents=True)
    paths = _paths(world)
    p = d / "display_rebase_seq1.json"
    monkeypatch.setattr(RB, "_stamp", lambda: "20261122T000000Z")
    for body in (b"one", b"two"):
        p.write_bytes(body)
        RB.archive_file(paths, "staging", str(p), 1)
    assert sorted(f.read_bytes() for f in _archive_files(world)) == [b"one", b"two"]


def test_e_unrelated_old_archive_does_not_block(world):
    from wprime import rebase as RB
    d = _staged(world).parent / "_old"
    d.mkdir(parents=True)
    (d / "display_rebase_staging_seq9_20200101T000000Z_abcdef12.json").write_bytes(b"old")
    p = _staged(world)
    p.write_bytes(b"new")
    RB.archive_file(_paths(world), "staging", str(p), 1)
    assert not p.exists() and len(_archive_files(world)) == 2


@pytest.mark.parametrize("stage", ["before_rename", "after_rename"])
def test_e_started_transaction_resumes(world, monkeypatch, stage):
    from wprime import rebase as RB
    p = _staged(world)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"payload")
    real = RB._rename_exclusive

    def boom(a, b):
        if stage == "after_rename":
            real(a, b)
        raise KeyboardInterrupt("注入中断")
    monkeypatch.setattr(RB, "_rename_exclusive", boom)
    with pytest.raises(KeyboardInterrupt):
        RB.archive_file(_paths(world), "staging", str(p), 1)
    monkeypatch.setattr(RB, "_rename_exclusive", real)
    assert p.exists() and [x["status"] for x in _archive_log(world)] == ["started"]
    RB.archive_file(_paths(world), "staging", str(p), 1)
    assert not p.exists()
    files = _archive_files(world)
    assert len(files) == 1 and files[0].read_bytes() == b"payload"
    assert [x["status"] for x in _archive_log(world)] == ["started", "done"]


def test_e_resume_with_mismatched_final_refused(world, monkeypatch):
    from wprime import rebase as RB
    p = _staged(world)
    p.parent.mkdir(parents=True)
    p.write_bytes(b"payload")
    real = RB._rename_exclusive

    def boom(a, b):
        real(a, b)
        raise KeyboardInterrupt
    monkeypatch.setattr(RB, "_rename_exclusive", boom)
    with pytest.raises(KeyboardInterrupt):
        RB.archive_file(_paths(world), "staging", str(p), 1)
    monkeypatch.setattr(RB, "_rename_exclusive", real)
    _archive_files(world)[0].write_bytes(b"tampered")
    with pytest.raises(RB.RebaseRefused, match="哈希"):
        RB.archive_file(_paths(world), "staging", str(p), 1)
    assert p.read_bytes() == b"payload"


def test_e_first_row_precondition_refuses_when_l2_row_missing(base, tmp_path, monkeypatch):
    from wprime import rebase as RB
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    w = RW.copy_world(base, tmp_path)
    w.repo = RW.make_code_repo(tmp_path / "code", date="2026-11-23")     # L″ 当日没有主行
    with pytest.raises(RB.RebaseRefused, match="主行"):
        _prep(w, now=at_et("2026-11-23", "23:50:00"))
    assert not _staged(w).exists()
