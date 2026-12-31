"""M11 的 CLI 验收。临时 sitecustomize 只注入合成世界与故障，父进程独立核对返回、磁盘及调用记录。"""
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]

# 在同一子进程内制备带真实合成签名的历史，随后由 -m wprime daily 执行被验收的一轮。
SETUP = r'''
import datetime as dt
import errno, hashlib, json, os, socket
from pathlib import Path

def deny(*args, **kw):
    raise AssertionError("禁止网络连接")
socket.socket.connect = deny
from fwd import config, tsa
from fwd.fsio import LocalStoreError
from fwd.timeutil import FakeClock, at_et
from wprime import daily, records as R, chain, attest as AT, constants as K
from wprime.lock import WLock
from wprime_synth import World

root = Path.cwd()
case = os.environ["CASE"]
day, tomorrow = "2026-11-12", "2026-11-13"
w = World(root)
for d in w.cal.sessions("2026-11-02", "2026-11-11"):
    w.add_payload(str(d.date()))
w.make_supplement_token()
w.make_site(root)
p = R.Paths(w.wdir)
main, receipts = Path(p.main), Path(p.receipts)
when = at_et(day, "23:40:00")
if case not in ("cutoff", "late", "wait"):
    override = {"L1":None, "L2":None, "L3":None, "L5":None} if case=="blank" else {}
    w.add_payload(day, override=override, L4_override=1 if case=="selfcheck" else None)
if case=="token_fail":
    w.token_dir = str(root/"missing")
if case=="locked":
    lock = WLock(p.lock)
    lock.__enter__()
if case=="launch_incomplete":
    w.site = None

def record(s):
    with (root/"calls").open("a") as f:
        f.write(s+"\n")

def fault(*args, **kw):
    raise OSError(errno.ENOSPC, "synthetic-private")

if case in ("cutoff", "late"):
    assert w.run(when)["status"]=="ok"
    when = at_et(tomorrow, "09:30:00" if case=="cutoff" else "10:00:00")
if case.startswith(("receipt_", "tag_", "existing_", "missing_", "bad_")) or case=="closed":
    assert w.run(when)["status"]=="ok"
    when = at_et(tomorrow, "10:00:00")
    token_dir = Path(p.tsa_dir(day))
    mark = next(token_dir.glob("*.verify.json"))
    if case=="closed":
        when = at_et("2026-11-14", "12:00:00")
    if case=="missing_salt":
        Path(p.salts).unlink()
    if case=="missing_summary":
        Path(p.summary_file(day)).unlink()
    if case=="bad_summary":
        Path(p.summary_file(day)).write_bytes(b"{}")
    if case=="missing_tsr":
        next(token_dir.glob("*.tsr")).unlink()
    if case=="bad_tsr":
        next(token_dir.glob("*.tsr")).write_bytes(b"changed")
    if case=="missing_crl":
        mark.write_text(json.dumps(dict(json.loads(mark.read_bytes()),revocation="crl_saved")))
    if case in ("tag_before","tag_after"):
        mark.unlink()
        receipts.unlink()
        if case=="tag_before":
            when = at_et(day, "23:45:00")
    if case in ("receipt_pair","receipt_ambiguous","tag_other","tag_other_incomplete"):
        ah = hashlib.sha256(Path(p.summary_file(day)).read_bytes()).hexdigest()
        digest = "cc"*32 if case.startswith("tag_other") else ah
        rec, = AT.acquire(p,day,digest,at_et(tomorrow,"09:30:00"),w.clock,w.P,w.roots,w.inter,
                          w.post,lambda *_:b"",lambda _:None,{})
        if case=="tag_other_incomplete":
            (token_dir/(rec["tag"]+".verify.json")).unlink()
        if case.startswith("receipt_"):
            first = receipts.read_bytes()
            prefix = first.splitlines()[1].split(b",")[:3]
            second = b",".join(prefix+[rec["tsa"].encode(),rec["verify"]["gen_time"].encode(),
                                        rec["tsr_sha256"].encode()])+b"\n"
            (root/"expected").write_bytes(first+second)
            receipts.write_bytes(first+(second[:-10] if case=="receipt_pair" else second[:12]))
    elif case.startswith("receipt_"):
        original = receipts.read_bytes()
        header, row = original.splitlines()
        fields = row.split(b",")
        fields[3] = b"changed"
        broken = {"header": b"x"+original[1:], "short":header+b"\n"+row.rsplit(b",",1)[0]+b"\n",
                  "long":original[:-1]+b",extra\n","conflict":original+b",".join(fields)+b"\n",
                  "wrong":original[:-20]+b"!", "unique":original[:-10], "dup":original+row[:20]}
        (root/"expected").write_bytes(original)
        receipts.write_bytes(broken[case[8:]])
    if case.startswith("existing_"):
        w.add_payload(tomorrow)
        when = at_et(tomorrow, "23:40:00")

if case.startswith("write_"):
    assert w.run(when)["status"]=="ok"
    day=tomorrow
    when=at_et(day, "23:40:00")
    w.add_payload(day)
if case=="old_code":
    original_hash=K.code_sha256
    K.code_sha256=lambda:"a"*64
    assert w.run(when)["status"]=="ok"
    K.code_sha256=original_hash
if case=="stage_file":
    Path(p.staging).parent.mkdir(parents=True,exist_ok=True)
    Path(p.staging).write_bytes(b"broken")
if case.startswith("history_"):
    w.add_payload(tomorrow)
    when=at_et(tomorrow, "23:40:00")
    assert w.run(when)["status"]=="ok"
    Path(p.summary_file(day)).unlink()
if case!="stage_file" and case.startswith(("stage_", "existing_")):
    folder=Path(p.staging)
    folder.mkdir(parents=True,exist_ok=True)
    stage=Path(p.staging_file(day))
    stage.write_bytes({"stage_list":b"[]", "stage_date":b'{"date":"2026-11-13"}',
                       "stage_bad":b'{"_bad":true}', "stage_verify":b'{"date":"2026-11-12"}'}.get(case,b"{"))
    if case=="stage_unreadable":
        R.read_stage=fault
    prev=json.loads(main.read_bytes().splitlines()[-1])["row_hash"] if main.exists() else K.GENESIS
    row=daily.sealed_row(tomorrow,"live","合成",prev,when)
    R.write_stage(p,R.make_stage(chain.seal_row(row)[1],R.new_salt()))

if case.startswith("review_"):
    import shutil
    (root/"calls").touch()
    from fwd.store import SnapshotIndex
    assert w.run(when)["status"] == "ok"
    when = at_et(tomorrow, "10:00:00")
    salts = Path(p.salts)
    oversized = b'{"date":' + b"9"*4301 + b"}\n"
    if case == "review_diag_large":
        Path(p.diag).write_bytes(oversized)
    if case == "review_mark_large":
        receipts.unlink()
        next(Path(p.tsa_dir(day)).glob("*.verify.json")).write_bytes(oversized)
    if case.startswith("review_pair_"):
        # D 已提升但暂存未删，D+1 也有合法暂存。D 用磁盘原行和原盐重建。
        original = main.read_bytes().splitlines()[0]
        salt = bytes.fromhex(json.loads(salts.read_bytes())["salt_hex"])
        st = R.make_stage(original, salt)
        assert st["summary"].encode() == Path(p.summary_file(day)).read_bytes()
        R.write_stage(p, st)
    if case.startswith(("review_salt_", "review_pair_")):
        _, _, order, receipt = case.split("_")
        correct = salts.read_bytes()
        assert len(correct.splitlines()) == 1
        old = json.loads(correct)["salt_hex"].encode()
        conflict = correct.replace(old, b"0"*64 if old != b"0"*64 else b"1"*64)
        salts.write_bytes({"first": conflict+correct, "last": correct+conflict,
                           "same": correct+correct, "clean": correct}[order])
        if receipt == "absent":
            receipts.unlink()
    if case.startswith("review_tsq_"):
        receipts.unlink()
        tsq, = Path(p.tsa_dir(day)).glob("*.tsq")
        assert tsq.with_suffix(".verify.json").exists() and tsq.with_suffix(".tsr").exists()
        tsq.write_bytes(b"\x30\x03\x02\x01\x01")  # 只有版本，外层可读，必填字段缺失
        if case.endswith("before"):
            when = at_et(day, "23:45:00")
    if case.startswith(("review_recover_", "review_pair_")) or case in ("review_tail", "review_staged_large"):
        prev = json.loads(main.read_bytes().splitlines()[-1])["row_hash"]
        row = daily.sealed_row(tomorrow, "live", "合成", prev, when)
        next_stage = R.make_stage(chain.seal_row(row)[1], R.new_salt())
        R.write_stage(p, next_stage)
        if case == "review_tail":
            chain.append_line(p.main, next_stage["row"].encode())
            with salts.open("ab") as f:
                f.write(next_stage["salt"].encode()[:20])
        if case == "review_recover_main":
            with main.open("ab") as f:
                f.write(b"{}\n")
        if case == "review_staged_large":
            with salts.open("ab") as f:
                f.write(oversized)
    if case == "review_seed":
        folder = Path(w.fwd_dir)/"seed"
        folder.mkdir()
        (folder/"synthetic-private").write_bytes(b"changed")
        (folder/"seed_manifest.json").write_text(json.dumps(
            {"spx_tv": {"file": "synthetic-private", "sha256": "0"*64}}))
    if case.startswith(("review_promote", "review_preflight_")) or case in ("review_snapshot", "review_store_bug"):
        w.add_payload(tomorrow)
        when = at_et(tomorrow, "23:40:00")
        if case.startswith("review_preflight_"):
            bad = {"json": b"{\n", "key": b"{}\n", "list": b"[]\n", "large": oversized,
                   "duplicate": salts.read_bytes()}[case.removeprefix("review_preflight_")]
            with salts.open("ab") as f:
                f.write(bad)
        if case == "review_snapshot":
            idx = SnapshotIndex(w.fwd_dir)
            Path(idx.dir).mkdir()
            (Path(idx.dir)/"synthetic-private").write_bytes(b"changed")
            w.store.obs = lambda *_: idx.parsed(dict(file="synthetic-private", sha256="0"*64, source="spx"))
        if case == "review_store_bug":
            def store_bug(*args):
                raise RuntimeError("程序缺陷")
            w.store.obs = store_bug
    if case in ("review_diag_json", "review_diag_shape"):
        Path(p.diag).write_bytes(b"{\n" if case.endswith("json") else b"[]\n")
    if case == "review_diag_output":
        daily._diagnostics = fault
    if case == "review_diag_value":
        def diag_value(*args):
            raise ValueError("程序缺陷")
        daily._diagnostics = diag_value
    if case in ("review_diag_type", "review_diag_attr"):
        def diag_bug(*args):
            raise (TypeError if case.endswith("type") else AttributeError)("程序缺陷")
        daily._diagnostics = diag_bug
    shutil.copytree(w.wdir, root/"before-tree", ignore=shutil.ignore_patterns("logs", ".lock"))
    assert not Path(p.incidents).exists()

for source,name in ((main,"main"),(receipts,"receipts"),(Path(p.salts),"salts")):
    (root/("before-"+name)).write_bytes(source.read_bytes() if source.exists() else b"")

def trace(module, name):
    real=getattr(module,name)
    def call(*args,**kw):
        record(name)
        if name == "promote" and case.startswith("review_"):
            record("promote:" + args[1]["date"])
            (root/"at-promote").write_bytes(Path(p.staging_file(args[1]["date"])).read_bytes())
            # 第 50 条：在进入 promote 后才注入，保留第 42 条对部分写入的检查。
            if case in ("review_promote", "review_promote_key", "review_promote_list"):
                with salts.open("ab") as f:
                    f.write({"review_promote_key": b"{}\n", "review_promote_list": b"[]\n"}.get(case, b"{\n"))
            if case in ("review_promote_large", "review_recover_large"):
                with salts.open("ab") as f:
                    f.write(oversized)
            if case == "review_promote_value":
                raise ValueError("程序缺陷")
            if case in ("review_promote_bug", "review_recover_bug"):
                raise TypeError("程序缺陷")
        if case==name:
            raise LocalStoreError("synthetic-private")
        return real(*args,**kw)
    setattr(module,name,call)
for name in ("acquire","sync_receipts","repair_receipts","saved_candidates"):
    trace(AT,name)
for mod,name in ((R,"promote"),(daily,"write_row"),(daily,"_diagnostics")):
    trace(mod,name)
if case.startswith("write_"):
    point, kind = case.split("_")[1:]
    def fail(*args,**kw):
        if kind=="space":fault()
        if kind=="store":raise LocalStoreError("synthetic-private")
        raise chain.Incident("主行写入失败")
    if point=="stage": R.write_stage=fail
    if point=="summary":
        atomic=R.atomic_write
        def failing_summary(path,*args,**kw):
            if path==p.summary_file(day):fail()
            return atomic(path,*args,**kw)
        R.atomic_write=failing_summary
    if point=="read":
        real_read=R.read_summary
        def read(paths,d):
            if Path(paths.summary_file(d)).exists():fail()
            return real_read(paths,d)
        R.read_summary=read
    if point in ("main","salt"):
        append=R.append_line
        def failing_append(path,line):
            if path==(p.main if point=="main" else p.salts):fail()
            append(path,line)
        R.append_line=failing_append
if case in ("logger","double"):
    daily.Logger.__call__=fault
if case=="double":
    R.append_line=fault
    def secondary(*args):
        record("incident")
        raise OSError(errno.EIO,"secondary-private")
    R.incident=secondary
if case=="diag":
    daily._diagnostics=fault
if case=="crl":
    tsa.crl_urls=lambda *_:["https://example.invalid/synthetic-private"]
if case in ("unknown","type_bug","diag_bug"):
    def bug(*args,**kw):
        if case=="type_bug":raise TypeError("程序缺陷")
        raise RuntimeError("程序缺陷")
    if case=="diag_bug":daily._diagnostics=bug
    else:AT.acquire=bug

def post(*args):
    record("post")
    if case=="network":raise TimeoutError("synthetic-private")
    return w.post(*args)

w.clock=FakeClock(when)
config.default_env=lambda:w.env
config.LOCAL_FILE=str(root/"absent")
run=daily.run_daily
def bound(env,site_dir=None):
    return run(env,wdir=w.wdir,clock=w.clock,ctx=None if case=="review_seed" else w.ctx(),trust=(w.roots,w.inter),compromised={},
               tsa_post=post,crl_fetch=fault,site_dir=w.site,site_ref="main",fetch_site=False,
               token_dir=w.token_dir)
daily.run_daily=bound
(root/"ready").touch()
'''


def invoke(tmp_path, case, status="ok", date="2026-11-12"):
    # 夹具初始化失败必须终止子进程，禁止使用默认目录。
    (tmp_path/"sitecustomize.py").write_text(
        "import os, traceback\ntry:\n    exec(" + repr(SETUP) + ")\n"
        "except BaseException:\n    traceback.print_exc()\n    os._exit(90)\n")
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(map(str, (tmp_path, ROOT, ROOT/"tests"))),
               CASE=case, GIT_ALLOW_PROTOCOL="file")
    if case.endswith("_large"):
        env["PYTHONINTMAXSTRDIGITS"] = "4300"
    proc = subprocess.run([sys.executable, "-B", "-m", "wprime", "daily"], cwd=tmp_path,
                          env=env, capture_output=True, text=True, timeout=60)
    assert (tmp_path/"ready").exists(), proc.stderr
    if case.startswith("review_") and status == "unhandled":
        # 未知程序异常不得伪造受控返回。核末行无结果 JSON 且原异常外传。
        assert proc.returncode != 0 and "Traceback" in proc.stderr
        kind = {"review_diag_attr": "AttributeError", "review_store_bug": "RuntimeError"}.get(case, "TypeError")
        if case.endswith("_value"):
            kind = "ValueError"
        assert proc.stderr.rstrip().endswith(kind + ": 程序缺陷")
        assert not any(line.lstrip().startswith("{") for line in proc.stdout.splitlines())
        return None, (tmp_path/"calls").read_text().splitlines(), tmp_path/"forward"/"wprime"
    if case in ("unknown", "type_bug", "diag_bug"):
        assert proc.returncode != 0 and "程序缺陷" in proc.stderr
        return
    assert "Traceback" not in proc.stderr and "synthetic-private" not in proc.stdout + proc.stderr
    assert proc.returncode == (0 if status == "ok" else 1), (proc.stdout, proc.stderr)
    def reject(value):
        raise AssertionError(value)
    out = json.loads([s for s in proc.stdout.splitlines() if s.strip()][-1], parse_constant=reject)
    assert out["status"] == status and out["date"] == date and "token" not in out
    assert isinstance(out["incidents"], list) and bool(out["incidents"]) == (status == "incident")
    path = tmp_path/"calls"
    calls = path.read_text().splitlines() if path.exists() else []
    return out, calls, tmp_path/"forward"/"wprime"


@pytest.mark.parametrize("case", ["normal", "closed", "wait", "cutoff", "late", "blank", "selfcheck",
                                  "locked", "token_fail", "launch_incomplete"])
def test_v1(tmp_path, case):
    status = case if case in ("locked", "token_fail", "launch_incomplete") else "ok"
    date = {"closed": "2026-11-14", "cutoff": "2026-11-13", "late": "2026-11-13"}.get(case, "2026-11-12")
    out, calls, root = invoke(tmp_path, case, status, date)
    assert not (root/"wprime_incidents.jsonl").exists()
    if case in ("blank", "selfcheck", "late", "cutoff"):
        row = json.loads((root/"wprime_forward.jsonl").read_bytes().splitlines()[0])
        assert row["status"] == ("computed" if case=="blank" else
                                 "selfcheck_fail" if case=="selfcheck" else "sealed_missing")
        assert row["W_prime"] is None
    if case == "normal":
        assert out["attested"] == [date] and "post" in calls
    if case == "wait" or status != "ok":
        assert not (root/"wprime_forward.jsonl").exists()


@pytest.mark.parametrize("point", ["stage", "main", "salt", "summary", "read"])
@pytest.mark.parametrize("kind", ["space", "store", "incident"])
def test_v2_stop(tmp_path, point, kind):
    out, calls, root = invoke(tmp_path, f"write_{point}_{kind}", "incident", "2026-11-13")
    assert not set(calls) & {"acquire", "repair_receipts", "sync_receipts", "_diagnostics"}
    assert len((root/"wprime_incidents.jsonl").read_bytes().splitlines()) == 1
    for suffix, name in (("main", "wprime_forward.jsonl"), ("salts", "wprime_salts.jsonl")):
        file = root/name
        before = (tmp_path/("before-"+suffix)).read_bytes()
        assert before and file.read_bytes().startswith(before)


@pytest.mark.parametrize("case", ["logger", "double", "diag", "unknown", "type_bug", "diag_bug"])
def test_v2_v6(tmp_path, case):
    result = invoke(tmp_path, case, "incident" if case == "double" else "ok")
    if case in ("unknown", "type_bug", "diag_bug"):
        return
    out, calls, _ = result
    if case == "double":
        assert calls.count("incident") == 1 and out["incident_log_errors"]
        assert "ENOSPC" in out["incidents"][0] and "secondary" not in str(out)
    if case == "diag":
        assert out["diag_errors"] and out["attested"]


@pytest.mark.parametrize("case", ["stage_list", "stage_date", "stage_bad", "stage_verify",
                                  "stage_parse", "stage_unreadable", "existing_bad"])
def test_v3(tmp_path, case):
    out, calls, root = invoke(tmp_path, case, "incident", "2026-11-13" if case=="existing_bad" else "2026-11-12")
    assert "暂存不一致" in out["incidents"][0]
    main = root/"wprime_forward.jsonl"
    assert (main.read_bytes() if main.exists() else b"") == (tmp_path/"before-main").read_bytes()
    assert (root/"staging"/"2026-11-13.json").is_file()
    assert not set(calls) & {"promote", "write_row", "acquire", "saved_candidates",
                             "repair_receipts", "sync_receipts", "_diagnostics"}


@pytest.mark.parametrize("kind", ["header", "short", "long", "conflict", "wrong", "ambiguous", "dup", "unique", "pair"])
def test_v4(tmp_path, kind):
    ok = kind in ("unique", "pair")
    out, calls, root = invoke(tmp_path, "receipt_"+kind, "ok" if ok else "incident", "2026-11-13")
    assert "acquire" not in calls and "post" not in calls
    assert (root/"wprime_receipts.csv").read_bytes() == (tmp_path/("expected" if ok else "before-receipts")).read_bytes()
    if not ok:
        assert "sync_receipts" not in calls


@pytest.mark.parametrize("case", ["tag_before", "tag_after", "tag_other", "tag_other_incomplete",
                                  "missing_summary", "bad_summary", "missing_salt", "missing_tsr",
                                  "bad_tsr", "missing_crl", "history_summary"])
def test_v4c_v5_evidence(tmp_path, case):
    ok = case in ("tag_before", "tag_after")
    out, calls, root = invoke(tmp_path, case, "ok" if ok else "incident",
                              "2026-11-12" if case=="tag_before" else "2026-11-13")
    if case=="tag_before":
        assert "post" in calls and out["attested"] and len(list(root.rglob("*.tsr"))) == 2
    elif case=="tag_after":
        assert "post" not in calls and not out["attested"] and not (root/"wprime_receipts.csv").exists()
    else:
        assert not set(calls) & {"acquire", "sync_receipts", "post"}


@pytest.mark.parametrize("case", ["network", "crl", "acquire", "repair_receipts", "sync_receipts"])
def test_v5(tmp_path, case):
    remote = case in ("network", "crl")
    out, calls, root = invoke(tmp_path, case, "ok" if remote else "incident")
    if remote:
        assert out["attest_warnings"]
        if case == "crl":
            assert out["attested"] and (root/"wprime_receipts.csv").is_file()
    elif case == "acquire":
        assert calls.count("acquire") == 1 and "sync_receipts" not in calls

def test_summary_of_earlier_version(tmp_path):
    out, calls, root = invoke(tmp_path, "old_code")
    assert out["attested"] == ["2026-11-12"] and "post" not in calls
    assert (root/"wprime_forward.jsonl").read_bytes() == (tmp_path/"before-main").read_bytes()


def test_unreadable_staging_directory(tmp_path):
    out, calls, root = invoke(tmp_path, "stage_file", "incident")
    assert "暂存不一致" in out["incidents"][0] and "write_row" not in calls
    assert (root/"staging").read_bytes() == b"broken"


def _review_run(tmp_path, case, status="incident"):
    """第 42 条。除提升允许的追加外，逐文件对照运行前非空现场，含全部暂存。"""
    date = "2026-11-12" if case == "review_tsq_before" else "2026-11-13"
    out, calls, root = invoke(tmp_path, case, status, date)
    incidents = root/"wprime_incidents.jsonl"
    entries = [json.loads(line) for line in incidents.read_bytes().splitlines()] if incidents.exists() else []
    if status == "incident":
        assert len(entries) == 1 and out["incidents"] == [entries[0]["what"]]
        assert not out["incident_log_errors"]
    else:
        assert entries == []

    def files(folder):
        return {str(path.relative_to(folder)): path.read_bytes() for path in folder.rglob("*")
                if path.is_file() and path.relative_to(folder).parts[0] not in
                ("logs", ".lock", "wprime_incidents.jsonl")}

    expected = files(tmp_path/"before-tree")
    assert expected["wprime_forward.jsonl"] and expected["wprime_salts.jsonl"]
    promotion = case.startswith("review_promote")
    if promotion:
        stage = (tmp_path/"at-promote").read_bytes()
        expected["staging/2026-11-13.json"] = stage
    injected = {"review_promote": b"{\n", "review_promote_key": b"{}\n", "review_promote_list": b"[]\n"}
    if case in injected:
        expected["wprime_salts.jsonl"] += injected[case]
    if case in ("review_promote_large", "review_recover_large"):
        expected["wprime_salts.jsonl"] += b'{"date":' + b"9"*4301 + b"}\n"
    if (promotion and case not in ("review_promote_bug", "review_promote_value")) or case == "review_recover_large":
        stage = expected["staging/2026-11-13.json"]
        expected["wprime_forward.jsonl"] += json.loads(stage)["row"].encode() + b"\n"
    recovered = case in ("review_pair_clean_present", "review_tail")
    if recovered:
        if case == "review_pair_clean_present":
            expected.pop("staging/2026-11-12.json")
        st = json.loads(expected.pop("staging/2026-11-13.json"))
        if case == "review_tail":
            expected["wprime_salts.jsonl"] = expected["wprime_salts.jsonl"][:-20]
        else:
            expected["wprime_forward.jsonl"] += st["row"].encode() + b"\n"
        expected["wprime_salts.jsonl"] += st["salt"].encode() + b"\n"
        expected["attest/2026-11-13.json"] = st["summary"].encode()
    assert files(root) == expected
    assert calls.count("write_row") == int(promotion)
    if recovered:
        days = ["2026-11-13"] if case == "review_tail" else ["2026-11-12", "2026-11-13"]
        assert [c for c in calls if c.startswith("promote:")] == ["promote:" + d for d in days]
        assert calls.count("promote") == len(days)
    else:
        assert calls.count("promote") == int(promotion or case.startswith("review_recover_"))
    assert calls.count("post") == calls.count("acquire") == 0
    diagnostics = recovered or case.startswith("review_diag_")
    for stage in ("repair_receipts", "sync_receipts", "_diagnostics"):
        assert calls.count(stage) == int(diagnostics)
    if not diagnostics:
        assert calls.count("saved_candidates") == 0
    return out


@pytest.mark.parametrize("order", ["first", "last", "same"])
@pytest.mark.parametrize("receipt", ["present", "absent"])
def test_review_salt_duplicates(tmp_path, order, receipt):
    out = _review_run(tmp_path, f"review_salt_{order}_{receipt}")
    assert "盐" in out["incidents"][0] and "重复" in out["incidents"][0]


@pytest.mark.parametrize("case", ["promote", "promote_key", "promote_list", "seed", "snapshot"])
def test_review_local_integrity(tmp_path, case):
    out = _review_run(tmp_path, "review_"+case)
    reason = {"promote": "JSONDecodeError", "seed": "种子", "snapshot": "快照"}.get(case, "盐")
    assert reason in out["incidents"][0]


@pytest.mark.parametrize("when", ["before", "after"])
def test_review_completed_bad_request(tmp_path, when):
    out = _review_run(tmp_path, "review_tsq_"+when)
    assert ".tsq" in out["incidents"][0]


@pytest.mark.parametrize("case", ["diag_json", "diag_shape", "diag_output"])
def test_review_diagnostic_failure(tmp_path, case):
    out = _review_run(tmp_path, "review_"+case, "ok")
    assert len(out["diag_errors"]) == 1


@pytest.mark.parametrize("case", ["diag_type", "diag_attr", "promote_bug", "recover_bug", "store_bug"])
def test_review_unknown_exception(tmp_path, case):
    _review_run(tmp_path, "review_"+case, "unhandled")


def test_review_recover_malformed_main(tmp_path):
    out = _review_run(tmp_path, "review_recover_main")
    assert "暂存不一致" in out["incidents"][0]


@pytest.mark.parametrize("order", ["first", "last", "same", "clean"])
def test_r50_two_valid_stages(tmp_path, order):
    ok = order == "clean"
    out = _review_run(tmp_path, f"review_pair_{order}_present", "ok" if ok else "incident")
    if not ok:
        assert "盐" in out["incidents"][0] and "重复" in out["incidents"][0]


def test_r50_repair_salt_tail(tmp_path):
    _review_run(tmp_path, "review_tail", "ok")


def test_r50_diagnostics_large_integer(tmp_path):
    out = _review_run(tmp_path, "review_diag_large", "ok")
    assert len(out["diag_errors"]) == 1


def test_r50_verify_file_large_integer(tmp_path):
    out = _review_run(tmp_path, "review_mark_large")
    assert "ValueError" in out["incidents"][0]


@pytest.mark.parametrize("path", ["promote", "recover"])
def test_r50_large_integer_during_promotion(tmp_path, path):
    out = _review_run(tmp_path, f"review_{path}_large")
    assert "ValueError" in out["incidents"][0]


@pytest.mark.parametrize("path", ["promote", "diag"])
def test_r50_unrelated_value_error(tmp_path, path):
    _review_run(tmp_path, f"review_{path}_value", "unhandled")


def test_r50_large_integer_before_recovery(tmp_path):
    out = _review_run(tmp_path, "review_staged_large")
    assert "ValueError" in out["incidents"][0]


@pytest.mark.parametrize("kind", ["json", "key", "list", "large", "duplicate"])
def test_r50_bad_salt_before_new_row(tmp_path, kind):
    out = _review_run(tmp_path, "review_preflight_"+kind)
    assert not out["written"] and not out["sealed"]
