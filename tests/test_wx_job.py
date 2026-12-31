"""T04 包装任务 tools/wx_job.py 的合成测试。

依据：docs/design/T04_行业现状面板_设计_v1.6.md 第 2.1 节、第 6 节第 1、3 项。
- 每个用例在 pytest 临时目录（项目外）构造一个合成项目根：替身 wx 包（真实 config.py 的副本 + 可控的
  update.py / compute.py 替身）+ 合成 STORE + 合成正式目录。不联网，不读真实 STORE，不读 .env。
- 哈希、受控清单、日志前缀等由本文件独立重算，不调用被测模块的哈希函数（CLAUDE.md 第 7 条）。
- 用例名或注释标注设计条款编号。
"""
import csv
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import Mock

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
sys.path.insert(0, str(TOOLS))
import wx_job as J  # noqa: E402
from _jobproc_compat import (HOLDER_SCRIPT, JOB_KILLED_RC, OsLock, cgroup_cleanup_after_wrapper_killed,  # noqa: E402
                             in_windows_job, make_tree_writable, pid_gone)
from _jobproc_compat import unlock_readonly as _unlock_readonly_path  # noqa: E402

# 迁移设计 v5 §6.1：原模块级"非 Windows 跳过"改为逐用例标注。共同语义（整组终止、锁、事务恢复、握手、超时）
# 在 Windows 与 Linux 上都实际执行；锁、进程存活与只读注入的平台差异由 tests/_jobproc_compat.py 处理。

UNITS = ["SPY", "QQQ", "IWM", "SMH", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
EXT = ["VIX", "VIX3M", "HY_OAS", "IG_OAS"]
LOG_HEADER = ["logged_at", "version", "date", "unit", "temp", "storm_level", "vol20_fc", "vol_normal",
              "cold20", "warm20", "cold_alert", "shock1"]
AGGS0 = "date,open,high,low,close,volume,vwap,transactions\n2026-10-28,10,11,9,10,1000,10,5\n2026-10-29,10,11,9,10.5,1000,10,5\n"
SPLITS0 = "execution_date,split_from,split_to\n"
DIVS0 = "ex_dividend_date,cash_amount,currency,dividend_type\n2026-09-20,0.5,USD,CD\n"
EXT0 = "date,value\n2026-10-28,19.5\n2026-10-29,20.0\n"
OLD_UPDATE_LOG = json.dumps({"_price_source": "yahoo", **{t: "至 2026-10-29，旧" for t in UNITS + EXT},
                             "_run_at": "2026-10-29T16:20:00"}, ensure_ascii=False, indent=1)
OLD_LATEST = b'{"schema": "wx-latest/1", "old": true}'
OLD_META = b'{"schema": "wx-job-meta/1", "old": true}'


# ---------------------------------------------------------------- 替身 wx 包
FAKE_UPDATE = r'''
import json, os, stat, sys, time, datetime as dt

def _spawn_sleeper(path, s):
    import subprocess as sp
    sp.Popen([sys.executable, "-c", "import os,sys,time,datetime as dt\nopen(sys.argv[1],'w').write(str(os.getpid()))\nend=time.time()+float(sys.argv[2])\nwhile time.time()<end:\n open(sys.argv[1]+'.hb','a').write(dt.datetime.now().isoformat(timespec='microseconds')+chr(10)); time.sleep(0.05)",
              str(path), str(s)])
    end = time.time() + 30
    while not (os.path.exists(path) and os.path.getsize(path) > 0) and time.time() < end:
        time.sleep(0.05)
from pathlib import Path
from . import config as C
CONTROL = Path(r"@CONTROL@")

def main():
    ctl = json.loads(CONTROL.read_text(encoding="utf-8")).get("update", {})
    diag = {"pid": os.getpid(), "WX_STORE": os.environ.get("WX_STORE"), "store": str(C.STORE)}
    (CONTROL.parent / "update_diag.json").write_text(json.dumps(diag), encoding="utf-8")
    log = {"_price_source": "fake"}
    date = ctl.get("date", "2026-10-30")
    for t in C.UNITS + list(C.EXT):
        log[t] = "至 " + date + "，替身"
    log.update(ctl.get("log", {}))
    for k in ctl.get("log_delete", []):
        log.pop(k, None)
    for a in ctl.get("actions", [{"op": "append_day"}]):
        op = a["op"]
        if op == "append_day":
            d = a.get("date", date)
            for t in a.get("units", C.UNITS):
                p = C.STORE / "aggs" / f"{t}.csv"
                txt = p.read_text(encoding="utf-8")
                if txt.strip().splitlines()[-1].split(",")[0] != d:
                    p.write_text(txt + f"{d},10,11,9,11,1000,10,5\n", encoding="utf-8")
            for n in a.get("ext", list(C.EXT)):
                p = C.STORE / "ext" / f"{n}.csv"
                txt = p.read_text(encoding="utf-8")
                if txt.strip().splitlines()[-1].split(",")[0] != d:
                    p.write_text(txt + f"{d},21.0\n", encoding="utf-8")
        elif op == "write":
            p = C.STORE / a["rel"]; p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(a["text"], encoding="utf-8")
        elif op == "readonly":
            os.chmod(C.STORE / a["rel"], stat.S_IREAD)
            if os.name != "nt":      # POSIX：只读文件仍可被 os.replace 覆盖；目录也设只读，恢复的原子写才会失败
                os.chmod((C.STORE / a["rel"]).parent, 0o555)
        elif op == "snap_txn":
            src = C.ROOT / "data" / "wx_job" / "txn.json"
            Path(a["to"]).write_bytes(src.read_bytes() if src.exists() else b"MISSING")
        elif op == "marker":
            Path(a["path"]).write_text(str(os.getpid()), encoding="utf-8")
        elif op == "wait_file":
            end = time.time() + a.get("max_s", 120)
            while not Path(a["path"]).exists() and time.time() < end:
                time.sleep(0.05)
        elif op == "spawn_sleeper":
            _spawn_sleeper(a["path"], a.get("s", 120))
        elif op == "print_env":
            print(*[os.environ.get(k, "") for k in a["names"]], flush=True)
        elif op == "sleep":
            time.sleep(a["s"])
        elif op == "exit":
            sys.stdout.flush(); os._exit(a["code"])
    if ctl.get("write_log", True):
        log["_run_at"] = ctl.get("run_at") or dt.datetime.now().isoformat(timespec="seconds")
        p = C.STORE / "update_log.json"; tmp = p.with_suffix(".json.tmp")
        if "log_bytes" in ctl:
            tmp.write_bytes(ctl["log_bytes"].encode("utf-8"))
        else:
            tmp.write_text(json.dumps(log, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, p)
    print("fake update done")
    sys.exit(ctl.get("exit_code", 0))

if __name__ == "__main__":
    main()
'''

FAKE_COMPUTE = r'''
import csv, hashlib, json, os, sys, time

def _spawn_sleeper(path, s):
    import subprocess as sp
    sp.Popen([sys.executable, "-c", "import os,sys,time,datetime as dt\nopen(sys.argv[1],'w').write(str(os.getpid()))\nend=time.time()+float(sys.argv[2])\nwhile time.time()<end:\n open(sys.argv[1]+'.hb','a').write(dt.datetime.now().isoformat(timespec='microseconds')+chr(10)); time.sleep(0.05)",
              str(path), str(s)])
    end = time.time() + 30
    while not (os.path.exists(path) and os.path.getsize(path) > 0) and time.time() < end:
        time.sleep(0.05)
from pathlib import Path
from . import config as C
CONTROL = Path(r"@CONTROL@")
HEADER = @HEADER@

def main():
    ctl = json.loads(CONTROL.read_text(encoding="utf-8")).get("compute", {})
    pkg_wx = Path(__file__).resolve().parent
    if ctl.get("spawn_sleeper"):
        _spawn_sleeper(ctl["spawn_sleeper"], 120)
        Path(ctl["spawn_sleeper"] + ".child").write_text(str(os.getpid()), encoding="utf-8")
    if ctl.get("sleep"):
        time.sleep(ctl["sleep"])
    if ctl.get("exit"):
        sys.exit(ctl["exit"])
    reads, units = {}, []
    for u in C.UNITS:
        p = C.STORE / "aggs" / f"{u}.csv"; b = p.read_bytes()
        reads[f"aggs/{u}.csv"] = hashlib.sha256(b).hexdigest()
        d = b.decode("utf-8").strip().splitlines()[-1].split(",")[0]
        units.append({"unit": u, "name": u, "date": d, "close": 1.0,
                      "temperature": {"score": 0}, "storm": {"level": "正常", "model": "B1+VIX"}})
    for m in ctl.get("mutate", []):
        q = pkg_wx / m["rel"]
        if m.get("op") == "create":
            q.parent.mkdir(parents=True, exist_ok=True); q.write_bytes(b"new")
        else:
            with open(q, "ab") as f: f.write(b"\n# changed\n")
    if ctl.get("drop_unit"): units.pop()
    if ctl.get("dup_unit"): units[-1] = dict(units[0])
    latest = {"schema": ctl.get("schema", "wx-latest/1"), "version": "wx2_20261024_01",
              "as_of": max(x["date"] for x in units), "units": units, "market": {}}
    site = C.SITE / "data"; site.mkdir(parents=True, exist_ok=True)
    (site / "latest.json").write_text(json.dumps(latest, ensure_ascii=False, indent=1), encoding="utf-8")
    (site / "history.json").write_text("{}", encoding="utf-8")
    (site / "bundle.js").write_text("window.WX_DATA = {};", encoding="utf-8")
    rows = [["2026-10-30T16:30:00", "wx2_20261024_01", x["date"], x["unit"], 0, "正常", 0.15, 0.16, 0.1, 0.1, False, 0.01]
            for x in units]
    if ctl.get("csv_mismatch"): rows[0][2] = "1999-01-01"
    if ctl.get("csv_extra"): rows.append(list(rows[0]))
    with open(site / "forecast_log.csv", "w", encoding="utf-8", newline="") as f:
        w = csv.writer(f, lineterminator=ctl.get("eol", "\r\n")); w.writerow(HEADER); w.writerows(rows)
    diag = {"env": dict(os.environ), "isolated": sys.flags.isolated, "dont_write_bytecode": sys.flags.dont_write_bytecode,
            "ca": os.environ.get("WX_CA", str(C.ROOT / "wx" / "corporate_actions.csv")), "params": str(C.PARAMS),
            "file": str(Path(__file__).resolve()), "reads": reads, "store": str(C.STORE),
            "fixed_local": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(1794799800))}   # 2026-11-16T03:30:00Z
    (C.SITE / "diag.json").write_text(json.dumps(diag), encoding="utf-8")
    print("fake compute done")

if __name__ == "__main__":
    main()
'''


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def code_manifest_sha(wxdir: Path) -> str:
    """独立重算受控清单哈希（设计 2.1 第 4 步、R3-I01）：除 model_params.json、__pycache__/、*.pyc 外
    全部文件的"相对路径<TAB>SHA-256<LF>"按路径排序后拼接，取 SHA-256。"""
    lines = []
    for p in wxdir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(wxdir).as_posix()
        if rel == "model_params.json" or "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        lines.append((rel, f"{rel}\t{sha(p.read_bytes())}\n"))
    return sha("".join(x for _, x in sorted(lines)).encode("utf-8"))


def write_formal_log(path: Path, rows_date="2026-10-28", newline_end=True):
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [",".join(LOG_HEADER)] + [
        f"2026-10-28T16:30:00,wx2_20261024_01,{rows_date},{u},0,正常,0.15,0.16,0.1,0.1,False,0.01" for u in UNITS]
    data = "\r\n".join(lines) + ("\r\n" if newline_end else "")
    path.write_bytes(data.encode("utf-8"))


class Proj:
    def __init__(self, tmp: Path):
        self.tmp = tmp
        self.root = tmp / "proj"
        self.wx = self.root / "wx"
        self.control = tmp / "control.json"
        self.store = self.root / "data" / "store"
        self.jobdir = self.root / "data" / "wx_job"
        self.site = self.root / "data" / "wx_site" / "data"
        self.wx.mkdir(parents=True)
        (self.wx / "__init__.py").write_text("", encoding="utf-8")
        shutil.copyfile(REPO / "wx" / "config.py", self.wx / "config.py")
        (self.wx / "update.py").write_text(FAKE_UPDATE.replace("@CONTROL@", str(self.control)), encoding="utf-8")
        (self.wx / "compute.py").write_text(FAKE_COMPUTE.replace("@CONTROL@", str(self.control))
                                            .replace("@HEADER@", repr(LOG_HEADER)), encoding="utf-8")
        (self.wx / "model_params.json").write_text('{"version": "wx2_20261024_01", "coef": [1, 2, 3]}', encoding="utf-8")
        (self.wx / "corporate_actions.csv").write_text("ticker,date,action,param\nXLF,2016-09-19,spinoff_inkind,XLRE:0.139146\n",
                                                       encoding="utf-8")
        (self.wx / "reviewed_jumps.csv").write_text("ticker,date\n", encoding="utf-8")
        (self.wx / "clean").mkdir()
        (self.wx / "clean" / "__init__.py").write_text("# sub\n", encoding="utf-8")
        for u in UNITS:
            for kind, txt in (("aggs", AGGS0), ("splits", SPLITS0), ("dividends", DIVS0)):
                p = self.store / kind / f"{u}.csv"; p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(txt, encoding="utf-8")
        for n in EXT:
            p = self.store / "ext" / f"{n}.csv"; p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(EXT0, encoding="utf-8")
        (self.store / "update_log.json").write_text(OLD_UPDATE_LOG, encoding="utf-8")
        (tmp / "seed_merged").mkdir(); (tmp / "seed_tv").mkdir()
        write_formal_log(self.site / "forecast_log.csv")
        (self.site / "latest.json").write_bytes(OLD_LATEST)
        (self.site / "latest.meta.json").write_bytes(OLD_META)
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith("WX_")}
        self.env["WX_SEED_MERGED"] = str(tmp / "seed_merged")
        self.env["WX_SEED_TV"] = str(tmp / "seed_tv")
        self.set_control()

    # --- 控制与运行
    def set_control(self, update=None, compute=None):
        self.control.write_text(json.dumps({"update": update or {}, "compute": compute or {}}, ensure_ascii=False),
                                encoding="utf-8")

    def opts(self, **kw):
        return J.Options(root=self.root, environ=dict(self.env), **kw)

    def run(self, **kw) -> int:
        return J.run(self.opts(**kw))

    def cli(self, *args, **popen_kw):
        return subprocess.Popen([sys.executable, str(TOOLS / "wx_job.py"), "--root", str(self.root), *args],
                                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, **popen_kw)

    # --- 读取
    @property
    def txn_path(self):
        return self.jobdir / "txn.json"

    def txn(self):
        return json.loads(self.txn_path.read_text(encoding="utf-8"))

    def run_dirs(self):
        d = self.jobdir / "runs"
        return sorted(p for p in d.iterdir() if p.is_dir()) if d.exists() else []

    def last_run(self) -> Path:
        return self.run_dirs()[-1]

    def runs_rows(self):
        p = self.jobdir / "runs.csv"
        if not p.exists():
            return []
        with open(p, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))

    def rows_for(self, run_id):
        return [r for r in self.runs_rows() if r["run_id"] == run_id]

    def managed(self):
        rels = [f"{k}/{u}.csv" for u in UNITS for k in ("aggs", "splits", "dividends")] + [f"ext/{n}.csv" for n in EXT]
        return {r: ((self.store / r).read_bytes() if (self.store / r).exists() else None) for r in rels}

    def formal(self):
        return {n: (self.site / n).read_bytes() if (self.site / n).exists() else None
                for n in ("latest.json", "latest.meta.json", "forecast_log.csv")}

    def diag(self, run_dir=None):
        return json.loads(((run_dir or self.last_run()) / "staging" / "diag.json").read_text(encoding="utf-8"))


SYNTH_HOST_MARK = "SYNTHxWXJOBxHOSTxMARKx5521"


# W3-I02：移除宿主密钥类变量的隔离 fixture 已移到仓库根 conftest.py（对全仓库生效）。
# 本模块只在其后注入自己的合成标记，使每一轮 wx_job 都带着一个已知密钥运行。
@pytest.fixture(autouse=True)
def _inject_synth_marker(monkeypatch):
    monkeypatch.setenv("WXJOB_TEST_SYNTH_API_KEY", SYNTH_HOST_MARK)


@pytest.fixture
def proj(tmp_path):
    p = Proj(tmp_path)
    yield p
    make_tree_writable(p.store)           # 清理只读文件（POSIX 还有只读目录），便于删除临时目录


def boom(*a, **k):
    raise KeyboardInterrupt("测试注入中断")


def make_open_txn(proj, monkeypatch, update=None):
    """运行 A：更新后、逐组判定前被中断 → 留下 open 事务与部分写入的 STORE（R4-B01）。"""
    proj.set_control(update=update or {"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"}]})
    with monkeypatch.context() as m:
        m.setattr(J, "_judge_groups", boom)
        with pytest.raises(KeyboardInterrupt):
            proj.run()
    t = proj.txn()
    assert t["state"] == "open"
    proj.set_control()
    return t


def make_quarantined(proj):
    """运行 A：SPY 行情被部分写入并设为只读 → 组恢复失败 → quarantined（R3-B01、R4-B01）。"""
    proj.set_control(update={"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                         {"op": "readonly", "rel": "aggs/SPY.csv"}],
                             "log": {"SPY": "失败：替身"}})
    rc = proj.run()
    assert rc == J.EXIT_RESTORE
    assert proj.txn()["state"] == "quarantined"
    proj.set_control()


def unlock_readonly(proj, rel="aggs/SPY.csv"):
    _unlock_readonly_path(proj.store / rel)


# OsLock（测试自用的操作系统独占锁）与 pid_gone 移到 tests/_jobproc_compat.py（按平台实现）。


def wait_for(path: Path, timeout_s=60.0):
    end = time.time() + timeout_s
    while time.time() < end:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.05)
    return False


def _capture_job_child(monkeypatch, launcher, on_spawn=None):
    """从父进程捕获真实启动的更新子进程，不依赖子进程执行到用户脚本。"""
    processes = []
    original_spawn = J.Job.spawn

    def spawn(job, args, **kwargs):
        process = original_spawn(job, args, **kwargs)
        if len(args) > 1 and Path(args[1]) == Path(launcher):
            processes.append(process)
            if on_spawn is not None:
                on_spawn()
        return process

    monkeypatch.setattr(J.Job, "spawn", spawn)
    return processes


def _assert_job_child_terminated(processes):
    assert len(processes) == 1, "应捕获一个真实的更新子进程"
    process = processes[0]
    # Job.terminate：Windows 传入退出码 1，POSIX 为 SIGKILL（-9）；替身自然结束时退出码为 0。
    code = process.poll()
    assert code == JOB_KILLED_RC, f"更新子进程 PID {process.pid} 未按作业终止退出，退出码为 {code}"


# ================================================================ 正常路径
def test_normal_run_completes_and_closes_txn(proj):
    """6.3⑤（R4-B01）：正常运行结束事务为 closed，下次不触发恢复；第 7–9 步全部完成。"""
    assert proj.run() == J.EXIT_OK
    t = proj.txn()
    assert t["state"] == "closed"
    assert set(t["groups"].values()) == {"new_complete"}
    rid1 = proj.last_run().name
    assert proj.run() == J.EXIT_OK
    rid2 = proj.last_run().name
    assert rid2 != rid1
    gate = [r for r in proj.rows_for(rid2) if r["step"] == "gate"]
    assert gate and gate[0]["result"] == "closed"


def test_meta_hashes_independently_recomputed(proj):
    """2.1 第 4、6、9 步（R2-B01、R3-I01）：旁注字段与独立重算的哈希一致。"""
    assert proj.run() == J.EXIT_OK
    f = proj.formal()
    meta = json.loads(f["latest.meta.json"])
    assert meta["schema"] == "wx-job-meta/1"
    assert meta["status"] == "complete"
    assert meta["run_id"] == proj.last_run().name
    assert meta["latest_sha256"] == sha(f["latest.json"])
    assert meta["params_sha256"] == sha((proj.wx / "model_params.json").read_bytes())
    assert meta["code_sha256"] == code_manifest_sha(proj.wx)
    assert meta["log_appended_rows"] == 13
    assert set(meta) == {"schema", "run_id", "status", "latest_sha256", "params_sha256", "code_sha256", "log_appended_rows"}
    # 提升的 latest 与暂存字节相同
    assert f["latest.json"] == (proj.last_run() / "staging" / "data" / "latest.json").read_bytes()


def test_copy_includes_csv_and_subdirs_excludes_pycache(proj):
    """2.1 第 4 步（R2-B01、R3-I01）：wx/ 全部文件（含 CSV、子目录）逐字节复制，不含 __pycache__。"""
    (proj.wx / "__pycache__").mkdir(exist_ok=True)
    (proj.wx / "__pycache__" / "x.cpython-312.pyc").write_bytes(b"junk")
    assert proj.run() == J.EXIT_OK
    pkg = proj.last_run() / "pkg" / "wx"
    for rel in ("config.py", "compute.py", "model_params.json", "corporate_actions.csv", "reviewed_jumps.csv", "clean/__init__.py"):
        assert (pkg / rel).read_bytes() == (proj.wx / rel).read_bytes()
    assert not (pkg / "__pycache__" / "x.cpython-312.pyc").exists()


def test_compute_isolated_minimal_env_reads_copy(proj):
    """6.1（Gemini-B1、R3-I01）：父进程的 WX_CA、其他 WX_*、密钥类变量、PYTHONPATH 不传给推理子进程；
    -I -B 启动；参数与公司行动文件读的是副本；WX_SITE 指向本次暂存目录。"""
    other_ca = proj.tmp / "elsewhere_ca.csv"; other_ca.write_text("ticker,date,action,param\n", encoding="utf-8")
    evil = proj.tmp / "evil" / "wx"; evil.mkdir(parents=True)
    (evil / "__init__.py").write_text("", encoding="utf-8")
    (evil / "compute.py").write_text(f"open(r'{proj.tmp / 'evil_imported.txt'}', 'w').write('x')\n", encoding="utf-8")
    proj.env.update({"WX_CA": str(other_ca), "WX_FOO": "1", "MASSIVE_ADVANCED_API_KEY": "dummy-not-a-key",
                     "POLYGON_API_KEY": "dummy-not-a-key", "PYTHONPATH": str(proj.tmp / "evil")})
    assert proj.run() == J.EXIT_OK
    run = proj.last_run()
    d = proj.diag(run)
    env = d["env"]
    assert "WX_CA" not in env and "WX_FOO" not in env
    assert not any(("KEY" in k.upper() or "TOKEN" in k.upper() or "SECRET" in k.upper()) for k in env)
    assert "PYTHONPATH" not in env
    assert {k for k in env if k.upper().startswith("WX_")} == {"WX_STORE", "WX_SEED_MERGED", "WX_SEED_TV", "WX_SITE"}
    assert Path(env["WX_SITE"]).resolve() == (run / "staging").resolve()
    assert Path(env["WX_STORE"]).resolve() == proj.store.resolve()
    assert d["isolated"] == 1 and d["dont_write_bytecode"] == 1
    assert Path(d["ca"]).resolve() == (run / "pkg" / "wx" / "corporate_actions.csv").resolve()
    assert Path(d["params"]).resolve() == (run / "pkg" / "wx" / "model_params.json").resolve()
    assert Path(d["file"]).resolve() == (run / "pkg" / "wx" / "compute.py").resolve()
    assert not (proj.tmp / "evil_imported.txt").exists()
    assert not list((run / "pkg").rglob("__pycache__"))


def test_update_child_env_pins_resolved_store(proj):
    """2.1 第 2 步：更新子进程使用第 2 步解析出的 STORE；路径记入运行记录。"""
    assert proj.run() == J.EXIT_OK
    d = json.loads((proj.tmp / "update_diag.json").read_text(encoding="utf-8"))
    assert Path(d["WX_STORE"]).resolve() == proj.store.resolve()
    assert Path(d["store"]).resolve() == proj.store.resolve()
    paths = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "paths"]
    assert paths and Path(json.loads(paths[0]["detail"])["store"]).resolve() == proj.store.resolve()


def test_txn_open_before_update_runs(proj):
    """2.1 第 3 步（R3-B01）：备份核验完成、txn.json 为 open 之后才运行 wx.update。"""
    snap = proj.tmp / "txn_seen_by_update.json"
    proj.set_control(update={"actions": [{"op": "snap_txn", "to": str(snap)}, {"op": "append_day"}]})
    assert proj.run() == J.EXIT_OK
    seen = json.loads(snap.read_text(encoding="utf-8"))
    assert seen["state"] == "open"
    assert seen["run_id"] == proj.last_run().name
    rels = {e["rel"] for e in seen["files"]}
    assert rels == set(proj.managed())
    for e in seen["files"]:
        assert e["exists"] is True and e["sha256"] == sha((proj.last_run() / "store_before" / e["rel"]).read_bytes())


def test_store_before_keeps_relative_paths(proj):
    """Gemini R3-S02：store_before/ 下保持相对 STORE 的路径，同名文件不互相覆盖；update_log.json 一并备份。"""
    before = proj.managed()
    (proj.store / "splits" / "SPY.csv").write_text(SPLITS0 + "2020-01-01,1,2\n", encoding="utf-8")
    before["splits/SPY.csv"] = (proj.store / "splits" / "SPY.csv").read_bytes()
    assert proj.run() == J.EXIT_OK
    sb = proj.last_run() / "store_before"
    for rel, b in before.items():
        assert (sb / rel).read_bytes() == b
    assert (sb / "aggs" / "SPY.csv").read_bytes() != (sb / "splits" / "SPY.csv").read_bytes()
    assert (sb / "update_log.json").read_text(encoding="utf-8") == OLD_UPDATE_LOG


def test_history_and_bundle_never_promoted(proj):
    """2.1 第 10 步：history.json、bundle.js 只留在暂存。"""
    assert proj.run() == J.EXIT_OK
    assert (proj.last_run() / "staging" / "data" / "history.json").exists()
    assert not (proj.site / "history.json").exists()
    assert not (proj.site / "bundle.js").exists()


def test_runs_csv_records_steps(proj):
    """2.1 第 10 步：每一步的阶段、结果与时刻写入 runs.csv。"""
    assert proj.run() == J.EXIT_OK
    rid = proj.last_run().name
    rows = proj.rows_for(rid)
    steps = [r["step"] for r in rows]
    for s in ("lock", "writer_check", "gate", "paths", "backup", "txn_open", "update", "judge", "txn_close",
              "freeze", "infer", "verify", "log", "promote", "meta", "done"):
        assert s in steps, s
    assert all(r["at"] for r in rows)
    assert rows[-1]["step"] == "done" and rows[-1]["result"] == "ok"


# ================================================================ 互斥与工作进程生命周期（R1-B03、R5-B01、Gemini R5-S01）
def test_concurrent_second_exits_immediately(proj):
    """6.3：两个 wx_job 并发 → 第二个立即非零退出，不等待。"""
    marker, release = proj.tmp / "upd_started", proj.tmp / "release"
    proj.set_control(update={"actions": [{"op": "marker", "path": str(marker)},
                                         {"op": "wait_file", "path": str(release)}, {"op": "append_day"}]})
    first = proj.cli()
    try:
        assert wait_for(marker), first.stdout.read().decode("utf-8", "replace") if first.poll() is not None else "超时"
        t0 = time.monotonic()
        rc = proj.run()
        assert rc == J.EXIT_LOCK_BUSY
        assert time.monotonic() - t0 < 5
    finally:
        release.write_text("go")
        out = first.communicate(timeout=120)[0]
    assert first.returncode == 0, out.decode("utf-8", "replace")


def test_launcher_exits_immediately_when_writer_lock_held(proj):
    """R5-B01 / Gemini R5-S01：启动脚本取不到 store_writer.lock 立即非零退出，绝不等待，不导入 wx.update。"""
    lockp = proj.jobdir / "store_writer.lock"
    holder = OsLock(lockp)
    try:
        before = proj.managed()
        t0 = time.monotonic()
        p = subprocess.run([sys.executable, str(J.UPDATE_LAUNCHER), str(proj.root), str(lockp),
                            *([str(os.getpid())] if sys.platform.startswith("linux") else [])],
                           input=b"GO\n", capture_output=True, timeout=30, env=proj.env)
        assert time.monotonic() - t0 < 10
        assert p.returncode == 3
        assert b"LOCKED" not in p.stdout
        assert not (proj.tmp / "update_diag.json").exists()
        assert proj.managed() == before
    finally:
        holder.release()


@pytest.mark.parametrize("reply", [None, b"NO\n"], ids=["eof", "other"])
def test_launcher_exits_on_eof_or_other_without_writing(proj, reply):
    """Gemini R5-S01：取锁后写 LOCKED，读到 EOF 或非 GO 内容立即退出，STORE 不变。"""
    lockp = proj.jobdir / "store_writer.lock"; lockp.parent.mkdir(parents=True, exist_ok=True)
    before = proj.managed()
    p = subprocess.Popen([sys.executable, str(J.UPDATE_LAUNCHER), str(proj.root), str(lockp),
                          *([str(os.getpid())] if sys.platform.startswith("linux") else [])],
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=proj.env)
    line = p.stdout.readline()
    assert line.strip() == b"LOCKED"
    if reply:
        p.stdin.write(reply); p.stdin.flush()
    p.stdin.close()
    p.wait(timeout=30)
    assert p.returncode == 4
    assert not (proj.tmp / "update_diag.json").exists()
    assert proj.managed() == before


def test_kill_wrapper_kills_update_child_and_next_run_recovers(proj):
    """R5-B01 + 6.3 跨运行②（R4-B01）：只结束包装进程，更新子进程停在首个文件写入之后 → 作业对象使其随之终止；
    下一轮取得 store_writer.lock 后先按 txn.json 恢复并核验，而不是直接做新备份。"""
    orig = proj.managed()
    marker = proj.tmp / "upd_pid"
    proj.set_control(update={"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                         {"op": "marker", "path": str(marker)}, {"op": "sleep", "s": 120}]})
    w = proj.cli()
    assert wait_for(marker), "更新替身未启动"
    child_pid = int(marker.read_text())
    w.kill(); w.wait(timeout=30)
    cgroup_cleanup_after_wrapper_killed(child_pid)     # POSIX：测试代替 systemd cgroup 清理；Windows：作业对象自动
    assert pid_gone(child_pid), "包装进程结束后更新子进程仍存活"
    a = proj.txn()
    assert a["state"] == "open"
    assert (proj.store / "aggs" / "SPY.csv").read_text() == "partial\n"
    proj.set_control()
    assert proj.run() == J.EXIT_OK
    b = proj.last_run()
    assert b.name != a["run_id"]
    assert (b / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]   # 新基线来自恢复后的旧完整组
    gate = [r for r in proj.rows_for(b.name) if r["step"] == "gate"]
    assert gate[0]["result"] == "recovered" and a["run_id"] in gate[0]["detail"]


def test_old_writer_alive_stops_without_touching(proj, monkeypatch):
    """R5-B01 写入者停止确认：不受作业约束的合成写入者持有 store_writer.lock → 本次停止：
    不恢复、不改事务状态、不备份、不推理。"""
    make_open_txn(proj, monkeypatch)
    txn_bytes = proj.txn_path.read_bytes()
    store_before = proj.managed()
    dirs_before = proj.run_dirs()
    formal_before = proj.formal()
    lockp = proj.jobdir / "store_writer.lock"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER_SCRIPT, str(lockp)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline().strip() == b"READY"
        assert proj.run() == J.EXIT_OLD_WRITER
    finally:
        holder.kill(); holder.wait()
    assert proj.txn_path.read_bytes() == txn_bytes
    assert proj.managed() == store_before
    assert proj.run_dirs() == dirs_before
    assert proj.formal() == formal_before


def test_update_locked_timeout_terminates_job(proj, monkeypatch):
    """R5-B01：更新子进程超时未报告"已取锁" → 终止作业、停止本次，事务保持未关闭。"""
    slow = proj.tmp / "slow_launcher.py"
    slow.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    processes = _capture_job_child(monkeypatch, slow)
    t0 = time.monotonic()
    rc = proj.run(update_launcher=slow, locked_timeout_s=2.0)
    elapsed = time.monotonic() - t0
    _assert_job_child_terminated(processes)
    assert rc == J.EXIT_UPDATE
    assert elapsed < 60
    assert proj.txn()["state"] == "open"
    assert proj.formal()["latest.json"] == OLD_LATEST
    assert "未在 2 秒内报告 LOCKED" in _update_row(proj)["detail"]


def test_reacquire_writer_lock_failure_stops(proj, monkeypatch):
    """R5-B01 握手细节：子进程结束后包装进程重取 store_writer.lock 失败 → 按未完成事务停止（不判定、不关闭、不推理）。"""
    monkeypatch.setattr(J, "_reacquire_writer_lock", lambda *a, **k: False)
    assert proj.run() == J.EXIT_UPDATE
    assert proj.txn()["state"] == "open"
    assert not (proj.last_run() / "staging").exists()
    assert proj.formal()["latest.json"] == OLD_LATEST


# ================================================================ 成组判定与恢复（R3-B01、Gemini R3-S01）
def test_partial_group_restored_and_compute_reads_old(proj):
    """6.3 成组故障注入（R3-B01）+ Gemini R3-S01：aggs 提升成功、splits 写入失败（massive 路径仍写"至 …"）
    → 该组按备份恢复，推理只读到恢复后的旧完整组，运行记录写明。"""
    orig = proj.managed()
    proj.set_control(update={"log": {"XLK_splits": "失败，保留旧文件：HTTPError"}})
    assert proj.run() == J.EXIT_PARTIAL
    t = proj.txn()
    assert t["state"] == "closed"
    assert t["groups"]["XLK"] == "restored"
    assert t["groups"]["SPY"] == "new_complete"
    assert (proj.store / "aggs" / "XLK.csv").read_bytes() == orig["aggs/XLK.csv"]
    assert proj.diag()["reads"]["aggs/XLK.csv"] == sha(orig["aggs/XLK.csv"])
    judge = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "judge"]
    assert "XLK" in judge[0]["detail"]


def test_dividends_failure_also_restores(proj):
    """Gemini R3-S01：t_dividends 以"失败"开头同样不算成功。"""
    orig = proj.managed()
    proj.set_control(update={"log": {"XLE_dividends": "失败，保留旧文件：URLError"}})
    assert proj.run() == J.EXIT_PARTIAL
    assert proj.txn()["groups"]["XLE"] == "restored"
    assert (proj.store / "aggs" / "XLE.csv").read_bytes() == orig["aggs/XLE.csv"]


def test_update_killed_midway_groups_judged(proj):
    """6.3（R3-B01）：更新进程中途异常结束（未写日志）→ 同样逐组判定：变化的组恢复，未变的保留，继续推理。"""
    orig = proj.managed()
    proj.set_control(update={"actions": [{"op": "append_day", "units": ["SPY", "QQQ"], "ext": []},
                                         {"op": "exit", "code": 1}]})
    assert proj.run() == J.EXIT_PARTIAL
    g = proj.txn()["groups"]
    assert g["SPY"] == "restored" and g["QQQ"] == "restored" and g["IWM"] == "unchanged_old"
    assert proj.managed() == orig
    assert proj.diag()["reads"]["aggs/SPY.csv"] == sha(orig["aggs/SPY.csv"])


def test_nonzero_exit_after_log_treated_as_failure(proj):
    """2.1 第 3 步："更新进程异常退出"属于"否则"分支：即使日志为本次新写，变化的组也按备份恢复。"""
    orig = proj.managed()
    proj.set_control(update={"exit_code": 3})
    assert proj.run() == J.EXIT_PARTIAL
    assert set(proj.txn()["groups"].values()) == {"restored"}
    assert proj.managed() == orig


def test_unit_failure_with_unchanged_group_continues(proj):
    """6.3（R3-B01）：wx.update 有单元失败而其输入组未变 → 继续推理与提升，运行记录写明失败单元。"""
    proj.set_control(update={"log": {"IWM": "失败：HTTPError 替身"},
                             "actions": [{"op": "append_day", "units": [u for u in UNITS if u != "IWM"]}]})
    assert proj.run() == J.EXIT_PARTIAL
    assert proj.txn()["groups"]["IWM"] == "unchanged_old"
    latest = json.loads(proj.formal()["latest.json"])
    dates = {u["unit"]: u["date"] for u in latest["units"]}
    assert dates["IWM"] == "2026-10-29" and dates["SPY"] == "2026-10-30"
    judge = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "judge"]
    assert "IWM" in judge[0]["detail"]


def test_log_not_newly_written_restores_changed_groups(proj):
    """Gemini R3-S01：update_log.json 不是本次新写（修改时间与哈希都未变）→ 所有变化的组恢复。"""
    orig = proj.managed()
    proj.set_control(update={"write_log": False})
    assert proj.run() == J.EXIT_PARTIAL
    assert set(proj.txn()["groups"].values()) == {"restored"}
    assert proj.managed() == orig


def test_log_same_run_at_but_new_content_counts_as_new(proj):
    """Gemini R3-S01：不只比较秒级 _run_at；内容（哈希）不同即为本次新写。"""
    proj.set_control(update={"run_at": "2026-10-29T16:20:00"})
    assert proj.run() == J.EXIT_OK
    assert set(proj.txn()["groups"].values()) == {"new_complete"}


@pytest.mark.parametrize("msg", ["雅虎无数据", "中止：与已有数据没有重叠日，无法核对，未写入",
                                 "下载失败（URLError），使用旧数据", "无新数据", "至"], ids=range(5))
def test_non_success_messages_restore(proj, msg):
    """Gemini R3-S01 正向判定：只有以"至 "开头才算成功；其余一律不算。"""
    orig = proj.managed()
    proj.set_control(update={"log": {"SPY": msg}})
    assert proj.run() == J.EXIT_PARTIAL
    assert proj.txn()["groups"]["SPY"] == "restored"
    assert (proj.store / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]


def test_missing_log_entry_restores(proj):
    """Gemini R3-S01：缺条目不算成功。"""
    proj.set_control(update={"log_delete": ["QQQ"]})
    assert proj.run() == J.EXIT_PARTIAL
    assert proj.txn()["groups"]["QQQ"] == "restored"


def test_ext_series_group_restored(proj):
    """2.1 第 3 步：外部序列每个文件自成一组，规则相同。"""
    orig = proj.managed()
    proj.set_control(update={"log": {"VIX": "下载失败（URLError），使用旧数据"}})
    assert proj.run() == J.EXIT_PARTIAL
    g = proj.txn()["groups"]
    assert g["ext:VIX"] == "restored" and g["ext:VIX3M"] == "new_complete"
    assert (proj.store / "ext" / "VIX.csv").read_bytes() == orig["ext/VIX.csv"]


def test_absent_external_file_success_is_retained(proj):
    """附注C v6：运行前不存在的外部序列经真实判定层确认成功后保留新文件。"""
    target = proj.store / "ext" / "VIX.csv"
    target.unlink()
    payload = "date,value\n2026-10-28,19.5\n2026-10-29,20.0\n"
    proj.set_control(update={"actions": [{"op": "write", "rel": "ext/VIX.csv", "text": payload}]})
    assert proj.run() == J.EXIT_OK
    assert target.read_text(encoding="utf-8") == payload
    assert proj.txn()["groups"]["ext:VIX"] == "new_complete"


def test_absent_external_file_failed_log_restores_to_absent(proj):
    """附注C v6 R1：创建外部文件但该组日志报告失败，判定层恢复为不存在并隔离部分文件。"""
    target = proj.store / "ext" / "VIX.csv"
    target.unlink()
    payload = "date,value\n2026-10-30,21.0\n"
    proj.set_control(update={"actions": [{"op": "write", "rel": "ext/VIX.csv", "text": payload}],
                             "log": {"VIX": "下载失败（URLError），使用旧数据"}})
    assert proj.run() == J.EXIT_PARTIAL
    run = proj.last_run()
    assert proj.txn()["groups"]["ext:VIX"] == "restored"
    assert not target.exists()
    assert (run / "store_partial" / "ext" / "VIX.csv").read_text(encoding="utf-8") == payload


def test_unparseable_new_update_log_restores_all_groups(proj):
    """附注C v6 R1：进程成功退出但新写日志不可解析时，所有组恢复并记录判定原因。"""
    before = proj.managed()
    actions = [{"op": "write", "rel": f"{kind}/{unit}.csv", "text": "partial\n"}
               for unit in UNITS for kind in ("aggs", "splits", "dividends")]
    actions.extend({"op": "write", "rel": f"ext/{name}.csv", "text": "partial\n"} for name in EXT)
    proj.set_control(update={"actions": actions,
                             "log_bytes": "{not json"})
    assert proj.run() == J.EXIT_PARTIAL
    txn = proj.txn()
    assert set(txn["groups"].values()) == {"restored"}
    assert (proj.store / "update_log.json").read_bytes() == b"{not json"
    decisions = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "judge"]
    detail = json.loads(decisions[-1]["detail"])
    assert decisions and detail["log_new_write"] is True and detail["update_exit"] == 0
    assert set(detail["failed"]) == set(UNITS + [f"ext:{name}" for name in EXT])
    assert set(detail["restored"]) == set(UNITS + [f"ext:{name}" for name in EXT])
    assert proj.managed() == before


def test_file_absent_before_moved_to_store_partial(proj):
    """2.1 第 3 步：更新前不存在的文件改名移入 runs/<run_id>/store_partial/（保持相对路径），不删除。"""
    (proj.store / "splits" / "QQQ.csv").unlink()
    proj.set_control(update={"actions": [{"op": "write", "rel": "splits/QQQ.csv", "text": "new splits\n"}],
                             "log": {"QQQ": "失败：替身"}})
    assert proj.run() == J.EXIT_PARTIAL
    assert not (proj.store / "splits" / "QQQ.csv").exists()
    run = proj.last_run()
    assert (run / "store_partial" / "splits" / "QQQ.csv").read_text() == "new splits\n"
    assert proj.txn()["groups"]["QQQ"] == "restored"


def test_restore_failure_stops_keeps_formal(proj):
    """6.3 成组故障注入（R3-B01）：恢复失败 → quarantined，本次不推理、不提升，正式 latest 与旁注保持原样。"""
    formal = proj.formal()
    make_quarantined(proj)
    assert proj.formal() == formal
    assert not (proj.last_run() / "staging").exists()


# ================================================================ 跨运行事务（R4-B01、R5-S01、Gemini R4-S1）
def test_quarantined_blocks_next_run_even_without_changes(proj):
    """6.3 跨运行①：运行 A 部分写入且恢复失败 → 运行 B 即使更新无变化也不得推理与提升；恢复成功后才放行。"""
    orig = proj.managed()
    formal = proj.formal()
    make_quarantined(proj)
    n_dirs = len(proj.run_dirs())
    proj.set_control(update={"actions": []})
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn()["state"] == "quarantined"
    assert proj.formal() == formal
    assert len(proj.run_dirs()) == n_dirs            # 未建新运行目录、未做新备份
    unlock_readonly(proj)
    assert proj.run() == J.EXIT_OK
    assert (proj.last_run() / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]


def test_gate_interrupted_open_stays_open(proj, monkeypatch):
    """6.3 跨运行③（R5-S01）：门槛恢复过程再次中断 → 从 open 进入保持 open，没有误写 closed、
    没有新建基线、原备份仍可用，下一次再恢复。"""
    orig = proj.managed()
    a = make_open_txn(proj, monkeypatch)
    txn_bytes = proj.txn_path.read_bytes()
    n_dirs = len(proj.run_dirs())
    with monkeypatch.context() as m:
        m.setattr(J.common, "_restore_file", boom)
        with pytest.raises(KeyboardInterrupt):
            proj.run()
    assert proj.txn_path.read_bytes() == txn_bytes
    assert len(proj.run_dirs()) == n_dirs
    assert (proj.jobdir / "runs" / a["run_id"] / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]
    assert proj.run() == J.EXIT_OK
    assert (proj.last_run() / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]


def test_gate_interrupted_quarantined_stays_quarantined(proj, monkeypatch):
    """6.3 跨运行③（R5-S01）：从 quarantined 进入、门槛恢复中断 → 保持 quarantined。"""
    make_quarantined(proj)
    unlock_readonly(proj)
    with monkeypatch.context() as m:
        m.setattr(J.common, "_restore_file", boom)
        with pytest.raises(KeyboardInterrupt):
            proj.run()
    assert proj.txn()["state"] == "quarantined"
    assert proj.run() == J.EXIT_OK
    assert proj.txn()["state"] == "closed"


def test_gate_backup_dir_missing_quarantines(proj, monkeypatch):
    """6.3 跨运行④：备份目录缺失 → 停止、quarantined。"""
    a = make_open_txn(proj, monkeypatch)
    shutil.rmtree(proj.jobdir / "runs" / a["run_id"] / "store_before")
    formal = proj.formal()
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn()["state"] == "quarantined"
    assert proj.formal() == formal
    assert proj.run() == J.EXIT_TXN_GATE          # 成功前不放行


def test_gate_manifest_incomplete_quarantines(proj, monkeypatch):
    """6.3 跨运行④：清单不完整 → 停止、quarantined。"""
    make_open_txn(proj, monkeypatch)
    t = proj.txn(); t["files"] = [e for e in t["files"] if e["rel"] != "dividends/XLB.csv"]
    proj.txn_path.write_text(json.dumps(t), encoding="utf-8")
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn()["state"] == "quarantined"


def test_gate_backup_hash_mismatch_quarantines(proj, monkeypatch):
    """2.1 第 3 步门槛：备份字节与清单哈希不符 → 恢复失败，quarantined。"""
    a = make_open_txn(proj, monkeypatch)
    (proj.jobdir / "runs" / a["run_id"] / "store_before" / "aggs" / "SPY.csv").write_text("tampered", encoding="utf-8")
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn()["state"] == "quarantined"


@pytest.mark.parametrize("bad", [b"{not json", b"[]", None], ids=["unparseable", "not_object", "missing_fields"])
def test_gate_txn_unconfirmable_stops(proj, monkeypatch, bad):
    """6.3 跨运行④：txn.json 不可解析或字段缺失 → 视为状态无法确认，停止；此后每次都停止。
    W1-I02 起：结构不合格（含字段缺失）一律原样保留，不再改写为 quarantined。"""
    make_open_txn(proj, monkeypatch)
    if bad is None:
        t = proj.txn(); del t["files"]; proj.txn_path.write_text(json.dumps(t), encoding="utf-8")
    else:
        proj.txn_path.write_bytes(bad)
    formal = proj.formal()
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.formal() == formal
    if bad is None:
        assert "files" not in proj.txn() and proj.txn()["state"] == "open"      # 原样保留
    else:
        assert proj.txn_path.read_bytes() == bad      # 不可解析的记录原样保留，不覆盖证据


def test_gate_moves_new_file_into_owning_run_partial(proj, monkeypatch):
    """Gemini R4-S1：门槛恢复与本轮恢复同一规则：备份记为"无"、当前存在的文件移入其所属运行目录的 store_partial/。"""
    (proj.store / "splits" / "QQQ.csv").unlink()
    a = make_open_txn(proj, monkeypatch, update={"actions": [{"op": "write", "rel": "splits/QQQ.csv", "text": "half\n"}]})
    assert proj.run() == J.EXIT_OK
    assert (proj.jobdir / "runs" / a["run_id"] / "store_partial" / "splits" / "QQQ.csv").read_text() == "half\n"
    assert not (proj.last_run() / "store_partial" / "splits" / "QQQ.csv").exists()


def test_archive_moves_old_runs_and_keeps_nonclosed(proj, monkeypatch):
    """2.1 第 10 步、6.3⑥：运行目录保留最近 10 个，旧的整目录移入 _old/（同名加后缀、不覆盖）；
    未关闭事务登记的运行目录不移动；在 Windows 上移动成功。"""
    make_quarantined(proj)
    a = proj.txn()["run_id"]
    runs = proj.jobdir / "runs"
    fakes = [f"29991231T0000{i:02d}_000000" for i in range(12)]
    for n in fakes:
        (runs / n).mkdir(); (runs / n / "f.txt").write_text(n)
    old = proj.jobdir / "_old"; old.mkdir(exist_ok=True)
    (old / fakes[0]).mkdir(); (old / fakes[0] / "f.txt").write_text("preexisting")
    assert proj.run() == J.EXIT_TXN_GATE           # 门槛失败的运行同样归档
    names = {p.name for p in proj.run_dirs()}
    assert a in names                              # 未关闭事务的运行目录不移动
    assert fakes[0] not in names and fakes[1] not in names
    assert set(fakes[2:]) <= names
    assert (old / fakes[0] / "f.txt").read_text() == "preexisting"
    moved0 = [p for p in old.iterdir() if p.name.startswith(fakes[0]) and p.name != fakes[0]]
    assert len(moved0) == 1 and (moved0[0] / "f.txt").read_text() == fakes[0]
    assert (old / fakes[1] / "f.txt").read_text() == fakes[1]


# ================================================================ 推理核对（R2-B01、R3-I01、6.1、6.3）
@pytest.mark.parametrize("ctl", [
    {"mutate": [{"rel": "model_params.json"}]},
    {"mutate": [{"rel": "corporate_actions.csv"}]},
    {"mutate": [{"rel": "extra.py", "op": "create"}]},
], ids=["params", "corporate_actions_csv", "new_file"])
def test_copy_modified_during_compute_stops(proj, ctl):
    """6.1（R2-B01、R3-I01）：推理运行期间修改副本 → 第 6 步前后哈希不同 → 停止，不追加、不提升、不写旁注。"""
    formal = proj.formal()
    proj.set_control(compute=ctl)
    assert proj.run() == J.EXIT_VERIFY
    assert proj.formal() == formal


def test_pycache_in_copy_is_not_code_change(proj):
    """6.3（R3-I01）：受控清单前后一致，不因 __pycache__ / *.pyc 判为代码变化。"""
    proj.set_control(compute={"mutate": [{"rel": "__pycache__/compute.cpython-312.pyc", "op": "create"},
                                          {"rel": "clean/__pycache__/x.pyc", "op": "create"}]})
    assert proj.run() == J.EXIT_OK


def test_compute_failure_stops(proj):
    """6.3：推理失败（退出码非 0）→ 停止，不追加、不提升。"""
    formal = proj.formal()
    proj.set_control(compute={"exit": 3})
    assert proj.run() == J.EXIT_INFER
    assert proj.formal() == formal


@pytest.mark.parametrize("ctl", [{"csv_mismatch": True}, {"csv_extra": True}, {"schema": "wx-latest/2"},
                                 {"drop_unit": True}, {"dup_unit": True}],
                         ids=["csv_mismatch", "csv_extra", "schema", "drop_unit", "dup_unit"])
def test_staging_inconsistent_stops(proj, ctl):
    """6.3 / 2.1 第 6 步：暂存 CSV 与 latest 不对应、schema 不符、单元不是恰好 13 个 → 停止，不追加、不提升。"""
    formal = proj.formal()
    proj.set_control(compute=ctl)
    assert proj.run() == J.EXIT_VERIFY
    assert proj.formal() == formal


# ================================================================ 正式日志只追加（CLAUDE.md 第 12 条、R2-I01）
def test_same_day_rerun_log_bytes_unchanged(proj):
    """6.3：同日重复运行 → 无新行，正式日志字节不变（没有新行则不打开写入）。"""
    assert proj.run() == J.EXIT_OK
    p = proj.site / "forecast_log.csv"
    b1, m1 = p.read_bytes(), p.stat().st_mtime_ns
    assert proj.run() == J.EXIT_OK
    assert p.read_bytes() == b1 and p.stat().st_mtime_ns == m1
    assert json.loads(proj.formal()["latest.meta.json"])["log_appended_rows"] == 0


def test_new_rows_prefix_unchanged(proj):
    """6.3：有新行 → 前缀不变，只多出新行。"""
    p = proj.site / "forecast_log.csv"
    b0 = p.read_bytes()
    assert proj.run() == J.EXIT_OK
    b1 = p.read_bytes()
    assert b1.startswith(b0)
    added = b1[len(b0):].decode("utf-8").splitlines()
    assert len(added) == 13 and all(",2026-10-30," in x for x in added)
    proj.set_control(update={"date": "2026-10-31"})
    assert proj.run() == J.EXIT_OK
    b2 = p.read_bytes()
    assert b2.startswith(b1)
    assert len(b2[len(b1):].decode("utf-8").splitlines()) == 13


def test_truncated_last_line_stops(proj):
    """6.3：正式日志末行残缺（不以换行结束）→ 停止并报警，不自动修复，latest 与旁注都不更新。"""
    write_formal_log(proj.site / "forecast_log.csv", newline_end=False)
    formal = proj.formal()
    assert proj.run() == J.EXIT_LOG
    assert proj.formal() == formal


def test_header_mismatch_stops(proj):
    """2.1 第 7 步：表头与暂存不一致 → 停止。"""
    p = proj.site / "forecast_log.csv"
    p.write_bytes(p.read_bytes().replace(b"logged_at,", b"logged,", 1))
    formal = proj.formal()
    assert proj.run() == J.EXIT_LOG
    assert proj.formal() == formal


def test_first_enable_legacy_site_log_stops_then_adopt(proj):
    """6.3 / R2-I01：首次启用时旧位置（项目 site/data/）存在日志 → 停止；--adopt-log 后逐字节一致并登记来源。"""
    (proj.site / "forecast_log.csv").unlink()
    legacy = proj.root / "site" / "data" / "forecast_log.csv"
    write_formal_log(legacy, rows_date="2026-10-27")
    lb = legacy.read_bytes()
    assert proj.run() == J.EXIT_LOG
    assert not (proj.site / "forecast_log.csv").exists()
    assert proj.formal()["latest.json"] == OLD_LATEST
    assert proj.run(init_log=True) == J.EXIT_LOG             # 有既存日志时不得新建
    assert not (proj.site / "forecast_log.csv").exists()
    assert proj.run(adopt_log=legacy) == J.EXIT_OK
    nb = (proj.site / "forecast_log.csv").read_bytes()
    assert nb.startswith(lb) and len(nb.decode("utf-8").splitlines()) == 1 + 13 + 13
    assert legacy.read_bytes() == lb
    adopt = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "adopt_log"]
    assert adopt and str(legacy) in adopt[0]["detail"] and sha(lb) in adopt[0]["detail"]


def test_first_enable_legacy_wx_site_env_stops(proj):
    """R2-I01：环境变量 WX_SITE 当前所指位置下的 data/forecast_log.csv 也算旧位置。"""
    (proj.site / "forecast_log.csv").unlink()
    old_site = proj.tmp / "old_site"
    write_formal_log(old_site / "data" / "forecast_log.csv")
    proj.env["WX_SITE"] = str(old_site)
    assert proj.run() == J.EXIT_LOG
    assert proj.run(init_log=True) == J.EXIT_LOG
    assert not (proj.site / "forecast_log.csv").exists()


def test_first_enable_no_legacy_requires_init(proj):
    """R2-I01：正式日志不存在且无旧日志 → 不自动新建，需 --init-log；之后以暂存表头新建。"""
    (proj.site / "forecast_log.csv").unlink()
    assert proj.run() == J.EXIT_LOG
    assert not (proj.site / "forecast_log.csv").exists()
    assert proj.run(init_log=True) == J.EXIT_OK
    b = (proj.site / "forecast_log.csv").read_bytes()
    staging = (proj.last_run() / "staging" / "data" / "forecast_log.csv").read_bytes()
    assert b == staging


def test_interrupt_between_promote_and_meta(proj, monkeypatch):
    """6.3 / R2-I01：第 8、9 步之间中断 → 新 latest + 旧旁注，旁注 latest_sha256 与新 latest 不配套（生成器得 meta_stale）。"""
    assert proj.run() == J.EXIT_OK
    meta1 = proj.formal()["latest.meta.json"]
    proj.set_control(update={"date": "2026-10-31"})
    with monkeypatch.context() as m:
        m.setattr(J, "_write_meta", boom)
        with pytest.raises(KeyboardInterrupt):
            proj.run()
    f = proj.formal()
    assert f["latest.meta.json"] == meta1
    assert json.loads(f["latest.json"])["as_of"] == "2026-10-31"
    assert json.loads(meta1)["latest_sha256"] != sha(f["latest.json"])


def test_cli_usage_adopt_and_init_exclusive(proj):
    """CLI：--adopt-log 与 --init-log 互斥。"""
    p = proj.cli("--init-log", "--adopt-log", str(proj.tmp / "x.csv"))
    p.communicate(timeout=60)
    assert p.returncode == J.EXIT_USAGE


# ================================================================ 阶段 1 修复（docs/tasks/T04_阶段1修复.md）
def _rows(proj, step):
    return [r for r in proj.rows_for(proj.last_run().name) if r["step"] == step]


def _probe_before_job_close(monkeypatch, pidfiles, processes=()):
    """在 _archive（Stop 之后、运行结束关闭作业句柄之前）当场检查这些进程是否已终止。
    这样区分"超时逻辑终止了作业"与"运行结束时 KILL_ON_JOB_CLOSE 顺带结束"。"""
    seen = {}
    orig = J._archive

    def probe(ctx):
        seen["gone"] = [p.poll() is not None for p in processes]
        seen["gone"].extend(pid_gone(int(f.read_text()), 0.5) for f in pidfiles)
        return orig(ctx)
    monkeypatch.setattr(J, "_archive", probe)
    return seen


def test_q3_update_total_timeout_kills_whole_job(proj, monkeypatch):
    """Q3：更新子进程超过总时限 → 终止整个作业对象（含孙进程），事务保持 open，runs.csv 记 alarm
    与 timeout:update，非零退出；下一轮按门槛恢复。"""
    orig = proj.managed()
    gp = proj.tmp / "upd_grandchild.pid"
    proj.set_control(update={"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                         {"op": "sleep", "s": 40}]})
    # 孙进程由夹具创建；真实 launcher 仍持锁并在 GO 后才执行更新。
    launcher = proj.tmp / "tree_launcher.py"
    sleeper = proj.tmp / "grandchild.py"
    sleeper.write_text(
        "import os, time\n"
        f"with open({str(gp)!r}, 'w') as pidfile:\n"
        "    pidfile.write(str(os.getpid()))\n"
        "time.sleep(120)\n",
        encoding="utf-8",
    )
    gp_output = proj.tmp / "grandchild.log"
    launcher.write_text(
        f"import subprocess, sys\nsys.path.insert(0, {str(TOOLS)!r})\n"
        "from wx_job_launch_update import main\n"
        f"with open({str(gp_output)!r}, 'wb') as log:\n"
        f"    subprocess.Popen([sys.executable, {str(sleeper)!r}], stdin=subprocess.DEVNULL,\n"
        "                     stdout=log, stderr=subprocess.STDOUT)\n"
        "sys.exit(main())\n",
        encoding="utf-8",
    )
    formal = proj.formal()
    ready_at = None

    def await_grandchild():
        nonlocal ready_at
        if not wait_for(gp, 10):
            output = gp_output.read_bytes() if gp_output.exists() else b""
            pytest.fail(f"未收到孙进程的 PID，孙进程输出为 {output!r}")
        if pid_gone(int(gp.read_text()), 0):
            pytest.fail("夹具就绪时孙进程应仍存活")
        ready_at = time.monotonic()

    with monkeypatch.context() as m:
        # 仅 Q3 的被测时钟在夹具就绪前暂停。生产计时调用点和外层墙钟上界照旧。
        clock = Mock(wraps=time)
        clock.monotonic.side_effect = lambda: 0.0 if ready_at is None else time.monotonic() - ready_at
        m.setattr(J, "time", clock)
        processes = _capture_job_child(m, launcher, await_grandchild)
        seen = _probe_before_job_close(m, [gp], processes)
        t0 = time.monotonic()
        rc = proj.run(update_launcher=launcher, update_timeout_s=3.0)
        elapsed = time.monotonic() - t0
    _assert_job_child_terminated(processes)
    assert seen["gone"] == [True, True]          # 报警时子进程与孙进程已被终止
    assert rc == J.EXIT_UPDATE and rc != 0
    assert elapsed < 25
    assert pid_gone(int(gp.read_text()), 0)
    assert proj.txn()["state"] == "open"
    row = _rows(proj, "update")[-1]
    assert row["result"] == "alarm" and row["detail"].startswith("timeout:update")
    assert proj.formal() == formal
    proj.set_control()
    assert proj.run() == J.EXIT_OK
    assert _rows(proj, "gate")[0]["result"] == "recovered"
    assert (proj.last_run() / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]


def test_q3_infer_total_timeout_kills_whole_job(proj, monkeypatch):
    """Q3：推理子进程超过总时限 → 终止整个作业对象（含孙进程），runs.csv 记 alarm 与 timeout:infer，
    非零退出，不追加、不提升。"""
    gp = proj.tmp / "inf_grandchild.pid"
    proj.set_control(compute={"spawn_sleeper": str(gp), "sleep": 40})
    formal = proj.formal()
    child = Path(str(gp) + ".child")
    seen = _probe_before_job_close(monkeypatch, [child, gp])
    t0 = time.monotonic()
    rc = proj.run(infer_timeout_s=3.0)
    monkeypatch.undo()
    assert seen["gone"] == [True, True]
    assert rc == J.EXIT_INFER
    assert time.monotonic() - t0 < 25
    assert pid_gone(int(child.read_text()), 5) and pid_gone(int(gp.read_text()), 5)
    row = _rows(proj, "infer")[-1]
    assert row["result"] == "alarm" and row["detail"].startswith("timeout:infer")
    assert proj.formal() == formal


def test_q3_default_timeouts(proj):
    """Q3：默认总时限为更新 1800 秒、推理 600 秒。"""
    o = proj.opts()
    assert o.update_timeout_s == 1800 and o.infer_timeout_s == 600


def test_q5_code_manifest_bytes_match_documented_format(proj):
    """Q5：按实现说明的格式在测试中独立构造受控清单，与 wx_job 写出的清单逐字节一致，其哈希即旁注 code_sha256。"""
    assert proj.run() == J.EXIT_OK
    lines = []
    for f in proj.wx.rglob("*"):
        if not f.is_file():
            continue
        rel = f.relative_to(proj.wx).as_posix()
        if rel == "model_params.json" or "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        lines.append((rel, rel + "\t" + sha(f.read_bytes()) + "\n"))
    mine = "".join(x for _, x in sorted(lines)).encode("utf-8")
    written = (proj.last_run() / "code_manifest.txt").read_bytes()
    assert written == mine
    assert b"clean/__init__.py\t" in written and b"corporate_actions.csv\t" in written
    assert b"model_params.json" not in written
    assert json.loads(proj.formal()["latest.meta.json"])["code_sha256"] == sha(written)


def test_q10_gate_row_lists_recovered_groups(proj, monkeypatch):
    """Q10：发生门槛恢复的那一轮，runs.csv 的 gate 行带 recovered=<组列表>，并注明 update_log.json 可能来自失败轮次。"""
    make_open_txn(proj, monkeypatch, update={"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "p\n"},
                                                         {"op": "write", "rel": "ext/VIX.csv", "text": "p\n"}]})
    assert proj.run() == J.EXIT_OK
    d = _rows(proj, "gate")[0]["detail"]
    field = d.split("；")[0]
    assert field.startswith("recovered=")
    assert set(field[len("recovered="):].split(",")) == {"SPY", "ext:VIX"}
    assert "update_log.json" in d


def test_q17_no_secret_env_values_in_any_output(proj, capfd):
    """Q17：替身环境放带标记的 POLYGON_API_KEY 假值，更新替身把它打印出来；跑完正常一轮与一轮报警后，
    wx_job 写出的全部文件（data/ 下）与标准错误中都不得出现该值（变量名可以出现）。"""
    mark1, mark2 = "MARKERxQ17xPOLYGONx9f3e", "MARKERxQ17xMASSIVEx51ab"
    proj.env["POLYGON_API_KEY"] = mark1
    proj.env["MASSIVE_ADVANCED_API_KEY"] = mark2
    proj.set_control(update={"actions": [{"op": "print_env", "names": ["POLYGON_API_KEY", "MASSIVE_ADVANCED_API_KEY"]},
                                         {"op": "append_day"}]})
    assert proj.run() == J.EXIT_OK
    write_formal_log(proj.site / "forecast_log.csv", newline_end=False)      # 再跑一轮报警（末行残缺）
    assert proj.run() == J.EXIT_LOG
    err = capfd.readouterr().err
    assert mark1 not in err and mark2 not in err
    out = (proj.last_run() / "update_output.txt").read_bytes()
    assert b"<env:POLYGON_API_KEY>" in out                                # 替身确实打印过，且已替换
    for f in (proj.root / "data").rglob("*"):
        if f.is_file():
            b = f.read_bytes()
            assert mark1.encode() not in b and mark2.encode() not in b, f


# ================================================================ W1 修复（docs/tasks/T04_阶段1修复2_W1.md）
W1_MARK = "SYNTHxW1xSECRETx8319"


def empty_store(proj):
    """删除全部 43 个受管文件与 update_log.json（全空基线；保留空目录）。"""
    for r in proj.managed():
        (proj.store / r).unlink()
    (proj.store / "update_log.json").unlink()
    assert all(v is None for v in proj.managed().values())


def seed_actions():
    text = {"aggs": AGGS0, "splits": SPLITS0, "dividends": DIVS0, "ext": EXT0}
    return [{"op": "write", "rel": r, "text": text[r.split("/")[0]]} for r in
            [f"{k}/{u}.csv" for u in UNITS for k in ("aggs", "splits", "dividends")] + [f"ext/{n}.csv" for n in EXT]]


def files_under(d: Path):
    return sorted(str(x.relative_to(d)) for x in d.rglob("*") if x.is_file())


def test_w1_b01_empty_baseline_creates_backup_dir(proj):
    """W1-B01：全部受管文件与更新日志都不存在时，store_before/ 仍须先建立（空目录即合法的全空基线），
    存在性清单完整记"无"后才写 open。"""
    empty_store(proj)
    snap = proj.tmp / "txn_seen.json"
    proj.set_control(update={"actions": [{"op": "snap_txn", "to": str(snap)}, {"op": "exit", "code": 1}]})
    proj.run()
    run = proj.last_run()
    assert (run / "store_before").is_dir()
    assert files_under(run / "store_before") == []
    seen = json.loads(snap.read_text(encoding="utf-8"))
    assert seen["state"] == "open" and len(seen["files"]) == 43
    assert all(e["exists"] is False for e in seen["files"]) and seen["update_log"]["exists"] is False


def test_w1_b01_empty_baseline_partial_write_interrupt_recovers_to_empty_then_new_baseline(proj):
    """W1-B01：全空 → 首次部分写入 → 真实杀死包装进程 → 下一轮恢复为空（部分文件移入原运行目录 store_partial/）、
    事务 closed → 再建新基线（仍为空）并正常完成。"""
    empty_store(proj)
    marker = proj.tmp / "upd_pid"
    proj.set_control(update={"actions": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                         {"op": "marker", "path": str(marker)}, {"op": "sleep", "s": 120}]})
    w = proj.cli()
    assert wait_for(marker), "更新替身未启动"
    child = int(marker.read_text())
    w.kill(); w.wait(timeout=30)                                   # 真实结束包装进程
    cgroup_cleanup_after_wrapper_killed(child)                     # POSIX：测试代替 systemd cgroup 清理
    assert pid_gone(child), "包装进程结束后更新子进程仍存活"
    a = proj.txn()
    assert a["state"] == "open" and all(e["exists"] is False for e in a["files"])
    assert (proj.store / "aggs" / "SPY.csv").read_text() == "partial\n"
    proj.set_control(update={"actions": seed_actions()})
    assert proj.run() == J.EXIT_OK
    b = proj.last_run()
    gate = [r for r in proj.rows_for(b.name) if r["step"] == "gate"]
    assert gate[0]["result"] == "recovered" and gate[0]["detail"].startswith("recovered=SPY；")
    assert (proj.jobdir / "runs" / a["run_id"] / "store_partial" / "aggs" / "SPY.csv").read_text() == "partial\n"
    assert (b / "store_before").is_dir() and files_under(b / "store_before") == []   # 新基线建立在恢复后的全空上
    t = proj.txn()
    assert t["state"] == "closed" and t["run_id"] == b.name and set(t["groups"].values()) == {"new_complete"}


def test_w1_i01_quarantine_reason_redacted(proj, monkeypatch, capfd):
    """W1-I01-1：恢复函数抛出含合成密钥值的 OSError → txn.json 的 quarantine_reason、runs.csv 与报警都不含该值。"""
    proj.env["POLYGON_API_KEY"] = W1_MARK
    make_open_txn(proj, monkeypatch)

    def bad(*a, **k):
        raise OSError(f"恢复失败 {W1_MARK}")
    monkeypatch.setattr(J.common, "_restore_file", bad)
    assert proj.run() == J.EXIT_TXN_GATE
    raw = proj.txn_path.read_text(encoding="utf-8")
    assert W1_MARK not in raw
    assert proj.txn()["state"] == "quarantined" and "<env:POLYGON_API_KEY>" in proj.txn()["quarantine_reason"]
    assert W1_MARK not in (proj.jobdir / "runs.csv").read_text(encoding="utf-8")
    assert W1_MARK not in capfd.readouterr().err


def test_w1_i01_uncaught_oserror_in_append_log_recorded_and_redacted(proj, monkeypatch, capfd):
    """W1-I01-2：正式日志阶段抛普通 OSError → 记 alarm（脱敏后的类型与消息）与 done、事务语义不变、固定退出码
    EXIT_INTERNAL；完整 traceback 只写 runs/<id>/internal_error.txt（脱敏后），标准错误只有一行脱敏摘要。"""
    proj.env["POLYGON_API_KEY"] = W1_MARK
    formal = proj.formal()

    def bad(*a, **k):
        raise OSError(f"磁盘错误 {W1_MARK}")
    monkeypatch.setattr(J, "_append_log", bad)
    rc = proj.run()
    assert rc == J.EXIT_INTERNAL
    assert J.EXIT_INTERNAL not in (0, 2, 10, 11, 12, 13, 14, 15, 16, 17, 18)
    run = proj.last_run()
    rows = proj.rows_for(run.name)
    alarm = [r for r in rows if r["result"] == "alarm"]
    assert len(alarm) == 1 and "OSError" in alarm[0]["detail"] and "<env:POLYGON_API_KEY>" in alarm[0]["detail"]
    assert rows[-1]["step"] == "done"
    assert all(W1_MARK not in r["detail"] for r in rows)
    err = capfd.readouterr().err
    assert W1_MARK not in err and len(err.strip().splitlines()) == 1
    tb = (run / "internal_error.txt").read_text(encoding="utf-8")
    assert "Traceback" in tb and "OSError" in tb and W1_MARK not in tb
    assert proj.txn()["state"] == "closed"                     # 第 7 步之前事务已关闭，异常不改事务
    assert proj.formal() == formal


def test_w1_i01_host_session_var_isolated_path_tests(tmp_path, monkeypatch, isolate_secret_env):
    """W1-I01-3：宿主有 CODEX_SESSION_ID=<路径片段> 时，隔离后原两项路径测试（更新子进程固定 STORE、采纳旧日志的
    来源登记）照常通过。"""
    monkeypatch.setenv("CODEX_SESSION_ID", tmp_path.name)
    isolate_secret_env(monkeypatch)
    assert "CODEX_SESSION_ID" not in os.environ
    p = Proj(tmp_path)
    assert p.run() == J.EXIT_OK
    paths = [r for r in p.rows_for(p.last_run().name) if r["step"] == "paths"]
    assert Path(json.loads(paths[0]["detail"])["store"]).resolve() == p.store.resolve()
    (p.site / "forecast_log.csv").unlink()
    legacy = p.root / "site" / "data" / "forecast_log.csv"
    write_formal_log(legacy, rows_date="2026-10-27")
    assert p.run(adopt_log=legacy) == J.EXIT_OK
    adopt = [r for r in p.rows_for(p.last_run().name) if r["step"] == "adopt_log"]
    assert str(legacy) in adopt[0]["detail"]


def test_w1_i01_secret_inside_path_is_still_redacted(proj, capfd):
    """W1-I01-3：密钥不落盘优先——合成密钥值恰为记录中某路径的片段时，该片段仍被替换；进程照常完成
    （内部使用真实路径对象，不使用记录文本）。修复 3 起，密钥值落在 STORE、备份目录、运行目录或项目根路径中
    会按 R4 拒绝运行（见 test_w1b_*），因此这里用不属于这四类的路径：被采纳的旧日志所在目录。"""
    frag = "legacyQ17frag"
    (proj.site / "forecast_log.csv").unlink()
    legacy = proj.tmp / frag / "data" / "forecast_log.csv"
    write_formal_log(legacy, rows_date="2026-10-27")
    assert frag not in str(proj.store) and frag not in str(proj.root)
    proj.env["SYNTH_PATH_TOKEN"] = frag
    assert proj.run(adopt_log=legacy) == J.EXIT_OK
    text = (proj.jobdir / "runs.csv").read_text(encoding="utf-8")
    assert frag not in text and "<env:SYNTH_PATH_TOKEN>" in text
    assert frag not in capfd.readouterr().err


CLOSED_BAD = {
    "only_state": lambda t: {"state": "closed"},
    "no_files": lambda t: {k: v for k, v in t.items() if k != "files"},
    "no_run_id": lambda t: {k: v for k, v in t.items() if k != "run_id"},
    "no_opened_at": lambda t: {k: v for k, v in t.items() if k != "opened_at"},
    "units_12": lambda t: dict(t, units=t["units"][:12]),
    "state_enum": lambda t: dict(t, state="done"),
}


@pytest.mark.parametrize("case", list(CLOSED_BAD), ids=list(CLOSED_BAD))
def test_w1_i02_closed_missing_fields_stops(proj, case):
    """W1-I02：任何状态先做结构校验；closed 记录缺必需字段（或状态不在枚举内）→ 停止、原样保留，每次都停止。"""
    assert proj.run() == J.EXIT_OK
    bad = json.dumps(CLOSED_BAD[case](proj.txn())).encode("utf-8")
    proj.txn_path.write_bytes(bad)
    formal = proj.formal()
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn_path.read_bytes() == bad
    assert proj.formal() == formal


def test_w1_i02_closed_bad_schema_stops(proj):
    """W1-I02：closed 记录 schema 不符 → 停止、原样保留。"""
    assert proj.run() == J.EXIT_OK
    t = proj.txn(); t["schema"] = "wx-job-txn/9"
    bad = json.dumps(t).encode("utf-8")
    proj.txn_path.write_bytes(bad)
    assert proj.run() == J.EXIT_TXN_GATE
    assert proj.txn_path.read_bytes() == bad


def test_w1_i02_valid_closed_passes_even_if_backup_archived(proj):
    """W1-I02 正对照：合法 closed 记录不要求其备份仍在原位（运行目录已被归档移走也放行）。"""
    assert proj.run() == J.EXIT_OK
    rid = proj.txn()["run_id"]
    shutil.move(str(proj.jobdir / "runs" / rid), str(proj.tmp / "archived_elsewhere"))
    assert proj.run() == J.EXIT_OK
    gate = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "gate"]
    assert gate[0]["result"] == "closed"


def _launcher(proj, name, body):
    f = proj.tmp / name
    pidf = proj.tmp / (name + ".pid")
    f.write_text(f"import os,sys,time\nopen(r'{pidf}','w').write(str(os.getpid()))\n{body}\n", encoding="utf-8")
    return f, pidf


def _update_row(proj):
    return [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "update"][-1]


def test_w1_i03_total_timeout_before_locked_is_alarm_timeout_update(proj, monkeypatch):
    """W1-I03：总时限（0.3 秒）先于握手时限（5 秒）到达、尚未 LOCKED → alarm、detail 以 timeout:update 开头、
    EXIT_UPDATE；终止作业，事务保持 open。"""
    f = proj.tmp / "silent.py"
    f.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    processes = _capture_job_child(monkeypatch, f)
    t0 = time.monotonic()
    rc = proj.run(update_launcher=f, locked_timeout_s=5.0, update_timeout_s=0.3)
    elapsed = time.monotonic() - t0
    _assert_job_child_terminated(processes)
    assert rc == J.EXIT_UPDATE and elapsed < 5
    row = _update_row(proj)
    assert row["result"] == "alarm" and row["detail"].startswith("timeout:update")
    assert proj.txn()["state"] == "open"


def test_w1_i03_locked_timeout_before_total_is_stop(proj, monkeypatch):
    """W1-I03：握手时限（1 秒）先于总时限（30 秒）到达 → stop、"未在 1 秒内报告 LOCKED"；终止作业，事务保持 open。"""
    f = proj.tmp / "silent.py"
    f.write_text("import time\ntime.sleep(10)\n", encoding="utf-8")
    processes = _capture_job_child(monkeypatch, f)
    rc = proj.run(update_launcher=f, locked_timeout_s=1.0, update_timeout_s=30.0)
    _assert_job_child_terminated(processes)
    assert rc == J.EXIT_UPDATE
    row = _update_row(proj)
    assert row["result"] == "stop" and "未在 1 秒内报告 LOCKED" in row["detail"]
    assert "timeout:update" not in row["detail"]
    assert proj.txn()["state"] == "open"


def test_w1_i03_eof_before_locked_is_stop_exited(proj):
    """W1-I03：更新子进程在报告 LOCKED 前退出（EOF）→ stop、"更新子进程在报告 LOCKED 前退出"；事务保持 open。"""
    f, _ = _launcher(proj, "quits.py", "sys.exit(7)")
    t0 = time.monotonic()
    assert proj.run(update_launcher=f, locked_timeout_s=60.0) == J.EXIT_UPDATE
    assert time.monotonic() - t0 < 30
    row = _update_row(proj)
    assert row["result"] == "stop" and "更新子进程在报告 LOCKED 前退出" in row["detail"]
    assert proj.txn()["state"] == "open"


# ================================================================ 修复 3（docs/tasks/T04_阶段1修复3_Q17补充.md）
REAL_ENV_NAMES = ["FRED_API_KEY", "TIINGO_API_KEY", "MYSQL_VERIFY_URL", "MASSIVE_API_KEY",
                  "MASSIVE_ADVANCED_API_KEY", "MASSIVE_ADVANCED_BASE_URL"]      # 发起人 2026-10-31 核对（只有名字）


def test_w1b_prefix_rules_cover_real_env_names(tmp_path):
    """R1：真实 .env 的 6 个变量名逐个被识别为密钥类（值为不含 URL 用户信息的普通字符串，只靠名字规则）。"""
    env = {n: f"plainvalue{i:02d}" for i, n in enumerate(REAL_ENV_NAMES)}
    env["ORDINARY_SETTING"] = "plainvalue99"
    ctx = J.Ctx(J.Options(root=tmp_path, environ=env))
    names = {k for k, _ in ctx.secrets}
    for n in REAL_ENV_NAMES:
        assert n in names, n
    assert "ORDINARY_SETTING" not in names
    for n in ("MYSQL_HOST", "FRED_SERIES", "TIINGO_X"):                  # 前缀规则
        assert J.is_secret_env(n, "plainvalue")


def test_w1b_url_userinfo_is_redacted(proj, capfd):
    """R2：值规则与名字无关——值中含 URL "用户:密码@" 的变量整值视为密钥。合成 MYSQL_VERIFY_URL 与一个名字
    不命中任何名字规则的变量，更新替身把它们打印出来；跑完一轮后全部输出文件与 stderr 不含密码。"""
    pw1, pw2 = "SYNTHETIC_PW_4471", "SYNTHETIC_PW_9902"
    proj.env["MYSQL_VERIFY_URL"] = f"mysql://u:{pw1}@localhost/db"
    proj.env["DB_CONNECTION"] = f"postgres://reader:{pw2}@localhost:5432/x"
    assert not J.SECRET_NAME.search("DB_CONNECTION")                    # 只能靠值规则识别
    assert J.is_secret_env("DB_CONNECTION", proj.env["DB_CONNECTION"])
    assert not J.is_secret_env("DB_CONNECTION", "postgres://db.invalid:5432/x")   # 无用户信息不算
    proj.set_control(update={"actions": [{"op": "print_env", "names": ["MYSQL_VERIFY_URL", "DB_CONNECTION"]},
                                         {"op": "append_day"}]})
    assert proj.run() == J.EXIT_OK
    write_formal_log(proj.site / "forecast_log.csv", newline_end=False)     # 再跑一轮报警
    assert proj.run() == J.EXIT_LOG
    err = capfd.readouterr().err
    assert pw1 not in err and pw2 not in err
    out = [r for r in proj.run_dirs() if (r / "update_output.txt").exists()][-1] / "update_output.txt"
    assert b"<env:DB_CONNECTION>" in out.read_bytes()
    for f in (proj.root / "data").rglob("*"):
        if f.is_file():
            b = f.read_bytes()
            assert pw1.encode() not in b and pw2.encode() not in b, f


def _r4_assert_refused(proj, before_managed, before_formal, name):
    rows = proj.runs_rows()
    stop = [r for r in rows if r["detail"].startswith("path_contains_secret:")]
    assert stop and stop[-1]["result"] == "stop" and stop[-1]["detail"] == f"path_contains_secret:{name}"
    assert proj.managed() == before_managed and proj.formal() == before_formal


def test_w1b_secret_in_store_path_refuses_to_run(proj, capfd):
    """R4：合成密钥值等于 STORE 路径片段 → 不开启事务、不启动子进程，runs.csv 记 stop 与
    path_contains_secret:<变量名>（只记名字），EXIT_PATH_SECRET；STORE 与正式目录不变，txn.json 不存在。"""
    frag = proj.tmp.name
    assert len(frag) >= 4 and frag in str(proj.store)
    proj.env["WXJOB_PATH_API_KEY"] = frag
    managed, formal = proj.managed(), proj.formal()
    rc = proj.run()
    assert rc == J.EXIT_PATH_SECRET and rc not in (0, 2, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19)
    _r4_assert_refused(proj, managed, formal, "WXJOB_PATH_API_KEY")
    assert not proj.txn_path.exists()
    assert proj.run_dirs() == []                                         # 未建运行目录、未备份
    assert not (proj.tmp / "update_diag.json").exists()                  # 更新子进程未启动
    assert frag not in (proj.jobdir / "runs.csv").read_text(encoding="utf-8")
    assert frag not in capfd.readouterr().err


def test_w1b_secret_in_store_path_keeps_existing_txn(proj):
    """R4：已有 closed 事务时同样拒绝运行，txn.json 保持原状；去掉该配置后照常运行。"""
    assert proj.run() == J.EXIT_OK
    txn_bytes = proj.txn_path.read_bytes()
    dirs = proj.run_dirs()
    proj.env["WXJOB_PATH_TOKEN"] = proj.store.name + "_never"            # 不是子串 → 不触发
    proj.env["WXJOB_PATH_SECRET"] = str(proj.root.name)                  # 项目根目录名是 STORE 等路径的子串 → 触发
    managed, formal = proj.managed(), proj.formal()
    assert proj.run() == J.EXIT_PATH_SECRET
    _r4_assert_refused(proj, managed, formal, "WXJOB_PATH_SECRET")
    assert proj.txn_path.read_bytes() == txn_bytes and proj.run_dirs() == dirs
    del proj.env["WXJOB_PATH_SECRET"]
    assert proj.run() == J.EXIT_OK


# ================================================================ 附注 C v10 V10-7：VIX 未更新、其余组成功（真实判定层）
def _real_vix_not_updated_log(tmp_path, monkeypatch):
    """用真实 wx.update.update_ext 生成"CBOE 未更新"的 VIX 日志（不联网：只替换 get_cboe），不写盘。"""
    import datetime as dt
    from zoneinfo import ZoneInfo
    from wx import config as C, ext_sources as X, update as U
    work = tmp_path / "v10_real_update"
    seed = work / "seed"; seed.mkdir(parents=True)
    days = [d.strftime("%Y-%m-%d") for d in __import__("pandas").bdate_range("2025-01-02", "2026-09-25")]
    raw = ("time,close\n" + "".join(f"{d},12.0\n" for d in days)).encode()
    (seed / "CBOE_DLY_VIX, 1D.csv").write_bytes(raw)
    body = "DATE,OPEN,HIGH,LOW,CLOSE\n" + "".join(
        f"{d[5:7]}/{d[8:10]}/{d[:4]},12,12,12,12\n" for d in days)          # 末日 09-25，缺 E
    with monkeypatch.context() as m:
        m.setattr(C, "STORE", work / "store"); m.setattr(C, "SEED_TV", seed)
        m.setitem(X.SEED_SHA256, "VIX", hashlib.sha256(raw).hexdigest())
        m.setattr(U, "get_cboe", lambda url: (body, {"start_url": url, "final_url": url, "final_status": 200,
                                                      "redirect_chain": [], "last_modified": "缺省", "attempts": 1}))
        log = {}
        U.update_ext("VIX", log, now=dt.datetime(2026, 11, 4, 20, 15, tzinfo=ZoneInfo("America/New_York")))
        assert not (work / "store").exists()                               # 失败路径不写盘
    assert log["VIX"].startswith("下载失败（SourceError）：CBOE 未更新到 2026-11-04，文件末日 2026-09-25")
    return log["VIX"]


@pytest.mark.parametrize("absent", [False, True], ids=["target_exists", "target_absent"])
@pytest.mark.parametrize("partial", [False, True], ids=["untouched", "partial_write"])
def test_v10_vix_not_updated_other_groups_succeed_real_judge(proj, tmp_path, monkeypatch, absent, partial):
    """V10-7：VIX 日志为真实 update_ext 生成的"未更新"失败；其余 13 单元与 3 个外部组成功。
    VIX 组：目标原本存在 → 字节不变；原本不存在 → 仍不存在。partial_write 额外模拟 VIX 被写过一份，判定层须恢复。"""
    text = _real_vix_not_updated_log(tmp_path, monkeypatch)
    target = proj.store / "ext" / "VIX.csv"
    if absent:
        target.unlink()
    orig = proj.managed()
    actions = [{"op": "append_day", "ext": ["VIX3M", "HY_OAS", "IG_OAS"]}]
    if partial:
        actions.append({"op": "write", "rel": "ext/VIX.csv", "text": "date,value\n2026-10-30,99.0\n"})
    proj.set_control(update={"actions": actions, "log": {"VIX": text}})
    assert proj.run() == J.EXIT_PARTIAL
    groups = proj.txn()["groups"]
    assert groups["ext:VIX"] == ("restored" if partial else "unchanged_old")
    assert all(groups[g] == "new_complete" for g in UNITS + ["ext:VIX3M", "ext:HY_OAS", "ext:IG_OAS"])
    assert proj.managed()["ext/VIX.csv"] == orig["ext/VIX.csv"]           # 存在 → 原字节；不存在 → None
    assert (target.exists()) is (not absent)
    assert json.loads((proj.store / "update_log.json").read_text(encoding="utf-8"))["VIX"] == text
    judge = json.loads([r for r in proj.rows_for(proj.last_run().name) if r["step"] == "judge"][-1]["detail"])
    assert judge["failed"] == ["ext:VIX"]


# ================================================================ 迁移实现 1（docs/tasks/迁移_实现1卡.md；迁移设计 v5 §6.1、§6.3、§6.4）
# 进程树替身：argv[1] = 孙进程 PID 文件，argv[2] = stay（子进程留着）/ exit_inherit（孙进程继承标准输出管道，
# 子进程退出 0）/ exit_devnull（孙进程标准输出为空设备，子进程退出 0）。子进程等孙进程写出 PID 后才继续。
TREE = r'''
import os, subprocess, sys, time
pf, mode = sys.argv[1], sys.argv[2]
code = "import os,sys,time\nopen(sys.argv[1] + '.tmp', 'w').write(str(os.getpid()))\nos.replace(sys.argv[1] + '.tmp', sys.argv[1])\ntime.sleep(120)"
out = sys.stdout if mode == "exit_inherit" else subprocess.DEVNULL
subprocess.Popen([sys.executable, "-c", code, pf], stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT)
end = time.time() + 60
while not os.path.exists(pf) and time.time() < end:
    time.sleep(0.02)
if mode == "stay":
    time.sleep(120)
'''


def _tree(job, tmp_path, mode, **kw):
    pf = tmp_path / f"gc_{mode}.pid"
    kw.setdefault("stdin", subprocess.DEVNULL)
    kw.setdefault("stdout", subprocess.DEVNULL)
    p = job.spawn([sys.executable, "-c", TREE, str(pf), mode], **kw)
    assert wait_for(pf, 60), "孙进程未启动"
    gc = int(pf.read_text())
    assert not pid_gone(gc, 0), "夹具就绪时孙进程应仍存活"
    return p, gc


def test_m1_job_terminate_kills_child_and_grandchild(tmp_path):
    """§6.1：terminate 立即强杀整个作业／进程组（子进程与孙进程），子进程退出码按平台（Windows 1，POSIX −SIGKILL）。"""
    job = J.Job()
    try:
        p, gc = _tree(job, tmp_path, "stay")
        t0 = time.monotonic()
        job.terminate()
        assert p.wait(timeout=30) == JOB_KILLED_RC
        assert pid_gone(gc, 10)
        assert time.monotonic() - t0 < 15          # 无宽限期
    finally:
        job.close()


def test_m1_child_exits_first_grandchild_alive_timeout_kills_grandchild(tmp_path):
    """§6.1：子进程先正常退出、孙进程仍存活并持有输出管道 → 等待输出超时（同 _resolve_paths 的 communicate 超时）
    → terminate 连带终止孙进程；不以子进程 wait() 返回作为整组结束的依据。"""
    job = J.Job()
    try:
        p, gc = _tree(job, tmp_path, "exit_inherit", stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        assert p.wait(timeout=60) == 0                 # 子进程已正常退出
        with pytest.raises(subprocess.TimeoutExpired):
            p.communicate(timeout=2)                   # 孙进程仍持有管道写端
        assert not pid_gone(gc, 0)
        job.terminate()
        p.communicate(timeout=30)                      # 孙进程被终止后管道关闭
        assert pid_gone(gc, 10)
        assert p.returncode == 0
    finally:
        job.close()


def test_m1_close_kills_orphan_grandchild_after_normal_exit(tmp_path):
    """§6.1：子进程正常结束后留下的孙进程，在关闭作业时被终止（Windows KILL_ON_JOB_CLOSE；POSIX close 强杀进程组）。"""
    job = J.Job()
    p, gc = _tree(job, tmp_path, "exit_devnull")
    assert p.wait(timeout=60) == 0
    assert not pid_gone(gc, 0)
    job.close()
    assert pid_gone(gc, 10)


def test_m1_spawned_tree_is_inside_job(tmp_path):
    """§6.1：子进程及其后代都在作业之内（两平台各按自身机制断言，不设平台跳过）。
    Windows：IsProcessInJob 对作业句柄为真；POSIX：start_new_session → 子进程自成会话与进程组（pgid == pid，
    不同于包装进程），孙进程默认同组，终止并确认清空后该组移出清单。"""
    job = J.Job()
    try:
        p, gc = _tree(job, tmp_path, "stay")
        if os.name == "nt":
            assert in_windows_job(job.h, p.pid) and in_windows_job(job.h, gc)
            assert not in_windows_job(job.h, os.getpid())
        else:
            assert os.getpgid(p.pid) == p.pid and os.getsid(p.pid) == p.pid
            assert os.getpgid(p.pid) != os.getpgrp()
            assert os.getpgid(gc) == p.pid
            assert job.groups == [(p, p.pid)]
        job.terminate()
        assert p.wait(timeout=30) == JOB_KILLED_RC and pid_gone(gc, 10)
        if os.name != "nt":
            assert job.groups == []                    # 确认清空的组立即移出清单
    finally:
        job.close()


class _FakeProc:
    def __init__(self, events):
        self.events = events

    def wait(self, timeout=None):
        self.events.append(("wait", timeout is not None))
        return -9


def _fake_posix_job(monkeypatch, probe_results, events):
    """在任何平台上检验 POSIX 分支的判定逻辑：替换 os.killpg（发 SIGKILL 与 0 号信号）。"""
    import signal as _signal
    monkeypatch.setattr(_signal, "SIGKILL", 9, raising=False)
    seq = list(probe_results)

    def killpg(g, sig):
        events.append(("killpg", g, sig))
        if sig == 9:
            return None
        r = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(r, BaseException):
            raise r
        return None
    monkeypatch.setattr(os, "killpg", killpg, raising=False)
    job = J.Job.__new__(J.Job)
    job.posix, job.h = True, None
    job.groups = [(_FakeProc(events), 4242)]
    return job


def test_m1_posix_logic_kill_before_wait_then_probe_until_gone(monkeypatch):
    """§6.1：先 killpg(SIGKILL)，再 wait() 回收，再以 killpg(pgid, 0) 报 ProcessLookupError 判定清空（短轮询）。"""
    events = []
    job = _fake_posix_job(monkeypatch, [None, None, ProcessLookupError()], events)
    job.terminate()
    assert events[0] == ("killpg", 4242, 9)
    assert events[1] == ("wait", True)
    probes = [e for e in events if e[0] == "killpg" and e[2] == 0]
    assert len(probes) == 3 and job.groups == []
    events.clear()
    job.terminate()                                    # 已确认清空的组不再发信号
    assert events == []


def test_m1_posix_logic_sigkill_lookup_error_ignored(monkeypatch):
    """§6.1：强杀时进程组已不存在（ProcessLookupError）→ 忽略，照常回收与确认。"""
    events = []
    job = _fake_posix_job(monkeypatch, [ProcessLookupError()], events)

    def killpg(g, sig):
        events.append(("killpg", g, sig))
        raise ProcessLookupError()
    monkeypatch.setattr(os, "killpg", killpg, raising=False)
    job.terminate()
    assert job.groups == [] and ("wait", True) in events


@pytest.mark.parametrize("stuck", [None, PermissionError()], ids=["probe_ok", "probe_eperm"])
def test_m1_posix_logic_group_not_empty_times_out_as_failure(monkeypatch, capfd, stuck):
    """§6.1：短时轮询超时仍未清空 → terminate 抛 JobKillError（按失败处理）；close 不抛出、返回未清空的组（R1 B01：由包装器记 alarm 并非零退出）。"""
    events = []
    monkeypatch.setattr(J.Job, "GROUP_EMPTY_TIMEOUT_S", 0.3)
    job = _fake_posix_job(monkeypatch, [stuck], events)
    t0 = time.monotonic()
    with pytest.raises(J.JobKillError):
        job.terminate()
    assert 0.25 <= time.monotonic() - t0 < 5
    assert [g for _, g in job.groups] == [4242]
    assert job.close() == [4242]                       # 不抛出；返回未清空的组，由包装器按失败处理（R1 B01）


def test_m1_update_timeout_failure_to_empty_group_is_recorded(proj, monkeypatch):
    """§6.1：整组清空确认失败按失败处理：本轮非零退出、事务保持 open、记 alarm（不当作已终止继续）。"""
    slow = proj.tmp / "slow_launcher.py"
    slow.write_text("import time\ntime.sleep(120)\n", encoding="utf-8")
    orig = J.Job.terminate

    def failing(job):
        orig(job)
        raise J.JobKillError("合成：进程组未清空")
    monkeypatch.setattr(J.Job, "terminate", failing)
    rc = proj.run(update_launcher=slow, locked_timeout_s=1.0)
    assert rc not in (J.EXIT_OK,)
    assert proj.txn()["state"] == "open"
    assert proj.formal()["latest.json"] == OLD_LATEST
    assert any(r["result"] == "alarm" and "进程组未清空" in r["detail"] for r in proj.rows_for(proj.last_run().name))


FIXED_UTC_INSTANT = "2026-11-16T03:30:00"     # 跨 UTC 午夜：UTC 日期 11-16，美东／UTC−7 仍为 11-15
_TZ_CASES = [("JST-9", "2026-11-16T12:30:00"), ("MST7", "2026-11-15T20:30:00")]
if os.name != "nt":
    _TZ_CASES += [("Etc/GMT+7", "2026-11-15T20:30:00"), ("UTC", "2026-11-16T03:30:00")]


@pytest.mark.parametrize("tz,expected", _TZ_CASES)
def test_m1_compute_child_inherits_tz(proj, tz, expected):
    """静态清单 PM 处置第 2 条：推理子进程环境白名单只多传 TZ；子进程按该时区把固定时刻（跨 UTC 午夜）转为本地时间。
    期望值按固定偏移独立写出（MST7 / Etc/GMT+7 = UTC−7，JST-9 = UTC+9）。"""
    import datetime as _dt
    assert _dt.datetime.fromtimestamp(1794799800, _dt.timezone.utc).isoformat(timespec="seconds") == FIXED_UTC_INSTANT + "+00:00"
    proj.env["TZ"] = tz
    assert proj.run() == J.EXIT_OK
    d = proj.diag()
    assert d["env"].get("TZ") == tz
    assert d["fixed_local"] == expected
    assert {k for k in d["env"] if k.upper().startswith("WX_")} == {"WX_STORE", "WX_SEED_MERGED", "WX_SEED_TV", "WX_SITE"}


def test_m1_compute_child_without_tz_gets_none(proj):
    """父进程没有 TZ → 推理子进程也没有（白名单只透传、不注入）。"""
    proj.env.pop("TZ", None)
    assert proj.run() == J.EXIT_OK
    assert "TZ" not in proj.diag()["env"]


def _mixed_eol_log(path: Path):
    """表头与奇数行 CRLF（Windows 追加），偶数行 LF（Linux 追加）。"""
    lines = path.read_bytes().split(b"\r\n")
    assert lines[-1] == b""
    body = b"".join(ln + (b"\r\n" if i % 2 == 0 else b"\n") for i, ln in enumerate(lines[:-1]))
    path.write_bytes(body)


@pytest.mark.parametrize("prefix", ["crlf", "lf", "mixed"])
def test_m1_formal_log_append_across_platform_eols(proj, prefix):
    """§6.3：forecast_log 已有字节（前缀）不变；无论已有行是 CRLF、LF 还是混合，都能继续追加。
    第 1 轮暂存行为 LF（Linux 上 pandas 默认），第 2 轮为 CRLF（Windows）；两轮都只在末尾追加暂存原字节。"""
    p = proj.site / "forecast_log.csv"
    if prefix == "lf":
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n"))
    elif prefix == "mixed":
        _mixed_eol_log(p)
    b0 = p.read_bytes()
    proj.set_control(compute={"eol": "\n"})
    assert proj.run() == J.EXIT_OK
    b1 = p.read_bytes()
    assert b1[:len(b0)] == b0
    added = b1[len(b0):]
    assert added.count(b"\n") == 13 and b"\r" not in added
    proj.set_control(update={"date": "2026-10-31"}, compute={"eol": "\r\n"})
    assert proj.run() == J.EXIT_OK
    b2 = p.read_bytes()
    assert b2[:len(b1)] == b1
    added2 = b2[len(b1):]
    assert added2.count(b"\r\n") == 13 and added2.count(b"\n") == 13
    with open(p, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["date"] for r in rows] == ["2026-10-28"] * 13 + ["2026-10-30"] * 13 + ["2026-10-31"] * 13
    assert all(set(r) == set(LOG_HEADER) and all(v is not None for v in r.values()) for r in rows)
    assert all(not v.endswith("\r") for r in rows for v in r.values())


def test_m1_runs_csv_mixed_eol_readable(proj):
    """§6.3：runs.csv 为运维日志，沿用现有写法；混合行尾（他平台追加过 LF 行）仍可被 csv 读取方逐行读出，并可继续追加。"""
    assert proj.run() == J.EXIT_OK
    p = proj.jobdir / "runs.csv"
    with open(p, encoding="utf-8", newline="") as f:
        rows0 = list(csv.reader(f))
    with open(p, "w", encoding="utf-8", newline="") as f:
        csv.writer(f, lineterminator="\r\n").writerow(rows0[0])
        for i, r in enumerate(rows0[1:]):
            csv.writer(f, lineterminator="\n" if i % 2 else "\r\n").writerow(r)
    assert b"\r\n" in p.read_bytes() and b"\n" in p.read_bytes().replace(b"\r\n", b"")
    assert proj.run() == J.EXIT_OK
    rows = proj.runs_rows()
    assert len(rows) == len(rows0) - 1 + len(proj.rows_for(proj.last_run().name))
    assert all(set(r) == set(J.RUNS_CSV_FIELDS) and None not in r and not r["detail"].endswith("\r") for r in rows)
    assert len({r["run_id"] for r in rows}) == 2


def test_m1_closed_txn_with_windows_path_passes_gate(proj):
    """§6.3（ChatGPT 阻塞 4）：已关闭的 txn.json 不改写其中的绝对路径；含 Windows 路径的 closed 事务在门槛下正常放行。"""
    assert proj.run() == J.EXIT_OK
    t = proj.txn()
    assert t["state"] == "closed"
    t["store"] = r"D:\fixture\wx_store"
    proj.txn_path.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    assert proj.run() == J.EXIT_OK
    gate = [r for r in proj.rows_for(proj.last_run().name) if r["step"] == "gate"]
    assert gate[0]["result"] == "closed"


def test_m1_eol_roundtrip_same_copy(proj):
    """§6.3 与代码字节基线说明 v7 §3：同一份 forecast_log 副本在两平台依次追加，已有字节（前缀）不变。
    无环境变量：在本平台追加一次并核对前缀（任何平台都实际执行）。Linux 子集运行单第 5 步：Linux 上设
    MW_EOL_ROUNDTRIP_OUT=<目录> 导出本平台追加后的副本与清单；带回 Windows 后设 MW_EOL_ROUNDTRIP_IN=<目录> 导入，
    先核对清单哈希，再在 Windows 上继续追加并核对前缀。"""
    src, dst = os.environ.get("MW_EOL_ROUNDTRIP_IN"), os.environ.get("MW_EOL_ROUNDTRIP_OUT")
    p = proj.site / "forecast_log.csv"
    if src:
        d = Path(src) / "wx"
        man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        b = (d / "forecast_log.csv").read_bytes()
        assert sha(b) == man["sha256"] and len(b) == man["bytes"]
        p.write_bytes(b)
        proj.set_control(update={"date": "2026-10-31"})
    b0 = p.read_bytes()
    assert proj.run() == J.EXIT_OK
    b1 = p.read_bytes()
    assert b1[:len(b0)] == b0 and len(b1) > len(b0)
    with open(p, encoding="utf-8", newline="") as f:
        rows = list(csv.DictReader(f))
    assert len(rows) == len(b1.splitlines()) - 1 and all(None not in r for r in rows)
    if dst:
        d = Path(dst) / "wx"
        d.mkdir(parents=True, exist_ok=True)
        (d / "forecast_log.csv").write_bytes(b1)
        (d / "manifest.json").write_text(json.dumps({"sha256": sha(b1), "bytes": len(b1), "os_name": os.name,
                                                     "prefix_sha256": sha(b0)}), encoding="utf-8")


# ================================================================ 迁移审查 R1 B01（docs/tasks/迁移_实现1_修复卡_R1.md 第 1 项）
def _fail_final_close(monkeypatch, J):
    """收尾关闭作业照常真实执行（两平台），但第一次关闭报告"进程组 4242 未能确认清空"（POSIX 失败分支的替身）。"""
    orig, calls = J.Job.close, []

    def close(job):
        r = orig(job)
        calls.append(r)
        return [4242] if len(calls) == 1 else r
    monkeypatch.setattr(J.Job, "close", close)
    return calls


def test_r1_b01_final_cleanup_failure_after_success_is_nonzero(proj, monkeypatch):
    """B01：主流程成功、收尾清空未能确认 → EXIT_JOB_CLEANUP；runs.csv 记 job_close / alarm（job_cleanup_failed），
    最后一行 done 为 stop（不以 done=ok 结束）；锁照常释放，恢复正常后下一轮成功。"""
    latest0 = proj.formal()["latest.json"]
    _fail_final_close(monkeypatch, J)
    assert proj.run() == J.EXIT_JOB_CLEANUP != J.EXIT_OK
    rows = proj.rows_for(proj.last_run().name)
    jc = [r for r in rows if r["step"] == "job_close"]
    assert len(jc) == 1 and jc[0]["result"] == "alarm" and jc[0]["detail"].startswith("job_cleanup_failed")
    assert rows[-1]["step"] == "done" and rows[-1]["result"] == "stop" and str(J.EXIT_JOB_CLEANUP) in rows[-1]["detail"]
    assert not any(r["step"] == "done" and r["result"] == "ok" for r in rows)
    assert proj.txn()["state"] == "closed" and proj.formal()["latest.json"] != latest0   # 主流程本身已完成
    monkeypatch.undo()
    assert proj.run() == J.EXIT_OK                                                       # 两把锁均已释放


def test_r1_b01_final_cleanup_failure_keeps_earlier_failure_code(proj, monkeypatch):
    """B01：本轮已失败（推理退出码非 0）时收尾清空失败 → 保留原退出码，另记 job_close / alarm。"""
    proj.set_control(compute={"exit": 3})
    _fail_final_close(monkeypatch, J)
    assert proj.run() == J.EXIT_INFER
    rows = proj.rows_for(proj.last_run().name)
    assert [r["result"] for r in rows if r["step"] == "job_close"] == ["alarm"]
    assert rows[-1]["step"] == "done" and rows[-1]["result"] == "stop"


# M27-C：用独立临时包标记业务导入与执行时刻，不读取任何真实配置。
def _m27_launcher(root, kind, *, prelude="", running=False):
    pkg = root / "wx"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("from pathlib import Path\nPath('imported').touch()\n")
    action = "import sys, time\nfrom pathlib import Path\n"
    if kind == "compute":
        action += "assert sys.flags.isolated and sys.dont_write_bytecode\n"
    action += "assert not sys.argv[1:]\n"
    if running:
        action += ("with open('partial', 'wb') as stream:\n"
                   "    stream.write(b'first')\n    stream.flush()\n"
                   "    time.sleep(30)\n    stream.write(b'second')\n")
    (pkg / f"{kind}.py").write_text(action + "Path('done').touch()\n")
    args = [sys.executable, "-I", "-B"]
    if prelude:
        args += ["-c", "import os, runpy, sys\nsys.argv.pop(0)\n" + prelude +
                 "\nrunpy.run_path(sys.argv[0], run_name='__main__')"]
    args += [str(TOOLS / f"wx_job_launch_{kind}.py"), str(root)]
    if kind == "update":
        args.append(str(root / "writer.lock"))
    return args


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux 父进程守卫")
@pytest.mark.parametrize("kind", ["update", "compute"])
@pytest.mark.parametrize("fault", ["missing", "invalid", "zero", "negative", "wrong", "prctl"])
def test_m27_guard_rejected_before_lock_and_import(tmp_path, kind, fault):
    prelude = ""
    if fault == "prctl":
        prelude = """
import ctypes, errno
from types import SimpleNamespace
def fail(option, sig, *rest):
    assert option == 1 and sig == 9
    print('prctl failed', file=sys.stderr)
    ctypes.set_errno(errno.EPERM)
    return -1
ctypes.CDLL = lambda *a, **kw: SimpleNamespace(prctl=fail)
"""
    args = _m27_launcher(tmp_path, kind, prelude=prelude)
    if fault != "missing":
        args.append({"invalid": "bad", "zero": "0", "negative": "-1",
                     "wrong": str(os.getpid() + 1), "prctl": str(os.getpid())}[fault])
    proc = subprocess.run(args, cwd=tmp_path, input=b"GO\n", capture_output=True, timeout=15)
    assert proc.returncode == 6 and proc.stdout == b"", proc.stderr
    assert (b"prctl failed" in proc.stderr) == (fault == "prctl")
    assert not (tmp_path / "writer.lock").exists()
    assert not (tmp_path / "imported").exists()


@pytest.mark.parametrize("kind", ["update", "compute"])
def test_m27_non_linux_original_arguments(tmp_path, kind):
    args = _m27_launcher(tmp_path, kind, prelude="""
import ctypes
if sys.platform.startswith('linux'):
    sys.platform = 'darwin'
def forbid(*args, **kwargs):
    raise AssertionError('unexpected prctl')
ctypes.CDLL = forbid
""")
    proc = subprocess.run(args, cwd=tmp_path, input=b"GO\n", capture_output=True, timeout=15)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.splitlines() == ([b"LOCKED"] if kind == "update" else [])
    assert (tmp_path / "done").exists()


@pytest.mark.parametrize("kind, fault, code", [("update", "args", 2), ("compute", "args", 2),
                                               ("compute", "package", 5)])
def test_m27_original_errors(tmp_path, kind, fault, code):
    prelude = ""
    if fault == "package":
        prelude = "import types\nsys.modules['wx'] = types.SimpleNamespace(__file__='elsewhere/__init__.py')"
    args = _m27_launcher(tmp_path, kind, prelude=prelude)
    if sys.platform.startswith("linux"):
        args.append(str(os.getpid()))
    if fault == "args":
        args.append("extra")
    proc = subprocess.run(args, cwd=tmp_path, input=b"GO\n", capture_output=True, timeout=15)
    assert proc.returncode == code and proc.stdout == b"", proc.stderr
    assert not (tmp_path / "imported").exists()


_M27_PARENT = """
import os, subprocess, sys
from pathlib import Path
child = subprocess.Popen([*sys.argv[1:], str(os.getpid())], start_new_session=True)
Path("child").write_text(str(child.pid))
sys.exit(child.wait())
"""


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="依赖 Linux 子进程收养与父死亡信号")
@pytest.mark.parametrize("kind, phase", [("update", "before"), ("compute", "before"),
                                         ("update", "armed"), ("compute", "armed"), ("update", "locked"),
                                         ("update", "writing"), ("compute", "computing")])
def test_m27_parent_sigkill(tmp_path, kind, phase):
    """只杀直接父进程。观察者持有管道写端，等待 GO 的子进程不会因 EOF 提前退出。"""
    import ctypes
    import signal

    prelude = ""
    if phase == "before":
        prelude = """
import time
from pathlib import Path
Path('ready').write_text('waiting')
while os.getppid() == int(sys.argv[-1]):
    time.sleep(.01)
"""
    elif phase == "armed":
        # 在核对 PID 的入口确认内核确实已设置信号，再通知观察者杀父进程。
        prelude = """
import ctypes, signal
from pathlib import Path
def pause_before_check():
    sig = ctypes.c_int()
    assert ctypes.CDLL(None).prctl(2, ctypes.byref(sig), 0, 0, 0) == 0  # PR_GET_PDEATHSIG
    assert sig.value == signal.SIGKILL
    Path('ready').write_text('armed')
    signal.pause()
os.getppid = pause_before_check
"""
    entered = phase in ("writing", "computing")
    locked = kind == "update" and phase in ("locked", "writing")
    args = _m27_launcher(tmp_path, kind, prelude=prelude, running=entered)
    # 临时收养失去父进程的启动器，以 waitpid 获取真实退出状态。恢复原设置。
    libc = ctypes.CDLL(None, use_errno=True)
    old = ctypes.c_int()
    assert libc.prctl(37, ctypes.byref(old), 0, 0, 0) == 0  # PR_GET_CHILD_SUBREAPER
    assert libc.prctl(36, 1, 0, 0, 0) == 0                # PR_SET_CHILD_SUBREAPER
    stdout = tmp_path / "output"
    pidfile = tmp_path / "child"
    try:
        with stdout.open("wb") as stream:
            parent = subprocess.Popen([sys.executable, "-I", "-B", "-c", _M27_PARENT, *args],
                                      cwd=tmp_path, stdin=subprocess.PIPE, stdout=stream)
        child = None
        try:
            assert wait_for(pidfile, 10)
            child = int(pidfile.read_text())
            if phase in ("before", "armed"):
                assert wait_for(tmp_path / "ready", 10)
            elif locked:
                assert wait_for(stdout, 10) and stdout.read_bytes() == b"LOCKED\n"
                if phase == "writing":
                    parent.stdin.write(b"GO\n")
                    parent.stdin.flush()
            if entered:
                assert wait_for(tmp_path / "partial", 10)
            parent.kill()
            assert parent.wait(timeout=10) == -signal.SIGKILL
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                pid, status = os.waitpid(child, os.WNOHANG)
                if pid:
                    child = None
                    break
                time.sleep(.01)
            assert child is None, "父进程退出后启动器仍在运行"
            assert os.waitstatus_to_exitcode(status) == (6 if phase == "before" else -signal.SIGKILL)
        finally:
            if parent.poll() is None:
                parent.kill()
                parent.wait(timeout=10)
            parent.stdin.close()
            if child is not None and os.waitpid(child, os.WNOHANG)[0] == 0:
                os.kill(child, signal.SIGKILL)
                os.waitpid(child, 0)
    finally:
        assert libc.prctl(36, old.value, 0, 0, 0) == 0
    assert (tmp_path / "imported").exists() == entered
    assert not (tmp_path / "done").exists()
    assert stdout.read_bytes() == (b"LOCKED\n" if locked else b"")
    if entered:
        assert (tmp_path / "partial").read_bytes() == b"first"
    lock = tmp_path / "writer.lock"
    if locked:
        assert lock.exists()
        OsLock(lock).release()
    else:
        assert not lock.exists()
