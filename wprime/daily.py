"""每日运行 `python -m wprime daily`（设计 §5.1–§5.2、§7 暖机；补充登记 A §0 前置核验）。

顺序：补充登记 A 令牌核验（不通过即退出，不写任何文件）→ 单写锁（取不到即退出，不写）→ 恢复（暂存、半行）
→ 启动（暖机证据、warmup.json、launch.json；未完成则不写任何主行）→ 上线前分支（一次性，按日期）
→ 上线后分支（固定交易日日历推进，截止 C_d）→ 存证（同一摘要续申请，截止 C_d）→ 收据 → 诊断档、初判档。
"""
from __future__ import annotations
import datetime as dt
import errno, json, os, sys
from contextlib import contextmanager
from pathlib import Path
import pandas as pd
from asn1crypto import tsp
from fwd import tsa as TS
from fwd.fsio import LocalStoreError
from fwd.payload import ChainError
from fwd.sources import SourceError
from fwd.config import FrozenMismatch
from fwd.cal import CalendarError
from fwd.attest import snapshot_manifest_from_payload
from fwd.timeutil import Clock, ET, at_et
from . import constants as K, records as R, source as SRC, attest as AT, launch as LA
from .calc import Ctx, compute_from_payload
from .chain import Incident, read_complete_lines, repair_tail, seal_row, verify_chain
from .lock import LockBusy, WLock


class Logger:
    def __init__(self, paths: R.Paths, date: str, echo=True):
        self.p = os.path.join(paths.logs, f"{date}.log")
        self.echo = echo

    def __call__(self, msg):
        os.makedirs(os.path.dirname(self.p), exist_ok=True)
        line = f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {msg}"
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if self.echo:
            try:
                print(line)
            except UnicodeEncodeError:
                print(line.encode("ascii", "backslashreplace").decode("ascii"))


def cutoff(cal, d: str) -> dt.datetime:
    """C_d = d 之后下一交易日美东 09:30。"""
    return at_et(cal.next_after(d).date(), K.COMMIT_CUTOFF_ET)


# ---------------------------------------------------------------- 主行
def _blank(date: str, phase: str) -> dict:
    return dict(schema=K.SCHEMA, date=date, status=None, phase=phase, reason=None,
                source_payload_hash=None, source_payload_line=None, upto=None, hy_obs_date=None,
                reb60=None, mom20=None, pull10=None, G2=None, L1=None, L2=None, L3=None, L5=None,
                L4_payload=None, L4_recomputed=None, A_prime=None, n_prime=None, W_prime=None, W=None,
                wprime_code_sha256=K.code_sha256(), design_sha256=K.DESIGN_SHA256,
                prereg_sha256s=list(K.PREREG_SHA256S), engine_sha256=None, params_sha256=None,
                rwarn_params_sha256=None, closures_sha256=None, snapshot_manifest_hash=None)


def computed_row(ctx: Ctx, src: dict, phase: str, prev_hash: str, now: dt.datetime) -> dict:
    p = src["payload"]
    row = _blank(p["date"], phase)
    row.update(compute_from_payload(ctx, p))
    code = p.get("code") or {}
    row.update(source_payload_hash=src["hash"], source_payload_line=src["line"],
               engine_sha256=code.get("engine_sha256"), params_sha256=code.get("params_sha256"),
               rwarn_params_sha256=code.get("rwarn_params_sha256"), closures_sha256=code.get("closures_sha256"),
               snapshot_manifest_hash=snapshot_manifest_from_payload(p))
    row.update(computed_at=now.isoformat(), prev_hash=prev_hash)
    return row


def sealed_row(date: str, phase: str, reason: str, prev_hash: str, now: dt.datetime) -> dict:
    row = _blank(date, phase)
    row.update(status="sealed_missing", reason=reason, computed_at=now.isoformat(), prev_hash=prev_hash)
    return row


def _chain_tail(paths: R.Paths) -> tuple[str, str | None]:
    lines = R.main_lines(paths)
    if not lines:
        return K.GENESIS, None
    o = json.loads(lines[-1])
    return o["row_hash"], o["date"]


def write_row(paths: R.Paths, row: dict) -> str:
    """暂存先行 → 提升。返回 attest_hash。"""
    r, b = seal_row(row)
    st = R.make_stage(b, R.new_salt())
    R.write_stage(paths, st)
    return _promote(paths, st)


# ---------------------------------------------------------------- 恢复
_LOCAL = (Incident, LA.LaunchIncident, LocalStoreError, OSError, ChainError, SourceError, FrozenMismatch, CalendarError)
_FORMAT = (ValueError, TypeError, KeyError, IndexError, AttributeError, OverflowError)


def _reason(exc):
    """仅输出固定类别和系统错误码，不携带路径、远端回显或原始证据。"""
    if isinstance(exc, LA.LaunchIncident):
        # 只摘取冻结绑定检查中的固定项目名，排除文件内容与路径。
        items = ("launch.json 缺失", "warmup.json 缺失", "warmup.json 的证据", "warmup.json",
                 "launch.json", "schema", "上线日", "bundle")
        return "上线文件与冻结暖机绑定不符：" + "、".join(k for k in items if k in str(exc))
    if isinstance(exc, Incident):
        return getattr(exc, "safe_reason", "本地记录不一致（Incident）")
    cause = exc.__cause__ if isinstance(exc, LocalStoreError) else exc
    if isinstance(cause, OSError) and cause.errno is not None:
        return f"{type(exc).__name__} {errno.errorcode.get(cause.errno, cause.errno)}"
    return type(exc).__name__


def _conflict(reason, date=None):
    # reason 只接收内部固定文案，日期须已校验。
    err = Incident(reason)
    err.safe_reason = reason
    err.date = date
    return err


@contextmanager
def _reading_evidence():
    """只在解读本地证据时转换结构和格式错误，申请、写盘等路径的程序错误外传。"""
    try:
        yield
    except _FORMAT as exc:
        raise _conflict("本地证据格式错误：" + _reason(exc)) from exc


@contextmanager
def _store_integrity():
    """fwd.store 用普通 RuntimeError 报告这两项完整性错误，文件名不得进入事故档。"""
    try:
        yield
    except RuntimeError as exc:
        if type(exc) is RuntimeError and str(exc).endswith(" 哈希不符"):
            for kind in ("种子存档", "快照"):
                if str(exc).startswith(kind + " "):
                    raise _conflict(kind + "哈希不符") from exc
        raise


def _stderr(message):
    try:
        print(message, file=sys.stderr)
    except Exception:
        pass  # 最后的诊断出口，不可覆盖首因


def _safe_logger(paths, date, echo):
    try:
        logger = Logger(paths, date, echo)
    except Exception:
        _stderr("运行日志初始化失败")
        logger = None

    def log(message):
        if logger is not None:
            try:
                logger(message)
                return
            except Exception:
                pass
        _stderr("运行日志不可用，继续按主记录状态处理")
    return log


def _record_incident_safe(result, paths, now, phase, exc):
    reason = f"{phase}：{_reason(exc)}"
    result["incidents"].append(reason)
    result["status"] = "incident"
    try:
        R.incident(paths, getattr(exc, "date", None), reason, now)
    except Exception as secondary:
        result["incident_log_errors"].append(_reason(secondary))
        _stderr("事故档写入失败，首因：" + reason)


def _salt_index(paths, *, allow_tail=False):
    """完整行逐条核对，不能让后写的同日盐覆盖前一条。"""
    lines, tail = read_complete_lines(paths.salts)
    if tail and not allow_tail:
        raise _conflict("盐残尾须由暂存修复")
    salts = {}
    for line in lines:
        salt = json.loads(line)
        if not isinstance(salt, dict) or not isinstance(salt.get("date"), str):
            raise _conflict("盐记录缺少有效日期")
        d = salt["date"]
        if dt.date.fromisoformat(d).isoformat() != d:
            raise _conflict("盐记录日期格式错误")
        if d in salts:
            raise _conflict("同日盐记录重复或冲突", d)
        salts[d] = salt
    return salts


def _promote(paths, st, *, recovering=False):
    """新写、恢复均先核完整盐行。只有已核验的恢复暂存能补合法残尾。"""
    with _reading_evidence():
        _salt_index(paths, allow_tail=recovering)
    try:
        return R.promote(paths, st)
    except (ValueError, KeyError, TypeError):
        # JSON 整数超限也会抛普通 ValueError。独立确认主行或盐损坏，否则原异常外传。
        with _reading_evidence():
            if verify_chain(R.main_lines(paths))["first_break"] is not None:
                raise _conflict("提升时主行链核对失败", st["date"])
            _salt_index(paths)
        raise


def recover(paths: R.Paths, log, now) -> set:
    """按日期恢复，首错向持锁入口报告，由入口统一登记一次。"""
    try:
        dates = sorted(n[:-5] for n in os.listdir(paths.staging) if n.endswith(".json"))
    except FileNotFoundError:
        dates = []
    except OSError as exc:
        raise _conflict("暂存不一致，枚举失败：" + _reason(exc)) from exc
    for d in dates:
        try:
            if dt.date.fromisoformat(d).isoformat() != d:
                raise ValueError
        except ValueError as exc:
            raise _conflict("暂存不一致，文件名日期非法") from exc
        try:
            with _reading_evidence():
                st = R.read_stage(paths, d)
                if not isinstance(st, dict) or "_bad" in st or st.get("date") != d or R.verify_stage(st):
                    raise _conflict("暂存核验失败")
            _promote(paths, st, recovering=True)
        except _LOCAL as exc:
            raise _conflict(f"{d} 暂存不一致，保留现场：" + _reason(exc), d) from exc
        log(f"{d} 从暂存补完提升")
    if read_complete_lines(paths.main)[1]:
        raise _conflict("主行残尾缺少暂存依据")
    # 即使没有待恢复暂存，也要在创建任何新暂存前拦截坏盐及无依据残尾。
    with _reading_evidence():
        _salt_index(paths)
    return set()


def _check_receipts(paths, expected, *, repaired=False):
    """完整行严格按六列及原字节核对，残尾须是一个尚未写入的唯一候选的前缀。"""
    header = R.receipt_header()
    wanted = {}
    for item in expected:
        key = (item["date"], item["attest_hash"], item["tsr_sha256"])
        line = R.receipt_line(item)
        if wanted.setdefault(key, line) != line:
            raise _conflict("同键收据候选冲突")
    lines, tail = read_complete_lines(paths.receipts)
    if lines and lines[0] != header:
        raise _conflict("收据表头不符")
    seen = set()
    for line in lines[1:]:
        fields = line.decode("utf-8").split(",")
        if len(fields) != 6:
            raise _conflict("收据必须为六列")
        key = fields[0], fields[2], fields[5]
        if key in seen or wanted.get(key) != line:
            raise _conflict("收据重复或与有效令牌不符")
        seen.add(key)
    if tail:
        matches = [key for key, line in wanted.items() if line.startswith(tail)]
        if repaired or (not lines and not header.startswith(tail)):
            raise _conflict("收据残尾或表头不符")
        if lines and (len(matches) != 1 or matches[0] in seen):
            raise _conflict("收据残尾无唯一未写候选")


def _summary(paths, row, salts):
    d = row["date"]
    salt = salts[d]
    raw = bytes.fromhex(salt["salt_hex"])
    if len(raw) != 32 or salt["row_hash"] != row["row_hash"] or salt["date"] != d:
        raise _conflict("盐与主行不符", d)
    commit = R.commit_of(raw, row["row_hash"])
    expected = R.build_summary(row, commit)
    got = R.read_summary(paths, d)
    if got is None or got[1] != expected or got[0] != R.sha(expected):
        raise _conflict("正式摘要缺失或与主行、盐不符", d)
    return commit, got[0]


def _checked_candidates(paths, d, ah, deadline, params, roots, inter, comp):
    # 仅枚举 .tsr 无法发现完成记录所声明的令牌已丢失。
    folder = Path(paths.tsa_dir(d))
    try:
        names = os.listdir(folder)
    except FileNotFoundError:
        names = []
    files = {n: (folder/n).read_bytes() for n in names if not n.startswith(".")}
    for name, data in files.items():
        if not name.endswith(".verify.json"):
            continue
        tag = name.removesuffix(".verify.json")
        try:
            rec = json.loads(data)
        except ValueError as exc:
            # 标记缺席仍按未完成处理。已落盘却无法解析的标记是本地证据损坏。
            raise _conflict("核验记录 JSON 解析失败：" + _reason(exc), d) from exc
        if not isinstance(rec, dict) or rec.get("tag") != tag:
            continue
        if AT.tag_incomplete(files, tag) or (rec.get("ok") and "tsr_sha256" not in rec):
            raise _conflict("完成记录与令牌或 CRL 不符", d)
        # 已完成的请求须能完整解码。仅加载外层不足以触发 ASN.1 的延迟解析。
        try:
            tsp.TimeStampReq.load(files[tag + ".tsq"], strict=True).native
        except _FORMAT as exc:
            raise _conflict("已完成存证的请求 .tsq 无法解析", d) from exc
    candidates = AT.saved_candidates(paths, d, ah, deadline, params, roots, inter, comp)
    if any(c.get("other_digest") and c.get("valid") for c in candidates):
        raise _conflict("存在其他摘要的有效令牌", d)
    return candidates


def _attest_rows(paths, rows, cal, clock, params, roots, inter, comp, tsa_post, crl_fetch, result, log):
    with _reading_evidence():
        salts = _salt_index(paths)
    expected = []
    for row in rows:
        d = row["date"]
        with _reading_evidence():
            commit, ah = _summary(paths, row, salts)
            deadline = cutoff(cal, d)
            args = paths, d, ah, deadline, params, roots, inter, comp
            candidates = _checked_candidates(*args)
        if row["status"] != "computed" or row["phase"] != "live":
            continue
        if clock.now() < deadline and not any(c.get("ok") for c in candidates):
            # 远端异常已由 TSA 转为记录。此处外传的本地异常必须中止。
            recs = AT.acquire(paths, d, ah, deadline, clock, params, roots, inter, tsa_post, crl_fetch,
                              lambda _: log(f"{d} TSA 请求状态已记录"), comp)
            for rec in recs:
                if rec.get("error"):
                    result["attest_warnings"].append(f"{d} TSA 请求失败")
                if rec.get("crl_errors"):
                    result["attest_warnings"].append(f"{d} CRL 请求失败")
            with _reading_evidence():
                candidates = _checked_candidates(*args)
        with _reading_evidence():
            expected.extend(AT.expected_receipts(paths, d, commit, ah, deadline, params, roots, inter, comp))
        if any(c.get("ok") for c in candidates):
            result["attested"].append(d)
    return expected


# ---------------------------------------------------------------- 主流程
def default_ctx(env) -> Ctx:
    from fwd.config import import_engine
    from fwd.store import Store, SnapshotIndex, load_seed
    from fwd.cal import Calendar
    P = env.params
    engine, run_mod = import_engine(P)
    store = Store(load_seed(env.data_dir, P["seed_end"]), SnapshotIndex(env.data_dir), P["seed_end"])
    return Ctx(P=P, engine=engine, RP=run_mod.PARAMS, store=store, cal=None)


def run_daily(env, wdir: str | None = None, clock: Clock | None = None, ctx: Ctx | None = None, trust=None,
              compromised: dict | None = None, tsa_post=TS.urllib_post, crl_fetch=TS.urllib_get_bytes,
              site_dir: str | None = None, site_ref: str = "origin/main", fetch_site: bool = True,
              token_dir: str = K.SUPPLEMENT_A_TOKEN_DIR, echo: bool = True) -> dict:
    """env：fwd.config.Env（只读：记录器参数与 data/forward）。wdir 缺省 = data/forward/wprime。"""
    clock = clock or Clock()
    P = env.params
    wdir = wdir or os.path.join(env.data_dir, K.SUBDIR)
    paths = R.Paths(wdir)
    now = clock.now()
    run_date = str(now.astimezone(ET).date())
    result = dict(status=None, date=run_date, written=[], sealed=[], attested=[], incidents=[],
                  incident_log_errors=[], attest_warnings=[], diag_errors=[])
    try:
        if trust is None:
            from fwd.daily import load_trust
            trust = load_trust(env)
        roots, inter = trust
        if compromised is None:
            from fwd.evaluate import load_compromised
            compromised, _ = load_compromised(P)
        tok = LA.check_supplement_token(P, roots, inter, now, token_dir, compromised)
        if not tok["ok"]:
            result.update(status="token_fail", token=tok)
            return result
        tok["verified_at"] = clock.now().isoformat()
        lk = WLock(paths.lock)
        lk.__enter__()
    except LockBusy:
        result["status"] = "locked"
        return result
    except _LOCAL + _FORMAT as exc:
        # 未持锁，不能写事故档。
        result.update(status="incident", incidents=["前置核验或取锁：" + _reason(exc)])
        return result
    try:
        log = _safe_logger(paths, run_date, echo)
        log("补充登记 A 令牌核验通过")
        try:
            with _store_integrity():
                _run_locked(env, paths, clock, ctx, roots, inter, compromised, tsa_post, crl_fetch,
                            site_dir, site_ref, fetch_site, tok, result, log)
        except LA.LaunchIncomplete:
            result.update(status="launch_incomplete", reason="启动条件未就绪")
        except _LOCAL as exc:
            _record_incident_safe(result, paths, now, result.get("phase", "初始化"), exc)
            log("【事故】" + result["incidents"][0])
        result.pop("phase", None)
        if result["incidents"]:
            result["status"] = "incident"
        elif result["status"] is None:
            result["status"] = "ok"
        return result
    finally:
        lk.__exit__()


def _run_locked(env, paths, clock, ctx, roots, inter, comp, tsa_post, crl_fetch, site_dir, site_ref, fetch_site,
                tok, result, log):
    P = env.params
    run_date = result["date"]
    if ctx is None:
        with _reading_evidence():
            ctx = default_ctx(env)
    if ctx.cal is None:
        from fwd import closures as CL
        from fwd.cal import Calendar
        with _reading_evidence():
            shut, probs = CL.local_valid(P, roots, inter, compromised=comp)
        for pr in probs:
            log(f"【非计划休市登记无效，已忽略】{pr}")
        ctx.cal = Calendar.load(shut=shut)
    cal = ctx.cal
    result["phase"] = "暂存恢复"
    stopped = recover(paths, log, clock.now())
    if stopped or result["incidents"]:
        raise _conflict("暂存不一致，停止恢复")
    result["phase"] = "上线与源载荷"
    with _reading_evidence():
        first_run = LA.read_launch(paths) is None
        try:
            launch = LA.ensure_launch(paths, ctx, env.data_dir, run_date, clock.now, site_dir, site_ref, fetch_site,
                                      roots, inter, comp, tok, log)
        except RuntimeError as exc:
            # launch._atomic_write 的回读失败使用普通 RuntimeError，其他程序异常仍外传。
            if type(exc) is RuntimeError and str(exc) in (f"{paths.launch} 回读不一致", f"{paths.warmup} 回读不一致"):
                raise _conflict("启动文件回读不一致") from exc
            raise
        D_launch = launch["D_launch"]
        pays = SRC.load_payloads(env.data_dir)
        have = R.rows_by_date(paths)
        need_start = not have and not any(json.loads(l).get("event") == "first_row_compute_started"
                                for l in _log_lines(paths.launch_log))
    if need_start:
        R.append_log(paths.launch_log, dict(event="first_row_compute_started", at=clock.now().isoformat(),
                                            first_run=first_run))
    # 4. 上线前分支（L′ ≤ d < D_launch）
    # Gemini S01：上线前分支对有源载荷之日取 Store.obs('oas', source_payload.snapshot_frozen_at)，即预登记 §3
    # 所述"当时 STORE 中的数据"按各日快照截点的精确无后视实现。（见 calc.compute_from_payload）
    result["phase"] = "计算与主行提升"
    for m in cal.sessions(K.L_PRIME, pd.Timestamp(D_launch) - pd.Timedelta(days=1)):
        d = str(m.date())
        if d in stopped:
            raise _conflict("暂存不一致", d)
        if d in have:
            continue
        with _reading_evidence():
            prev, _ = _chain_tail(paths)
        src = pays.get(d)
        with _reading_evidence():
            row = (computed_row(ctx, src, "prelaunch_backfill", prev, clock.now()) if src else
                   sealed_row(d, "prelaunch_backfill", "无源载荷", prev, clock.now()))
        write_row(paths, row)
        result["written"].append(d)
        log(f"上线前补算 {d}：{row['status']}")
    # 5. 上线后分支（d ≥ D_launch，按固定交易日日历）
    for m in cal.sessions(D_launch, run_date):
        d = str(m.date())
        with _reading_evidence():
            have = R.rows_by_date(paths)
        if d in stopped:
            raise _conflict("暂存不一致", d)
        if d in have:
            continue
        C = cutoff(cal, d)
        with _reading_evidence():
            prev, _ = _chain_tail(paths)
        src = pays.get(d)
        if clock.now() < C:
            if src is None:
                log(f"{d} 截止前源载荷尚不存在：本次不写行")
                break
            with _reading_evidence():
                row = computed_row(ctx, src, "live", prev, clock.now())
            write_row(paths, row)
            result["written"].append(d)
            log(f"{d} 主行已写：{row['status']}")
        else:
            why = "截止前未运行或源载荷未到" if src is None else "截止前未运行（源载荷已存在，重算只进诊断档）"
            write_row(paths, sealed_row(d, "live", why, prev, clock.now()))
            result["sealed"].append(d)
            log(f"{d} 已过截止 C_d：封存（{why}）")
    result["phase"] = "摘要与存证"
    with _reading_evidence():
        checked = verify_chain(R.main_lines(paths))
    if checked["first_break"] is not None:
        raise _conflict("主行链核对失败")
    rows = checked["rows"]
    expected = _attest_rows(paths, rows, cal, clock, P, roots, inter, comp, tsa_post, crl_fetch, result, log)
    result["phase"] = "收据"
    with _reading_evidence():
        _check_receipts(paths, expected)
    AT.repair_receipts(paths, expected)
    with _reading_evidence():
        _check_receipts(paths, expected, repaired=True)
    n = AT.sync_receipts(paths, expected)
    if n:
        log(f"收据新增 {n} 行")
    result["phase"] = "诊断"
    try:
        _diagnostics(paths, ctx, rows, pays, clock.now(), log)
    except (OSError, LocalStoreError, _DiagnosticFormatError) as exc:
        result["diag_errors"].append(_reason(exc))
        log("诊断档更新失败：" + _reason(exc))
    result["phase"] = "首次写成登记"
    with _reading_evidence():
        need_written = rows and not any(json.loads(l).get("event") == "first_row_written"
                                        for l in _log_lines(paths.launch_log))
    if need_written:
        R.append_log(paths.launch_log, dict(event="first_row_written", at=clock.now().isoformat(), date=rows[0]["date"],
                                            note="登记事件 A 以首次正式主行实际写入为触发"))


def _log_lines(p):
    lines, _ = read_complete_lines(p)
    return lines


class _DiagnosticFormatError(ValueError):
    """仅表示诊断档中已保存的行无法解析。"""


def _diagnostics(paths, ctx, rows, pays, now, log):
    seen = set()
    for line in _log_lines(paths.diag):
        try:
            item = json.loads(line)
        except ValueError as exc:
            raise _DiagnosticFormatError from exc
        if not isinstance(item, dict) or not all(isinstance(item.get(k), str) for k in ("date", "source_payload_hash")):
            raise _DiagnosticFormatError
        seen.add((item["date"], item["source_payload_hash"]))
    for row in rows:
        d = row["date"]
        if row["status"] != "sealed_missing" or row["phase"] != "live" or d not in pays:
            continue
        src = pays[d]
        if (d, src["hash"]) in seen:
            continue
        c = compute_from_payload(ctx, src["payload"])
        R.append_log(paths.diag, dict(kind="after_cutoff_recompute", date=d, source_payload_hash=src["hash"],
                                      at=now.isoformat(), **{k: c.get(k) for k in
                                      ("status", "G2", "W_prime", "L4_payload", "L4_recomputed")}))
        log(f"{d} 截止后到达的源载荷：重算只记诊断档")


def check_integrity(paths: R.Paths) -> dict:
    return verify_chain(R.main_lines(paths))
