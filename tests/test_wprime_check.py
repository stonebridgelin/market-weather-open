"""与独立核对脚本 tools/wprime_check.py（不导入 wprime）逐日一致（设计 §9；CLAUDE.md 第 7 条）。"""
import importlib.util, json, os, re
import pytest

from fwd import canon
from fwd.timeutil import at_et, parse_iso
from wprime import records as R
from wprime_synth import World, ensure_git

TOOL = os.path.join(os.path.dirname(__file__), "..", "tools", "wprime_check.py")


def load_tool():
    spec = importlib.util.spec_from_file_location("wprime_check_tool", TOOL)
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    return m


def test_tool_does_not_import_wprime():
    src = open(TOOL, encoding="utf-8").read()
    assert not re.search(r"^\s*(import|from)\s+wprime\b", src, re.M)


@pytest.fixture(scope="module")
def run_world(tmp_path_factory):
    mp = pytest.MonkeyPatch()
    ensure_git(mp)
    tmp = tmp_path_factory.mktemp("wcheck")
    w = World(tmp)
    w.make_supplement_token(); w.make_site(tmp)
    days = [str(d.date()) for d in w.cal.sessions("2026-11-02", "2026-12-14")]
    for d in days:
        if d == "2026-11-20":
            continue                                                  # 无载荷日 → 封存行
        w.add_payload(d, L4_override=1 if d == "2026-11-18" else None)   # 11-18 自检失败
    r = w.run(at_et("2026-12-14", "23:40:00"))                         # 晚上线：L′..12-11 为上线前补算
    assert r["status"] == "ok"
    yield w
    mp.undo()


def _inputs(w):
    p = R.Paths(w.wdir)
    lines = R.main_lines(p)
    salts = {d: json.loads(l) for d, l in R.salts_by_date(p).items()}
    summ = {d: R.read_summary(p, d)[1] for d in [json.loads(l)["date"] for l in lines]}
    pays = {}
    for l in open(os.path.join(w.fwd_dir, "rwarn_forward_payloads.jsonl"), "rb").read().split(b"\n")[:-1]:
        import hashlib
        pays[json.loads(l)["date"]] = (hashlib.sha256(l).hexdigest(), json.loads(l))
    seed_days = [str(x.date()) for x in w.store.seed["spx"].index]
    master_of = lambda d: seed_days + [str(x.date()) for x in w.cal.sessions(w.P["seed_end"], d)
                                       if str(x.date()) > w.P["seed_end"]]
    oas_view = lambda upto: {str(k.date()): float(v) for k, v in w.store.obs("oas", parse_iso(upto)).items()}
    return lines, salts, summ, pays, oas_view, master_of


def test_daily_agreement(run_world):
    w = run_world
    tool = load_tool()
    lines, salts, summ, pays, oas_view, master_of = _inputs(w)
    rows = [json.loads(l) for l in lines]
    st = {r["status"] for r in rows}
    assert st == {"computed", "sealed_missing", "selfcheck_fail"}
    assert any(r["G2"] == 1 for r in rows) and any(r["G2"] == 0 for r in rows)       # 覆盖亮与灭
    assert tool.check(lines, salts, summ, pays, oas_view, master_of) == []


def test_tool_detects_tampering(run_world):
    w = run_world
    tool = load_tool()
    lines, salts, summ, pays, oas_view, master_of = _inputs(w)
    i = next(k for k, l in enumerate(lines) if json.loads(l)["G2"] == 1)
    o = json.loads(lines[i]); o["G2"] = 0; o["W_prime"] = 0
    body = {k: v for k, v in o.items() if k != "row_hash"}
    import hashlib
    o["row_hash"] = hashlib.sha256(canon.line_bytes(body)).hexdigest()
    bad = list(lines); bad[i] = canon.line_bytes(o)
    probs = tool.check(bad, salts, summ, pays, oas_view, master_of)
    assert any("G2" in x for x in probs)


def test_wprime_verify_integrity_and_recompute(run_world):
    from wprime import verify as V
    w = run_world
    p = R.Paths(w.wdir)
    assert V.integrity(p)["problems"] == []
    assert V.recompute(p, w.ctx(), w.fwd_dir) == []
