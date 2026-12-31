"""T05 阶段 1：包装任务 tools/stocks_job.py（设计 v1.4 第 3.2 节；第 7 节第 6、9–12 项）。

- 每个用例在 pytest 临时目录（项目外）构造合成项目根：真实 stocks/ 包的副本 + 测试池文件 + 替身 wx/source_yahoo.py
  （真实文件文本 + 受控的替身 fetch，不联网）。不读真实 STORE、不读 .env。
- 哈希、日志前缀、汇总等由本文件独立重算（CLAUDE.md 第 7 条）。
- 注释标设计条款编号；"继承"指 3.2 第 7 项继承清单。
"""
import csv
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
TOOLS = REPO / "tools"
sys.path.insert(0, str(TOOLS))
import stocks_job as J  # noqa: E402
from _jobproc_compat import (HOLDER_SCRIPT, OsLock, cgroup_cleanup_after_wrapper_killed, make_tree_writable,  # noqa: E402
                             pid_gone, unlock_readonly)

# 迁移设计 v5 §6.1：原模块级"非 Windows 跳过"改为逐用例标注。共同语义（整组终止、锁、事务恢复、握手、超时）
# 在 Windows 与 Linux 上都实际执行；锁、进程存活与只读注入的平台差异由 tests/_jobproc_compat.py 处理。

BENCH = ["SPY", "XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB"]
HEADER = "ticker,name,gics_sector,sector_etf,added_date,status,status_date,approval_ref"
CA_BYTES = b"ticker,date,type,ratio,note\n"
LOG_HEADER = "logged_at,date,ticker,status,temp,above_ma50,above_ma200,pct_vs_ma200,beta_spy,beta_sector"
START, D0, D1 = "2026-05-01", "2026-10-23", "2026-10-30"


def pl(t, sector, etf, status="active", sd="2026-10-31"):
    return f"{t},{t} Corp.,{sector},{etf or 'null'},2026-10-31,{status},{sd},docs/design/T05_个股现状面板_设计_v1.4.md"


POOL = [pl("AAA", "信息技术", "XLK"), pl("BBB", "金融", "XLF"), pl("CCC", "通信服务", None),
        pl("DDD", "医疗保健", "XLV", "delisted", "2020-01-02"), pl("EEE", "工业", "XLI")]
LISTED = ["AAA", "BBB", "CCC", "EEE"]


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def pool_bytes(lines):
    return ("\n".join([HEADER] + list(lines)) + "\n").encode("utf-8")


# ---------------------------------------------------------------- 替身雅虎（追加在真实 wx/source_yahoo.py 文本之后，覆盖 fetch）
FAKE_FETCH = r'''

# ======== 测试替身：覆盖 fetch（不联网） ========
import json as _json, os as _os, sys as _sys, time as _time, zlib as _zlib, datetime as _dt
from pathlib import Path as _P
_CONTROL = _P(r"@CONTROL@")

def _spawn_sleeper(path, s):
    import subprocess as sp
    sp.Popen([_sys.executable, "-c", "import os,sys,time\nopen(sys.argv[1],'w').write(str(os.getpid()))\ntime.sleep(float(sys.argv[2]))",
              str(path), str(s)])
    end = _time.time() + 30
    while not (_os.path.exists(path) and _os.path.getsize(path) > 0) and _time.time() < end:
        _time.sleep(0.05)

def _bdays(a, b, hol):
    d, e = _dt.date.fromisoformat(a), _dt.date.fromisoformat(b); out = []
    while d <= e:
        if d.weekday() < 5 and d.isoformat() not in hol: out.append(d.isoformat())
        d += _dt.timedelta(days=1)
    return out

def fetch(t, start, end=None):
    import numpy as np
    ctl = _json.loads(_CONTROL.read_text(encoding="utf-8"))
    y = ctl["yahoo"]; store = _P(ctl["store"])
    with open(ctl["calls"], "a", encoding="utf-8") as f:
        f.write(f"{t}\t{start}\n")
    for a in y.get("actions", {}).get(t, []):
        op = a["op"]
        if op == "write":
            p = store / a["rel"]; p.parent.mkdir(parents=True, exist_ok=True); p.write_text(a["text"], encoding="utf-8")
        elif op == "readonly":
            _os.chmod(store / a["rel"], 0o444)
            if _os.name != "nt":     # POSIX：只读文件仍可被 os.replace 覆盖；目录也设只读，恢复的原子写才会失败
                _os.chmod((store / a["rel"]).parent, 0o555)
        elif op == "marker":
            _P(a["path"]).write_text(str(_os.getpid()), encoding="utf-8")
        elif op == "wait_file":
            e = _time.time() + a.get("max_s", 120)
            while not _P(a["path"]).exists() and _time.time() < e: _time.sleep(0.05)
        elif op == "spawn_sleeper":
            _spawn_sleeper(a["path"], a.get("s", 120))
        elif op == "print_env":
            print(*[_os.environ.get(k, "") for k in a["names"]], flush=True)
        elif op == "sleep":
            _time.sleep(a["s"])
        elif op == "exit":
            _sys.stdout.flush(); _os._exit(a["code"])
        elif op == "raise":
            raise RuntimeError(a.get("msg", "替身失败"))
    tk = y.get("tickers", {}).get(t, {})
    if tk.get("raise"):
        raise RuntimeError(tk["raise"])
    if tk.get("empty"):
        return pd.DataFrame(), pd.DataFrame(columns=["execution_date", "ratio"]), pd.DataFrame(columns=["ex_dividend_date", "cash_amount"])
    dates = _bdays(y["start"], tk.get("end", y["end"]), set(y.get("holidays", [])))
    rng = np.random.default_rng(_zlib.crc32(t.encode("utf-8")))
    r = rng.normal(0.0004, 0.012, len(dates)); r[0] = 0.0
    c = 50.0 * np.exp(np.cumsum(r)) + tk.get("shift", 0.0)
    bars = pd.DataFrame({"date": dates, "open": c, "high": c, "low": c, "close": c, "volume": 1000.0,
                         "vwap": float("nan"), "transactions": float("nan")})
    bars = bars[bars.date >= str(start)].reset_index(drop=True)
    return bars, pd.DataFrame(columns=["execution_date", "ratio"]), pd.DataFrame(columns=["ex_dividend_date", "cash_amount"])
'''

# 更新启动脚本的测试外壳：先原样运行真实启动脚本，再按控制文件做"事后"操作（模拟日志缺条目、非零退出等）
WRAPPED_UPDATE = r'''
import json, os, runpy, shutil, sys
from pathlib import Path
REAL = r"@REAL@"; CONTROL = Path(r"@CONTROL@")
sys.argv = [REAL] + sys.argv[1:]
code = 0
try:
    runpy.run_path(REAL, run_name="__main__")
except SystemExit as e:
    code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
if code != 0:
    sys.stdout.flush(); os._exit(code)
ctl = json.loads(CONTROL.read_text(encoding="utf-8")); post = ctl.get("post", {})
store = Path(ctl["store"]); log = store / "update_log.json"
if post.get("log_delete") or post.get("log_set"):
    d = json.loads(log.read_text(encoding="utf-8"))
    for k in post.get("log_delete", []): d.pop(k, None)
    d.update(post.get("log_set", {}))
    log.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
if post.get("log_restore"):
    t = json.loads((Path(ctl["jobdir"]) / "txn.json").read_text(encoding="utf-8"))
    src = Path(ctl["jobdir"]) / t["backup_dir"] / "update_log.json"
    shutil.copyfile(src, log); mt = t["update_log"]["mtime_ns"]; os.utime(log, ns=(mt, mt))
sys.stdout.flush(); os._exit(post.get("exit_code", 0))
'''

# 计算启动脚本的测试外壳：记录环境与标志后运行真实启动脚本，再按控制文件篡改暂存输出（暂存核验负对照）
WRAPPED_COMPUTE = r'''
import json, os, runpy, sys
from pathlib import Path
REAL = r"@REAL@"; CONTROL = Path(r"@CONTROL@")
ctl = json.loads(CONTROL.read_text(encoding="utf-8")); c = ctl.get("compute", {})
Path(ctl["diag"]).write_text(json.dumps({"env": dict(os.environ), "isolated": sys.flags.isolated,
                                        "nobytecode": sys.flags.dont_write_bytecode}), encoding="utf-8")
if c.get("sleeper"):
    import subprocess as sp, time
    sp.Popen([sys.executable, "-c", "import os,sys,time\nopen(sys.argv[1],'w').write(str(os.getpid()))\ntime.sleep(120)", c["sleeper"]])
    Path(c["sleeper"] + ".child").write_text(str(os.getpid()), encoding="utf-8")
    time.sleep(c.get("sleep", 40))
sys.argv = [REAL] + sys.argv[1:]
code = 0
try:
    runpy.run_path(REAL, run_name="__main__")
except SystemExit as e:
    code = e.code if isinstance(e.code, int) else (0 if e.code is None else 1)
out = Path(os.environ["STOCKS_OUT"]); m = c.get("mutate")
if m and code == 0:
    lp = out / "stocks_latest.json"; L = json.loads(lp.read_text(encoding="utf-8"))
    logp = out / "stocks_log.csv"; text = logp.read_text(encoding="utf-8")
    st = L["stocks"]
    if m == "schema": L["schema"] = "mw-stocks-latest/1"
    if m == "drop_ticker": st.pop()
    if m == "dup_ticker": st[-1] = dict(st[0])
    if m == "universe_sha": L["universe_sha256"] = "0" * 64
    if m == "ca_sha": L["corporate_actions_sha256"] = "0" * 64
    if m == "version": L["universe_version"] = "v9"
    if m == "d_ref": L["d_ref"] = "1999-01-01"
    if m == "attr": st[0]["name"] = "Changed"
    if m == "extra_key": st[0]["sector_temp"] = 1
    if m == "summary": L["summary"]["n_ok"] += 1
    if m == "notok_nonnull":
        for s in st:
            if s["status"] != "ok": s["close"] = 1.0
    if m == "delisted_as_ok":
        for s in st:
            if s["status"] == "delisted": s["status"] = "ok"
    if m == "temp_window":
        row = next(s for s in st if s["status"] == c.get("status", "ok"))
        row.update(temp_window_n=c["n"], temp_score=c["temp"], temp_change_5d=None)
        if c.get("drop_n"):
            del row["temp_window_n"]
    if m == "log_mismatch": text = text.replace(",AAA,", ",ZZZ,")
    if m == "log_extra": text = text + text.splitlines()[-1] + "\n"
    lp.write_text(json.dumps(L, ensure_ascii=False), encoding="utf-8"); logp.write_text(text, encoding="utf-8")
sys.stdout.flush(); os._exit(code)
'''

SPAWN = r'''
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
import stocks_job as J
o = json.loads(Path(sys.argv[1]).read_text(encoding="utf-8"))
for k in ("root", "update_launcher", "compute_launcher"):
    o[k] = Path(o[k])
sys.exit(J.run(J.Options(**o)))
'''


class SProj:
    def __init__(self, tmp: Path, pool=POOL):
        self.tmp = tmp
        self.root = tmp / "sproj"
        self.store = self.root / "data" / "stocks_store"
        self.jobdir = self.root / "data" / "stocks_job"
        self.site = self.root / "data" / "stocks_site" / "data"
        (self.root / "stocks").mkdir(parents=True)
        for p in (REPO / "stocks").glob("*.py"):
            shutil.copyfile(p, self.root / "stocks" / p.name)
        self.set_pool(pool)
        (self.root / "stocks" / "corporate_actions.csv").write_bytes(CA_BYTES)
        (self.root / "wx").mkdir()
        (self.root / "wx" / "__init__.py").write_text("", encoding="utf-8")
        shutil.copyfile(REPO / "wx" / "fs_primitives.py", self.root / "wx" / "fs_primitives.py")
        self.control = tmp / "scontrol.json"
        self.calls_file = tmp / "fetch_calls.txt"
        self.diag_file = tmp / "compute_diag.json"
        (self.root / "wx" / "source_yahoo.py").write_text(
            (REPO / "wx" / "source_yahoo.py").read_text(encoding="utf-8") + FAKE_FETCH.replace("@CONTROL@", str(self.control)),
            encoding="utf-8")
        self.wrapped_update = tmp / "wrapped_update.py"
        self.wrapped_update.write_text(WRAPPED_UPDATE.replace("@REAL@", str(J.UPDATE_LAUNCHER))
                                       .replace("@CONTROL@", str(self.control)), encoding="utf-8")
        self.wrapped_compute = tmp / "wrapped_compute.py"
        self.wrapped_compute.write_text(WRAPPED_COMPUTE.replace("@REAL@", str(J.COMPUTE_LAUNCHER))
                                        .replace("@CONTROL@", str(self.control)), encoding="utf-8")
        self.env = {k: v for k, v in os.environ.items() if not k.upper().startswith(("WX_", "STOCKS_"))}
        self.end = D0
        self.set_control()

    def set_pool(self, lines, name="universe_v1.csv"):
        b = pool_bytes(lines)
        (self.root / "stocks" / name).write_bytes(b)
        self.pool_sha = sha(b)

    def set_control(self, yahoo=None, post=None, compute=None):
        y = {"start": START, "end": self.end}
        y.update(yahoo or {})
        self.control.write_text(json.dumps({"store": str(self.store), "jobdir": str(self.jobdir), "calls": str(self.calls_file),
                                            "diag": str(self.diag_file), "yahoo": y, "post": post or {},
                                            "compute": compute or {}}, ensure_ascii=False), encoding="utf-8")

    def opts_dict(self, **kw):
        d = {"root": self.root, "environ": dict(self.env), "universe_sha256": self.pool_sha, "ca_sha256": sha(CA_BYTES),
             "update_launcher": self.wrapped_update, "compute_launcher": self.wrapped_compute, "today": "2026-10-31"}
        d.update(kw)
        return d

    def opts(self, **kw):
        return J.Options(**self.opts_dict(**kw))

    def run(self, **kw) -> int:
        return J.run(self.opts(**kw))

    def spawn(self, **kw):
        """在独立进程中运行包装任务（并发、杀进程用例）。"""
        d = {k: (str(v) if isinstance(v, Path) else v) for k, v in self.opts_dict(**kw).items()}
        f = self.tmp / f"opts_{time.monotonic_ns()}.json"
        f.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        return subprocess.Popen([sys.executable, "-c", SPAWN, str(f), str(TOOLS)], env=self.env,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT)

    # --- 读取
    @property
    def txn_path(self):
        return self.jobdir / "txn.json"

    def txn(self):
        return json.loads(self.txn_path.read_text(encoding="utf-8"))

    def run_dirs(self):
        d = self.jobdir / "runs"
        return sorted(p for p in d.iterdir() if p.is_dir()) if d.exists() else []

    def last_run(self):
        return self.run_dirs()[-1]

    def runs_rows(self):
        p = self.jobdir / "runs.csv"
        if not p.exists():
            return []
        with open(p, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f))

    def rows(self, step=None, run=None):
        rid = run or (self.last_run().name if self.run_dirs() else None)
        rs = [r for r in self.runs_rows() if r["run_id"] == rid] if rid else self.runs_rows()
        return [r for r in rs if step is None or r["step"] == step]

    def managed(self):
        out = {}
        for t in BENCH + ["AAA", "BBB", "CCC", "DDD", "EEE"]:
            for k in ("aggs", "splits", "dividends"):
                p = self.store / k / f"{t}.csv"
                out[f"{k}/{t}.csv"] = p.read_bytes() if p.exists() else None
        return out

    def formal(self):
        return {n: (self.site / n).read_bytes() if (self.site / n).exists() else None
                for n in ("stocks_latest.json", "stocks_log.csv")}

    def latest(self):
        return json.loads((self.site / "stocks_latest.json").read_text(encoding="utf-8"))

    def status(self):
        return {s["ticker"]: (s["status"], s["date"]) for s in self.latest()["stocks"]}

    def calls(self):
        if not self.calls_file.exists():
            return []
        return [ln.split("\t")[0] for ln in self.calls_file.read_text(encoding="utf-8").splitlines()]

    def log_rows(self):
        return list(csv.DictReader(io.StringIO((self.site / "stocks_log.csv").read_text(encoding="utf-8"), newline="")))

    def ready(self):
        assert self.run(init=True) == J.EXIT_OK
        self.calls_file.unlink(missing_ok=True)
        return self

    def advance(self, end):
        self.end = end
        self.set_control()


SYNTH_MARK = "SYNTHxSTOCKSJOBxHOSTx7731"


def isolate_secret_env(mp):
    """同 test_wx_job：移除宿主中命中密钥识别规则的变量，注入合成标记；任何机器上结果一致。"""
    for k, v in list(os.environ.items()):
        if J.is_secret_env(k, v):
            mp.delenv(k, raising=False)
    mp.setenv("STOCKSJOB_TEST_SYNTH_API_KEY", SYNTH_MARK)


@pytest.fixture(autouse=True)
def _isolated_secrets(monkeypatch):
    isolate_secret_env(monkeypatch)


@pytest.fixture
def proj(tmp_path):
    p = SProj(tmp_path)
    yield p
    make_tree_writable(p.store)


@pytest.fixture
def ready(proj):
    return proj.ready()


# OsLock 与 pid_gone 移到 tests/_jobproc_compat.py（按平台实现）。


def wait_for(path: Path, timeout_s=60.0):
    end = time.time() + timeout_s
    while time.time() < end:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.05)
    return False


def all_data_files(proj):
    return [f for f in (proj.root / "data").rglob("*") if f.is_file()]


# ================================================================ 正常路径：初始化 → 日常增量（3.1、3.2）
def test_7_11_init_then_incremental_normal(proj):
    assert proj.run(init=True) == J.EXIT_OK
    calls = proj.calls()
    assert calls[0] == "SPY"                                                  # SPY 先行
    assert "DDD" not in calls and sorted(calls) == sorted(BENCH + LISTED)    # 已生效退市不更新
    ic = json.loads((proj.jobdir / "init_complete.json").read_text(encoding="utf-8"))
    assert ic["universe_sha256"] == proj.pool_sha and ic["run_id"] == proj.last_run().name
    t = proj.txn()
    assert t["state"] == "closed" and t["mode"] == "init"
    assert all(t["groups"][g] == "new_complete" for g in BENCH + LISTED)
    assert t["groups"]["DDD"] == "not_in_list"
    L = proj.latest()
    assert L["d_ref"] == D0 and L["universe_sha256"] == proj.pool_sha and L["corporate_actions_sha256"] == sha(CA_BYTES)
    assert proj.status() == {"AAA": ("ok", D0), "BBB": ("ok", D0), "CCC": ("ok", D0), "DDD": ("delisted", None),
                             "EEE": ("ok", D0)}
    assert proj.formal()["stocks_latest.json"] == (proj.last_run() / "staging" / "stocks_latest.json").read_bytes()
    log = proj.formal()["stocks_log.csv"].decode("utf-8")
    assert log.splitlines()[0] == LOG_HEADER and len(log.splitlines()) == 6
    proj.advance(D1)
    proj.calls_file.unlink()
    assert proj.run() == J.EXIT_OK
    assert proj.txn()["mode"] == "incremental"
    assert proj.latest()["d_ref"] == D1
    assert {(r["date"], r["ticker"], r["status"]) for r in proj.log_rows()} == \
        {(D0, t, "ok") for t in LISTED} | {(D1, t, "ok") for t in LISTED} | {("", "DDD", "delisted")}


def test_3_2_runs_csv_records_steps(ready):
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    steps = [r["step"] for r in ready.rows()]
    for s in ("lock", "writer_check", "gate", "paths", "universe", "mode", "backup", "txn_open", "update", "judge",
              "txn_close", "compute", "verify", "log", "promote", "done"):
        assert s in steps, s
    assert steps[-1] == "done" and ready.rows()[-1]["result"] == "ok"


def test_3_1_init_state_guards(proj):
    """日常增量要求 init_complete.json；初始化完成后 --init 拒绝运行。两者都不建运行目录、不开事务。"""
    assert proj.run() == J.EXIT_INIT_STATE
    assert proj.run_dirs() == [] and not proj.txn_path.exists() and proj.calls() == []
    proj.ready()
    txn = proj.txn_path.read_bytes()
    n = len(proj.run_dirs())
    assert proj.run(init=True) == J.EXIT_INIT_STATE
    assert proj.txn_path.read_bytes() == txn and len(proj.run_dirs()) == n and proj.calls() == []


def test_3_2_update_plan_explicit_paths(ready):
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    plan = json.loads((ready.last_run() / "plan.json").read_text(encoding="utf-8"))
    assert Path(plan["store"]).resolve() == ready.store.resolve()
    assert Path(plan["universe"]).resolve() == (ready.root / "stocks" / "universe_v1.csv").resolve()
    assert plan["mode"] == "incremental" and plan["skip"] == []


# ================================================================ 继承：两锁与握手、作业对象、旧写入者
def test_7_9_two_stocks_jobs_second_exits_immediately(ready):
    marker, release = ready.tmp / "upd_started", ready.tmp / "release"
    ready.advance(D1)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "marker", "path": str(marker)},
                                                 {"op": "wait_file", "path": str(release)}]}})
    first = ready.spawn()
    try:
        assert wait_for(marker), "第一个 stocks_job 未进入更新"
        t0 = time.monotonic()
        assert ready.run() == J.EXIT_LOCK_BUSY
        assert time.monotonic() - t0 < 5
    finally:
        release.write_text("go")
        out = first.communicate(timeout=180)[0]
    assert first.returncode == 0, out.decode("utf-8", "replace")


def update_launcher_cmd(root, lockp, plan):
    """按正式调用方 tools/stocks_job.py 的方式组装命令：Linux 末尾附包装进程 PID（这里的包装进程就是 pytest 进程）。"""
    cmd = [sys.executable, str(J.UPDATE_LAUNCHER), str(root), str(lockp), str(plan)]
    if sys.platform.startswith("linux"):
        cmd.append(str(os.getpid()))
    return cmd


def test_3_2_launcher_exits_immediately_when_writer_lock_held(ready):
    lockp = ready.jobdir / "stocks_store_writer.lock"
    holder = OsLock(lockp)
    try:
        before = ready.managed()
        t0 = time.monotonic()
        p = subprocess.run(update_launcher_cmd(ready.root, lockp, ready.tmp / "none.json"),
                           input=b"GO\n", capture_output=True, timeout=30,
                           env={**ready.env, "PYTHONIOENCODING": "utf-8"})
        assert time.monotonic() - t0 < 10 and p.returncode != 0 and b"LOCKED" not in p.stdout
        # 修复 R4：退出码 3 + 锁被占用的报错，证明走到了取锁路径，而不是在参数校验（退出 6）提前退出。
        err = p.stderr.decode("utf-8")
        assert p.returncode == 3, err
        assert "已被其他进程持有" in err and "包装进程" not in err
        assert ready.managed() == before and ready.calls() == []
    finally:
        holder.release()


@pytest.mark.parametrize("reply", [None, b"NO\n"], ids=["eof", "other"])
def test_3_2_launcher_exits_on_eof_or_other(ready, reply):
    lockp = ready.jobdir / "stocks_store_writer.lock"
    before = ready.managed()
    p = subprocess.Popen(update_launcher_cmd(ready.root, lockp, ready.tmp / "none.json"),
                         stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ready.env)
    assert p.stdout.readline().strip() == b"LOCKED"
    if reply:
        p.stdin.write(reply); p.stdin.flush()
    p.stdin.close()
    p.wait(timeout=30)
    assert p.returncode != 0 and ready.managed() == before and ready.calls() == []


def test_3_2_kill_wrapper_kills_update_child_next_run_recovers(ready):
    orig = ready.managed()
    marker = ready.tmp / "upd_pid"
    ready.advance(D1)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                                 {"op": "marker", "path": str(marker)}, {"op": "sleep", "s": 120}]}})
    w = ready.spawn()
    assert wait_for(marker), "更新替身未启动"
    child = int(marker.read_text())
    w.kill(); w.wait(timeout=30)
    cgroup_cleanup_after_wrapper_killed(child)     # POSIX：测试代替 systemd cgroup 清理；Windows：作业对象自动
    assert pid_gone(child), "包装进程结束后更新子进程仍存活"
    a = ready.txn()
    assert a["state"] == "open"
    ready.set_control()
    assert ready.run() == J.EXIT_OK
    b = ready.last_run()
    assert (b / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]
    g = ready.rows("gate")[0]
    assert g["result"] == "recovered" and a["run_id"] in g["detail"] and g["detail"].startswith("recovered=SPY")


def test_r2_f1_kill_wrapper_update_child_dies_without_cgroup(ready):
    """修复 R2 F1：只结束包装进程、不做任何外部清理（不调用 cgroup 替身），更新子进程须随之结束
    （Windows：作业对象 KILL_ON_JOB_CLOSE；Linux：启动脚本的 PR_SET_PDEATHSIG）。修复前 Linux 上子进程睡满 120 秒。"""
    marker = ready.tmp / "upd_pid"
    ready.advance(D1)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "marker", "path": str(marker)}, {"op": "sleep", "s": 120}]}})
    w = ready.spawn()
    assert wait_for(marker), "更新替身未启动"
    child = int(marker.read_text())
    w.kill(); w.wait(timeout=30)
    try:
        assert pid_gone(child), "包装进程被杀后更新子进程仍存活（未随包装进程结束）"
    finally:
        cgroup_cleanup_after_wrapper_killed(child)     # 仅防失败时遗留进程；成功路径下组已不存在
    assert ready.txn()["state"] == "open"


def test_3_2_old_writer_alive_stops_without_touching(ready):
    txn = ready.txn_path.read_bytes()
    managed, dirs, formal = ready.managed(), ready.run_dirs(), ready.formal()
    lockp = ready.jobdir / "stocks_store_writer.lock"
    holder = subprocess.Popen([sys.executable, "-c", HOLDER_SCRIPT, str(lockp)], stdout=subprocess.PIPE)
    try:
        assert holder.stdout.readline().strip() == b"READY"
        assert ready.run() == J.EXIT_OLD_WRITER
    finally:
        holder.kill(); holder.wait()
    assert ready.txn_path.read_bytes() == txn and ready.managed() == managed
    assert ready.run_dirs() == dirs and ready.formal() == formal


# ================================================================ 继承：三种握手结局与总时限
def _launcher(proj, name, body):
    f = proj.tmp / name
    pidf = proj.tmp / (name + ".pid")
    f.write_text(f"import os,sys,time\nopen(r'{pidf}','w').write(str(os.getpid()))\n{body}\n", encoding="utf-8")
    return f, pidf


def test_3_2_total_timeout_before_locked_is_alarm(ready):
    f, pidf = _launcher(ready, "silent.py", "time.sleep(10)")
    t0 = time.monotonic()
    assert ready.run(update_launcher=f, locked_timeout_s=5.0, update_timeout_s=0.3) == J.EXIT_UPDATE
    assert time.monotonic() - t0 < 5
    r = ready.rows("update")[-1]
    assert r["result"] == "alarm" and r["detail"].startswith("timeout:update")
    assert ready.txn()["state"] == "open"
    assert wait_for(pidf, 5) and pid_gone(int(pidf.read_text()))


def test_3_2_locked_timeout_before_total_is_stop(ready):
    f, pidf = _launcher(ready, "silent.py", "time.sleep(10)")
    assert ready.run(update_launcher=f, locked_timeout_s=1.0, update_timeout_s=30.0) == J.EXIT_UPDATE
    r = ready.rows("update")[-1]
    assert r["result"] == "stop" and "未在 1 秒内报告 LOCKED" in r["detail"] and "timeout:update" not in r["detail"]
    assert ready.txn()["state"] == "open"


def test_3_2_eof_before_locked_is_stop(ready):
    f, _ = _launcher(ready, "quits.py", "sys.exit(7)")
    assert ready.run(update_launcher=f, locked_timeout_s=60.0) == J.EXIT_UPDATE
    r = ready.rows("update")[-1]
    assert r["result"] == "stop" and "更新子进程在报告 LOCKED 前退出" in r["detail"]
    assert ready.txn()["state"] == "open"


def _probe_before_job_close(monkeypatch, pidfiles):
    seen = {}
    orig = J._archive

    def probe(ctx):
        seen["gone"] = [pid_gone(int(f.read_text()), 0.5) for f in pidfiles]
        return orig(ctx)
    monkeypatch.setattr(J, "_archive", probe)
    return seen


def test_7_6_update_total_timeout_kills_whole_job(ready, monkeypatch):
    orig = ready.managed()
    child, gp = ready.tmp / "upd_child.pid", ready.tmp / "upd_gc.pid"
    ready.advance(D1)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                                 {"op": "spawn_sleeper", "path": str(gp)},
                                                 {"op": "marker", "path": str(child)}, {"op": "sleep", "s": 60}]}})
    formal = ready.formal()
    seen = _probe_before_job_close(monkeypatch, [child, gp])
    rc = ready.run(update_timeout_s=12.0)
    monkeypatch.undo()
    assert rc == J.EXIT_UPDATE and seen["gone"] == [True, True]
    r = ready.rows("update")[-1]
    assert r["result"] == "alarm" and r["detail"].startswith("timeout:update")
    assert ready.txn()["state"] == "open" and ready.formal() == formal
    ready.set_control()
    assert ready.run() == J.EXIT_OK
    assert ready.rows("gate")[0]["result"] == "recovered"
    assert (ready.last_run() / "store_before" / "aggs" / "SPY.csv").read_bytes() == orig["aggs/SPY.csv"]


def test_7_6_compute_total_timeout_kills_whole_job(ready, monkeypatch):
    gp = ready.tmp / "cmp_gc.pid"
    ready.advance(D1)
    ready.set_control(compute={"sleeper": str(gp), "sleep": 40})
    formal = ready.formal()
    child = Path(str(gp) + ".child")
    seen = _probe_before_job_close(monkeypatch, [child, gp])
    t0 = time.monotonic()
    rc = ready.run(compute_timeout_s=6.0)
    monkeypatch.undo()
    assert rc == J.EXIT_COMPUTE and seen["gone"] == [True, True] and time.monotonic() - t0 < 60
    r = ready.rows("compute")[-1]
    assert r["result"] == "alarm" and r["detail"].startswith("timeout:compute")
    assert ready.formal() == formal


def test_3_2_default_timeouts(proj):
    o = proj.opts()
    assert o.update_timeout_s == 1800 and o.compute_timeout_s == 600


# ================================================================ 3.2 第 3 项 / 7.9：正向成功判定
D_HALF = "2026-10-26"            # 只前进 1 个交易日：未成功的组保持旧日期而不变成 stale


def _advance_half(p):
    p.advance(D_HALF)


def test_7_9_missing_success_entry_not_released(ready):
    """退出码 0 + 新日志 + 某组没有失败条目但也缺成功条目 → 该组不放行（恢复为旧组，计算读旧组）。"""
    orig = ready.managed()
    _advance_half(ready)
    ready.set_control(post={"log_delete": ["AAA"]})
    assert ready.run() == J.EXIT_PARTIAL
    t = ready.txn()
    assert t["groups"]["AAA"] == "restored" and "AAA" in t["failed"] and t["groups"]["BBB"] == "new_complete"
    assert ready.managed()["aggs/AAA.csv"] == orig["aggs/AAA.csv"]
    assert ready.status()["AAA"] == ("ok", D0) and ready.status()["BBB"] == ("ok", D_HALF)


@pytest.mark.parametrize("msg", ["雅虎无数据", "中止：与已有数据没有重叠日，无法核对，未写入", "跳过：已完成", "至",
                                 "失败：替身"], ids=range(5))
def test_3_2_non_success_messages_restore(ready, msg):
    orig = ready.managed()
    _advance_half(ready)
    ready.set_control(post={"log_set": {"AAA": msg}})
    assert ready.run() == J.EXIT_PARTIAL
    assert ready.txn()["groups"]["AAA"] == "restored" and ready.managed()["aggs/AAA.csv"] == orig["aggs/AAA.csv"]


@pytest.mark.parametrize("kind", ["splits", "dividends"])
def test_3_2_action_failure_entry_restores(ready, kind):
    orig = ready.managed()
    _advance_half(ready)
    ready.set_control(post={"log_set": {f"BBB_{kind}": "失败，保留旧文件：HTTPError"}})
    assert ready.run() == J.EXIT_PARTIAL
    assert ready.txn()["groups"]["BBB"] == "restored" and ready.managed()["aggs/BBB.csv"] == orig["aggs/BBB.csv"]


def test_7_9_nonzero_exit_nothing_released_spy_invalid(ready):
    """非 0 退出 → 全部组不算成功；SPY 组因此不是有效组 → 不计算不提升，alarm / spy_unavailable。"""
    orig, formal = ready.managed(), ready.formal()
    _advance_half(ready)
    ready.set_control(post={"exit_code": 3})
    assert ready.run() == J.EXIT_SPY
    assert ready.managed() == orig and ready.formal() == formal
    assert set(ready.txn()["groups"][g] for g in BENCH + LISTED) == {"restored"}
    r = ready.rows("spy")[-1]
    assert r["result"] == "alarm" and "spy_unavailable" in r["detail"]
    assert not (ready.last_run() / "staging").exists()


def test_3_2_log_not_newly_written_restores(ready):
    orig, formal = ready.managed(), ready.formal()
    _advance_half(ready)
    ready.set_control(post={"log_restore": True})
    assert ready.run() == J.EXIT_SPY
    assert ready.managed() == orig and ready.formal() == formal


def test_7_9_spy_update_failure_no_compute_no_promote(ready):
    formal = ready.formal()
    _advance_half(ready)
    ready.set_control(yahoo={"tickers": {"SPY": {"raise": "替身 SPY 失败"}}})
    assert ready.run() == J.EXIT_SPY
    assert ready.formal() == formal and not (ready.last_run() / "staging").exists()
    t = ready.txn()
    assert t["state"] == "closed" and t["groups"]["SPY"] == "unchanged_old" and "SPY" in t["failed"]
    assert t["groups"]["AAA"] == "new_complete"


def test_3_1_incremental_spy_missing_before_update_stops(ready):
    (ready.store / "aggs" / "SPY.csv").unlink()
    formal = ready.formal()
    assert ready.run() == J.EXIT_SPY
    assert ready.calls() == [] and ready.formal() == formal
    assert any("spy_unavailable" in r["detail"] and r["result"] == "alarm" for r in ready.runs_rows())


# ================================================================ 7.12 三文件组部分写入
def test_7_12_partial_group_write_then_failure_restored_compute_reads_old(ready):
    orig = ready.managed()
    _advance_half(ready)
    ready.set_control(yahoo={"actions": {"AAA": [{"op": "write", "rel": "aggs/AAA.csv", "text": "partial\n"},
                                                 {"op": "write", "rel": "dividends/AAA.csv", "text": "x\n"},
                                                 {"op": "raise"}]}})
    assert ready.run() == J.EXIT_PARTIAL
    assert ready.txn()["groups"]["AAA"] == "restored"
    m = ready.managed()
    for k in ("aggs", "splits", "dividends"):
        assert m[f"{k}/AAA.csv"] == orig[f"{k}/AAA.csv"]
    assert ready.status()["AAA"] == ("ok", D0)
    j = ready.rows("judge")[0]
    assert "AAA" in j["detail"]


def test_3_2_child_dies_midway_all_restored(ready):
    orig, formal = ready.managed(), ready.formal()
    _advance_half(ready)
    ready.set_control(yahoo={"actions": {"BBB": [{"op": "write", "rel": "aggs/BBB.csv", "text": "partial\n"},
                                                 {"op": "exit", "code": 1}]}})
    assert ready.run() == J.EXIT_SPY
    assert ready.managed() == orig and ready.formal() == formal


def test_3_2_group_outside_update_list_changed_is_restored(ready):
    """不在更新列表中的组（已生效退市 DDD）被写入 → 恢复（原本不存在 → 移入 store_partial/）。"""
    _advance_half(ready)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "write", "rel": "aggs/DDD.csv", "text": "stray\n"}]}})
    assert ready.run() == J.EXIT_OK
    assert not (ready.store / "aggs" / "DDD.csv").exists()
    assert (ready.last_run() / "store_partial" / "aggs" / "DDD.csv").read_text() == "stray\n"
    assert ready.txn()["groups"]["DDD"] == "restored"


# ================================================================ 7.9 / 7.11 初始化分支
def test_7_11_first_spy_failure_stops_then_resume(proj):
    proj.set_control(yahoo={"tickers": {"SPY": {"empty": True}}})
    assert proj.run(init=True) == J.EXIT_SPY
    assert proj.calls() == ["SPY"]                                        # 不下载其他代码
    assert not (proj.jobdir / "init_complete.json").exists()
    assert proj.formal() == {"stocks_latest.json": None, "stocks_log.csv": None}
    assert all(v is None for v in proj.managed().values())
    assert proj.txn()["state"] == "closed"
    proj.set_control()
    assert proj.run(init=True) == J.EXIT_OK
    assert (proj.jobdir / "init_complete.json").exists() and proj.calls()[1] == "SPY"


def test_7_10_init_partial_then_resume_only_missing(proj):
    """SPY 首轮成功、其他股票失败 → 续做时跳过 SPY（仍为有效组）并只补未完成组，已完成组字节不变。"""
    proj.set_control(yahoo={"tickers": {"AAA": {"raise": "替身"}}})
    assert proj.run(init=True) == J.EXIT_OK
    assert not (proj.jobdir / "init_complete.json").exists()
    assert proj.status()["AAA"] == ("stale", None)
    before = proj.managed()
    proj.calls_file.unlink()
    proj.set_control()
    assert proj.run(init=True) == J.EXIT_OK
    assert proj.calls() == ["AAA"]
    after = proj.managed()
    for rel, b in before.items():
        if "/AAA." not in rel:
            assert after[rel] == b, rel
    t = proj.txn()
    assert t["groups"]["SPY"] == "skipped_complete" and t["groups"]["AAA"] == "new_complete"
    assert (proj.jobdir / "init_complete.json").exists()
    assert proj.status()["AAA"] == ("ok", D0)


def test_init_skipped_group_tampered_is_redownloaded(proj):
    proj.set_control(yahoo={"tickers": {"AAA": {"raise": "替身"}}})
    assert proj.run(init=True) == J.EXIT_OK
    p = proj.store / "aggs" / "BBB.csv"
    p.write_bytes(p.read_bytes() + b"2026-10-24,1,1,1,1,1,,\n")         # 已完成组被改动 → 不再算已完成
    proj.calls_file.unlink()
    proj.set_control()
    assert proj.run(init=True) == J.EXIT_OK
    assert sorted(proj.calls()) == ["AAA", "BBB"]


def test_7_11_delisted_marker_judged_after_spy_obtained(tmp_path):
    p = SProj(tmp_path, pool=[pl("AAA", "信息技术", "XLK", "delisted", "2026-10-20"),
                              pl("BBB", "金融", "XLF", "delisted", "2026-11-30"), pl("CCC", "通信服务", None)])
    assert p.run(init=True) == J.EXIT_OK
    assert "AAA" not in p.calls() and "BBB" in p.calls()
    assert p.status()["AAA"] == ("delisted", None) and p.status()["BBB"] == ("ok", D0)
    assert (p.jobdir / "init_complete.json").exists()


def test_7_10_delisting_crossing_round(ready):
    """SPY 日期推进跨过退市生效日的那一轮：更新一次、输出 delisted；下一轮不再更新。"""
    ready.set_pool([pl("AAA", "信息技术", "XLK", "delisted", "2026-10-27")] + POOL[1:])
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    assert "AAA" in ready.calls()
    a = [s for s in ready.latest()["stocks"] if s["ticker"] == "AAA"][0]
    assert a["status"] == "delisted" and a["status_date"] == "2026-10-27" and a["close"] is None
    ready.calls_file.unlink()
    assert ready.run() == J.EXIT_OK
    assert "AAA" not in ready.calls()


# ================================================================ 7.9 池登记与版本
def test_7_9_unapproved_pool_change_stops(ready):
    managed, formal, dirs = ready.managed(), ready.formal(), ready.run_dirs()
    pool = ready.root / "stocks" / "universe_v1.csv"
    pool.write_bytes(pool.read_bytes().replace(b"AAA Corp.", b"AAA Inc."))      # 未重新登记哈希
    assert ready.run() == J.EXIT_UNIVERSE
    assert ready.managed() == managed and ready.formal() == formal and ready.run_dirs() == dirs
    assert ready.calls() == []
    assert any(r["step"] == "universe" and r["result"] == "stop" for r in ready.runs_rows())


def test_7_9_unregistered_ca_change_stops(ready):
    (ready.root / "stocks" / "corporate_actions.csv").write_bytes(CA_BYTES.replace(b"\n", b"\r\n"))
    assert ready.run() == J.EXIT_UNIVERSE
    assert ready.calls() == []


def test_7_9_invalid_pool_with_matching_hash_stops(tmp_path):
    p = SProj(tmp_path, pool=[pl("AAA", "信息技术", "XLK"), pl("AAA", "信息技术", "XLK")])    # 重复 ticker
    assert p.run(init=True) == J.EXIT_UNIVERSE and p.calls() == []


def test_7_9_pool_version_upgrade_old_not_read(ready):
    v2 = [pl("AAA", "信息技术", "XLK"), pl("BBB", "金融", "XLF"), pl("CCC", "通信服务", None), pl("EEE", "工业", "XLI")]
    ready.set_pool(v2, name="universe_v2.csv")
    (ready.root / "stocks" / "universe_v1.csv").write_bytes(b"garbage,not,a,pool\n\xff")
    ready.advance(D1)
    assert ready.run(universe_rel="stocks/universe_v2.csv", universe_version="v2") == J.EXIT_OK
    L = ready.latest()
    assert L["universe_version"] == "v2" and L["universe_sha256"] == ready.pool_sha
    assert [s["ticker"] for s in L["stocks"]] == ["AAA", "BBB", "CCC", "EEE"]


# ================================================================ 3.2 适配：暂存输出核验
@pytest.mark.parametrize("m", ["schema", "drop_ticker", "dup_ticker", "universe_sha", "ca_sha", "version", "d_ref",
                               "attr", "extra_key", "summary", "notok_nonnull", "delisted_as_ok", "log_mismatch",
                               "log_extra"])
def test_3_2_staging_verification_rejects(ready, m):
    formal = ready.formal()
    ready.advance(D1)
    ready.set_control(compute={"mutate": m})
    assert ready.run() == J.EXIT_VERIFY
    assert ready.formal() == formal


@pytest.mark.parametrize(("n", "temp", "drop_n"), [
    (252, 0, True), (True, None, False), (False, None, False), ("252", 0, False),
    (252.5, 0, False), (None, None, False), (-1, None, False), (757, 0, False),
    (756, None, False), (251, 0, False),
])
def test_staging_temp_window_rejected_before_log_and_promote(ready, n, temp, drop_n):
    formal = ready.formal()
    ready.advance(D1)
    ready.set_control(compute={"mutate": "temp_window", "n": n, "temp": temp, "drop_n": drop_n})
    assert ready.run() == J.EXIT_VERIFY
    assert ready.formal() == formal
    assert not ready.rows("log") and not ready.rows("promote")


@pytest.mark.parametrize(("n", "temp"), [
    (0, None), (251, None), (252, None), (755, None), (252, 0), (755, 0), (756, 0),
])
def test_staging_temp_window_valid_pairs(ready, n, temp):
    ready.advance(D1)
    ready.set_control(compute={"mutate": "temp_window", "n": n, "temp": temp})
    assert ready.run() == J.EXIT_OK
    latest = json.loads(ready.formal()["stocks_latest.json"])
    assert latest["schema"] == "mw-stocks-latest/2"
    row = next(s for s in latest["stocks"] if s["status"] == "ok")
    assert (row["temp_window_n"], row["temp_score"]) == (n, temp)
    assert all(s["temp_window_n"] is None for s in latest["stocks"] if s["status"] != "ok")


def test_staging_non_ok_temp_window_must_be_null(ready):
    formal = ready.formal()
    ready.advance(D1)
    ready.set_control(compute={"mutate": "temp_window", "status": "delisted", "n": 0, "temp": None})
    assert ready.run() == J.EXIT_VERIFY
    assert ready.formal() == formal
    assert not ready.rows("log") and not ready.rows("promote")


def test_3_2_compute_child_isolated_minimal_env(ready):
    ready.env.update({"WX_STORE": str(ready.tmp / "x"), "STOCKS_FOO": "1", "POLYGON_API_KEY": "dummy-not-a-key",
                      "PYTHONPATH": str(ready.tmp / "evil")})
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    d = json.loads(ready.diag_file.read_text(encoding="utf-8"))
    env = d["env"]
    assert d["isolated"] == 1 and d["nobytecode"] == 1
    assert "PYTHONPATH" not in env and not any(k.upper().startswith("WX_") for k in env)
    assert not any(J.is_secret_env(k, v) for k, v in env.items())
    assert {k for k in env if k.startswith("STOCKS_")} == {"STOCKS_STORE", "STOCKS_OUT", "STOCKS_UNIVERSE",
                                                         "STOCKS_UNIVERSE_VERSION", "STOCKS_CA"}
    allowed = set(J.SYSTEM_ENV) | {"STOCKS_STORE", "STOCKS_OUT", "STOCKS_UNIVERSE", "STOCKS_UNIVERSE_VERSION", "STOCKS_CA"}
    # 修复 R2 F2（白名单变更，PM 卡指定）：POSIX 上包装器显式设 LC_ALL=C.UTF-8，子进程不得再出现 PEP 538 写入的
    # LC_CTYPE；Windows 不设 LC_ALL（白名单不变）。
    if os.name == "nt":
        assert "LC_ALL" not in env
    else:
        assert env.get("LC_ALL") == "C.UTF-8" and "LC_CTYPE" not in env
        allowed |= {"LC_ALL"}
    assert {k.upper() for k in env} <= allowed | {"PYTHONIOENCODING"}
    assert Path(env["STOCKS_STORE"]).resolve() == ready.store.resolve()
    assert Path(env["STOCKS_OUT"]).resolve() == (ready.last_run() / "staging").resolve()


def test_r2_f2_locale_env_posix_only():
    """修复 R2 F2：计算子进程的区域变量只在 POSIX 上显式设定，值固定；Windows 为空（白名单不变）。"""
    assert J._locale_env(posix=True) == {"LC_ALL": "C.UTF-8"}
    assert J._locale_env(posix=False) == {}


# ================================================================ 继承：正式日志只追加与三元组去重
def test_3_2_same_day_rerun_log_unchanged(ready):
    """同日重跑（周末 / 节假日无新数据）：日志不变；状态不误判 stale。"""
    log, st = ready.formal()["stocks_log.csv"], ready.status()
    assert ready.run() == J.EXIT_OK
    assert ready.formal()["stocks_log.csv"] == log and ready.status() == st
    assert ready.rows("log")[0]["detail"].startswith("追加 0 行")


def test_3_2_new_rows_prefix_unchanged(ready):
    old = ready.formal()["stocks_log.csv"]
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    new = ready.formal()["stocks_log.csv"]
    assert new.startswith(old) and len(new.decode("utf-8").splitlines()) == len(old.decode("utf-8").splitlines()) + 4


def test_3_2_truncated_last_line_stops(ready):
    p = ready.site / "stocks_log.csv"
    p.write_bytes(p.read_bytes().rstrip(b"\n"))
    latest = ready.formal()["stocks_latest.json"]
    ready.advance(D1)
    assert ready.run() == J.EXIT_LOG and ready.formal()["stocks_latest.json"] == latest


def test_3_2_header_mismatch_stops(ready):
    p = ready.site / "stocks_log.csv"
    b = p.read_bytes()
    p.write_bytes(b.replace(b"logged_at,", b"logged,", 1))
    ready.advance(D1)
    assert ready.run() == J.EXIT_LOG


def test_3_2_formal_log_missing_in_incremental_stops(ready):
    (ready.site / "stocks_log.csv").unlink()
    ready.advance(D1)
    assert ready.run() == J.EXIT_LOG and not (ready.site / "stocks_log.csv").exists()


def test_7_10_log_ok_stale_ok_third_not_appended(ready):
    ready.advance(D1)
    ready.set_control(yahoo={"tickers": {"AAA": {"end": D0}}})
    assert ready.run() == J.EXIT_OK
    assert ready.status()["AAA"] == ("stale", None)
    # 第三轮：SPY 最新日回到 10-27（STORE 中截掉之后的行，替身也只给到 10-27）→ AAA 滞后 < 5，恢复 ok（同一记录日）
    p = ready.store / "aggs" / "SPY.csv"
    lines = p.read_text(encoding="utf-8").splitlines(keepends=True)
    p.write_text("".join(ln for ln in lines if ln[:10] <= "2026-10-27" or ln.startswith("date")), encoding="utf-8")
    ready.set_control(yahoo={"tickers": {"AAA": {"end": D0}, "SPY": {"end": "2026-10-27"}}})
    assert ready.run() == J.EXIT_OK
    assert ready.status()["AAA"] == ("ok", D0)
    aaa = [(r["date"], r["status"]) for r in ready.log_rows() if r["ticker"] == "AAA"]
    assert aaa == [(D0, "ok"), ("", "stale")]


def test_3_2_stale_row_null_status_date_and_delisted_row(ready):
    ready.advance(D1)
    ready.set_control(yahoo={"tickers": {"EEE": {"end": D0}}})
    assert ready.run() == J.EXIT_OK
    s = {x["ticker"]: x for x in ready.latest()["stocks"]}
    assert s["EEE"]["status"] == "stale" and s["EEE"]["status_date"] is None
    assert s["DDD"]["status"] == "delisted" and s["DDD"]["status_date"] == "2020-01-02"


# ================================================================ 继承：原子提升与归档
def test_3_2_promote_failure_keeps_formal_latest(ready, monkeypatch):
    latest = ready.formal()["stocks_latest.json"]
    real = J.atomic_write_bytes

    def bad(path, data):
        if Path(path).name == "stocks_latest.json":
            raise OSError("注入：提升失败")
        return real(path, data)
    monkeypatch.setattr(J.common, "atomic_write_bytes", bad)
    ready.advance(D1)
    assert ready.run() == J.EXIT_PROMOTE
    assert ready.formal()["stocks_latest.json"] == latest


def test_3_2_archive_moves_old_runs(ready):
    runs = ready.jobdir / "runs"
    fakes = [f"20000101T0000{i:02d}_000000" for i in range(12)]
    for n in fakes:
        (runs / n).mkdir(); (runs / n / "f.txt").write_text(n)
    assert ready.run() == J.EXIT_OK
    names = {p.name for p in ready.run_dirs()}
    assert len(names) == 10 and fakes[0] not in names
    assert (ready.jobdir / "_old" / fakes[0] / "f.txt").read_text() == fakes[0]


# ================================================================ 继承：跨运行事务（全空基线、结构校验、quarantined）
def test_7_12_empty_store_first_write_interrupted_recovers_to_empty(proj):
    marker = proj.tmp / "upd_pid"
    proj.set_control(yahoo={"actions": {"SPY": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                                {"op": "marker", "path": str(marker)}, {"op": "sleep", "s": 120}]}})
    w = proj.spawn(init=True)
    assert wait_for(marker), "更新替身未启动"
    child = int(marker.read_text())
    w.kill(); w.wait(timeout=30)
    cgroup_cleanup_after_wrapper_killed(child)     # POSIX：测试代替 systemd cgroup 清理
    assert pid_gone(child)
    a = proj.txn()
    assert a["state"] == "open" and all(e["exists"] is False for e in a["files"])
    assert (proj.jobdir / "runs" / a["run_id"] / "store_before").is_dir()
    proj.set_control()
    assert proj.run(init=True) == J.EXIT_OK
    b = proj.last_run()
    g = proj.rows("gate")[0]
    assert g["result"] == "recovered" and g["detail"].startswith("recovered=SPY；")
    assert (proj.jobdir / "runs" / a["run_id"] / "store_partial" / "aggs" / "SPY.csv").read_text() == "partial\n"
    assert (b / "store_before").is_dir() and not any(x.is_file() for x in (b / "store_before").rglob("*"))
    assert (proj.jobdir / "init_complete.json").exists()


def test_3_2_quarantined_blocks_until_recovered(ready):
    _advance_half(ready)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "write", "rel": "aggs/SPY.csv", "text": "partial\n"},
                                                 {"op": "readonly", "rel": "aggs/SPY.csv"}, {"op": "raise"}]}})
    assert ready.run() == J.EXIT_RESTORE
    assert ready.txn()["state"] == "quarantined"
    ready.set_control()
    n = len(ready.run_dirs())
    assert ready.run() == J.EXIT_TXN_GATE and len(ready.run_dirs()) == n
    unlock_readonly(ready.store / "aggs" / "SPY.csv")
    assert ready.run() == J.EXIT_OK and ready.txn()["state"] == "closed"


@pytest.mark.parametrize("case", ["no_files", "no_tickers_spy", "state_enum", "schema", "unparseable"])
def test_3_2_gate_structure_invalid_stops_kept(ready, case):
    t = ready.txn()
    if case == "no_files":
        del t["files"]
    elif case == "no_tickers_spy":
        t["tickers"] = [x for x in t["tickers"] if x != "SPY"]
    elif case == "state_enum":
        t["state"] = "done"
    elif case == "schema":
        t["schema"] = "stocks-job-txn/9"
    bad = b"{not json" if case == "unparseable" else json.dumps(t).encode("utf-8")
    ready.txn_path.write_bytes(bad)
    formal = ready.formal()
    assert ready.run() == J.EXIT_TXN_GATE and ready.run() == J.EXIT_TXN_GATE
    assert ready.txn_path.read_bytes() == bad and ready.formal() == formal


def test_3_2_gate_backup_missing_quarantines(ready, monkeypatch):
    def boom(*a, **k):
        raise KeyboardInterrupt("注入中断")
    ready.advance(D1)
    with monkeypatch.context() as m:
        m.setattr(J, "_judge_groups", boom)
        with pytest.raises(KeyboardInterrupt):
            ready.run()
    a = ready.txn()
    assert a["state"] == "open"
    shutil.rmtree(ready.jobdir / "runs" / a["run_id"] / "store_before")
    assert ready.run() == J.EXIT_TXN_GATE and ready.txn()["state"] == "quarantined"


# ================================================================ 继承：脱敏与路径拒绝
MARK = "SYNTHxT05xSECRETx4410"


def test_3_2_secret_values_never_written(ready, capfd):
    ready.env["POLYGON_API_KEY"] = MARK
    ready.env["DB_CONNECTION"] = f"postgres://u:{MARK}2@localhost/x"
    ready.advance(D1)
    ready.set_control(yahoo={"actions": {"SPY": [{"op": "print_env", "names": ["POLYGON_API_KEY", "DB_CONNECTION"]}]}})
    assert ready.run() == J.EXIT_OK
    (ready.site / "stocks_log.csv").write_bytes(ready.formal()["stocks_log.csv"].rstrip(b"\n"))
    assert ready.run() == J.EXIT_LOG
    err = capfd.readouterr().err
    assert MARK not in err
    outs = [r / "update_output.txt" for r in ready.run_dirs() if (r / "update_output.txt").exists()]
    assert any(b"<env:POLYGON_API_KEY>" in o.read_bytes() for o in outs)
    for f in all_data_files(ready):
        assert MARK.encode() not in f.read_bytes(), f


def test_3_2_secret_in_store_path_refuses(ready, capfd):
    frag = ready.tmp.name
    ready.env["STOCKSJOB_PATH_API_KEY"] = frag
    managed, formal, dirs = ready.managed(), ready.formal(), ready.run_dirs()
    txn = ready.txn_path.read_bytes()
    n_before = len((ready.jobdir / "runs.csv").read_text(encoding="utf-8"))
    assert ready.run() == J.EXIT_PATH_SECRET
    assert ready.managed() == managed and ready.formal() == formal and ready.run_dirs() == dirs
    assert ready.txn_path.read_bytes() == txn and ready.calls() == []
    rows = [r for r in ready.runs_rows() if r["detail"].startswith("path_contains_secret:")]
    assert rows and rows[-1]["detail"] == "path_contains_secret:STOCKSJOB_PATH_API_KEY"
    # 只看被拒绝这一轮新写的记录（此前初始化轮写入路径时该变量尚不存在）
    assert frag not in (ready.jobdir / "runs.csv").read_text(encoding="utf-8")[n_before:]
    assert frag not in capfd.readouterr().err


def test_3_2_internal_error_recorded_and_redacted(ready, monkeypatch, capfd):
    ready.env["POLYGON_API_KEY"] = MARK
    formal = ready.formal()

    def bad(*a, **k):
        raise OSError(f"磁盘错误 {MARK}")
    monkeypatch.setattr(J, "_append_log", bad)
    ready.advance(D1)
    assert ready.run() == J.EXIT_INTERNAL
    run = ready.last_run()
    alarm = [r for r in ready.rows(run=run.name) if r["result"] == "alarm"]
    assert len(alarm) == 1 and "<env:POLYGON_API_KEY>" in alarm[0]["detail"]
    tb = (run / "internal_error.txt").read_text(encoding="utf-8")
    assert "Traceback" in tb and MARK not in tb
    assert MARK not in capfd.readouterr().err and ready.formal() == formal


def test_3_2_secret_rules_shared_with_wx_job():
    import wx_job as W
    assert J.is_secret_env is W.is_secret_env and J.SECRET_NAME is W.SECRET_NAME


# ================================================================ 3.2 第 8 项 / 7.9：与 wx_job 并行（正对照）、不读 wx STORE
def test_7_9_runs_concurrently_with_wx_job(tmp_path):
    import test_wx_job as WXT
    (tmp_path / "wxside").mkdir()
    (tmp_path / "stside").mkdir()
    wx = WXT.Proj(tmp_path / "wxside")
    st = SProj(tmp_path / "stside").ready()
    # ① wx_job 占用全部 wx 锁（更新进行中）时 stocks_job 完整运行
    marker, release = wx.tmp / "wx_started", wx.tmp / "wx_release"
    wx.set_control(update={"actions": [{"op": "marker", "path": str(marker)},
                                       {"op": "wait_file", "path": str(release)}, {"op": "append_day"}]})
    first = wx.cli()
    try:
        assert wait_for(marker), "wx_job 未进入更新"
        st.advance(D1)
        assert st.run() == J.EXIT_OK
    finally:
        release.write_text("go")
        out = first.communicate(timeout=180)[0]
    assert first.returncode == 0, out.decode("utf-8", "replace")
    # ② stocks_job 占用其锁时 wx_job 完整运行
    m2, r2 = st.tmp / "st_started", st.tmp / "st_release"
    st.set_control(yahoo={"actions": {"SPY": [{"op": "marker", "path": str(m2)}, {"op": "wait_file", "path": str(r2)}]}})
    sp = st.spawn()
    try:
        assert wait_for(m2), "stocks_job 未进入更新"
        wx.set_control()
        assert wx.run() == WXT.J.EXIT_OK
    finally:
        r2.write_text("go")
        out = sp.communicate(timeout=180)[0]
    assert sp.returncode == 0, out.decode("utf-8", "replace")


def test_7_9_wx_store_nonexistent_full_flow(proj):
    nowhere = proj.tmp / "no_such_wx"
    proj.env.update({"WX_STORE": str(nowhere / "store"), "WX_SEED_MERGED": str(nowhere / "seed"),
                     "WX_SEED_TV": str(nowhere / "tv"), "WX_CA": str(nowhere / "ca.csv")})
    assert proj.run(init=True) == J.EXIT_OK
    proj.advance(D1)
    assert proj.run() == J.EXIT_OK
    assert proj.latest()["d_ref"] == D1
    assert not nowhere.exists()


# ================================================================ 迁移实现 1（docs/tasks/迁移_实现1卡.md；迁移设计 v5 §6.3、§6.4）
def test_m1_compute_child_inherits_tz_logged_at(ready):
    """静态清单 PM 处置第 2 条：计算子进程白名单只多传 TZ；真实 stocks.compute 的 logged_at（无时区本地时间）
    按该时区写出。JST-9 = UTC+9，与 Windows 本机（UTC−7）及常见 Linux 主机（UTC）都不同；期望值按固定偏移独立计算。"""
    import datetime as _dt
    ready.env["TZ"] = "JST-9"
    old = ready.formal()["stocks_log.csv"]
    ready.advance(D1)
    t0 = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))).replace(tzinfo=None)
    assert ready.run() == J.EXIT_OK
    t1 = _dt.datetime.now(_dt.timezone(_dt.timedelta(hours=9))).replace(tzinfo=None)
    env = json.loads(ready.diag_file.read_text(encoding="utf-8"))["env"]
    assert env.get("TZ") == "JST-9"
    new = ready.formal()["stocks_log.csv"][len(old):].decode("utf-8")
    stamps = {_dt.datetime.fromisoformat(ln.split(",")[0]) for ln in new.splitlines() if ln}
    assert len(stamps) == 1
    s = stamps.pop()
    assert t0.replace(microsecond=0) - _dt.timedelta(seconds=1) <= s <= t1 + _dt.timedelta(seconds=1)


def test_m1_formal_log_mixed_eol_prefix_kept_and_appendable(ready):
    """§6.3：stocks_log 已有字节（前缀）不变；含他平台行尾（CRLF 与 LF 混合）的日志仍可解析并继续追加。"""
    p = ready.site / "stocks_log.csv"
    lines = p.read_bytes().split(b"\n")
    assert lines[-1] == b"" and len(lines) > 3
    p.write_bytes(b"".join(ln + (b"\r\n" if i % 2 else b"\n") for i, ln in enumerate(lines[:-1])))
    b0 = p.read_bytes()
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    b1 = p.read_bytes()
    assert b1[:len(b0)] == b0 and len(b1) > len(b0)
    rows = ready.log_rows()
    assert all(None not in r and not any(v.endswith("\r") for v in r.values()) for r in rows)
    assert len(rows) == len(lines) - 2 + 4


def test_m1_closed_txn_with_windows_path_passes_gate(ready):
    """§6.3（ChatGPT 阻塞 4）：含 Windows 路径的已关闭 txn.json 不改写，门槛正常放行。"""
    t = ready.txn()
    assert t["state"] == "closed"
    t["store"] = r"D:\fixture\stocks_store"
    ready.txn_path.write_text(json.dumps(t, ensure_ascii=False, indent=1), encoding="utf-8")
    ready.advance(D1)
    assert ready.run() == J.EXIT_OK
    assert ready.rows("gate")[0]["result"] == "closed"


def test_m1_eol_roundtrip_same_copy(ready):
    """§6.3 与代码字节基线说明 v7 §3：同一份 stocks_log 副本在两平台依次追加，已有字节（前缀）不变。
    用法同 tests/test_wx_job.py 的同名用例（MW_EOL_ROUNDTRIP_OUT 导出、MW_EOL_ROUNDTRIP_IN 导入）。"""
    src, dst = os.environ.get("MW_EOL_ROUNDTRIP_IN"), os.environ.get("MW_EOL_ROUNDTRIP_OUT")
    p = ready.site / "stocks_log.csv"
    end = D1
    if src:
        d = Path(src) / "stocks"
        man = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
        b = (d / "stocks_log.csv").read_bytes()
        assert sha(b) == man["sha256"] and len(b) == man["bytes"]
        p.write_bytes(b)
        end = "2026-11-06"
    b0 = p.read_bytes()
    ready.advance(end)
    assert ready.run() == J.EXIT_OK
    b1 = p.read_bytes()
    assert b1[:len(b0)] == b0 and len(b1) > len(b0)
    rows = ready.log_rows()
    assert len(rows) == len(b1.splitlines()) - 1 and all(None not in r for r in rows)
    if dst:
        d = Path(dst) / "stocks"
        d.mkdir(parents=True, exist_ok=True)
        (d / "stocks_log.csv").write_bytes(b1)
        (d / "manifest.json").write_text(json.dumps({"sha256": sha(b1), "bytes": len(b1), "os_name": os.name,
                                                     "prefix_sha256": sha(b0)}), encoding="utf-8")


# ================================================================ 迁移审查 R1 B01（docs/tasks/迁移_实现1_修复卡_R1.md 第 1 项）
def test_r1_b01_final_cleanup_failure_after_success_is_nonzero(ready, monkeypatch):
    """B01：主流程成功、收尾关闭作业时进程组清空未能确认 → EXIT_JOB_CLEANUP；runs.csv 记 job_close / alarm，
    最后一行 done 为 stop；锁照常释放，恢复正常后下一轮成功。"""
    orig, calls = J.Job.close, []

    def close(job):
        r = orig(job)
        calls.append(r)
        return [4242] if len(calls) == 1 else r
    monkeypatch.setattr(J.Job, "close", close)
    latest0 = ready.formal()["stocks_latest.json"]
    ready.advance(D1)
    assert ready.run() == J.EXIT_JOB_CLEANUP != J.EXIT_OK
    rows = ready.rows()
    jc = [r for r in rows if r["step"] == "job_close"]
    assert len(jc) == 1 and jc[0]["result"] == "alarm" and jc[0]["detail"].startswith("job_cleanup_failed")
    assert rows[-1]["step"] == "done" and rows[-1]["result"] == "stop" and str(J.EXIT_JOB_CLEANUP) in rows[-1]["detail"]
    assert not any(r["step"] == "done" and r["result"] == "ok" for r in rows)
    assert ready.txn()["state"] == "closed" and ready.formal()["stocks_latest.json"] != latest0
    monkeypatch.undo()
    assert ready.run() == J.EXIT_OK
