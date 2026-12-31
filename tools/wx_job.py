"""T04 包装任务：串行调用 wx.update 与 wx.compute，成组核对 STORE、冻结读源、只追加正式日志、原子提升 latest。

依据：docs/design/T04_行业现状面板_设计_v1.6.md 第 2.1 节（发起人 2026-10-28 签发）。本文件不改、不替换 wx/ 的任何代码。
用法：
    uv run python tools/wx_job.py [--root 项目根] [--init-log | --adopt-log 路径] [--locked-timeout 秒]
目录（均在 <项目根>/data/ 下，git 忽略）：
    wx_job/wx_job.lock、store_writer.lock、txn.json、runs.csv、runs/<run_id>/、_old/
    wx_site/data/latest.json、history60.json、latest.meta.json、forecast_log.csv（正式目录；history60.json 见 T04 附注 D v3）
退出码：EXIT_* 常量；0 = 第 1–9 步全部成功。条款 → 函数对照见 tools/wx_job_实现说明.md。
本阶段不注册计划任务（2.2）、不做雅虎验收（2.3）。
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
import re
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
    DirSyncFailed, FileLock, Job, JobKillError, REACQUIRE_RETRY_S, RestoreError, SECRET_NAME,
    SECRET_VALUE, SYSTEM_ENV, atomic_write_bytes, close_job_and_judge, fsync_parent,
    is_secret_env, sha256_bytes, create_exclusive as _create_exclusive, file_state as _file_state,
    minimal_env as _minimal_env, restore_group as _restore_group, strip_eol as _strip_eol,
    report_restore_evidence as _report_restore_evidence, unique_path as _unique, unit_ok as _unit_ok,
    write_json_atomic as _write_json_atomic, wx_alarm as _alarm,
)

_restore_file = common._restore_file  # 兼容旧的模块级入口
UPDATE_LAUNCHER = TOOLS / "wx_job_launch_update.py"
COMPUTE_LAUNCHER = TOOLS / "wx_job_launch_compute.py"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_LOCK_BUSY = 10      # 第 1 步：wx_job.lock 被另一个包装进程持有
EXIT_OLD_WRITER = 11     # 第 1 步：store_writer.lock 被上一轮写入者持有（R5-B01）
EXIT_TXN_GATE = 12       # 第 3 步门槛：未结清事务恢复失败或状态无法确认（R4-B01）
EXIT_UPDATE = 13         # 第 2–3 步：路径解析、备份、启动握手、超时、重取锁失败
EXIT_RESTORE = 14        # 第 3 步：本轮组恢复失败 → quarantined（R3-B01）
EXIT_INFER = 15          # 第 5 步：推理退出码非 0
EXIT_VERIFY = 16         # 第 6 步：副本哈希前后不同、暂存输出不配套
EXIT_LOG = 17            # 第 7 步：正式日志问题（首次启用、末行残缺、表头不符、前缀核对失败）
EXIT_PROMOTE = 18        # 第 8 步：提升 latest.json 失败
EXIT_INTERNAL = 19       # W1-I01-2：未预期的异常（已脱敏记录，事务状态不变）
EXIT_PATH_SECRET = 20    # 修复 3 R4：密钥类变量的值出现在 STORE / 备份目录 / 运行目录 / 项目根路径中，拒绝运行
EXIT_JOB_CLEANUP = 24    # 迁移审查 R1 B01：收尾关闭作业时进程组清空未能确认（POSIX）；与 stocks_job 同值
EXIT_PARTIAL = 25        # 失败组已恢复，后续流程与收尾均成功

TXN_SCHEMA = "wx-job-txn/1"
META_SCHEMA = "wx-job-meta/1"
LATEST_SCHEMA = "wx-latest/1"
UNIT_KINDS = ("aggs", "splits", "dividends")
RUNS_CSV_FIELDS = ["run_id", "at", "step", "result", "detail"]
UPDATE_TIMEOUT_S = 1800.0  # Q3：更新子进程总时限（自启动起算）
INFER_TIMEOUT_S = 600.0    # Q3：推理子进程总时限
@dataclass
class Options:
    root: Path
    environ: dict = field(default_factory=lambda: dict(os.environ))
    adopt_log: Path | None = None
    init_log: bool = False
    python: str = sys.executable
    update_launcher: Path = UPDATE_LAUNCHER
    compute_launcher: Path = COMPUTE_LAUNCHER
    locked_timeout_s: float = 120.0
    update_timeout_s: float = UPDATE_TIMEOUT_S
    infer_timeout_s: float = INFER_TIMEOUT_S
    keep_runs: int = 10


class Stop(Exception):
    """本次停止（已登记原因）；不是中断。"""
    def __init__(self, code: int, step: str, msg: str, result: str = "stop"):
        super().__init__(msg)
        self.code, self.step, self.msg, self.result = code, step, msg, result


# ---------------------------------------------------------------- 基础工具
def _now() -> str:
    return dt.datetime.now().isoformat(timespec="microseconds")


def code_manifest(wxdir: Path) -> bytes:
    """受控清单字节（Q5，已定格式，见 code_and_params_sha 说明）。"""
    lines = []
    for p in wxdir.rglob("*"):
        if not p.is_file():
            continue
        rel = p.relative_to(wxdir).as_posix()
        if rel == "model_params.json" or "__pycache__" in rel.split("/") or rel.endswith(".pyc"):
            continue
        lines.append((rel, f"{rel}\t{sha256_bytes(p.read_bytes())}\n"))
    return "".join(x for _, x in sorted(lines)).encode("utf-8")


def code_and_params_sha(wxdir: Path):
    """第 4、6 步同一受控清单规则（R3-I01）：
    params_sha256 = 副本 model_params.json 的字节哈希（缺失为 None）；
    code_sha256 = 除 model_params.json、__pycache__/ 目录与 *.pyc 以外全部文件的
    "相对路径<TAB>SHA-256<LF>"按路径排序拼接后的 SHA-256（含 CSV；出现新文件或缺少文件即不同）。"""
    pp = wxdir / "model_params.json"
    params = sha256_bytes(pp.read_bytes()) if pp.is_file() else None
    return params, sha256_bytes(code_manifest(wxdir))


# ---------------------------------------------------------------- 运行上下文
class Ctx:
    def __init__(self, opts: Options):
        self.opts = opts
        self.partial = False
        self.root = Path(opts.root).resolve()
        self.jobdir = self.root / "data" / "wx_job"
        self.runs = self.jobdir / "runs"
        self.old = self.jobdir / "_old"
        self.txn_path = self.jobdir / "txn.json"
        self.runs_csv = self.jobdir / "runs.csv"
        self.site = self.root / "data" / "wx_site" / "data"
        self.formal_log = self.site / "forecast_log.csv"
        self.latest = self.site / "latest.json"
        self.meta = self.site / "latest.meta.json"
        self.wrapper_lock = FileLock(self.jobdir / "wx_job.lock")
        self.writer_lock_path = self.jobdir / "store_writer.lock"
        self.writer = FileLock(self.writer_lock_path)
        self.run_id = dt.datetime.now().strftime("%Y%m%dT%H%M%S_%f")
        self.run_dir: Path | None = None
        self._job: Job | None = None
        self.txn: dict | None = None
        self.secrets = sorted(((k, v) for k, v in opts.environ.items() if is_secret_env(k, v) and v and len(v) >= 4),
                              key=lambda kv: -len(kv[1]))

    def redact(self, text: str) -> str:
        """Q17：去掉密钥类环境变量的值（变量名保留）。"""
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
        """第 10 步运行记录（审计用，生成器不读）。"""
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
        """异常路径的兜底收尾（正常路径已在 _run_locked 中经 close_job_and_judge 关闭作业）：释放写入者锁；
        清空未确认只报警（进程即将以异常结束）。"""
        try:
            if self._job is not None:
                alive = self._job.close()
                if alive:
                    _alarm(f"job_cleanup_failed:关闭作业时进程组 {alive} 未能确认清空（由 systemd cgroup 兜底清理）")
        finally:
            self.writer.release()


# ---------------------------------------------------------------- 入口
def run(opts: Options) -> int:
    if opts.adopt_log is not None and opts.init_log:
        _alarm("--adopt-log 与 --init-log 不能同时使用")
        return EXIT_USAGE
    ctx = Ctx(opts)
    try:
        acquired = ctx.wrapper_lock.try_acquire()
    except OSError as ex:
        _alarm(ctx.redact(f"无法取得 {ctx.wrapper_lock.path.name}：{ex}"))
        return EXIT_INTERNAL
    if not acquired:
        _alarm("wx_job.lock 已被另一个 wx_job 持有，立即退出")
        return EXIT_LOCK_BUSY
    try:
        return _run_locked(ctx)
    finally:
        try:
            ctx.close()
        finally:
            ctx.wrapper_lock.release()


def _run_locked(ctx: Ctx) -> int:
    ctx.record("lock", "ok", "取得 wx_job.lock")
    # 第 1 步：写入者停止确认（R5-B01）。取不到 → 不恢复、不改事务、不备份、不推理、不归档。
    try:
        acquired = ctx.writer.try_acquire()
    except OSError as ex:
        _alarm(ctx.redact(f"无法取得 {ctx.writer.path.name}：{ex}"))
        return EXIT_INTERNAL
    if not acquired:
        msg = "store_writer.lock 被占用：上一轮写入者仍存活；本次停止（不恢复、不改事务状态、不备份、不推理）"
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
    except Exception as ex:                        # W1-I01-2：普通异常也经脱敏记录；中断（BaseException）照旧上抛
        code = _internal_error(ctx, ex)
    _archive(ctx)
    code = close_job_and_judge(ctx, code, EXIT_JOB_CLEANUP)
    if code == EXIT_OK and ctx.partial:
        code = EXIT_PARTIAL
    ctx.record("done", "ok" if code == EXIT_OK else "stop", f"退出码 {code}")
    return code


def _internal_error(ctx: Ctx, ex: Exception) -> int:
    """未预期异常：记 alarm（脱敏后的类型与消息）；完整 traceback（脱敏后）只写运行目录 internal_error.txt；
    标准错误只给一行脱敏摘要；不改事务状态；返回 EXIT_INTERNAL。"""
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


def _check_paths_free_of_secrets(ctx: Ctx, paths: dict):
    """修复 3 R4：任一密钥类变量的值是 STORE、备份目录、运行目录、项目根任一解析后路径的子串 → 拒绝运行
    （不建运行目录、不开启事务、不启动子进程）；记录只写变量名。txn.json 的 store / backup_dir 因而永不含密钥值。"""
    run_dir = ctx.runs / ctx.run_id
    cands = [paths["store"], run_dir / "store_before", run_dir, ctx.root]
    texts = set()
    for c in cands:
        for q in (Path(c), Path(c).resolve()):
            texts.update({str(q), q.as_posix()})
    for k, v in ctx.secrets:
        if any(v in t for t in texts):
            raise Stop(EXIT_PATH_SECRET, "path_check", f"path_contains_secret:{k}")


def _main_flow(ctx: Ctx) -> int:
    _gate(ctx)                                     # 第 3 步门槛（R4-B01，先于一切）
    paths = _resolve_paths(ctx)                    # 第 2 步
    _check_paths_free_of_secrets(ctx, paths)       # 修复 3 R4：先于运行目录、备份与事务
    ctx.make_run_dir()
    backup = _backup(ctx, paths)                   # 第 3 步：备份并逐文件核验
    _txn_open(ctx, paths, backup)                  # 第 3 步：事务开启先于首次写入
    rc = _run_update(ctx, paths)                   # 第 3 步：wx.update（作业对象 + 握手）
    concl, failed = _judge_groups(ctx, paths, backup, rc)
    if rc != 0:
        msg = f"更新失败（子进程退出码 {rc}），已恢复写前基线。后续推理使用旧数据。"
        _alarm(ctx.redact(msg))
        ctx.record("update_failure", "alarm", msg)
    _txn_close(ctx, concl, failed)
    freeze = _freeze(ctx)                          # 第 4 步
    _infer(ctx, paths)                             # 第 5 步
    staged = _verify(ctx, paths, freeze)           # 第 6 步
    appended = _append_log(ctx, staged)            # 第 7 步
    latest_sha = _promote(ctx, staged)             # 第 8 步
    _write_history60(ctx, staged, latest_sha)      # 附注 D：60 日走势投影（隔离，不抛、不影响第 9 步）
    _write_meta(ctx, latest_sha, freeze, appended)  # 第 9 步（只有前 8 步全部成功才写）
    return EXIT_OK


# ---------------------------------------------------------------- 第 3 步门槛：未完成事务（R4-B01、R5-S01）
def _group_rels(units, ext):
    groups = [(u, [f"{k}/{u}.csv" for k in UNIT_KINDS]) for u in units]
    groups += [(f"ext:{n}", [f"ext/{n}.csv"]) for n in ext]
    return groups


def _txn_structure_problem(t) -> str | None:
    """W1-I02：所有状态共用的结构 / schema 校验；返回问题描述，合格返回 None。"""
    if not isinstance(t, dict):
        return "不是对象"
    if t.get("schema") != TXN_SCHEMA:
        return f"schema 不是 {TXN_SCHEMA}"
    state = t.get("state")
    if state not in ("open", "closed", "quarantined"):
        return f"state 不在 open / closed / quarantined 内（{state!r}）"
    need = [("run_id", str), ("opened_at", str), ("store", str), ("backup_dir", str), ("units", list), ("ext", list),
            ("files", list), ("update_log", dict)]
    need += {"closed": [("closed_at", str), ("closed_by", str)],
             "quarantined": [("quarantined_at", str), ("quarantine_reason", str)]}.get(state, [])
    for k, typ in need:
        if not isinstance(t.get(k), typ) or (typ is str and not t[k]):
            return f"字段 {k} 缺失或类型不符"
    if len(t["units"]) != 13 or not t["ext"] or not all(isinstance(x, str) for x in t["units"] + t["ext"]):
        return "单元或外部序列清单不合规"
    for e in t["files"]:
        if not (isinstance(e, dict) and isinstance(e.get("rel"), str) and isinstance(e.get("exists"), bool)):
            return "文件条目格式不符"
        if e["exists"] and not (isinstance(e.get("sha256"), str) and len(e["sha256"]) == 64):
            return f"条目 {e['rel']} 缺少哈希"
    return None


def _validate_txn(ctx: Ctx, t: dict):
    """open / quarantined 事务的清单是否完整可用；不完整、备份目录缺失 → RestoreError。"""
    for k, typ in (("run_id", str), ("store", str), ("backup_dir", str), ("units", list), ("ext", list), ("files", list)):
        if not isinstance(t.get(k), typ):
            raise RestoreError(f"txn.json 字段 {k} 缺失或类型不符")
    if len(t["units"]) != 13 or not all(isinstance(x, str) for x in t["units"] + t["ext"]) or not t["ext"]:
        raise RestoreError("txn.json 单元或外部序列清单不完整")
    files = {}
    for e in t["files"]:
        if not (isinstance(e, dict) and isinstance(e.get("rel"), str) and isinstance(e.get("exists"), bool)):
            raise RestoreError("txn.json 文件条目格式不符")
        if e["exists"] and not (isinstance(e.get("sha256"), str) and len(e["sha256"]) == 64):
            raise RestoreError(f"txn.json 条目 {e['rel']} 缺少哈希")
        if e["rel"] in files:
            raise RestoreError(f"txn.json 条目重复：{e['rel']}")
        files[e["rel"]] = e
    expected = {r for _, rels in _group_rels(t["units"], t["ext"]) for r in rels}
    if set(files) != expected:
        raise RestoreError(f"txn.json 清单不完整：缺 {sorted(expected - set(files))[:3]}，多 {sorted(set(files) - expected)[:3]}")
    bdir = ctx.jobdir / t["backup_dir"]
    if not bdir.is_dir():
        raise RestoreError(f"备份目录缺失：{bdir}")
    return files, bdir


def _quarantine(ctx: Ctx, t: dict, reason: str):
    t = dict(t)
    t["state"] = "quarantined"
    t["quarantine_reason"] = ctx.redact(reason)          # W1-I01-1：写入 txn.json 的诊断字符串一律脱敏
    t["quarantined_at"] = _now()
    t["quarantined_by"] = ctx.run_id
    try:
        _write_json_atomic(ctx.txn_path, t)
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
    problem = _txn_structure_problem(t)              # W1-I02：先做结构校验，再按状态分流
    if problem:
        raise Stop(EXIT_TXN_GATE, "gate", f"txn.json 结构不合格（{problem}），状态无法确认；原样保留，停止")
    state = t["state"]
    if state == "closed":                            # closed 不要求备份仍在原位（运行目录可能已归档）
        ctx.record("gate", "closed", f"上次事务 {t['run_id']} 已关闭")
        return
    try:
        files, bdir = _validate_txn(ctx, t)
        store = Path(t["store"])
        partial = ctx.runs / t["run_id"] / "store_partial"   # 移入其所属运行目录（Gemini R4-S1）
        concl = {}
        for g, rels in _group_rels(t["units"], t["ext"]):
            concl[g] = _restore_group(store, bdir, partial, [files[r] for r in rels])
        _report_restore_evidence(partial, ctx, _alarm)
    except (RestoreError, OSError) as ex:
        reason = f"门槛恢复失败（事务 {t.get('run_id')}，进入时 {state}）：{ex}"
        _quarantine(ctx, t, reason)
        raise Stop(EXIT_TXN_GATE, "gate", reason + "；保持 quarantined，本次停止")
    # 恢复并核验全部通过 → closed。中断（KeyboardInterrupt 等）不走到这里，事务状态保持进入时的值（R5-S01）。
    t = dict(t)
    t["state"] = "closed"
    t["closed_at"] = _now()
    t["closed_by"] = ctx.run_id
    t["gate_recovery"] = {"from_state": state, "groups": concl}
    _write_json_atomic(ctx.txn_path, t)
    restored = [g for g, c in concl.items() if c == "restored"]
    ctx.record("gate", "recovered", f"recovered={','.join(restored)}；按事务 {t['run_id']}（{state}）恢复并核验；"
               "恢复后 STORE 内的 update_log.json 可能来自失败轮次")


# ---------------------------------------------------------------- 第 2 步：路径解析
_PROBE = r"""
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("_wx_config_probe", sys.argv[1])
m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)
print(json.dumps({"STORE": str(m.STORE), "SEED_MERGED": str(m.SEED_MERGED), "SEED_TV": str(m.SEED_TV),
                  "UNITS": list(m.UNITS), "EXT": list(m.EXT)}))
"""


def _resolve_paths(ctx: Ctx) -> dict:
    """按 wx/config.py 的规则解析 STORE 与两个种子目录：在子进程里只执行 config.py（不做计算），
    使用本次的环境变量。"""
    cfg = ctx.root / "wx" / "config.py"
    try:
        p = ctx.job.spawn([ctx.opts.python, "-I", "-B", "-c", _PROBE, str(cfg)], cwd=str(ctx.root),
                          env=dict(ctx.opts.environ), stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        try:
            out, err = p.communicate(timeout=120)
        except subprocess.TimeoutExpired:
            ctx.job.terminate()
            p.communicate()
            raise
    except (OSError, subprocess.TimeoutExpired) as ex:
        raise Stop(EXIT_UPDATE, "paths", f"路径解析子进程失败：{type(ex).__name__}")
    if p.returncode != 0:
        raise Stop(EXIT_UPDATE, "paths", f"路径解析失败（退出码 {p.returncode}）：{err.decode('utf-8', 'replace')[-300:]}")
    try:
        cfgv = json.loads(out.decode("utf-8").strip().splitlines()[-1])
    except (ValueError, IndexError) as ex:
        raise Stop(EXIT_UPDATE, "paths", f"路径解析输出不可读：{type(ex).__name__}")

    def absol(s):
        q = Path(s)
        return q if q.is_absolute() else (ctx.root / q)
    paths = {"store": absol(cfgv["STORE"]), "seed_merged": absol(cfgv["SEED_MERGED"]), "seed_tv": absol(cfgv["SEED_TV"]),
             "units": cfgv["UNITS"], "ext": cfgv["EXT"]}
    if len(paths["units"]) != 13 or len(set(paths["units"])) != 13 or not paths["ext"]:
        raise Stop(EXIT_UPDATE, "paths", f"wx/config.py 的单元清单不是 13 个：{paths['units']}")
    ctx.record("paths", "ok", json.dumps({k: str(v) if isinstance(v, Path) else v for k, v in paths.items()},
                                         ensure_ascii=False))
    return paths


# ---------------------------------------------------------------- 第 3 步：备份、事务、更新、逐组判定
def _backup(ctx: Ctx, paths: dict) -> dict:
    store = paths["store"]
    sb = ctx.run_dir / "store_before"
    entries = []
    try:
        os.mkdir(sb)                                 # W1-B01：任何条目之前独占创建（全空基线也有备份目录）
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "backup", f"无法独占创建备份目录 store_before/：{type(ex).__name__}")
    try:
        for _, rels in _group_rels(paths["units"], paths["ext"]):
            for rel in rels:
                src = store / rel
                if src.is_file():
                    data = src.read_bytes()
                    h = sha256_bytes(data)
                    dst = sb / rel
                    _create_exclusive(dst, data)
                    if sha256_bytes(dst.read_bytes()) != h:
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
            _create_exclusive(sb / "update_log.json", data)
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


def _txn_open(ctx: Ctx, paths: dict, backup: dict):
    t = {"schema": TXN_SCHEMA, "run_id": ctx.run_id, "state": "open", "opened_at": _now(),
         "store": str(paths["store"]), "backup_dir": (Path("runs") / ctx.run_id / "store_before").as_posix(),
         "units": list(paths["units"]), "ext": list(paths["ext"]),
         "files": backup["files"], "update_log": backup["update_log"]}
    try:
        _write_json_atomic(ctx.txn_path, t)
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "txn_open", f"写 txn.json 失败：{type(ex).__name__}")
    ctx.txn = t
    ctx.record("txn_open", "ok", "txn.json = open")


def _reacquire_writer_lock(ctx: Ctx) -> bool:
    end = time.monotonic() + REACQUIRE_RETRY_S
    while True:
        if ctx.writer.try_acquire():
            return True
        if time.monotonic() >= end:
            return False
        time.sleep(0.05)


def _run_update(ctx: Ctx, paths: dict) -> int:
    o = ctx.opts
    env = dict(o.environ)
    env.update({"WX_STORE": str(paths["store"]), "WX_SEED_MERGED": str(paths["seed_merged"]),
                "WX_SEED_TV": str(paths["seed_tv"]), "PYTHONIOENCODING": "utf-8"})
    out_path = ctx.run_dir / "update_output.txt"
    ctx.writer.release()                           # 启动更新子进程前释放；子进程报告"已取锁"后才等待其结束
    t_start = time.monotonic()
    command = [o.python, str(o.update_launcher), str(ctx.root), str(ctx.writer_lock_path)]
    if sys.platform.startswith("linux"):
        command.append(str(os.getpid()))
    try:
        p = ctx.job.spawn(command,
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
    if not locked:                                   # W1-I03：三种原因分开记录；都终止作业、事务保持 open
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
        pass                                       # 子进程已退出：照常等待并逐组判定
    try:
        rc = p.wait(timeout=max(0.0, t_start + o.update_timeout_s - time.monotonic()))
    except subprocess.TimeoutExpired:
        _kill_on_timeout(ctx, p)
        th.join(5)
        raise Stop(EXIT_UPDATE, "update",
                   f"timeout:update 更新子进程超过 {o.update_timeout_s:g} 秒未结束；已终止整个作业（含孙进程），"
                   "事务保持 open，下一轮按门槛恢复", result="alarm")
    th.join(5)
    ctx.record("update", "ok" if rc == 0 else "abnormal", f"wx.update 退出码 {rc}（不以退出码判定成功）")
    if not _reacquire_writer_lock(ctx):
        raise Stop(EXIT_UPDATE, "update", "更新子进程结束后重取 store_writer.lock 失败：按未完成事务停止（不判定、不关闭、不推理）")
    return rc


def _kill_on_timeout(ctx: Ctx, p: subprocess.Popen):
    """Q3：总时限到 → 终止整个作业对象（作业内全部进程，含孙进程），再收回子进程。"""
    ctx.job.terminate()
    p.wait()


def _ext_ok(log: dict, n: str) -> bool:
    v = log.get(n)
    return isinstance(v, str) and v.startswith("至 ")


def _judge_groups(ctx: Ctx, paths: dict, backup: dict, rc: int):
    """逐组判定（R3-B01、Gemini R3-S01）。返回 (每组结论, 不成功的组)。恢复失败 → quarantined、停止。"""
    store = paths["store"]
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
    usable = new_write and rc == 0                 # 日志非本次新写、或更新进程异常退出 → 一律不算成功
    files = {e["rel"]: e for e in backup["files"]}
    partial = ctx.run_dir / "store_partial"
    concl, failed = {}, []
    try:
        for g, rels in _group_rels(paths["units"], paths["ext"]):
            ok = usable and (_ext_ok(log, g[4:]) if g.startswith("ext:") else _unit_ok(log, g))
            if ok:
                concl[g] = "new_complete"
            else:
                failed.append(g)
                concl[g] = _restore_group(store, backup["dir"], partial, [files[r] for r in rels])
        _report_restore_evidence(partial, ctx, _alarm)
    except (RestoreError, OSError) as ex:
        reason = f"本轮组恢复失败：{ex}"
        _quarantine(ctx, ctx.txn, reason)
        raise Stop(EXIT_RESTORE, "judge", reason + "；txn.json = quarantined，停止本次（不推理、不追加、不提升）")
    detail = {"log_new_write": new_write, "update_exit": rc, "failed": failed,
              "restored": [g for g, c in concl.items() if c == "restored"]}
    ctx.partial = bool(failed)
    if ctx.partial:
        _alarm(ctx.redact("未成功的更新组：" + "、".join(failed)))
    ctx.record("judge", "alarm" if ctx.partial else "ok", json.dumps(detail, ensure_ascii=False))
    return concl, failed


def _txn_close(ctx: Ctx, concl: dict, failed: list):
    t = dict(ctx.txn)
    t.update({"state": "closed", "closed_at": _now(), "closed_by": ctx.run_id, "groups": concl, "failed": failed})
    try:
        _write_json_atomic(ctx.txn_path, t)
    except DirSyncFailed as ex:
        raise Stop(EXIT_UPDATE, "txn_close", "txn.json 已替换为 closed、持久性未确认（父目录同步失败）") from ex
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "txn_close", f"写 txn.json = closed 失败：{type(ex).__name__}；事务保持 open")
    ctx.txn = t
    ctx.record("txn_close", "ok", "txn.json = closed")


# ---------------------------------------------------------------- 第 4–6 步：冻结、推理、核对
def _freeze(ctx: Ctx) -> dict:
    src = ctx.root / "wx"
    dst = ctx.run_dir / "pkg" / "wx"
    try:
        for dirpath, dirnames, filenames in os.walk(src):
            dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
            rel = Path(dirpath).relative_to(src)
            (dst / rel).mkdir(parents=True, exist_ok=True)
            for fn in sorted(filenames):
                if fn.endswith(".pyc"):
                    continue
                shutil.copyfile(Path(dirpath) / fn, dst / rel / fn)
    except OSError as ex:
        raise Stop(EXIT_UPDATE, "freeze", f"复制 wx/ 失败：{type(ex).__name__}")
    params, code = code_and_params_sha(dst)
    if params is None:
        raise Stop(EXIT_UPDATE, "freeze", "副本中没有 model_params.json")
    manifest = code_manifest(dst)
    if sha256_bytes(manifest) != code:
        raise Stop(EXIT_UPDATE, "freeze", "受控清单两次计算不一致")
    _create_exclusive(ctx.run_dir / "code_manifest.txt", manifest)
    ctx.record("freeze", "ok", json.dumps({"params_sha256": params, "code_sha256": code}))
    return {"dir": dst, "params_sha256": params, "code_sha256": code}


def _infer(ctx: Ctx, paths: dict):
    o = ctx.opts
    staging = ctx.run_dir / "staging"
    staging.mkdir()
    env = _minimal_env(o.environ, {"WX_STORE": str(paths["store"]), "WX_SEED_MERGED": str(paths["seed_merged"]),
                                   "WX_SEED_TV": str(paths["seed_tv"]), "WX_SITE": str(staging)})
    command = [o.python, "-I", "-B", str(o.compute_launcher), str(ctx.run_dir / "pkg")]
    if sys.platform.startswith("linux"):
        command.append(str(os.getpid()))
    try:
        p = ctx.job.spawn(command,
                          cwd=str(ctx.run_dir), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                          stderr=subprocess.STDOUT)
    except OSError as ex:
        raise Stop(EXIT_INFER, "infer", f"启动推理子进程失败：{type(ex).__name__}")

    def reader():
        with open(ctx.run_dir / "compute_output.txt", "wb") as f:
            for line in p.stdout:
                f.write(ctx.redact_bytes(line))
                f.flush()
    th = threading.Thread(target=reader, daemon=True)
    th.start()
    try:
        rc = p.wait(timeout=o.infer_timeout_s)
    except subprocess.TimeoutExpired:
        _kill_on_timeout(ctx, p)
        th.join(5)
        raise Stop(EXIT_INFER, "infer", f"timeout:infer 推理子进程超过 {o.infer_timeout_s:g} 秒未结束；"
                   "已终止整个作业（含孙进程），停止（不追加、不提升）", result="alarm")
    th.join(5)
    if rc != 0:
        raise Stop(EXIT_INFER, "infer", f"推理退出码 {rc}，停止（不追加、不提升）")
    ctx.record("infer", "ok", "推理退出码 0")


@dataclass
class Staged:
    latest_bytes: bytes
    header_line: bytes
    header: list
    body_lines: list
    keys: list


def _verify(ctx: Ctx, paths: dict, freeze: dict) -> Staged:
    params, code = code_and_params_sha(freeze["dir"])
    if params != freeze["params_sha256"] or code != freeze["code_sha256"]:
        raise Stop(EXIT_VERIFY, "verify", "推理前后副本哈希不同（params_sha256 或 code_sha256），停止，不写旁注")
    data_dir = ctx.run_dir / "staging" / "data"
    try:
        lb = (data_dir / "latest.json").read_bytes()
        latest = json.loads(lb.decode("utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as ex:
        raise Stop(EXIT_VERIFY, "verify", f"暂存 latest.json 不可解码：{type(ex).__name__}")
    if not isinstance(latest, dict) or latest.get("schema") != LATEST_SCHEMA:
        raise Stop(EXIT_VERIFY, "verify", "暂存 latest.json 的 schema 不是 wx-latest/1")
    units = latest.get("units")
    if not (isinstance(units, list) and len(units) == 13 and all(isinstance(u, dict) for u in units)
            and all(isinstance(u.get("unit"), str) and isinstance(u.get("date"), str) for u in units)):
        raise Stop(EXIT_VERIFY, "verify", "暂存 latest.json 的 units 不是 13 个合法条目")
    names = [u["unit"] for u in units]
    if len(set(names)) != 13 or set(names) != set(paths["units"]):
        raise Stop(EXIT_VERIFY, "verify", f"暂存 latest.json 的单元集合不符：{names}")
    want = {(u["date"], u["unit"]) for u in units}
    try:
        cb = (data_dir / "forecast_log.csv").read_bytes()
        rows = list(csv.reader(io.StringIO(cb.decode("utf-8"), newline="")))
    except (OSError, UnicodeDecodeError, csv.Error) as ex:
        raise Stop(EXIT_VERIFY, "verify", f"暂存 forecast_log.csv 不可读：{type(ex).__name__}")
    lines = cb.splitlines(keepends=True)
    if not rows or len(rows) != 14 or len(lines) != 14:
        raise Stop(EXIT_VERIFY, "verify", f"暂存 forecast_log.csv 不是表头 + 13 行（{len(rows)} 行记录）")
    header = rows[0]
    if "date" not in header or "unit" not in header:
        raise Stop(EXIT_VERIFY, "verify", "暂存 forecast_log.csv 表头缺 date / unit")
    di, ui = header.index("date"), header.index("unit")
    keys = [(r[di], r[ui]) for r in rows[1:]]
    if len(set(keys)) != 13 or set(keys) != want:
        raise Stop(EXIT_VERIFY, "verify", "暂存 forecast_log.csv 的 date + unit 与 latest.json 各单元不一一对应")
    ctx.record("verify", "ok", "副本哈希前后一致；暂存 latest.json 与 forecast_log.csv 配套")
    return Staged(lb, lines[0], header, lines[1:], keys)


# ---------------------------------------------------------------- 第 7 步：正式日志只追加（CLAUDE.md 第 12 条、R2-I01）
def _first_enable(ctx: Ctx, staged: Staged):
    o = ctx.opts
    legacy = [ctx.root / "site" / "data" / "forecast_log.csv"]
    if o.environ.get("WX_SITE"):
        legacy.append(Path(o.environ["WX_SITE"]) / "data" / "forecast_log.csv")
    found = [str(p) for p in legacy if p.exists()]
    if o.adopt_log is not None:
        src = Path(o.adopt_log)
        try:
            data = src.read_bytes()
            h = sha256_bytes(data)
            _create_exclusive(ctx.formal_log, data)
            ok = sha256_bytes(ctx.formal_log.read_bytes()) == h
        except OSError as ex:
            raise Stop(EXIT_LOG, "adopt_log", f"--adopt-log 复制失败：{type(ex).__name__} {ex}")
        if not ok:
            raise Stop(EXIT_LOG, "adopt_log", "--adopt-log 复制后字节核验失败")
        ctx.record("adopt_log", "ok", f"来源 {src}；SHA-256 {h}；{len(data)} 字节；旧位置检查发现 {found}")
        return
    if o.init_log:
        if found:
            raise Stop(EXIT_LOG, "init_log", f"旧位置存在既存日志 {found}：不得新建，请由发起人执行 --adopt-log <路径>")
        try:
            _create_exclusive(ctx.formal_log, staged.header_line)
        except OSError as ex:
            raise Stop(EXIT_LOG, "init_log", f"--init-log 新建失败：{type(ex).__name__}")
        ctx.record("init_log", "ok", "确认旧位置无既存日志，以暂存表头新建正式日志")
        return
    if found:
        raise Stop(EXIT_LOG, "log", f"正式日志不存在，旧位置发现既存日志 {found}：停止；请由发起人执行 --adopt-log <路径>")
    raise Stop(EXIT_LOG, "log", "正式日志不存在：确认没有既存日志后由发起人执行 --init-log")


_DIFF_KEY = ("date", "unit", "column", "first", "current")


def _save_diffs(ctx: Ctx, changes: list[tuple]) -> int:
    """正式日志追加前确认差异文件持久化。上轮可能只完成了写入，重跑仍须同步。"""
    path = ctx.jobdir / "forecast_diffs.jsonl"
    try:
        try:
            before = path.read_bytes()
        except FileNotFoundError:
            if not changes:
                return 0
            before = b""
        if before and not before.endswith(b"\n"):
            raise ValueError("末行残缺")
        seen = set()
        for line in before.splitlines():
            record = json.loads(line.decode("utf-8"))
            fields = (*_DIFF_KEY, "run_id", "logged_at")
            if not isinstance(record, dict) or not all(isinstance(record.get(k), str) for k in fields):
                raise ValueError("差异记录字段不合格")
            seen.add(tuple(record[k] for k in _DIFF_KEY))

        entries = []
        for key in changes:
            if key not in seen:
                seen.add(key)
                item = dict(zip(_DIFF_KEY, key), run_id=ctx.run_id, logged_at=_now())
                entries.append(json.dumps(item, ensure_ascii=False) + "\n")
        blob = "".join(entries).encode("utf-8")
        with open(path, "ab") as fh:
            if blob:
                if fh.write(blob) != len(blob):
                    raise OSError("差异文件短写")
                fh.flush()
            os.fsync(fh.fileno())
        fsync_parent(path)
        if path.read_bytes() != before + blob:
            raise OSError("差异文件回读不符")
        return len(entries)
    except (OSError, ValueError, RecursionError) as ex:
        raise Stop(EXIT_LOG, "log", f"forecast_diffs.jsonl 解析或落盘核对失败：{type(ex).__name__}") from ex


def _append_log(ctx: Ctx, staged: Staged) -> int:
    o = ctx.opts
    f = ctx.formal_log
    if not f.exists():
        _first_enable(ctx, staged)
    elif o.adopt_log is not None or o.init_log:
        raise Stop(EXIT_LOG, "log", "正式日志已存在：不接受 --adopt-log / --init-log，不覆盖")
    try:
        data = f.read_bytes()
    except OSError as ex:
        raise Stop(EXIT_LOG, "log", f"读正式日志失败：{type(ex).__name__}")
    if not data.endswith(b"\n"):
        raise Stop(EXIT_LOG, "log", "正式日志不以换行结束：上次追加可能中断；停止并报警，不自动修复")
    if _strip_eol(data.splitlines(keepends=True)[0]) != _strip_eol(staged.header_line):
        raise Stop(EXIT_LOG, "log", "正式日志表头与暂存不一致，停止")
    size0, sha0 = len(data), sha256_bytes(data)
    try:
        rows = list(csv.reader(io.StringIO(data.decode("utf-8"), newline="")))
    except (UnicodeDecodeError, csv.Error) as ex:
        raise Stop(EXIT_LOG, "log", f"正式日志不可解析：{type(ex).__name__}")
    di, ui = rows[0].index("date"), rows[0].index("unit")
    first = {}
    for row in rows[1:]:
        if len(row) > max(di, ui):
            first.setdefault((row[di], row[ui]), row)
    new, changes = [], []
    for line, key in zip(staged.body_lines, staged.keys):
        if key not in first:
            new.append(line)
            continue
        current = next(csv.reader([line.decode("utf-8")]))
        original = first[key]
        if len(original) != len(staged.header) or len(current) != len(staged.header):
            raise Stop(EXIT_LOG, "log", "同键记录列数与表头不符，无法核对差异")
        for column, old, value in zip(staged.header, original, current):
            if column != "logged_at" and old != value:
                changes.append((*key, column, old, value))
    count = _save_diffs(ctx, changes)
    if new:                                        # 没有新行则不打开写入
        blob = b"".join(new)
        with open(f, "ab") as fh:
            fh.write(blob)
            fh.flush()
            os.fsync(fh.fileno())
        after = f.read_bytes()
        if len(after) != size0 + len(blob) or sha256_bytes(after[:size0]) != sha0 or after[size0:] != blob:
            raise Stop(EXIT_LOG, "log", "追加后前缀字节数或 SHA-256 核对失败，停止并报警")
    detail = f"追加 {len(new)} 行；追加前 {size0} 字节，SHA-256 {sha0}"
    ctx.record("log", "alarm" if count else "ok", detail + (f"；新增同键差异 {count} 条" if count else ""))
    return len(new)


# ---------------------------------------------------------------- 第 8–9 步：提升与旁注
def _promote(ctx: Ctx, staged: Staged) -> str:
    try:
        atomic_write_bytes(ctx.latest, staged.latest_bytes)
        h = sha256_bytes(ctx.latest.read_bytes())
    except OSError as ex:
        raise Stop(EXIT_PROMOTE, "promote", f"提升 latest.json 失败：{type(ex).__name__}")
    if h != sha256_bytes(staged.latest_bytes):
        raise Stop(EXIT_PROMOTE, "promote", "提升后 latest.json 字节核验失败")
    ctx.record("promote", "ok", f"latest.json SHA-256 {h}")
    return h


# ---------------------------------------------------------------- 第 8 步之后、第 9 步之前：60 日走势投影（T04 附注 D v3 §3）
# 只读暂存 history.json，写出白名单投影 history60.json。全部异常在本函数内隔离：只记 history60 / alarm，
# 不进入第 6 步核对、不抛向顶层、不影响旁注；只处理自己的临时文件，不动 latest.json、旁注与已有 history60.json。
HISTORY_SCHEMA = "wx-history/1"
HISTORY60_SCHEMA = "wx-history60/1"
HISTORY60_FILE = "history60.json"
HISTORY60_ROWS = 60
_DATE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class History60Error(ValueError):
    """源核对或投影不合规（附注 D §3）。"""


def _h60_date(x) -> bool:
    if not (isinstance(x, str) and _DATE_RX.match(x)):
        return False
    try:
        dt.date.fromisoformat(x)
    except ValueError:
        return False
    return True


def _h60_close(x) -> bool:
    return x is None or (isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and x > 0)


def _h60_temp(x) -> bool:
    return x is None or (isinstance(x, int) and not isinstance(x, bool) and -4 <= x <= 4)


def _h60_reject_constant(name):
    raise History60Error(f"history.json 含非标准 JSON 常量 {name}")


def history60_project(hist_bytes: bytes, latest_bytes: bytes, latest_sha: str) -> dict:
    """附注 D §3：源核对 → 同索引组行 → 三键重构 → 每单元取 date ≤ as_of 的最后 60 行。不合规 → History60Error。"""
    def need(ok, msg):
        if not ok:
            raise History60Error(msg)
    try:
        latest = json.loads(latest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as ex:
        raise History60Error(f"latest.json 不可解码：{type(ex).__name__}")
    need(isinstance(latest, dict) and isinstance(latest.get("units"), list), "latest.json 结构不符")
    as_of = latest.get("as_of")
    need(_h60_date(as_of), "latest.json 的 as_of 不是合法日期")
    names = [u.get("unit") if isinstance(u, dict) else None for u in latest["units"]]
    need(len(names) == 13 and len(set(names)) == 13 and all(isinstance(n, str) for n in names), "latest.json 的单元不是 13 个")
    try:
        hist = json.loads(hist_bytes.decode("utf-8"), parse_constant=_h60_reject_constant)
    except (UnicodeDecodeError, ValueError) as ex:
        raise History60Error(f"history.json 不可解码：{type(ex).__name__}")
    need(isinstance(hist, dict) and hist.get("schema") == HISTORY_SCHEMA, "history.json 的 schema 不是 wx-history/1")
    need(hist.get("as_of") == as_of, "history.json 的 as_of 与同轮 latest.json 不一致")
    units = hist.get("units")
    need(isinstance(units, dict) and set(units) == set(names) and len(units) == 13, "history.json 的单元集合不是同轮 13 个单元")
    out = {}
    for u in names:
        src = units[u]
        need(isinstance(src, dict), f"{u}：单元不是对象")
        cols = {}
        for k in ("date", "close", "temp"):
            need(isinstance(src.get(k), list), f"{u}：缺少数组 {k}")
            cols[k] = src[k]
        n = len(cols["date"])
        need(len(cols["close"]) == n and len(cols["temp"]) == n, f"{u}：date / close / temp 不等长")
        for i in range(n):
            need(_h60_date(cols["date"][i]), f"{u}：第 {i} 个日期不合法")
            need(i == 0 or cols["date"][i - 1] < cols["date"][i], f"{u}：日期重复或不是严格升序")
            need(_h60_close(cols["close"][i]), f"{u}：第 {i} 个 close 不是正有限数或 null")
            need(_h60_temp(cols["temp"][i]), f"{u}：第 {i} 个 temp 不是 −4…4 的整数或 null")
        rows = [{"date": cols["date"][i], "close": cols["close"][i], "temp": cols["temp"][i]}
                for i in range(n) if cols["date"][i] <= as_of]
        out[u] = rows[-HISTORY60_ROWS:]
    return {"schema": HISTORY60_SCHEMA, "as_of": as_of, "source_latest_sha256": latest_sha, "units": out}


def history60_bytes(obj: dict) -> bytes:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8")


def _write_history60(ctx: Ctx, staged: Staged, latest_sha: str):
    """附注 D §3 异常隔离：捕获全部非中断 Exception，清理自己的 .tmp，记 history60 / alarm 后正常返回。
    清理失败、记录失败等二次异常同样不逃逸；记录写不进时退回到脱敏的标准错误（尽力而为）。
    R1 修补（ChatGPT I03）：字节核验在临时文件阶段完成（写临时文件 → 读回 → 核验 SHA），os.replace 是提交点。
    提交点之前的失败报"未更新"（正式文件原字节不变）；提交点之后的失败（成功记录写入失败）报"已更新，但……"。"""
    tmp = None
    committed = None                                 # 提交点之后为新文件的 SHA-256
    try:
        hb = (ctx.run_dir / "staging" / "data" / "history.json").read_bytes()
        data = history60_bytes(history60_project(hb, staged.latest_bytes, latest_sha))
        h = sha256_bytes(data)
        dst = ctx.site / HISTORY60_FILE
        tmp = dst.with_name(f"{dst.name}.h60-{os.getpid()}-{time.monotonic_ns()}.tmp")
        _h60_write_tmp(tmp, data)
        if sha256_bytes(_h60_read_tmp(tmp)) != h:
            raise History60Error("临时文件字节核验失败")
        os.replace(tmp, dst)                         # 提交点
        tmp, committed = None, h
        fsync_parent(dst)
        ctx.record("history60", "ok", f"history60.json SHA-256 {h}；{len(data)} 字节")
    except Exception as ex:                          # 键盘中断等非 Exception 照原规则传播
        if committed is None:
            _history60_alarm(ctx, ex, tmp)
        elif isinstance(ex, DirSyncFailed):
            _h60_report(ctx, lambda: f"history60.json 已更新（SHA-256 {committed}），但父目录同步失败：{ex}",
                        "history60.json 已更新，但父目录同步失败")
        else:
            _h60_report(ctx, lambda: f"history60.json 已更新（SHA-256 {committed}），但成功记录写入失败：{type(ex).__name__}：{ex}",
                        "history60.json 已更新，但成功记录写入失败（报警信息生成失败）")


def _h60_write_tmp(tmp: Path, data: bytes):
    with open(tmp, "xb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def _h60_read_tmp(tmp: Path) -> bytes:
    with open(tmp, "rb") as f:
        return f.read()


def _history60_alarm(ctx: Ctx, ex: Exception, tmp):
    """提交点之前的失败：清理本函数自己的临时文件，报"未更新"。"""
    def build():
        msg = f"history60.json 未更新：{type(ex).__name__}：{ex}"
        if tmp is not None:
            try:
                tmp.unlink(missing_ok=True)
            except Exception as ex2:
                msg += f"；临时文件清理失败：{type(ex2).__name__}"
        return msg
    _h60_report(ctx, build, "history60.json 未更新（报警信息生成失败）")


def _h60_report(ctx: Ctx, build, fallback: str):
    """记 history60 / alarm（经 Ctx.redact）；任何二次异常不逃逸，runs.csv 写不进时退回脱敏的标准错误。"""
    try:
        msg = ctx.redact(build()).replace("\r", " ").replace("\n", " ")
    except Exception:
        msg = fallback
    try:
        ctx.record("history60", "alarm", msg)
    except Exception as ex3:
        try:
            _alarm(f"{msg}；runs.csv 写入失败：{type(ex3).__name__}")
        except Exception:
            pass


def _write_meta(ctx: Ctx, latest_sha: str, freeze: dict, appended: int):
    meta = {"schema": META_SCHEMA, "run_id": ctx.run_id, "status": "complete", "latest_sha256": latest_sha,
            "params_sha256": freeze["params_sha256"], "code_sha256": freeze["code_sha256"],
            "log_appended_rows": appended}
    try:
        _write_json_atomic(ctx.meta, meta)
    except OSError as ex:
        raise Stop(EXIT_PROMOTE, "meta", f"写 latest.meta.json 失败：{type(ex).__name__}（新 latest + 旧旁注，按 3.3 不授候选）")
    ctx.record("meta", "ok", json.dumps(meta, ensure_ascii=False))


# ---------------------------------------------------------------- 第 10 步：归档
def _archive(ctx: Ctx):
    """保留最近 keep_runs 个运行目录，旧的整目录移入 _old/（同名加后缀，不覆盖、不删除）；
    txn.json 中状态不是 closed 的事务登记的运行目录不移动；txn.json 无法确认时不归档。"""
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
            dst = _unique(ctx.old / d.name)
            os.rename(d, dst)
            moved.append(dst.name)
        except OSError as ex:
            errors.append(f"{d.name}: {type(ex).__name__}")
    if moved or errors:
        ctx.record("archive", "ok" if not errors else "error",
                   json.dumps({"moved": moved, "errors": errors, "protected": sorted(protected)}, ensure_ascii=False))
        if errors:
            _alarm(f"归档运行目录失败：{errors}")


# ---------------------------------------------------------------- 命令行
def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="T04 wx 包装任务（设计 v1.6 第 2.1 节）")
    ap.add_argument("--root", default=str(TOOLS.parent), help="项目根（默认本仓库）")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--init-log", action="store_true", help="首次启用：确认旧位置无既存日志后，以暂存表头新建正式日志")
    g.add_argument("--adopt-log", metavar="路径", help="首次启用：把既存日志逐字节复制为正式日志并登记来源")
    ap.add_argument("--locked-timeout", type=float, default=120.0, help="等待更新子进程报告已取锁的秒数")
    ap.add_argument("--update-timeout", type=float, default=UPDATE_TIMEOUT_S, help="更新子进程总时限（秒）")
    ap.add_argument("--infer-timeout", type=float, default=INFER_TIMEOUT_S, help="推理子进程总时限（秒）")
    a = ap.parse_args(argv)
    return run(Options(root=Path(a.root), environ=dict(os.environ), init_log=a.init_log,
                       adopt_log=Path(a.adopt_log) if a.adopt_log else None, locked_timeout_s=a.locked_timeout,
                       update_timeout_s=a.update_timeout, infer_timeout_s=a.infer_timeout))


if __name__ == "__main__":
    sys.exit(main())
