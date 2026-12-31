"""W′ 实现审查第一轮修复（docs/tasks/W换灯_实现审查修复卡_R1.md；处置 reviews/处置_W换灯_实现审查_R1.md）。

审查报告列出的负例在修复后按预期失败或拒绝，并各有正常对应项。全部合成数据，不联网；不依赖审查目录。
"""
import json, os, subprocess
from pathlib import Path

import pytest

from fwd.timeutil import at_et
from wprime import constants as K, ontime as OT, publish as PB, records as R, source as SRC
from wprime_synth import World, ensure_git

PRE = ["2026-11-02", "2026-11-03", "2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09", "2026-11-10", "2026-11-11"]
REL = f"{K.PUBLIC_PREFIX}/attest/2026-11-12.json"


@pytest.fixture
def w(tmp_path, monkeypatch):
    ensure_git(monkeypatch)
    w = World(tmp_path)
    for d in PRE:
        w.add_payload(d)
    w.make_supplement_token()
    w.make_site(tmp_path)
    return w


def _g(path, *a):
    return subprocess.run(["git", "-C", str(path), *a], capture_output=True, check=True).stdout.decode().strip()


def _published_files(w):
    p = R.Paths(w.wdir)
    out = {}
    for rel, src in PB.manifest(p).items():
        with open(src, "rb") as f:
            out[rel] = f.read()
    return out


def _evaluate(w, hist):
    p = R.Paths(w.wdir)
    pays = SRC.load_payloads(w.fwd_dir)
    rf = [dict(date=d, payload_hash=x["hash"], on_time=True, reasons=[]) for d, x in pays.items()]
    return {r["date"]: r for r in OT.evaluate(p, w.cal, w.P, w.roots, w.inter, hist, rf, {})}


def _clone(src, dst, *extra):
    subprocess.run(["git", "clone", "-q", *extra, Path(src).as_uri(), str(dst)], check=True, capture_output=True)
    _g(dst, "remote", "set-url", "origin", K.WEB_REPO_URL)          # 身份与登记一致：只剩浅克隆这一项差异
    return str(dst)


# ================================================================ B01 浅克隆、git 失败、仓库身份
def test_b01_shallow_clone_after_replacement_is_unavailable(w, tmp_path):
    """审查负例 shallow_history_false_positive：A 公开 → 替换为本地 B；浅克隆只见 B。修复后不得产出按时资格。"""
    w.add_payload("2026-11-12")
    assert w.run(at_et("2026-11-12", "23:40:00"))["status"] == "ok"
    w.site_commit({REL: b'{"old":"different"}'}, "A")
    w.site_commit(_published_files(w), "B")
    full = OT.public_history(w.site, "main")
    assert "2026-11-12" in full["conflicts"]
    sh = _clone(w.site, tmp_path / "shallow", "--depth", "1")
    assert _g(sh, "rev-parse", "--is-shallow-repository") == "true"
    hist = OT.public_history(sh, "origin/main")
    assert isinstance(hist, OT.Unavailable) and "浅克隆" in hist.reason
    r = _evaluate(w, hist)["2026-11-12"]
    assert r["on_time"] is False and any("浅克隆" in x and "不产出按时资格" in x for x in r["reasons"])
    # 对应：同一历史的完整克隆照常检出冲突（不按时，原因是冲突而不是历史不可得）
    fc = _clone(w.site, tmp_path / "full")
    hf = OT.public_history(fc, "origin/main")
    assert not isinstance(hf, OT.Unavailable) and "2026-11-12" in hf["conflicts"]
    rf = _evaluate(w, hf)["2026-11-12"]
    assert not rf["on_time"] and any(x.startswith("冲突") for x in rf["reasons"])


def test_b01_full_clone_clean_history_is_on_time(w, tmp_path):
    """正常对应项：只公开过本地摘要的完整克隆 → 按时。"""
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.site_commit(_published_files(w), "publish")
    fc = _clone(w.site, tmp_path / "full")
    assert _evaluate(w, OT.public_history(fc, "origin/main"))["2026-11-12"]["on_time"] is True


def test_b01_unavailable_differs_from_empty_history(w):
    hist = OT.public_history(w.site, "main")                          # 合成仓库尚无任何摘要
    assert isinstance(hist, dict) and hist["first"] == {} and hist["conflicts"] == {}
    assert OT.unavailable(hist) is None
    assert OT.unavailable(None) and OT.unavailable(OT.Unavailable("x"))
    assert not OT.Unavailable("x")                                    # 不能被当作非空历史使用


def test_b01_git_object_missing_is_unavailable(w):
    """任一 git 子命令失败（此处摘要 blob 丢失 → cat-file 失败）→ 历史不可得，不是空集合。"""
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.site_commit(_published_files(w), "publish")
    assert OT.public_history(w.site, "main")["first"].get("2026-11-12")
    blob = _g(w.site, "rev-parse", f"main:{REL}")
    obj = Path(w.site) / ".git" / "objects" / blob[:2] / blob[2:]
    assert obj.exists()
    os.chmod(obj, 0o666)
    obj.unlink()
    hist = OT.public_history(w.site, "main")
    assert isinstance(hist, OT.Unavailable) and "cat-file" in hist.reason
    assert not _evaluate(w, hist)["2026-11-12"]["on_time"]


def test_b01_unresolvable_ref_and_missing_dir_unavailable(w, tmp_path):
    assert isinstance(OT.public_history(w.site, "origin/nope"), OT.Unavailable)
    assert isinstance(OT.public_history(str(tmp_path / "nowhere"), "main"), OT.Unavailable)
    assert isinstance(OT.public_history(None, "main"), OT.Unavailable)


@pytest.mark.parametrize("url", [None, "https://github.com/stonebridgelin/market-weather-site",
                                 "https://example.invalid/market-weather-web"])
def test_b01_repo_identity_must_be_registered_web_repo(w, url):
    """仓库身份：origin 必须等于登记的网站仓库；没有 origin、记录器仓库或其他地址 → 历史不可得。"""
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.site_commit(_published_files(w), "publish")
    if url is None:
        _g(w.site, "remote", "remove", "origin")
    else:
        _g(w.site, "remote", "set-url", "origin", url)
    hist = OT.public_history(w.site, "main")
    assert isinstance(hist, OT.Unavailable) and "origin" in hist.reason
    assert not _evaluate(w, hist)["2026-11-12"]["on_time"]
    # 对应：改回登记值（容许结尾 .git 与 /）→ 可得且按时
    _g(w.site, "remote", "add" if url is None else "set-url", "origin", K.WEB_REPO_URL + ".git")
    assert _evaluate(w, OT.public_history(w.site, "main"))["2026-11-12"]["on_time"] is True


# ================================================================ M04（R2）仓库身份：HTTPS 与 SSH 同一身份
M04_ACCEPT = [
    "https://github.com/stonebridgelin/market-weather-web",              # 审查表第 1 行
    "https://github.com/stonebridgelin/market-weather-web.git/",         # 第 2 行
    "git" + "@github.com:stonebridgelin/market-weather-web.git",              # 第 3 行：scp 式 SSH
    "ssh://git" + "@github.com/stonebridgelin/market-weather-web.git",        # 第 4 行：ssh://
    "git" + "@GitHub.com:stonebridgelin/market-weather-web",                  # 主机大小写不敏感、无 .git
]
M04_REJECT = [
    "https://github.com/stonebridgelin/market-weather-site",             # 审查表第 5 行：记录器仓库
    "git" + "@github.com:stonebridgelin/market-weather-site.git",             # 同上，SSH 写法
    "git" + "@gitlab.com:stonebridgelin/market-weather-web.git",              # 错主机（SSH）
    "ssh://git" + "@example.invalid/stonebridgelin/market-weather-web.git",   # 错主机（ssh://）
    "git" + "@github.com:someone-else/market-weather-web.git",                # 错 owner
    "git" + "@github.com:stonebridgelin/market-weather-web/extra.git",        # 路径多一段
    "git://github.com/stonebridgelin/market-weather-web.git",            # 未认可的协议
    "C:/stonebridgelin/market-weather-web",                              # 本地路径（盘符）
]


def _published_world(w):
    w.add_payload("2026-11-12")
    w.run(at_et("2026-11-12", "23:40:00"))
    w.site_commit(_published_files(w), "publish")


@pytest.mark.parametrize("url", M04_ACCEPT)
def test_m04_https_and_ssh_origin_same_identity_available(w, url):
    """同一完整、无冲突的网站克隆，origin 用 HTTPS 或 SSH 写法 → 历史可得且按时。"""
    _published_world(w)
    _g(w.site, "remote", "set-url", "origin", url)
    hist = OT.public_history(w.site, "main")
    assert isinstance(hist, dict), hist
    assert _evaluate(w, hist)["2026-11-12"]["on_time"] is True


@pytest.mark.parametrize("url", M04_REJECT + [None])
def test_m04_wrong_identity_or_no_origin_still_unavailable(w, url):
    """错仓库、错主机、错 owner、无法认可的写法、无 origin → 仍不可得、不按时（身份门未取消）。"""
    _published_world(w)
    if url is None:
        _g(w.site, "remote", "remove", "origin")
    else:
        _g(w.site, "remote", "set-url", "origin", url)
    hist = OT.public_history(w.site, "main")
    assert isinstance(hist, OT.Unavailable) and "origin" in hist.reason
    assert not _evaluate(w, hist)["2026-11-12"]["on_time"]


def test_m04_all_fetch_urls_checked(w):
    """origin 有多个取回地址时全部核对：一个 SSH 正确、另一个指向错仓库 → 不可得；两个都正确 → 可得。"""
    _published_world(w)
    _g(w.site, "remote", "set-url", "origin", M04_ACCEPT[2])
    _g(w.site, "config", "--add", "remote.origin.url", M04_REJECT[0])
    assert isinstance(OT.public_history(w.site, "main"), OT.Unavailable)
    _g(w.site, "config", "--unset-all", "remote.origin.url")
    _g(w.site, "config", "--add", "remote.origin.url", M04_ACCEPT[2])
    _g(w.site, "config", "--add", "remote.origin.url", M04_ACCEPT[3])
    assert isinstance(OT.public_history(w.site, "main"), dict)


def test_m04_ssh_origin_keeps_shallow_gate(w, tmp_path):
    """SSH origin 放行身份后，浅克隆门仍生效（只有身份写法这一项差异）。"""
    _published_world(w)
    w.site_commit({"x.txt": b"x"}, "more")                              # 两个提交，浅克隆才真正截断
    dst = _clone(w.site, tmp_path / "shallow", "--depth", "1")
    _g(dst, "remote", "set-url", "origin", M04_ACCEPT[2])
    hist = OT.public_history(dst, "origin/main")
    assert isinstance(hist, OT.Unavailable) and "浅克隆" in hist.reason


def test_m04_repo_identity_parse():
    want = ("github.com", "stonebridgelin", "market-weather-web")
    assert all(OT.repo_identity(u) == want for u in M04_ACCEPT)
    assert all(OT.repo_identity(u) != want for u in M04_REJECT)
    assert OT.repo_identity(K.WEB_REPO_URL) == want


# ================================================================ B02 W′ 自写摘要：原子写入
class Killed(BaseException):
    pass


def test_b02_summary_crash_before_replace_leaves_no_partial_public_file(w, monkeypatch):
    """摘要临时文件写出、os.replace 之前被结束：最终路径没有摘要（不出现部分字节），临时文件不在公开目录；
    重跑由暂存补完提升，摘要字节等于暂存。"""
    w.add_payload("2026-11-12")
    real = os.replace

    def kill(src, dst):
        if dst.endswith(os.path.join("attest", "2026-11-12.json")):
            raise Killed("摘要替换前被结束")
        return real(src, dst)
    monkeypatch.setattr(R.os, "replace", kill)
    with pytest.raises(Killed):
        w.run(at_et("2026-11-12", "23:40:00"))
    monkeypatch.setattr(R.os, "replace", real)
    p = R.Paths(w.wdir)
    assert not os.path.exists(p.summary_file("2026-11-12"))
    assert os.listdir(p.attest) == []                                   # 公开目录下没有临时文件
    assert os.path.exists(p.summary_tmp("2026-11-12"))
    assert set(PB.manifest(p)) & {REL} == set()
    st = R.read_stage(p, "2026-11-12")
    assert w.run(at_et("2026-11-12", "23:45:00"))["status"] == "ok"
    assert R.read_summary(p, "2026-11-12")[1] == st["summary"].encode()
    assert not os.path.exists(p.staging_file("2026-11-12"))


def test_b02_atomic_write_readback_mismatch_is_incident(tmp_path, monkeypatch):
    target = tmp_path / "x.json"
    real_open = open

    class Lying:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *a):
            self.f.close()

        def read(self):
            return b"different"
    monkeypatch.setattr("builtins.open", lambda p, m="r", *a, **k: Lying(real_open(p, m, *a, **k)) if m == "rb"
                        else real_open(p, m, *a, **k))
    from wprime.chain import Incident
    with pytest.raises(Incident, match="回读不一致"):
        R.atomic_write(str(target), b"abc")
    monkeypatch.undo()
    assert not target.exists()


# ================================================================ B03 已有 launch.json：核对冻结暖机绑定
def _canon(o):
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _tool():
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "wprime_check_tool_r1", os.path.join(os.path.dirname(__file__), "..", "tools", "wprime_check.py"))
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def _launched(w):
    w.add_payload("2026-11-12")
    assert w.run(at_et("2026-11-12", "23:40:00"))["status"] == "ok"
    w.add_payload("2026-11-13")
    return R.Paths(w.wdir)


def _change_prestate(p):
    o = json.loads(Path(p.warmup).read_bytes())
    o["prestate"]["W_prime"]["value"] = "unknown"                       # 另一个规范 JSON（审查负例）
    Path(p.warmup).write_bytes(_canon(o))


def _delete_warmup(p):
    os.remove(p.warmup)


def _append_bundle(p):
    b = next(Path(p.evid).glob("*.bundle"))
    with open(b, "ab") as f:
        f.write(b"\0")


def _bundle_other_head(p):
    """bundle 与 warmup.json 的证据一并改成另一头提交（自洽），launch.json 不变 → 仍须检出。"""
    o = json.loads(Path(p.warmup).read_bytes())
    o["evidence"]["head_sha"] = "1" * 40
    Path(p.warmup).write_bytes(_canon(o))


def _launch_date(p):
    o = json.loads(Path(p.launch).read_bytes())
    o["D_launch"] = "2026-11-13"
    Path(p.launch).write_bytes(_canon(o))


def _launch_schema(p):
    o = json.loads(Path(p.launch).read_bytes())
    o["schema"] = "mw-wprime-launch/0"
    Path(p.launch).write_bytes(_canon(o))


def _delete_launch(p):
    os.remove(p.launch)


@pytest.mark.parametrize("mutate,word", [(_change_prestate, "warmup.json"), (_delete_warmup, "warmup.json 缺失"),
                                         (_append_bundle, "bundle"), (_bundle_other_head, "warmup.json 的证据"),
                                         (_launch_date, "上线日"), (_launch_schema, "schema"),
                                         (_delete_launch, "launch.json 缺失")])
def test_b03_launch_binding_mismatch_is_incident(w, mutate, word):
    """审查负例 changed_warmup_not_checked 及修改／缺失／bundle 不符：daily → 事故、保留现场、不重建不重算；
    verify 与独立核对都报告。"""
    p = _launched(w)
    mutate(p)
    snap = {f: Path(f).read_bytes() for f in (p.launch, p.warmup) if os.path.exists(f)}
    n_rows = len(R.main_lines(p))
    r = w.run(at_et("2026-11-13", "23:40:00"))
    assert r["status"] == "incident" and any(word in x for x in r["incidents"]), r
    assert len(R.main_lines(p)) == n_rows                                # 不写新主行
    assert {f: Path(f).read_bytes() for f in snap} == snap                # 不重建、不改写
    assert not os.path.exists(p.launch) or mutate is not _delete_launch   # 缺失时不以新上线日重建
    assert "上线文件与冻结暖机绑定不符" in Path(p.incidents).read_text(encoding="utf-8")
    from wprime import verify as V
    assert any(x.startswith("上线文件：") and word in x for x in V.integrity(p)["problems"])
    assert _tool().check_launch_files(w.wdir)


def test_b03_intact_launch_ok_and_checks_clean(w):
    """正常对应项：绑定一致 → 继续运行写新行；verify 与独立核对无上线文件问题。"""
    p = _launched(w)
    assert w.run(at_et("2026-11-13", "23:40:00"))["status"] == "ok"
    assert "2026-11-13" in R.rows_by_date(p)
    from wprime import verify as V
    assert not any(x.startswith("上线文件") for x in V.integrity(p)["problems"])
    assert _tool().check_launch_files(w.wdir) == []


def test_b03_not_launched_has_no_launch_problems(w, tmp_path):
    from wprime import verify as V
    p = R.Paths(str(tmp_path / "empty_wprime"))
    assert V.launch_problems(p) == [] and _tool().check_launch_files(str(tmp_path / "empty_wprime")) == []


def test_b03_rows_without_launch_dryrun_style(w):
    """dryrun 式目录（有主行、无 launch.json、上线日志未记载写出）：verify 与独立核对不报上线文件问题；
    但 daily 不得在其上以新上线日重建（事故）。"""
    from wprime import verify as V
    p = _launched(w)
    os.remove(p.launch)
    os.remove(p.launch_log)
    assert V.launch_problems(p) == [] and _tool().check_launch_files(w.wdir) == []
    r = w.run(at_et("2026-11-13", "23:40:00"))
    assert r["status"] == "incident" and not os.path.exists(p.launch)


# ================================================================ M01 摘要半写：由完整暂存恢复
def _stage_world(tmp_path, partial_len, monkeypatch):
    """审查负例 partial_summary_not_recoverable_from_valid_stage：有效暂存、主行与盐已提升、摘要只有前 n 字节。"""
    from wprime import chain as C, daily as D
    ensure_git(monkeypatch)
    w2 = World(tmp_path / "m01")
    w2.add_payload("2026-11-12")
    src = SRC.load_payloads(w2.fwd_dir)["2026-11-12"]
    _, rb = C.seal_row(D.computed_row(w2.ctx(), src, "live", K.GENESIS, at_et("2026-11-12", "23:40:00")))
    pp = R.Paths(w2.wdir)
    st = R.make_stage(rb, bytes(range(32)))
    R.write_stage(pp, st)
    C.append_line(pp.main, st["row"].encode())
    C.append_line(pp.salts, st["salt"].encode())
    os.makedirs(pp.attest)
    Path(pp.summary_file("2026-11-12")).write_bytes(st["summary"].encode()[:partial_len])
    return w2, pp, st


@pytest.mark.parametrize("n", [0, 20])
def test_m01_partial_summary_recovered_from_valid_stage(tmp_path, monkeypatch, n):
    w2, pp, st = _stage_world(tmp_path, n, monkeypatch)
    assert R.promote(pp, st) == st["attest_hash"]
    assert R.read_summary(pp, "2026-11-12") == (st["attest_hash"], st["summary"].encode())
    assert not os.path.exists(pp.staging_file("2026-11-12"))
    rep = [json.loads(l) for l in Path(pp.repairs).read_bytes().split(b"\n")[:-1]]
    assert len(rep) == 1 and rep[0]["date"] == "2026-11-12" and rep[0]["partial_len"] == n
    assert set(PB.manifest(pp)) == {REL}                                 # 修复日志不在公开清单
    assert PB.scan(PB.manifest(pp), pp) == []


def test_m01_recover_path_in_daily(tmp_path, monkeypatch):
    """daily 的恢复步骤（recover）同样补完。"""
    from wprime import daily as D
    w2, pp, st = _stage_world(tmp_path, 20, monkeypatch)
    D.recover(pp, lambda m: None, at_et("2026-11-12", "23:45:00"))
    assert R.read_summary(pp, "2026-11-12")[1] == st["summary"].encode()


def _other_complete(pp, st):
    o = json.loads(st["summary"]); o["commit"] = "0" * 64
    Path(pp.summary_file("2026-11-12")).write_bytes(_canon(o))


def _not_prefix(pp, st):
    Path(pp.summary_file("2026-11-12")).write_bytes(b'{"x"')


def _tsa_exists(pp, st):
    os.makedirs(pp.tsa_dir("2026-11-12"))
    Path(pp.tsa_dir("2026-11-12"), "globalsign_1.tsq").write_bytes(b"\x30")


def _receipt_exists(pp, st):
    Path(pp.receipts).write_bytes(R.receipt_header() + b"\n" + b"2026-11-12," + b"a" * 64 + b"," + b"b" * 64
                                  + b",globalsign,2026-11-13T03:00:00+00:00," + b"c" * 64 + b"\n")


@pytest.mark.parametrize("mutate,why", [(_other_complete, "严格前缀"), (_not_prefix, "严格前缀"),
                                        (_tsa_exists, "存证材料"), (_receipt_exists, "收据")])
def test_m01_other_summary_states_remain_incident(tmp_path, monkeypatch, mutate, why):
    """完整但不同、不是前缀、或该日已有存证材料（摘要可能已公开）→ 事故不变，暂存保留。"""
    from wprime.chain import Incident
    w2, pp, st = _stage_world(tmp_path, 20, monkeypatch)
    mutate(pp, st)
    before = Path(pp.summary_file("2026-11-12")).read_bytes()
    with pytest.raises(Incident, match=why):
        R.promote(pp, st)
    assert Path(pp.summary_file("2026-11-12")).read_bytes() == before
    assert os.path.exists(pp.staging_file("2026-11-12")) and not os.path.exists(pp.repairs)


# ================================================================ M02 独立核对：残尾报告并非零退出
def _append(path, b):
    with open(path, "ab") as f:
        f.write(b)


@pytest.mark.parametrize("target", ["main", "salts", "payloads"])
def test_m02_checker_rejects_partial_tail(w, capsys, target):
    """审查负例 checker_ignores_partial_main_tail：一条有效行后追加半行。修复后报告文件与位置并退出 1，不修复。"""
    p = _launched(w)
    path = {"main": p.main, "salts": p.salts,
            "payloads": os.path.join(w.fwd_dir, "rwarn_forward_payloads.jsonl")}[target]
    _append(path, b'{"date":"2026-11-13"')
    before = Path(path).read_bytes()
    tool = _tool()
    with pytest.raises(tool.TailError, match="残尾"):
        if target == "payloads":
            tool.load_payloads(w.fwd_dir)
        else:
            tool.load_dir_records(w.wdir)
    assert tool.main(["--fwd-dir", w.fwd_dir, "--wdir", w.wdir]) == 1
    out = json.loads(capsys.readouterr().out)
    assert out["problems"] and os.path.basename(path) in out["problems"][0] and "字节起" in out["problems"][0]
    assert Path(path).read_bytes() == before                             # 核对器不修复


def test_m02_single_line_without_newline_not_silently_empty(w):
    p = _launched(w)
    b = Path(p.main).read_bytes()
    Path(p.main).write_bytes(b[:-1])                                     # 唯一一行没有结尾换行
    tool = _tool()
    with pytest.raises(tool.TailError):
        tool.load_dir_records(w.wdir)


def test_m02_clean_inputs_load_completely(w):
    """正常对应项：无残尾 → 全部行读入，与 W′ 自身读取一致。"""
    p = _launched(w)
    tool = _tool()
    main_, salts, summ = tool.load_dir_records(w.wdir)
    assert main_ == R.main_lines(p) and set(salts) == set(R.salts_by_date(p))
    assert set(tool.load_payloads(w.fwd_dir)) == set(SRC.load_payloads(w.fwd_dir))


# ================================================================ S01 独立核对按有效非计划休市登记构造日历
CLOSED = "2026-11-16"                                                     # 合成的非计划休市日（周一）


def test_s01_checker_calendar_uses_valid_closures(tmp_path, monkeypatch):
    """改变窗口位置的案例：W′ 在有一个有效休市日的日历上运行；独立核对按登记构造日历 → 0 问题；
    若像旧版那样忽略登记（Calendar.load()）→ 主日历窗口错位，检出差异。"""
    from fwd import closures as CL
    from fwd.cal import Calendar
    from fwd.timeutil import parse_iso
    ensure_git(monkeypatch)
    cal = Calendar.load(shut={CLOSED})
    w3 = World(tmp_path / "s01", cal=cal)
    days = [str(d.date()) for d in cal.sessions("2026-11-02", "2026-11-20")]
    assert CLOSED not in days
    for d in days:
        w3.add_payload(d)
    w3.make_supplement_token(); w3.make_site(tmp_path / "s01")
    assert w3.run(at_et("2026-11-20", "23:40:00"))["status"] == "ok"
    tool = _tool()
    seen = {}

    def fake_local_valid(P, roots, inter, path=None, evid_dir=None, compromised=None):
        seen.update(P=P, roots=roots, compromised=compromised)
        return {CLOSED}, ["2026-12-01：没有合格的时间戳令牌"]
    monkeypatch.setattr(CL, "local_valid", fake_local_valid)
    got_cal, shut, bad = tool.load_calendar(w3.P, w3.fwd_dir)
    assert shut == [CLOSED] and bad and seen["P"] is w3.P and isinstance(seen["roots"], dict)
    assert not got_cal.is_session(CLOSED)
    p = R.Paths(w3.wdir)
    lines, salts = R.main_lines(p), {d: json.loads(l) for d, l in R.salts_by_date(p).items()}
    summ = {json.loads(l)["date"]: R.read_summary(p, json.loads(l)["date"])[1] for l in lines}
    pays = tool.load_payloads(w3.fwd_dir)
    seed_days = [str(x.date()) for x in w3.store.seed["spx"].index]
    oas = lambda u: {str(k.date()): float(v) for k, v in w3.store.obs("oas", parse_iso(u)).items()}
    good = tool.make_master_of(seed_days, got_cal, w3.P["seed_end"])
    assert tool.check(lines, salts, summ, pays, oas, good) == []
    plain = tool.make_master_of(seed_days, Calendar.load(), w3.P["seed_end"])
    assert tool.check(lines, salts, summ, pays, oas, plain) != []


def test_s01_real_registry_loads_read_only(tmp_path):
    """真实登记（fwd/closures.json 与证据，只读）可加载；不写任何文件。"""
    from fwd import config as CF
    tool = _tool()
    cal, shut, bad = tool.load_calendar(CF.load_params(), str(tmp_path))
    assert isinstance(shut, list) and isinstance(bad, list) and list(tmp_path.iterdir()) == []


# ================================================================ PM 裁定第 2 项：未越过完成边界的 tag 不计入合格、不写收据
def _kill_after_tsr(monkeypatch):
    import sys
    from fwd import tsa as TS
    real = TS.verify_response

    def boom(*a, **k):
        if sys._getframe(1).f_code.co_name == "acquire":
            raise Killed(".tsr 写出后、.verify.json 写出前被结束")
        return real(*a, **k)
    monkeypatch.setattr(TS, "verify_response", boom)


def _receipt_tsrs(p):
    return {r["tsr_sha256"] for r in R.load_receipts(p)}


def _tsr_of(p, tag):
    import hashlib
    return hashlib.sha256(Path(p.tsa_dir("2026-11-12"), tag + ".tsr").read_bytes()).hexdigest()


def test_pm2_incomplete_tag_not_qualified_rerun_before_cutoff_acquires_new(w):
    from wprime import attest as AT
    from wprime.daily import cutoff
    w.add_payload("2026-11-12")
    with pytest.MonkeyPatch.context() as mp:
        _kill_after_tsr(mp)
        with pytest.raises(Killed):
            w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    ah = R.read_summary(p, "2026-11-12")[0]
    C = cutoff(w.cal, "2026-11-12")
    tags = sorted(f[:-4] for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr"))
    assert len(tags) == 1 and not os.path.exists(os.path.join(p.tsa_dir("2026-11-12"), tags[0] + ".verify.json"))
    cands = AT.saved_candidates(p, "2026-11-12", ah, C, w.P, w.roots, w.inter, {})
    assert cands[0]["valid"] and cands[0]["incomplete"] and not cands[0]["ok"]          # 令牌本身有效，但不计入合格
    assert not AT.qualified(p, "2026-11-12", ah, C, w.P, w.roots, w.inter, {})
    assert AT.expected_receipts(p, "2026-11-12", "c" * 64, ah, C, w.P, w.roots, w.inter, {}) == []
    # 截止前重跑：按正常流程申请新令牌；收据只引用完成边界内的令牌
    assert w.run(at_et("2026-11-12", "23:50:00"))["status"] == "ok"
    tags2 = sorted(f[:-4] for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr"))
    new = [t for t in tags2 if t not in tags]
    assert new and AT.qualified(p, "2026-11-12", ah, C, w.P, w.roots, w.inter, {})
    assert _receipt_tsrs(p) == {_tsr_of(p, t) for t in new}
    assert _tsr_of(p, tags[0]) not in _receipt_tsrs(p)
    w.site_commit(_published_files(w), "publish")
    assert _evaluate(w, OT.public_history(w.site, "main"))["2026-11-12"]["on_time"] is True


def test_pm2_incomplete_tag_after_cutoff_day_not_on_time(w):
    w.add_payload("2026-11-12")
    with pytest.MonkeyPatch.context() as mp:
        _kill_after_tsr(mp)
        with pytest.raises(Killed):
            w.run(at_et("2026-11-12", "23:40:00"))
    p = R.Paths(w.wdir)
    n_tsr = len([f for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr")])
    assert w.run(at_et("2026-11-13", "10:00:00"))["status"] == "ok"          # 已过 C_d：不再申请
    assert len([f for f in os.listdir(p.tsa_dir("2026-11-12")) if f.endswith(".tsr")]) == n_tsr
    assert not any(r["date"] == "2026-11-12" for r in R.load_receipts(p))
    w.site_commit(_published_files(w), "publish")
    r = _evaluate(w, OT.public_history(w.site, "main"))["2026-11-12"]
    assert not r["on_time"] and any("完成边界" in x for x in r["reasons"]), r
