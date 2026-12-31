"""补充 B 审查 R1 修复：勘误 A（B01）、授权反例（B02）、永久边界（B03）、批准校验（B04）、独立复算口径（M01）、
真实子进程命令行（M02）、迁移发布清单（M05）。制备、独立核对、发布激活门三处各自验收。期望值在本文件独立写出。"""
import builtins, json, os, shutil, subprocess, sys
from pathlib import Path

import pytest

from fwd.store import SnapshotIndex
from fwd.timeutil import at_et, iso

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "tests"))
sys.path.insert(0, str(REPO / "tools"))
sys.path.insert(0, str(REPO / "web_build"))
import build as B  # noqa: E402
import rebase_world as RW  # noqa: E402
from rebase_world import L2, UPTO, LATER, canon, sha, carrier, auth_line  # noqa: E402

D = "2026-11-16"


@pytest.fixture(scope="module")
def base(tmp_path_factory):
    from wprime_synth import World
    from wprime import backtest as BT, launch as LA, records as R, rebase as RB
    tmp = tmp_path_factory.mktemp("rebr1")
    if shutil.which("git") is None and os.path.isdir(r"C:\Execute\Git\bin"):
        os.environ["PATH"] = r"C:\Execute\Git\bin" + os.pathsep + os.environ.get("PATH", "")
    w = World(tmp)
    for d in RW.DAYS:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp)
    for d in RW.DAYS[5:]:
        assert w.run(at_et(d, "23:40:00"))["status"] == "ok"
    now = at_et(L2, "23:50:00")
    tok = LA.check_supplement_token(w.P, w.roots, w.inter, now, w.token_dir, {})
    assert BT.enable_display(R.Paths(w.wdir), w.ctx(), w.fwd_dir, now, tok, log=lambda m: None, start="2026-10-01")["status"] == "enabled"
    RW.write_snapshots(w)
    repo = RW.make_code_repo(tmp / "code0")
    x = _call_prepare(RB, R.Paths(w.wdir), RW.real_ctx(w), RB.GitView(repo["root"]), w.fwd_dir, now)
    shutil.copyfile(Path(w.wdir) / "rebase_staging" / "display_rebase_seq1.json", Path(w.wdir) / "display_rebase.json")
    w.rebase_sha = x["sha256"]
    return w


def _call_prepare(RB, paths, ctx, git, fwd, now, gate=lambda: None, published=lambda: None):
    return RB.prepare(paths, ctx, git, fwd, now, seal_gate=gate, published_gate=published, log=lambda m: None)


@pytest.fixture(autouse=True)
def _clean_git(monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


# ---------------------------------------------------------------- 恶意登记（同一组，三处都验收）
def _repo(root, csv_lines, prereg, reg_over=None, e_csv=None):
    """按给定 CSV 行与预登记正文造 E／R。csv_lines 的最后一行作为机器登记引用的行。"""
    os.makedirs(root, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, capture_output=True)
    RW.write(root, "README.md", "code\n")
    RW.write(root, RW.CSV_REL, RW.CSV_HEAD + "".join(l + "\n" for l in (e_csv if e_csv is not None else csv_lines)))
    RW.write(root, RW.PREREG_REL, prereg)
    e = RW.commit(root, "E")
    if e_csv is not None:
        RW.write(root, RW.CSV_REL, RW.CSV_HEAD + "".join(l + "\n" for l in csv_lines))
        RW.commit(root, "HEAD 追加")
    line = csv_lines[-1]
    reg = RW.registration(root, e, line)
    reg.update(reg_over or {})
    RW.write(root, RW.REG_REL, canon(reg) + b"\n")
    RW.commit(root, "R")
    return dict(root=str(root), e=e, line=line, reg=reg)


P_OK = RW.prereg_text()
L1 = auth_line(1, L2)
BAD = {
    "日期后接xyz": ([L1], P_OK.replace(f"L″={L2}；发起人签字", f"L″={L2}xyz")),
    "全角等号": ([L1], P_OK.replace("L″=", "L″＝")),
    "等号两侧空格": ([L1], P_OK.replace("L″=", "L″ = ")),
    "seq前导零": ([L1], P_OK.replace("seq=1", "seq=01")),
    "预登记seq重复": ([L1], P_OK + carrier(1, L2) + "\n"),
    "预登记seq缺号": ([L1], P_OK + carrier(3, L2) + "\n"),
    "CSV_seq缺号": ([L1, auth_line(3, L2)], RW.prereg_text().replace("seq=1", "seq=3")),
    "CSV_seq重复": ([L1, auth_line(1, L2, tail="另一行")], P_OK),
    "CSV日期后接xyz": ([f"2026-11-19,【W′前瞻起点登记 seq=1】L″={L2}xyz,104"], P_OK),
    "CSV全角等号": ([f"2026-11-19,【W′前瞻起点登记 seq=1】L″＝{L2}；说明,104"], P_OK),
    "非法日历日": ([auth_line(1, "2026-02-30")], RW.prereg_text("2026-02-30")),
    "预登记日期不一致": ([L1], RW.prereg_text("2026-11-23")),
    "预登记没有登记行": ([L1], f"# 补充 B\n改为 **L″ = {L2}**。\n"),
}
BAD_REG = {
    "多余键": dict(extra=1),
    "seq为字符串": dict(seq="1"),
    "seq为布尔": dict(seq=True),
    "prereg_path不符": dict(prereg_path="docs/other.md"),
    "csv_row哈希不符": dict(csv_row_sha256="0" * 64),
    "日期类型不符": dict(forward_start=20261120),
}


def _make_bad(root, name):
    if name in BAD:
        csv, pre = BAD[name]
        return _repo(root, csv, pre)
    if name == "E中没有HEAD授权行":                                   # HEAD 有 seq=2，机器登记指向只含 seq=1 的旧 E
        return _repo(root, [L1, auth_line(2, L2)], RW.prereg_text(L2, appended=[L2]), e_csv=[L1],
                     reg_over=dict(seq=2))
    return _repo(root, [L1], P_OK, reg_over=BAD_REG[name])


ALL_BAD = list(BAD) + list(BAD_REG) + ["E中没有HEAD授权行"]


def _prep_end(w, root):
    from wprime import rebase as RB
    try:
        RB.check_registration(RB.GitView(str(root)), w.cal)
        return []
    except RB.RebaseRefused as e:
        return [str(e)]


def _verify_end(w, root):
    import verify_display_rebase as VD
    try:
        return VD.registration_problems(str(root), w.cal)[1]
    except (KeyError, TypeError, ValueError) as e:              # 结构异常未被转成问题列表 → 视为未正确拒绝
        pytest.fail(f"独立核对未把异常转成问题：{type(e).__name__}: {e}")


def _gate_cfg(w, root, tmp):
    work = tmp / "gw"
    work.mkdir(exist_ok=True)
    return B.Cfg(dict(data_dir=str(Path(w.fwd_dir).parent / "forward"), params_file="p", repo_dir="r", work_dir=str(work),
                      repo_url="u", site_repo_url="https://x", code_repo_dir=str(root)))


def _approve_any(root, rebase_sha, **over):
    return RW.approve(dict(root=str(root), reg=_safe_reg(root)), rebase_sha, **over)


def _safe_reg(root):
    r = json.loads(RW.git(root, "show", f"HEAD:{RW.REG_REL}").stdout)
    return dict(seq=r.get("seq"), forward_start=r.get("forward_start"))


def _publish_end(w, root, tmp):
    _approve_any(root, w.rebase_sha)
    cfg = _gate_cfg(w, root, tmp)
    use, probs = B.rebase_problems(cfg, dict(wprime=B.wprime_snapshot(cfg, None)))
    return probs if use is None else []


@pytest.mark.parametrize("name", ALL_BAD)
def test_b01_b02_preparation_end_refuses(base, tmp_path, name):
    assert _prep_end(base, _make_bad(tmp_path / "c", name)["root"]), name


@pytest.mark.parametrize("name", ALL_BAD)
def test_b01_b02_verifier_end_refuses(base, tmp_path, name):
    assert _verify_end(base, _make_bad(tmp_path / "c", name)["root"]), name


@pytest.mark.parametrize("name", ALL_BAD)
def test_b01_b02_publish_gate_refuses(base, tmp_path, name):
    assert _publish_end(base, _make_bad(tmp_path / "c", name)["root"], tmp_path), name


@pytest.mark.parametrize("name", ALL_BAD)
def test_b01_b02_publish_parser_refuses_directly(base, tmp_path, name):
    """发布门自身的登记解析：不经批准比对，避免被更早的 seq 不符掩盖。"""
    r = _make_bad(tmp_path / "c", name)
    info, probs = B.rebase_registration_problems(_gate_cfg(base, r["root"], tmp_path))
    assert probs, (name, info)


def test_b01_b02_publish_parser_accepts_valid(base, tmp_path):
    r = RW.make_code_repo(tmp_path / "c")
    info, probs = B.rebase_registration_problems(_gate_cfg(base, r["root"], tmp_path))
    assert probs == [] and (info["seq"], info["forward_start"]) == (1, L2)


NOISE = f"举例：L″={'2026-11-26'}\n说明里的 L″ = 2026-11-27 不算登记。\n- 【W′前瞻起点登记 seq=9】L″=2026-11-28（不在行首，不是登记）\n"


def test_b01_preparation_ignores_non_carrier_mentions(base, tmp_path):
    r = _repo(tmp_path / "c", [L1], P_OK + NOISE)
    assert _prep_end(base, r["root"]) == []


def test_b01_verifier_ignores_non_carrier_mentions(base, tmp_path):
    r = _repo(tmp_path / "c", [L1], P_OK + NOISE)
    assert _verify_end(base, r["root"]) == []


def test_b01_publish_gate_ignores_non_carrier_mentions(base, tmp_path):
    r = _repo(tmp_path / "c", [L1], P_OK + NOISE)
    assert _publish_end(base, r["root"], tmp_path) == []


@pytest.mark.parametrize("end", ["prep", "verify"])
def test_b01_date_directly_at_line_end_accepted(base, tmp_path, end):
    pre = f"# 补充 B\n【W′前瞻起点登记 seq=1】L″={L2}\n"
    r = _repo(tmp_path / "c", [f"2026-11-19,【W′前瞻起点登记 seq=1】L″={L2},104"], pre)
    assert (_prep_end if end == "prep" else _verify_end)(base, r["root"]) == []


# ---------------------------------------------------------------- B03：已发布 /3 后不得重新制备
@pytest.mark.parametrize("case", ["both_missing", "active_missing", "record_pending"])
def test_b03_prepare_refused_after_v3(base, tmp_path, case):
    from wprime import rebase as RB, records as R
    w = RW.copy_world(base, tmp_path)
    repo = RW.make_code_repo(tmp_path / "code")
    wd = Path(w.wdir)
    staged = wd / "rebase_staging" / "display_rebase_seq1.json"
    if case in ("both_missing", "record_pending"):
        staged.unlink()
    (wd / "display_rebase.json").unlink()
    before = sorted(p.relative_to(wd).as_posix() for p in wd.rglob("*") if p.is_file())
    with pytest.raises(RB.RebaseRefused, match="/3"):
        _call_prepare(RB, R.Paths(w.wdir), RW.real_ctx(w), RB.GitView(repo["root"]), w.fwd_dir, LATER,
                      published=lambda: "远端已发布 /3")
    assert sorted(p.relative_to(wd).as_posix() for p in wd.rglob("*") if p.is_file()) == before


# ---------------------------------------------------------------- B04：批准入口校验摘要
@pytest.mark.parametrize("bad", [None, "abc", "A" * 64, "g" * 64, 123])
def test_b04_activation_requires_full_verify_digest(base, tmp_path, bad):
    from wprime import rebase as RB, records as R
    w = RW.copy_world(base, tmp_path)
    (Path(w.wdir) / "display_rebase.json").unlink()
    repo = RW.make_code_repo(tmp_path / "code")
    RW.approve(repo, w.rebase_sha, verify_output_sha256=bad)
    with pytest.raises(RB.RebaseRefused, match="摘要"):
        RB.activate(R.Paths(w.wdir), RW.real_ctx(w), RB.GitView(repo["root"]), log=lambda m: None)
    assert not (Path(w.wdir) / "display_rebase.json").exists()


@pytest.mark.parametrize("bad", [None, "abc", "A" * 64])
def test_b04_publish_gate_requires_full_verify_digest(base, tmp_path, bad):
    repo = RW.make_code_repo(tmp_path / "code")
    RW.approve(repo, base.rebase_sha, verify_output_sha256=bad)
    cfg = _gate_cfg(base, repo["root"], tmp_path)
    use, probs = B.rebase_problems(cfg, dict(wprime=B.wprime_snapshot(cfg, None)))
    assert use is None and any("摘要" in p for p in probs), probs


# ---------------------------------------------------------------- M01：独立复算口径
def test_m01_same_instant_snapshots_keep_index_order(base, tmp_path):
    import verify_display_rebase as VD
    w = RW.copy_world(base, tmp_path)
    idx = SnapshotIndex(w.fwd_dir)
    at = iso(at_et("2026-11-13", "16:40:00"))
    idx.save("2026-11-13", "vix", "cboe_csv", b"DATE,CLOSE\n11/14/2026,100\n", at, None, True, tag="z")
    idx.save("2026-11-13", "vix", "cboe_csv", b"DATE,CLOSE\n11/14/2026,101\n", at, None, True, tag="a")
    got = VD.input_universe(SnapshotIndex(w.fwd_dir), UPTO)
    same = [r["file"] for r in got if r["received_at"] == at and r["source"] == "vix" and r["file"].endswith(("_z.csv", "_a.csv"))]
    assert [f.rsplit("_", 1)[1] for f in same] == ["z.csv", "a.csv"]


def test_m01_manifest_order_is_checked(base, tmp_path):
    import verify_display_rebase as VD
    w = RW.copy_world(base, tmp_path)
    u = VD.input_universe(SnapshotIndex(w.fwd_dir), UPTO)
    swapped = [dict(x, used=True) for x in u]
    swapped[0], swapped[1] = swapped[1], swapped[0]
    assert any("顺序" in p for p in VD.input_problems(swapped, u, str(Path(w.fwd_dir) / "snapshots")))


def test_m01_three_originals_read_once(base, tmp_path, monkeypatch):
    import verify_display_rebase as VD
    w = RW.copy_world(base, tmp_path)
    repo = RW.make_code_repo(tmp_path / "code")
    c = RW.real_ctx(w)
    seen = {}
    real = builtins.open

    def counting(f, *a, **k):
        n = os.path.basename(str(f))
        if n in ("launch.json", "display_backtest.json", "display_switch.json"):
            seen[n] = seen.get(n, 0) + 1
        return real(f, *a, **k)
    monkeypatch.setattr(builtins, "open", counting)
    out = VD.verify(w.wdir, w.fwd_dir, repo["root"], str(Path(w.wdir) / "display_rebase.json"),
                    deps=dict(P=w.P, engine=w.engine, RP=w.RP, store=c.store, cal=w.cal, index=c.store.index))
    monkeypatch.setattr(builtins, "open", real)
    assert out["problems"] == [] and seen == {"launch.json": 1, "display_backtest.json": 1, "display_switch.json": 1}


# ---------------------------------------------------------------- M05：迁移发布清单
def _activate(w, repo):
    from wprime import rebase as RB, records as R
    return RB.activate(R.Paths(w.wdir), RW.real_ctx(w), RB.GitView(repo["root"]), log=lambda m: None)


def _approve_release(repo, rebase_sha, **release_over):
    root = repo["root"]
    m = RW.write_release(root, **release_over)
    reg_b = RW.git(root, "show", f"HEAD:{RW.REG_REL}").stdout
    o = dict(seq=repo["reg"]["seq"], forward_start=repo["reg"]["forward_start"], display_rebase_sha256=rebase_sha,
             registration_sha256=sha(reg_b), verify_output_sha256="a" * 64, release_manifest_sha256=sha(m))
    RW.write(root, RW.APPROVED_REL, canon(o) + b"\n")
    RW.commit(root, "approve")


def test_m05_keys_in_approval():
    from wprime import rebase as RB
    assert "release_manifest_sha256" in RB.APPROVED_KEYS and "release_manifest_sha256" in B.REBASE_APPROVED_KEYS


@pytest.mark.parametrize("over", [dict(rebase_sha256="0" * 64), dict(verifier_sha256="0" * 64), dict(generator_sha256="0" * 64),
                                  dict(deploy_commit="0" * 40), dict(schema="x")],
                         ids=["rebase", "verifier", "generator", "commit", "schema"])
@pytest.mark.parametrize("end", ["activate", "publish"])
def test_m05_wrong_release_manifest_refused(base, tmp_path, over, end):
    from wprime import rebase as RB
    w = RW.copy_world(base, tmp_path)
    repo = RW.make_code_repo(tmp_path / "code")
    _approve_release(repo, w.rebase_sha, **over)
    if end == "activate":
        (Path(w.wdir) / "display_rebase.json").unlink()
        with pytest.raises(RB.RebaseRefused, match="发布清单"):
            _activate(w, repo)
    else:
        cfg = _gate_cfg(w, repo["root"], tmp_path)
        cfg.data_dir = w.fwd_dir
        use, probs = B.rebase_problems(cfg, dict(wprime=B.wprime_snapshot(cfg, None)))
        assert use is None and any("发布清单" in p for p in probs), probs


@pytest.mark.parametrize("end", ["activate", "publish"])
def test_m05_code_changed_after_manifest_refused(base, tmp_path, end):
    from wprime import rebase as RB
    w = RW.copy_world(base, tmp_path)
    repo = RW.make_code_repo(tmp_path / "code")
    _approve_release(repo, w.rebase_sha)
    p = Path(repo["root"]) / "web_build" / "build.py"
    p.write_bytes(p.read_bytes() + b"# changed\n")
    RW.commit(repo["root"], "部署后改生成器")
    if end == "activate":
        (Path(w.wdir) / "display_rebase.json").unlink()
        with pytest.raises(RB.RebaseRefused, match="发布清单"):
            _activate(w, repo)
    else:
        cfg = _gate_cfg(w, repo["root"], tmp_path)
        cfg.data_dir = w.fwd_dir
        use, probs = B.rebase_problems(cfg, dict(wprime=B.wprime_snapshot(cfg, None)))
        assert use is None and any("发布清单" in p for p in probs), probs


def test_m05_good_manifest_activates(base, tmp_path):
    w = RW.copy_world(base, tmp_path)
    (Path(w.wdir) / "display_rebase.json").unlink()
    repo = RW.make_code_repo(tmp_path / "code")
    _approve_release(repo, w.rebase_sha)
    assert _activate(w, repo)["status"] == "activated"


def test_m05_verifier_prints_manifest(tmp_path):
    repo = RW.make_code_repo(tmp_path / "code")
    RW.write_release(repo["root"])
    RW.commit(repo["root"], "m")
    head = RW.git(repo["root"], "rev-parse", "HEAD~1").stdout.decode().strip()
    r = subprocess.run([sys.executable, "-B", str(REPO / "tools" / "verify_display_rebase.py"), "--release-manifest", head,
                        "--repo", repo["root"]], capture_output=True, text=True, encoding="utf-8")
    assert r.returncode == 0, r.stderr
    o = json.loads(r.stdout)
    assert o["deploy_commit"] == head and o["generator_sha256"] == RW.norm_sha((REPO / "web_build" / "build.py").read_bytes())


# ---------------------------------------------------------------- M02：真实子进程命令行










DEFAULT_SERIAL = "/srv/lock/run.lock"                   # 生产缺省值，测试内独立写出，不从 wprime 读取
