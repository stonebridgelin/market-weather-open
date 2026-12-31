"""T05 包装任务：在事务保护下调用 stocks.update 与 stocks.compute，成组核对 STORE、只追加正式日志、原子提升
stocks_latest.json。

依据：docs/design/T05_个股现状面板_设计_v1.4.md 第 3.1、3.2 节（发起人 2026-10-31 签发）；协议同
T04 v1.6 第 2.1 节第 1、3 步与 W1 四项修复。公共作业工具由 job_common 提供。
用法：
    uv run python tools/stocks_job.py [--root 项目根] [--init]
目录（均在 <项目根>/data/ 下，git 忽略）：
    stocks_store/                         aggs/、splits/、dividends/ 三文件组与 update_log.json
    stocks_job/stocks_job.lock、stocks_store_writer.lock、txn.json、runs.csv、runs/<run_id>/、_old/、
               init_progress.json、init_complete.json
    stocks_site/data/stocks_latest.json、stocks_log.csv（正式目录）
退出码：EXIT_* 常量；0 = 全部步骤成功。本阶段不注册计划任务、不做真实下载。
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import io
import json
import math
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import traceback
from dataclasses import dataclass, field
from pathlib import Path

TOOLS = Path(__file__).resolve().parent
sys.path[:0] = [str(TOOLS), str(TOOLS.parent)]
if "job_common" in sys.modules:
    origin = getattr(sys.modules["job_common"], "__file__", None)
    if not origin or Path(origin).resolve() != TOOLS / "job_common.py":
        raise ImportError("job_common 来源与当前项目不符")

import job_common as common  # noqa: E402
from job_common import (  # noqa: E402,F401
    DirSyncFailed, FileLock, Job, REACQUIRE_RETRY_S, RestoreError, SECRET_NAME, SECRET_VALUE, SYSTEM_ENV,
    atomic_write_bytes, close_job_and_judge, create_exclusive, file_state, is_secret_env, minimal_env,
    report_restore_evidence, restore_group, sha256_bytes, strip_eol, unique_path, unit_ok, write_json_atomic,
)

from stocks import compute as K  # noqa: E402
from stocks import config as C  # noqa: E402
from stocks import data as D  # noqa: E402
from stocks import universe as U  # noqa: E402

UPDATE_LAUNCHER = TOOLS / "stocks_job_launch_update.py"
COMPUTE_LAUNCHER = TOOLS / "stocks_job_launch_compute.py"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOCK_BUSY = 10      # stocks_job.lock 被另一个 stocks_job 持有
EXIT_OLD_WRITER = 11     # stocks_store_writer.lock 被上一轮写入者持有
EXIT_TXN_GATE = 12       # 门槛：未结清事务恢复失败或状态无法确认
EXIT_UPDATE = 13         # 备份、启动握手、超时、重取锁失败
EXIT_RESTORE = 14        # 本轮组恢复失败 → quarantined
EXIT_COMPUTE = 15        # 计算子进程非 0 / 超时
EXIT_VERIFY = 16         # 暂存输出核验失败
EXIT_LOG = 17            # 正式日志问题
EXIT_PROMOTE = 18        # 提升 stocks_latest.json 失败
EXIT_INTERNAL = 19       # 未预期异常（已脱敏记录，事务状态不变）
EXIT_PATH_SECRET = 20    # 密钥类变量的值出现在 STORE / 备份 / 运行目录 / 项目根路径中
EXIT_UNIVERSE = 21       # 池文件或公司行动文件与登记哈希不符、或不合规
EXIT_SPY = 22            # SPY 组不是有效组（alarm / spy_unavailable）：不计算、不提升
EXIT_INIT_STATE = 23     # --init 与 init_complete.json 状态不符
EXIT_JOB_CLEANUP = 24    # 迁移审查 R1 B01：收尾关闭作业时进程组清空未能确认（POSIX）；与 wx_job 同值
EXIT_PARTIAL = 25        # 失败组已恢复，后续流程与收尾均成功

TXN_SCHEMA = "stocks-job-txn/1"
PROGRESS_SCHEMA = "stocks-init-progress/1"
INIT_COMPLETE_SCHEMA = "stocks-init-complete/1"
RUNS_CSV_FIELDS = ["run_id", "at", "step", "result", "detail"]
UPDATE_TIMEOUT_S = 1800.0
COMPUTE_TIMEOUT_S = 600.0
STOCKS_ENV = ("STOCKS_STORE", "STOCKS_OUT", "STOCKS_UNIVERSE", "STOCKS_UNIVERSE_VERSION", "STOCKS_CA")
LATEST_KEYS = {"schema", "d_ref", "universe_version", "universe_sha256", "corporate_actions_sha256", "as_of", "summary",
               "stocks"}


@dataclass
class Options:
    root: Path
    environ: dict = field(default_factory=lambda: dict(os.environ))
    init: bool = False
    python: str = sys.executable
    update_launcher: Path = UPDATE_LAUNCHER
    compute_launcher: Path = COMPUTE_LAUNCHER
    locked_timeout_s: float = 120.0
    update_timeout_s: float = UPDATE_TIMEOUT_S
    compute_timeout_s: float = COMPUTE_TIMEOUT_S
    keep_runs: int = 10
    universe_rel: str = C.UNIVERSE_REL
    universe_version: str = C.UNIVERSE_VERSION
    universe_sha256: str = C.UNIVERSE_SHA256
    ca_rel: str = C.CA_REL
    ca_sha256: str = C.CA_SHA256
    today: str | None = None


class Stop(Exception):
    def __init__(self, code: int, step: str, msg: str, result: str = "stop"):
        super().__init__(msg)
        self.code, self.step, self.msg, self.result = code, step, msg, result


def _now() -> str:
    return dt.datetime.now().isoformat(timespec="microseconds")


def _alarm(msg: str):
    line = f"【stocks_job 报警】{msg}"
    try:
        print(line, file=sys.stderr, flush=True)
    except UnicodeEncodeError:
        print(line.encode("ascii", "backslashreplace").decode("ascii"), file=sys.stderr, flush=True)


def _group_rels(tickers):
    return [(t, [f"{k}/{t}.csv" for k in C.KINDS]) for t in tickers]


# ---------------------------------------------------------------- 运行上下文（适配自 wx_job.Ctx）
class Ctx:
    def __init__(self, opts: Options):
        self.opts = opts
        self.partial = False
        self.root = Path(opts.root).resolve()
        self.store = self.root / C.STORE_REL
        self.jobdir = self.root / C.JOB_REL
        self.runs = self.jobdir / "runs"
        self.old = self.jobdir / "_old"
        self.txn_path = self.jobdir / "txn.json"
        self.runs_csv = self.jobdir / "runs.csv"
        self.progress_path = self.jobdir / "init_progress.json"
        self.init_complete = self.jobdir / "init_complete.json"
        self.site = self.root / C.SITE_REL
        self.formal_log = self.site / C.LOG_NAME
        self.latest = self.site / C.LATEST_NAME
        self.universe = self.root / opts.universe_rel
        self.ca = self.root / opts.ca_rel
        self.wrapper_lock = FileLock(self.jobdir / "stocks_job.lock")
        self.writer_lock_path = self.jobdir / "stocks_store_writer.lock"
        self.writer = FileLock(self.writer_lock_path)
        self.run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S_%f")
        self.run_dir: Path | None = None
        self._job: Job | None = None
        self.txn: dict | None = None
        self.secrets = sorted(((k, v) for k, v in opts.environ.items() if is_secret_env(k, v) and v and len(v) >= 4),
                              key=lambda kv: -len(kv[1]))

    def redact(self, text: str) -> str:
        for k, v in self.secrets:
            text = text.replace(v, f"<env:{k}>")
        return text

    def redact_bytes(self, b: bytes) -> bytes:
        for k, v in self.secrets:
            b = b.replace(v.encode("utf-8"), f"<env:{k}>".encode("utf-8"))
        return b

    @property
    def job(self) -> Job:
        if self._job is None:
            self._job = Job()
        return self._job

    def record(self, step: str, result: str, detail: str = ""):
        self.jobdir.mkdir(parents=True, exist_ok=True)
        new = not self.runs_csv.exists()
        with open(self.runs_csv, "a", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(RUNS_CSV_FIELDS)
            w.writerow([self.run_id, _now(), step, result, self.redact(detail)])

    def make_run_dir(self):
        while True:
            d = self.runs / self.run_id
            try:
                d.mkdir(parents=True)
                break
            except FileExistsError:
                time.sleep(0.001)
                self.run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S_%f")
        self.run_dir = d

    def close(self):
        """异常路径的兜底收尾（正常路径已在 _run_locked 中经 close_job_and_judge 关闭作业）。"""
        try:
            if self._job is not None:
                alive = self._job.close()
                if alive:
                    _alarm(f"job_cleanup_failed:关闭作业时进程组 {alive} 未能确认清空（由 systemd cgroup 兜底清理）")
        finally:
            self.writer.release()


# ---------------------------------------------------------------- 入口
def run(opts: Options) -> int:
    ctx = Ctx(opts)
    try:
        acquired = ctx.wrapper_lock.try_acquire()
    except OSError as ex:
        _alarm(ctx.redact(f"无法取得 {ctx.wrapper_lock.path.name}：{ex}"))
        return EXIT_INTERNAL
    if not acquired:
        _alarm("stocks_job.lock 已被另一个 stocks_job 持有，立即退出")
        return EXIT_LOCK_BUSY
    try:
        return _run_locked(ctx)
    finally:
        try:
            ctx.close()
        finally:
            ctx.wrapper_lock.release()


def _run_locked(ctx: Ctx) -> int:
    ctx.record("lock", "ok", "取得 stocks_job.lock")
    try:
        acquired = ctx.writer.try_acquire()
    except OSError as ex:
        _alarm(ctx.redact(f"无法取得 {ctx.writer.path.name}：{ex}"))
        return EXIT_INTERNAL
    if not acquired:
        msg = "stocks_store_writer.lock 被占用：上一轮写入者仍存活；本次停止（不恢复、不改事务状态、不备份、不计算）"
        ctx.record("writer_check", "alarm", msg)
        _alarm(msg)
        return EXIT_OLD_WRITER
    ctx.record("writer_check", "ok", "没有存活的旧写入者")
    try:
        code = _main_flow(ctx)
    except Stop as s:
        _alarm(ctx.redact(s.msg))
        try:
            ctx.record(s.step, s.result, s.msg)
        except OSError:
            if s.step != "quarantine":
                raise
            return EXIT_INTERNAL
        code = s.code
    except Exception as ex:
        code = _internal_error(ctx, ex)
    _archive(ctx)
    code = close_job_and_judge(ctx, code, EXIT_JOB_CLEANUP, _alarm)      # 迁移审查 R1 B01
    if code == EXIT_OK and ctx.partial:
        code = EXIT_PARTIAL
    ctx.record("done", "ok" if code == EXIT_OK else "stop", f"退出码 {code}")
    return code


def _internal_error(ctx: Ctx, ex: Exception) -> int:
    msg = ctx.redact(f"内部错误 {type(ex).__name__}：{ex}").replace("\r", " ").replace("\n", " ")
    where = "（traceback 未能写入）"
    try:
        if ctx.run_dir is None:
            ctx.make_run_dir()
        (ctx.run_dir / "internal_error.txt").write_text(
            ctx.redact("".join(traceback.format_exception(type(ex), ex, ex.__traceback__))), encoding="utf-8")
        where = f"traceback 见 runs/{ctx.run_dir.name}/internal_error.txt"
    except OSError:
        pass
    ctx.record("internal", "alarm", f"{msg}；{where}；事务状态未改")
    _alarm(msg)
    return EXIT_INTERNAL


def _check_paths_free_of_secrets(ctx: Ctx):
    run_dir = ctx.runs / ctx.run_id
    texts = set()
    for c in (ctx.store, run_dir / "store_before", run_dir, ctx.root):
        for q in (Path(c), Path(c).resolve()):
            texts.update({str(q), q.as_posix()})
    for k, v in ctx.secrets:
        if any(v in t for t in texts):
            raise Stop(EXIT_PATH_SECRET, "path_check", f"path_contains_secret:{k}")


def _main_flow(ctx: Ctx) -> int:
    _gate(ctx)                                     # 门槛恢复先于一切
    _check_paths_free_of_secrets(ctx)
    ctx.record("paths", "ok", json.dumps({"store": str(ctx.store), "universe": str(ctx.universe), "ca": str(ctx.ca)},
                                         ensure_ascii=False))
    rows = _check_universe(ctx)
    mode = _check_mode(ctx)
    d_ref_prev = D.store_last_date(ctx.store, C.SPY)
    if mode == "incremental" and d_ref_prev is None:
        raise Stop(EXIT_SPY, "spy", "spy_unavailable：日常增量模式下更新前 STORE 中 SPY 组没有有效历史，"
                   "不得用系统日期代替；本次停止（不更新、不计算、不提升）", result="alarm")
    tickers = list(C.BENCHMARKS) + [r["ticker"] for r in rows if r["ticker"] not in C.BENCHMARKS]
    skip = _completed_groups(ctx, tickers) if mode == "init" else []
    ctx.make_run_dir()
    backup = _backup(ctx, tickers)
    _txn_open(ctx, tickers, backup, mode, skip)
    plan = _write_plan(ctx, mode, skip)
    rc = _run_update(ctx, plan)
    concl, valid, failed, ulist = _judge_groups(ctx, rows, tickers, backup, rc, mode, skip, d_ref_prev)
    if rc != 0:
        action = "后续计算使用旧数据" if C.SPY in valid else "SPY 无效，无法使用旧数据，本轮不计算、不提升"
        msg = f"更新失败（子进程退出码 {rc}），已恢复写前基线。{action}。"
        _alarm(ctx.redact(msg))
        ctx.record("update_failure", "alarm", msg)
    _txn_close(ctx, concl, valid, failed, ulist)
    if C.SPY not in valid:
        raise Stop(EXIT_SPY, "spy", "spy_unavailable：SPY 组不是有效组，d_ref 无定义；本次不计算、不提升"
                   + ("、init_complete.json 不写" if mode == "init" else ""), result="alarm")
    if mode == "init":
        _record_init(ctx, ulist, valid)
    _compute(ctx)
    staged = _verify(ctx, rows)
    _append_log(ctx, staged, mode)
    _promote(ctx, staged)
    return EXIT_OK


# ---------------------------------------------------------------- 登记核对与模式
def _check_universe(ctx: Ctx):
    o = ctx.opts
    try:
        ub, cb = ctx.universe.read_bytes(), ctx.ca.read_bytes()
    except OSError as ex:
        raise Stop(EXIT_UNIVERSE, "universe", f"读池文件或公司行动文件失败：{type(ex).__name__}")
    if sha256_bytes(ub) != o.universe_sha256:
        raise Stop(EXIT_UNIVERSE, "universe", f"universe_hash_mismatch：池文件 {o.universe_rel} 的 SHA-256 "
                   f"{sha256_bytes(ub)} 与登记值 {o.universe_sha256} 不符（未批准修改）；停止")
    if sha256_bytes(cb) != o.ca_sha256:
        raise Stop(EXIT_UNIVERSE, "universe", f"corporate_actions_hash_mismatch：{o.ca_rel} 的 SHA-256 "
                   f"{sha256_bytes(cb)} 与登记值 {o.ca_sha256} 不符；停止")
    try:
        rows = U.read_universe(ub)
        D.read_corporate_actions(cb)
    except (U.UniverseError, D.CorporateActionsError) as ex:
        raise Stop(EXIT_UNIVERSE, "universe", f"universe_invalid：{ex}")
    ctx.record("universe", "ok", f"池 {o.universe_version}（{len(rows)} 只）与公司行动文件哈希符合登记")
    return rows


def _check_mode(ctx: Ctx) -> str:
    done = ctx.init_complete.exists()
    if ctx.opts.init and done:
        raise Stop(EXIT_INIT_STATE, "mode", "init_complete.json 已存在：初始化已完成，--init 拒绝运行")
    if not ctx.opts.init and not done:
        raise Stop(EXIT_INIT_STATE, "mode", "init_complete.json 不存在：日常增量不允许；请由发起人运行 --init 直至完成")
    mode = "init" if ctx.opts.init else "incremental"
    ctx.record("mode", "ok", mode)
    return mode


def _read_progress(ctx: Ctx) -> dict:
    try:
        p = json.loads(ctx.progress_path.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not (isinstance(p, dict) and p.get("schema") == PROGRESS_SCHEMA and isinstance(p.get("groups"), dict)):
        return {}
    return p["groups"]


def _group_hashes(ctx: Ctx, t: str):
    out = {}
    for rel in _group_rels([t])[0][1]:
        ex, h = file_state(ctx.store / rel)
        if not ex:
            return None
        out[rel] = h
    return out


def _completed_groups(ctx: Ctx, tickers) -> list:
    """初始化续做：已完成组 = 登记于 init_progress.json、当前三文件哈希与登记一致、且通过完整性核验。"""
    prog = _read_progress(ctx)
    out = []
    for t in tickers:
        if t in prog and _group_hashes(ctx, t) == prog[t] and D.group_status(ctx.store, t)[0]:
            out.append(t)
    return out


# ---------------------------------------------------------------- 门槛：未完成事务（复制自 wx_job，单元清单改为本事务登记的代码）
def _txn_structure_problem(t) -> str | None:
    if not isinstance(t, dict):
        return "不是对象"
    if t.get("schema") != TXN_SCHEMA:
        return f"schema 不是 {TXN_SCHEMA}"
    state = t.get("state")
    if state not in ("open", "closed", "quarantined"):
        return f"state 不在 open / closed / quarantined 内（{state!r}）"
    need = [("run_id", str), ("opened_at", str), ("store", str), ("backup_dir", str), ("tickers", list), ("mode", str),
            ("files", list), ("update_log", dict)]
    need += {"closed": [("closed_at", str), ("closed_by", str)],
             "quarantined": [("quarantined_at", str), ("quarantine_reason", str)]}.get(state, [])
    for k, typ in need:
        if not isinstance(t.get(k), typ) or (typ is str and not t[k]):
            return f"字段 {k} 缺失或类型不符"
    tk = t["tickers"]
    if not tk or not all(isinstance(x, str) and x for x in tk) or len(set(tk)) != len(tk) or C.SPY not in tk:
        return "代码清单不合规（为空、重复或不含 SPY）"
    for e in t["files"]:
        if not (isinstance(e, dict) and isinstance(e.get("rel"), str) and isinstance(e.get("exists"), bool)):
            return "文件条目格式不符"
        if e["exists"] and not (isinstance(e.get("sha256"), str) and len(e["sha256"]) == 64):
            return f"条目 {e['rel']} 缺少哈希"
    return None


def _validate_txn(ctx: Ctx, t: dict):
    files = {}
    for e in t["files"]:
        if e["rel"] in files:
            raise RestoreError(f"txn.json 条目重复：{e['rel']}")
        files[e["rel"]] = e
    expected = {r for _, rels in _group_rels(t["tickers"]) for r in rels}
    if set(files) != expected:
        raise RestoreError(f"txn.json 清单不完整：缺 {sorted(expected - set(files))[:3]}，多 {sorted(set(files) - expected)[:3]}")
    bdir = ctx.jobdir / t["backup_dir"]
    if not bdir.is_dir():
        raise RestoreError(f"备份目录缺失：{bdir}")
    return files, bdir


def _quarantine(ctx: Ctx, t: dict, reason: str):
    t = dict(t)
    t["state"] = "quarantined"
    t["quarantine_reason"] = ctx.redact(reason)
    t["quarantined_at"] = _now()
    t["quarantined_by"] = ctx.run_id
    try:
        write_json_atomic(ctx.txn_path, t)
    except OSError as ex:
        msg = ctx.redact(f"{reason}；隔离状态写入失败：{ex}")
        raise Stop(EXIT_INTERNAL, "quarantine", msg, result="alarm") from ex


def _gate(ctx: Ctx):
    p = ctx.txn_path
    if not p.exists():
        ctx.record("gate", "none", "无事务记录")
        return
    try:
        t = json.loads(p.read_bytes().decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as ex:
        raise Stop(EXIT_TXN_GATE, "gate", f"txn.json 不可解析（{type(ex).__name__}），状态无法确认；原样保留，停止")
    problem = _txn_structure_problem(t)
    if problem:
        raise Stop(EXIT_TXN_GATE, "gate", f"txn.json 结构不合格（{problem}），状态无法确认；原样保留，停止")
    state = t["state"]
    if state == "closed":
        ctx.record("gate", "closed", f"上次事务 {t['run_id']} 已关闭")
        return
    try:
        files, bdir = _validate_txn(ctx, t)
        store = Path(t["store"])
        partial = ctx.runs / t["run_id"] / "store_partial"
        concl = {}
        for g, rels in _group_rels(t["tickers"]):
            concl[g] = restore_group(store, bdir, partial, [files[r] for r in rels])
        report_restore_evidence(partial, ctx, _alarm)
    except (RestoreError, OSError) as ex:
        reason = f"门槛恢复失败（事务 {t.get('run_id')}，进入时 {state}）：{ex}"
        _quarantine(ctx, t, reason)
        raise Stop(EXIT_TXN_GATE, "gate", reason + "；保持 quarantined，本次停止")
    t = dict(t)
    t.update({"state": "closed", "closed_at": _now(), "closed_by": ctx.run_id,
              "gate_recovery": {"from_state": state, "groups": concl}})
    write_json_atomic(ctx.txn_path, t)
    restored = [g for g, c in concl.items() if c == "restored"]
    ctx.record("gate", "recovered", f"recovered={','.join(restored)}；按事务 {t['run_id']}（{state}）恢复并核验；"
               "恢复后 STORE 内的 update_log.json 可能来自失败轮次")


# ---------------------------------------------------------------- 备份、事务、更新（适配自 wx_job）
def _backup(ctx: Ctx, tickers) -> dict:
    store = ctx.store
    sb = ctx.run_dir / "store_before"
    entries = []
    try:
        os.mkdir(sb)                                 # 任何条目之前独占创建（全空基线也有备份目录）
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "backup", f"无法独占创建备份目录 store_before/：{type(ex).__name__}")
    try:
        for _, rels in _group_rels(tickers):
            for rel in rels:
                src = store / rel
                if src.is_file():
                    data = src.read_bytes()
                    h = sha256_bytes(data)
                    create_exclusive(sb / rel, data)
                    if sha256_bytes((sb / rel).read_bytes()) != h:
                        raise Stop(EXIT_UPDATE, "backup", f"备份核验失败：{rel}")
                    entries.append({"rel": rel, "exists": True, "sha256": h})
                elif src.exists():
                    raise Stop(EXIT_UPDATE, "backup", f"{rel} 存在但不是普通文件")
                else:
                    entries.append({"rel": rel, "exists": False, "sha256": None})
        ul = store / "update_log.json"
        if ul.is_file():
            st = os.stat(ul)
            data = ul.read_bytes()
            h = sha256_bytes(data)
            create_exclusive(sb / "update_log.json", data)
            if sha256_bytes((sb / "update_log.json").read_bytes()) != h:
                raise Stop(EXIT_UPDATE, "backup", "update_log.json 备份核验失败")
            ulinfo = {"exists": True, "sha256": h, "mtime_ns": st.st_mtime_ns}
        else:
            ulinfo = {"exists": False, "sha256": None, "mtime_ns": None}
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "backup", f"备份失败：{type(ex).__name__} {ex}")
    n = sum(e["exists"] for e in entries)
    ctx.record("backup", "ok", f"{len(entries)} 个受管文件（存在 {n} 个）与 update_log.json 已备份并逐文件核验")
    return {"files": entries, "update_log": ulinfo, "dir": sb}


def _txn_open(ctx: Ctx, tickers, backup: dict, mode: str, skip):
    t = {"schema": TXN_SCHEMA, "run_id": ctx.run_id, "state": "open", "opened_at": _now(), "mode": mode,
         "store": str(ctx.store), "backup_dir": (Path("runs") / ctx.run_id / "store_before").as_posix(),
         "tickers": list(tickers), "skip": list(skip), "files": backup["files"], "update_log": backup["update_log"]}
    try:
        write_json_atomic(ctx.txn_path, t)
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "txn_open", f"写 txn.json 失败：{type(ex).__name__}")
    ctx.txn = t
    ctx.record("txn_open", "ok", f"txn.json = open（{mode}，{len(tickers)} 组，跳过 {len(skip)} 组）")


def _init_start(today: str | None) -> str:
    d = dt.date.fromisoformat(today) if today else dt.date.today()
    try:
        return d.replace(year=d.year - C.INIT_YEARS).isoformat()
    except ValueError:                               # 2 月 29 日
        return (d - dt.timedelta(days=365 * C.INIT_YEARS + 1)).isoformat()


def _write_plan(ctx: Ctx, mode: str, skip) -> Path:
    plan = {"mode": mode, "store": str(ctx.store), "universe": str(ctx.universe), "skip": list(skip),
            "init_start": _init_start(ctx.opts.today)}
    p = ctx.run_dir / "plan.json"
    create_exclusive(p, json.dumps(plan, ensure_ascii=False, indent=1).encode("utf-8"))
    return p


def _reacquire_writer_lock(ctx: Ctx) -> bool:
    end = time.monotonic() + REACQUIRE_RETRY_S
    while True:
        if ctx.writer.try_acquire():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def _kill_on_timeout(ctx: Ctx, p: subprocess.Popen):
    ctx.job.terminate()
    p.wait()


def _run_update(ctx: Ctx, plan: Path) -> int:
    """复制自 wx_job._run_update：挂起创建、加入作业对象、LOCKED / GO 握手；握手与总运行计入同一单调时钟总时限。"""
    o = ctx.opts
    env = dict(o.environ)
    env["PYTHONIOENCODING"] = "utf-8"
    out_path = ctx.run_dir / "update_output.txt"
    ctx.writer.release()
    t_start = time.monotonic()
    try:
        args = [o.python, str(o.update_launcher), str(ctx.root), str(ctx.writer_lock_path), str(plan)]
        if sys.platform.startswith("linux"):
            args.append(str(os.getpid()))
        p = ctx.job.spawn(args,
                          cwd=str(ctx.root), env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "update", f"启动更新子进程失败：{type(ex).__name__}；事务保持 open")
    q: queue.Queue = queue.Queue()

    def reader():
        with open(out_path, "wb") as f:
            try:
                for line in p.stdout:
                    f.write(ctx.redact_bytes(line))
                    f.flush()
                    q.put(line)
            finally:
                q.put(None)
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    lock_dl = time.monotonic() + o.locked_timeout_s
    total_dl = t_start + o.update_timeout_s
    deadline = min(lock_dl, total_dl)
    locked, eof = False, False
    while not locked:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        try:
            line = q.get(timeout=remaining)
        except queue.Empty:
            break
        if line is None:
            eof = True
            break
        locked = line.strip() == b"LOCKED"
    if not locked:
        ctx.job.terminate()
        p.wait()
        th.join(5)
        if eof:
            raise Stop(EXIT_UPDATE, "update", f"更新子进程在报告 LOCKED 前退出（退出码 {p.returncode}）；"
                       "已终止作业，停止本次，事务保持 open")
        if total_dl <= lock_dl:
            raise Stop(EXIT_UPDATE, "update",
                       f"timeout:update 更新子进程在报告 LOCKED 前超过总时限 {o.update_timeout_s:g} 秒；"
                       "已终止整个作业（含孙进程），事务保持 open，下一轮按门槛恢复", result="alarm")
        raise Stop(EXIT_UPDATE, "update", f"未在 {o.locked_timeout_s:g} 秒内报告 LOCKED；已终止作业，"
                   "停止本次，事务保持 open")
    try:
        p.stdin.write(b"GO\n")
        p.stdin.flush()
        p.stdin.close()
    except OSError:
        pass
    try:
        rc = p.wait(timeout=max(0.0, t_start + o.update_timeout_s - time.monotonic()))
    except subprocess.TimeoutExpired:
        _kill_on_timeout(ctx, p)
        th.join(5)
        raise Stop(EXIT_UPDATE, "update",
                   f"timeout:update 更新子进程超过 {o.update_timeout_s:g} 秒未结束；已终止整个作业（含孙进程），"
                   "事务保持 open，下一轮按门槛恢复", result="alarm")
    th.join(5)
    ctx.record("update", "ok" if rc == 0 else "abnormal", f"stocks.update 退出码 {rc}（不以退出码判定成功）")
    if not _reacquire_writer_lock(ctx):
        raise Stop(EXIT_UPDATE, "update", "更新子进程结束后重取 stocks_store_writer.lock 失败：按未完成事务停止")
    return rc


def _unchanged(ctx: Ctx, files: dict, rels) -> bool:
    return all(file_state(ctx.store / r) == (files[r]["exists"], files[r]["sha256"]) for r in rels)


def _judge_groups(ctx: Ctx, rows, tickers, backup: dict, rc: int, mode: str, skip, d_ref_prev):
    """逐组判定（3.2 第 3 项正向判定；3.1 有效组定义）。返回 (每组结论, 有效组, 更新列表中不成功的组, 更新列表)。"""
    store = ctx.store
    before = backup["update_log"]
    ul = store / "update_log.json"
    new_write, log = False, {}
    if ul.is_file():
        st = os.stat(ul)
        data = ul.read_bytes()
        new_write = (not before["exists"]) or st.st_mtime_ns != before["mtime_ns"] or sha256_bytes(data) != before["sha256"]
        if new_write:
            try:
                obj = json.loads(data.decode("utf-8"))
                log = obj if isinstance(obj, dict) else {}
            except (UnicodeDecodeError, ValueError):
                log = {}
    usable = new_write and rc == 0
    files = {e["rel"]: e for e in backup["files"]}
    rels_of = dict(_group_rels(tickers))
    partial = ctx.run_dir / "store_partial"
    skip = set(skip)

    def positive(t):
        return usable and unit_ok(log, t) and D.group_status(store, t)[0]

    def skipped_valid(t):
        return _unchanged(ctx, files, rels_of[t]) and D.group_status(store, t)[0]

    concl, valid, failed = {}, [], []
    try:
        dprev = d_ref_prev
        if dprev is None:                          # 初始化分支：SPY 先行，取得后以其最新日生成更新列表
            dprev = D.store_last_date(store, C.SPY) if positive(C.SPY) else None
        ulist = U.update_list(rows, dprev) if dprev is not None else [C.SPY]
        for t in tickers:
            rels = rels_of[t]
            entries = [files[r] for r in rels]
            if t not in ulist:
                r = restore_group(store, backup["dir"], partial, entries)
                concl[t] = "not_in_list" if r == "unchanged_old" else "restored"
            elif t in skip and skipped_valid(t):
                concl[t] = "skipped_complete"
                valid.append(t)
            elif t not in skip and positive(t):
                concl[t] = "new_complete"
                valid.append(t)
            else:
                failed.append(t)
                concl[t] = restore_group(store, backup["dir"], partial, entries)
        report_restore_evidence(partial, ctx, _alarm)
    except (RestoreError, OSError) as ex:
        reason = f"本轮组恢复失败：{ex}"
        _quarantine(ctx, ctx.txn, reason)
        raise Stop(EXIT_RESTORE, "judge", reason + "；txn.json = quarantined，停止本次（不计算、不追加、不提升）")
    detail = {"log_new_write": new_write, "update_exit": rc, "d_ref_prev": dprev, "failed": failed,
              "restored": [g for g, c in concl.items() if c == "restored"]}
    ctx.partial = mode == "incremental" and bool(failed)
    if ctx.partial:
        _alarm(ctx.redact("未成功的更新组：" + "、".join(failed)))
    ctx.record("judge", "alarm" if ctx.partial else "ok", json.dumps(detail, ensure_ascii=False))
    return concl, valid, failed, ulist


def _txn_close(ctx: Ctx, concl, valid, failed, ulist):
    t = dict(ctx.txn)
    t.update({"state": "closed", "closed_at": _now(), "closed_by": ctx.run_id, "groups": concl, "valid": valid,
              "failed": failed, "update_list": ulist})
    try:
        write_json_atomic(ctx.txn_path, t)
    except DirSyncFailed as ex:
        raise Stop(EXIT_UPDATE, "txn_close", "txn.json 已替换为 closed、持久性未确认（父目录同步失败）") from ex
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "txn_close", f"写 txn.json = closed 失败：{type(ex).__name__}；事务保持 open")
    ctx.txn = t
    ctx.record("txn_close", "ok", "txn.json = closed")


def _record_init(ctx: Ctx, ulist, valid):
    """事务 closed 之后：登记已完成组；全部适用组都是有效组 → 写 init_complete.json。"""
    prog = _read_progress(ctx)
    for t in valid:
        h = _group_hashes(ctx, t)
        if h is not None:
            prog[t] = h
    write_json_atomic(ctx.progress_path, {"schema": PROGRESS_SCHEMA, "updated_by": ctx.run_id, "groups": prog})
    missing = [t for t in ulist if t not in valid]
    if missing:
        ctx.record("init_record", "partial", f"初始化未完成：{len(missing)} 组待续做（{','.join(missing[:10])}）")
        return
    obj = {"schema": INIT_COMPLETE_SCHEMA, "run_id": ctx.run_id, "completed_at": _now(),
           "d_ref": D.store_last_date(ctx.store, C.SPY), "universe_version": ctx.opts.universe_version,
           "universe_sha256": ctx.opts.universe_sha256, "corporate_actions_sha256": ctx.opts.ca_sha256,
           "groups": {t: prog[t] for t in ulist}}
    create_exclusive(ctx.init_complete, json.dumps(obj, ensure_ascii=False, indent=1).encode("utf-8"))
    ctx.record("init_record", "complete", f"全部 {len(ulist)} 个适用组都是有效组：已写 init_complete.json")


# ---------------------------------------------------------------- 计算与暂存核验
# 迁移实现 1 修复 R2 F2：POSIX 上最小环境不含 LANG／LC_*，子进程 Python 3.12 会按 PEP 538 把 C 区域强制转换为
# C.UTF-8，并在自身环境里写入 LC_CTYPE。改为由包装器显式设定 LC_ALL=C.UTF-8（与 systemd 单元 §5.3 同值），
# 子进程区域确定、与宿主无关，且不再触发强制转换。Windows 不设（白名单不变）。
POSIX_LOCALE_ENV = {"LC_ALL": "C.UTF-8"}


def _locale_env(posix: bool) -> dict:
    return dict(POSIX_LOCALE_ENV) if posix else {}


def _compute(ctx: Ctx):
    o = ctx.opts
    staging = ctx.run_dir / "staging"
    staging.mkdir()
    env = minimal_env(o.environ, {"STOCKS_STORE": str(ctx.store), "STOCKS_OUT": str(staging),
                                   "STOCKS_UNIVERSE": str(ctx.universe), "STOCKS_UNIVERSE_VERSION": o.universe_version,
                                   "STOCKS_CA": str(ctx.ca), **_locale_env(os.name != "nt")})
    try:
        args = [o.python, "-I", "-B", str(o.compute_launcher), str(ctx.root)]
        if sys.platform.startswith("linux"):
            args.append(str(os.getpid()))
        p = ctx.job.spawn(args, cwd=str(ctx.run_dir), env=env,
                          stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    except OSError as ex:
        raise Stop(EXIT_COMPUTE, "compute", f"启动计算子进程失败：{type(ex).__name__}")

    def reader():
        with open(ctx.run_dir / "compute_output.txt", "wb") as f:
            for line in p.stdout:
                f.write(ctx.redact_bytes(line))
                f.flush()
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        rc = p.wait(timeout=o.compute_timeout_s)
    except subprocess.TimeoutExpired:
        _kill_on_timeout(ctx, p)
        th.join(5)
        raise Stop(EXIT_COMPUTE, "compute", f"timeout:compute 计算子进程超过 {o.compute_timeout_s:g} 秒未结束；"
                   "已终止整个作业（含孙进程），停止（不追加、不提升）", result="alarm")
    th.join(5)
    if rc != 0:
        raise Stop(EXIT_COMPUTE, "compute", f"计算退出码 {rc}，停止（不追加、不提升）")
    ctx.record("compute", "ok", "计算退出码 0")


@dataclass
class Staged:
    latest_bytes: bytes
    header_line: bytes
    body_lines: list
    keys: list


def _finite_pos(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) and v > 0


def _verify(ctx: Ctx, rows) -> Staged:
    """适配：stocks_latest.json schema + 池集合 + 日志行对应（3.2 第 7 项）。"""
    o = ctx.opts
    data_dir = ctx.run_dir / "staging"

    def bad(msg):
        return Stop(EXIT_VERIFY, "verify", f"暂存输出核验失败：{msg}")
    try:
        lb = (data_dir / C.LATEST_NAME).read_bytes()
        L = json.loads(lb.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as ex:
        raise bad(f"stocks_latest.json 不可解码（{type(ex).__name__}）")
    if not isinstance(L, dict) or L.get("schema") != C.LATEST_SCHEMA or set(L) - {"breadth_history"} != LATEST_KEYS:
        raise bad("schema 或顶层键集合不符")
    d_ref = D.store_last_date(ctx.store, C.SPY)
    if L["d_ref"] != d_ref:
        raise bad(f"d_ref {L['d_ref']!r} 与 STORE 中 SPY 最新日 {d_ref!r} 不符")
    if L["universe_version"] != o.universe_version:
        raise bad("universe_version 不符")
    if L["universe_sha256"] != o.universe_sha256 or L["corporate_actions_sha256"] != o.ca_sha256:
        raise bad("universe_sha256 / corporate_actions_sha256 与登记值不符")
    st = L["stocks"]
    if not isinstance(st, list) or not all(isinstance(s, dict) and set(s) == set(C.STOCK_FIELDS) for s in st):
        raise bad("stocks 条目键集合不符")
    if [s["ticker"] for s in st] != [r["ticker"] for r in rows]:
        raise bad("ticker 序列与池文件不一致（缺失、重复或多出）")
    for s, r in zip(st, rows):
        if (s["name"], s["gics_sector"], s["sector_etf"]) != (r["name"], r["gics_sector"], r["sector_etf"]):
            raise bad(f"{r['ticker']} 的 (name, gics_sector, sector_etf) 与池文件不符")
        want_delisted = U.delisted_effective(r, d_ref)
        if s["status"] not in ("ok", "stale", "delisted") or (s["status"] == "delisted") != want_delisted:
            raise bad(f"{r['ticker']} 的状态 {s['status']!r} 不符合状态规则")
        if s["status"] == "ok":
            if not (isinstance(s["date"], str) and _finite_pos(s["close"]) and s["status_date"] is None):
                raise bad(f"{r['ticker']} ok 条目的 date / close / status_date 不合规")
            n = s["temp_window_n"]
            if (type(n) is not int or not 0 <= n <= C.TEMP_WINDOW
                    or (s["temp_score"] is None and n == C.TEMP_WINDOW)
                    or (s["temp_score"] is not None and n < C.TEMP_MIN_PERIODS)):
                raise bad(f"{r['ticker']} 的 temp_window_n 与温度不合规")
        else:
            if any(s[k] is not None for k in C.NULL_WHEN_NOT_OK):
                raise bad(f"{r['ticker']} 状态 {s['status']} 残留非 null 字段")
            if s["status_date"] != (r["status_date"] if s["status"] == "delisted" else None):
                raise bad(f"{r['ticker']} 的 status_date 不符")
    if L["summary"] != K.summarize(st) or L["as_of"] != K.as_of(st):
        raise bad("汇总或 as_of 与明细重算不一致")
    try:
        cb = (data_dir / C.LOG_NAME).read_bytes()
        recs = list(csv.reader(io.StringIO(cb.decode("utf-8"), newline="")))
    except (OSError, UnicodeDecodeError, csv.Error) as ex:
        raise bad(f"stocks_log.csv 不可读（{type(ex).__name__}）")
    lines = cb.splitlines(keepends=True)
    if not recs or recs[0] != C.LOG_FIELDS or len(recs) != len(st) + 1 or len(lines) != len(st) + 1:
        raise bad("stocks_log.csv 不是表头 + 每只股票一行")
    keys = [(x[1], x[2], x[3]) for x in recs[1:]]
    if keys != [(s["date"] or "", s["ticker"], s["status"]) for s in st]:
        raise bad("stocks_log.csv 的 (date, ticker, status) 与 stocks_latest.json 不一一对应")
    ctx.record("verify", "ok", "暂存 stocks_latest.json 与池、登记哈希、汇总、日志行一致")
    return Staged(lb, lines[0], lines[1:], keys)


# ---------------------------------------------------------------- 正式日志只追加：三元组首次出现（ChatGPT R2 I04）
def _append_log(ctx: Ctx, staged: Staged, mode: str) -> int:
    f = ctx.formal_log
    if not f.exists():
        if mode != "init":
            raise Stop(EXIT_LOG, "log", "正式日志 stocks_log.csv 不存在：日常增量不新建（只在 --init 轮首次建立）；停止")
        try:
            create_exclusive(f, staged.header_line)
        except OSError as ex:
            raise Stop(EXIT_LOG, "log", f"新建正式日志失败：{type(ex).__name__}")
        ctx.record("log_init", "ok", "初始化轮：以暂存表头新建正式日志")
    try:
        data = f.read_bytes()
    except OSError as ex:
        raise Stop(EXIT_LOG, "log", f"读正式日志失败：{type(ex).__name__}")
    if not data.endswith(b"\n"):
        raise Stop(EXIT_LOG, "log", "正式日志不以换行结束：上次追加可能中断；停止并报警，不自动修复")
    if strip_eol(data.splitlines(keepends=True)[0]) != strip_eol(staged.header_line):
        raise Stop(EXIT_LOG, "log", "正式日志表头与暂存不一致，停止")
    size0, sha0 = len(data), sha256_bytes(data)
    try:
        recs = list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))
    except (UnicodeDecodeError, csv.Error) as ex:
        raise Stop(EXIT_LOG, "log", f"正式日志不可解析：{type(ex).__name__}")
    have = {(r[1], r[2], r[3]) for r in recs[1:] if len(r) >= 4}
    new = [ln for ln, k in zip(staged.body_lines, staged.keys) if k not in have]
    if new:
        blob = b"".join(new)
        with open(f, "ab") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        after = f.read_bytes()
        if len(after) != size0 + len(blob) or sha256_bytes(after[:size0]) != sha0 or after[size0:] != blob:
            raise Stop(EXIT_LOG, "log", "追加后前缀字节数或 SHA-256 核对失败，停止并报警")
    ctx.record("log", "ok", f"追加 {len(new)} 行；追加前 {size0} 字节，SHA-256 {sha0}")
    return len(new)


def _promote(ctx: Ctx, staged: Staged) -> str:
    try:
        common.atomic_write_bytes(ctx.latest, staged.latest_bytes)
        h = sha256_bytes(ctx.latest.read_bytes())
    except OSError as ex:
        raise Stop(EXIT_PROMOTE, "promote", f"提升 stocks_latest.json 失败：{type(ex).__name__}")
    if h != sha256_bytes(staged.latest_bytes):
        raise Stop(EXIT_PROMOTE, "promote", "提升后 stocks_latest.json 字节核验失败")
    ctx.record("promote", "ok", f"stocks_latest.json SHA-256 {h}")
    return h


# ---------------------------------------------------------------- 归档（复制自 wx_job）
def _archive(ctx: Ctx):
    if not ctx.runs.is_dir():
        return
    protected = set()
    if ctx.txn_path.exists():
        try:
            t = json.loads(ctx.txn_path.read_bytes().decode("utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            t = None
        if not isinstance(t, dict) or (t.get("state") != "closed" and not isinstance(t.get("run_id"), str)):
            ctx.record("archive", "skip", "txn.json 无法确认受保护的运行目录，本次不归档")
            return
        if t.get("state") != "closed":
            protected.add(t["run_id"])
    dirs = sorted((d for d in ctx.runs.iterdir() if d.is_dir()), key=lambda d: d.name)
    keep = max(int(ctx.opts.keep_runs), 1)
    moved, errors = [], []
    for d in dirs[:-keep] if len(dirs) > keep else []:
        if d.name in protected:
            continue
        try:
            ctx.old.mkdir(parents=True, exist_ok=True)
            dst = unique_path(ctx.old / d.name)
            os.rename(d, dst)
            moved.append(dst.name)
        except OSError as ex:
            errors.append(f"{d.name}: {type(ex).__name__}")
    if moved or errors:
        ctx.record("archive", "ok" if not errors else "error",
                   json.dumps({"moved": moved, "errors": errors, "protected": sorted(protected)}, ensure_ascii=False))
        if errors:
            _alarm(f"归档运行目录失败：{errors}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="T05 stocks 包装任务（设计 v1.4 第 3.2 节）")
    ap.add_argument("--root", default=str(TOOLS.parent), help="项目根（默认本仓库）")
    ap.add_argument("--init", action="store_true", help="初始化过程（发起人手动调用，可多次直至 init_complete）")
    ap.add_argument("--locked-timeout", type=float, default=120.0)
    ap.add_argument("--update-timeout", type=float, default=UPDATE_TIMEOUT_S)
    ap.add_argument("--compute-timeout", type=float, default=COMPUTE_TIMEOUT_S)
    a = ap.parse_args(argv)
    return run(Options(root=Path(a.root), environ=dict(os.environ), init=a.init, locked_timeout_s=a.locked_timeout,
                       update_timeout_s=a.update_timeout, compute_timeout_s=a.compute_timeout))


if __name__ == "__main__":
    sys.exit(main())
