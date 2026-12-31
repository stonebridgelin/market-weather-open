"""每日记录（设计 4.1–4.3）：ET 18:05 由计划任务启动。

流程：冻结检查 → 唯一快照（重试至全部取得或 18:30）→ 读 market-risk 一次 → 补写漏跑日（is_backfill）
→ 当日载荷（每日唯一，已有则不重算）→ 存证摘要 → RFC 3161 令牌（主→备，19:00 期限）→ 收据
→ 状态机派生台账 → 推送公开仓库。本地证据冲突或写盘失败停止发布，已写的载荷不改。
"""
from __future__ import annotations
import datetime as dt
import json, os, traceback
import pandas as pd
from . import canon, payload as PL, attest as AT, receipts as RC, publish as PB, tsa as TS
from .cal import Calendar, master_calendar
from .config import Env, code_hashes, import_engine, sha256_file, check_frozen, PARAMS_FILE, HERE
from .compute import compute_frame, pu
from .mr import read_mr
from .sources import parse_body, SourceError, sanity, urllib_get
from .fsio import LocalStoreError
from .store import check_local, Store, SnapshotIndex, load_seed
from .timeutil import Clock, ClockError, ET, at_et, iso, http_date, parse_iso


class Logger:
    def __init__(self, data_dir, date):
        self.p = os.path.join(data_dir, "logs", f"{date}.log")
        os.makedirs(os.path.dirname(self.p), exist_ok=True)

    def __call__(self, msg):
        line = f"{dt.datetime.now(dt.timezone.utc).isoformat(timespec='seconds')} {msg}"
        with open(self.p, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        try:
            print(line)
        except UnicodeEncodeError:            # Windows 计划任务重定向到非 UTF-8 控制台时
            print(line.encode("ascii", "backslashreplace").decode("ascii"))


def _os_lock(f, blocking_s: float = 0.0) -> bool:
    """对文件偏移 0 起 1 字节加操作系统独占锁；blocking_s > 0 时在该时长内重试。成功返回 True。"""
    import time
    end = time.monotonic() + blocking_s
    while True:
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            if time.monotonic() >= end:
                return False
            time.sleep(0.05)


def _os_unlock(f):
    f.seek(0)
    if os.name == "nt":
        import msvcrt
        msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)


class RunLock:
    """操作系统文件锁（Gemini-S1、v8R5-B01）：进程结束（含被强制结束、断电后重启）时由系统自动释放。
    - `.run.lock`：记录器之间的互斥，只由记录器取得；
    - `.run.busy`：运行中标志，记录器在整个运行期间持有。网站生成器只对它做瞬时的非阻塞探测（取得即立刻释放），
      以"能否取得"判断记录器是否在运行，不看文件是否存在；记录器取它时最多重试 10 秒，通常可避开探测的瞬间。
      若 10 秒内仍取不到，本次运行明确失败（抛出错误，错误输出记入计划任务日志 scheduler.log），
      由正常的计划任务或操作规程重试；不会为强行继续而删除锁文件。
    两个文件都保留、不删除；有无文件不代表是否在运行。"""
    BUSY = ".run.busy"

    def __init__(self, data_dir):
        self.p = os.path.join(data_dir, ".run.lock")
        self.pb = os.path.join(data_dir, self.BUSY)
        self.f = self.fb = None

    def __enter__(self):
        os.makedirs(os.path.dirname(self.p), exist_ok=True)
        f = open(self.p, "a+b")
        if not _os_lock(f):
            f.close()
            raise RuntimeError(f"另一个记录器正在运行（{self.p} 已被另一进程锁定）")
        fb = open(self.pb, "a+b")
        if not _os_lock(fb, blocking_s=10.0):
            fb.close(); _os_unlock(f); f.close()
            raise RuntimeError(f"无法取得运行中标志锁 {self.pb}")
        self.f, self.fb = f, fb
        return self

    def __exit__(self, *a):
        try:
            try:
                _os_unlock(self.fb)
            finally:
                self.fb.close(); self.fb = None
        finally:
            try:
                _os_unlock(self.f)
            finally:
                self.f.close(); self.f = None


# ---------------------------------------------------------------- 快照
def freeze_snapshot(env: Env, clock: Clock, http_get, cal: Calendar, run_date: str, log, mr_reader=None) -> dict:
    """唯一快照：每个输入自动重试，直到全部取得预期观测日或到达输入截止；在较早时刻一次性冻结。

    输入截止是硬截止（I1-B01）：截止时刻或之后不再发出请求；每次请求的超时裁到截止前剩余时间；
    截止之后才返回的响应一律丢弃，保留截止前的候选。记录器在截止之后才启动（迟到运行）时只取一轮，
    该日按时判定必然不成立。
    时钟：HTTP Date/Age 只记录（C2 第 1.1 版），本机时钟由运行开始与冻结后的时间戳校时令牌证明。"""
    P = env.params
    cutoff = at_et(run_date, P["input_cutoff"])
    late = clock.now() >= cutoff
    want = {n: (pd.Timestamp(run_date) if s["expected_lag"] == 0 else cal.prev(run_date, s["expected_lag"]))
            for n, s in P["sources"].items()}
    cand = {}       # name -> dict(body, received_at, http_date, series)
    done = set()
    events = []     # 每次请求的记录（写入日志与快照清单）
    mr_last = None  # market-risk 文件在截止之前的最后一次读取（每轮开始时读；I2-B01）
    seq = [0]       # 事件生成顺序（C2 第 1.3 版：trace 按 seq 校验单调时间不减）

    def next_seq():
        seq[0] += 1
        return seq[0]

    def read_mr_now():
        """读取开始与完成都须在截止之前；完成越过截止的读取丢弃，不覆盖之前的候选（I3-B01）。
        read_mr 一次读入全部字节后再解析，所用版本即这一份字节；read_at 记完成时刻。"""
        nonlocal mr_last
        if mr_reader is None or not (late or clock.now() <= cutoff):
            return
        started = clock.now()
        got = mr_reader()
        done = clock.now()
        done_m = clock.monotonic()
        if late or done <= cutoff:
            mr_last = dict(got, read_started_at=iso(started), read_at=iso(done), read_mono=done_m, read_seq=next_seq())
        else:
            log(f"market-risk 文件读取在输入截止之后才完成（{iso(done)}），丢弃这次读取")
    while True:
        read_mr_now()
        skew_bad = 0
        tried = 0
        for n, s in P["sources"].items():
            if n in done:
                continue
            now = clock.now()
            if not late and now >= cutoff:
                break
            timeout = 30.0 if late else min(30.0, (cutoff - now).total_seconds())
            if timeout <= 0:
                break
            tried += 1
            try:
                st, hd, body = http_get(s["url"], timeout)
            except Exception as e:
                log(f"取数 {n} 失败：{type(e).__name__}: {e}")
                events.append(dict(source=n, result="error")); continue
            rt = clock.now()
            rt_m = clock.monotonic()
            rt_seq = next_seq()
            if not late and rt > cutoff:
                log(f"取数 {n} 的响应在输入截止之后才返回（{iso(rt)}），丢弃")
                events.append(dict(source=n, result="after_cutoff", received_at=iso(rt))); continue
            hdt = http_date(hd.get("date"))
            age = 0.0
            try:
                age = float(hd.get("age") or 0)
            except ValueError:
                pass
            # HTTP 时间只记录、不用于取舍（C2 第 1.1 版）：本机时钟由时间戳校时令牌证明（fwd/clockcheck.py）
            http_skew = None
            if hdt:
                http_skew = dict(date=round((rt - hdt).total_seconds(), 1),
                                 date_plus_age=round((rt - hdt - dt.timedelta(seconds=age)).total_seconds(), 1))
            try:
                ser = parse_body(s["kind"], body, n)        # 按来源解析（C3）：vix 在解析层执行收盘门槛
                sanity(n, ser, since=P["seed_end"])
                if ser.index.max() > pd.Timestamp(run_date):
                    raise SourceError("包含运行日之后的观测")
            except SourceError as e:
                log(f"取数 {n} 内容不合格：{type(e).__name__}: {e}")
                events.append(dict(source=n, result="bad_content", received_at=iso(rt))); continue
            if n in cand:
                old = cand[n]["series"].index
                missing = old[old > pd.Timestamp(P["seed_end"])].difference(ser.index)
                if ser.index.max() < old.max() or len(missing):
                    sample = [str(d.date()) for d in missing[:5]]
                    log(f"取数 {n} 覆盖回退，保留原候选：缺 {len(missing)} 日，样本 {sample}")
                    events.append(dict(source=n, result="degraded_kept_prev", received_at=iso(rt),
                                       missing_count=len(missing), missing_sample=sample))
                    continue
            cand[n] = dict(body=body, received_at=rt, received_mono=rt_m, received_seq=rt_seq, http_date=hdt, series=ser)
            events.append(dict(source=n, result="ok", received_at=iso(rt), has_expected=bool(want[n] in ser.index),
                               http_skew=http_skew))
            if want[n] in ser.index:
                done.add(n)
        if len(done) == len(P["sources"]) or late or clock.now() >= cutoff:
            break
        clock.sleep(min(float(P["fetch_retry_seconds"]), max(0.0, (cutoff - clock.now()).total_seconds())))
    read_mr_now()                  # 冻结时若仍在截止之前，以此刻为准；否则保留截止前最后一次读取
    frozen_at = clock.now()
    frozen_mono = clock.monotonic()
    frozen_seq = next_seq()
    return dict(cand=cand, done=done, want={k: str(v.date()) for k, v in want.items()}, frozen_at=frozen_at,
                late=late, events=events, mr=mr_last, frozen_mono=frozen_mono, frozen_seq=frozen_seq)


def save_snapshot(env: Env, idx: SnapshotIndex, run_date: str, snap: dict) -> list[dict]:
    recs = []
    for n, c in sorted(snap["cand"].items()):
        kind = env.params["sources"][n]["kind"]
        recs.append(idx.save(run_date, n, kind, c["body"], iso(c["received_at"]),
                             iso(c["http_date"]) if c["http_date"] else None, used=True))
    return recs


# ---------------------------------------------------------------- 载荷
def compute_day(env: Env, engine, RP: dict, store: Store, cal: Calendar, date: str, upto) -> pd.DataFrame:
    P = env.params
    seed_idx = store.seed["spx"].index
    master = master_calendar(seed_idx, cal, P["seed_end"], date)
    return compute_frame(engine, RP, master, store.obs("spx", upto), store.obs("vix", upto), store.obs("oas", upto))


def _src_meta(store: Store, name: str, upto, rec_by_name: dict, obs_date) -> dict:
    r = rec_by_name.get(name)
    return dict(source=name, snapshot_sha256=r["sha256"] if r else None, snapshot_file=r["file"] if r else None,
                received_at=r["received_at"] if r else None,
                observation_date=None if obs_date is None else str(pd.Timestamp(obs_date).date()))


def _avail_obs_date(obs: pd.Series, master: pd.DatetimeIndex, date, lag: int, max_age: int):
    """可用值来自哪个观测日（与 engine.map_external 相同的规则）。"""
    i = master.get_loc(pd.Timestamp(date))
    ci = i - lag
    if ci < 0:
        return None
    cut = master[ci]
    o = obs.dropna()
    o = o[o.index <= cut]
    if o.empty:
        return None
    od = o.index[-1]
    pos = master.searchsorted(od, side="right") - 1
    return od if ci - pos <= max_age else None


def build_payload(env: Env, engine, RP: dict, store: Store, cal: Calendar, date: str, upto, recs: list[dict],
                  mr_info: dict, is_backfill: bool, prev_hash: str, computed_at, frozen_at, code: dict,
                  run_started_at=None, late_start: bool = False, clock_check: dict | None = None) -> dict:
    P = env.params
    df = compute_day(env, engine, RP, store, cal, date, upto)
    r = df.loc[pd.Timestamp(date)]
    master = df.index
    by = {x["source"]: x for x in recs}
    spx_obs, vix_obs, oas_obs = store.obs("spx", upto), store.obs("vix", upto), store.obs("oas", upto)
    spx_od = pd.Timestamp(date) if pd.Timestamp(date) in spx_obs.index else None
    vix_od = _avail_obs_date(vix_obs, master, date, 0, RP["max_age"])
    oas_od = _avail_obs_date(oas_obs, master, date, RP["L4_lag"], RP["max_age"])
    L = {k: canon.flag(r[k]) for k in ["L1", "L2", "L3", "L4", "L5"]}
    mA = mr_info["A"]["level"] if mr_info["A"]["status"] == "ok" else None
    mB = mr_info["B"]["level"] if mr_info["B"]["status"] == "ok" else None
    puA, n_conf, miss = pu(mA, L["L2"], L["L3"], L["L4"])
    puB, _, _ = pu(mB, L["L2"], L["L3"], L["L4"])
    as_num = lambda x: None if x is None else (int(x) if float(x).is_integer() else float(x))
    return dict(
        schema=PL.SCHEMA, date=date, is_backfill=is_backfill,
        inputs=dict(spx=_src_meta(store, "spx", upto, by, spx_od), vix=_src_meta(store, "vix", upto, by, vix_od),
                    oas=_src_meta(store, "oas", upto, by, oas_od)),
        snapshot_frozen_at=iso(frozen_at), computed_at=iso(computed_at),
        run_started_at=iso(run_started_at) if run_started_at else None, late_start=bool(late_start),
        clock_check=clock_check,
        spx_close=canon.num(r["C"]), vix_avail=canon.num(r["vix_avail"]), oas_avail=canon.num(r["oas_avail"]),
        sma200=canon.num(r["sma200"]),
        **L, n_available=int(r["A"]), n_lit=None if pd.isna(r["n"]) else int(r["n"]),
        W=canon.flag(r["W"]), W3=canon.flag(r["W3"]), S1=canon.flag(r["S1"]),
        mr=dict(status=mr_info["status"], file_lines=mr_info["file_lines"], last_line_hash=mr_info["last_line_hash"],
                chain_first_break=mr_info["chain_first_break"], read_at=mr_info.get("read_at"),
                A={k: mr_info["A"].get(k) for k in ("status", "level", "row_hash", "computed_at", "all_valid", "dup_rows")},
                B={k: mr_info["B"].get(k) for k in ("status", "level", "row_hash", "computed_at", "all_valid", "dup_rows")}),
        mr_A=as_num(mA), mr_B=as_num(mB), PU=puA, PU_B=puB, pu_confirm_available=n_conf, pu_confirm_missing=miss,
        code=dict(recorder_sha256=canon.hash_obj(code), engine_sha256=P["engine_sha256"],
                  closures_sha256=_closures_file_sha(),
                  params_sha256=sha256_file(PARAMS_FILE), rwarn_params_sha256=P["rwarn_params_sha256"]),
        prev_payload_hash=prev_hash,
    )


def _closures_file_sha():
    """休市登记文件字节的 SHA-256（无文件时为 None）。"""
    from .closures import FILE
    return sha256_file(FILE) if os.path.exists(FILE) else None


# ---------------------------------------------------------------- 存证
def load_trust(env: Env) -> tuple[dict, dict]:
    """登记的根证书（SHA-256 必须在 fwd_params 登记）与中间证书（只用于建链）。"""
    tdir = os.path.join(HERE, "trust")
    roots, inter = {}, {}
    for svc in env.params["tsa"]:
        n = svc["name"]
        rp = [os.path.join(tdir, n, "roots", f) for f in sorted(os.listdir(os.path.join(tdir, n, "roots")))] \
            if os.path.isdir(os.path.join(tdir, n, "roots")) else []
        ip = [os.path.join(tdir, n, "intermediates", f) for f in sorted(os.listdir(os.path.join(tdir, n, "intermediates")))] \
            if os.path.isdir(os.path.join(tdir, n, "intermediates")) else []
        reg = set(env.params["trust_roots_sha256"].get(n, []))
        roots[n] = [c for c in TS.load_pems(rp) if TS.cert_sha256(c) in reg]
        inter[n] = TS.load_pems(ip)
    return roots, inter


def attest_day(env: Env, clock, date: str, payload_hash: str, n_lines: int, mr_info: dict, snap_hash: str,
               tsa_post, crl_fetch, log, roots=None, inter=None, compromised=None, *, params_hash=None) -> list[dict]:
    P = env.params
    if params_hash is None:
        params_hash = sha256_file(PARAMS_FILE)
    summ = AT.build(date, payload_hash, n_lines, mr_info, snap_hash, P, params_hash)
    ah, b = AT.write_once(env.data_dir, summ)
    if roots is None:
        roots, inter = load_trust(env)
    outdir = os.path.join(env.data_dir, "tsa", date)
    # 已登记泄露、且泄露时点不晚于现在的服务，此后签发的令牌必然无效：跳过，直接请求其他服务（I5-I02）
    now_ = clock.now()
    svcs = [s for s in P["tsa"] if not (compromised and s["name"] in compromised
                                       and parse_iso(compromised[s["name"]]) <= now_)]
    if len(svcs) < len(P["tsa"]):
        log(f"跳过已登记泄露的 TSA：{[s['name'] for s in P['tsa'] if s not in svcs]}")
    recs = TS.acquire(bytes.fromhex(ah), svcs, roots, inter, at_et(date, P["attest_deadline"]), outdir, clock,
                      post=tsa_post, fetch=crl_fetch, timeout=P["tsa_timeout_seconds"], attempts=P["tsa_attempts"], log=log,
                      compromised=compromised)
    for r in recs:
        if r.get("ok"):
            v = r["verify"]
            RC.append(env.data_dir, dict(date=date, payload_hash=payload_hash, attest_hash=ah, tsa=r["tsa"],
                                         gen_time=v["gen_time"], accuracy_s=v["accuracy_s"],
                                         accuracy_source=v["accuracy_source"], conservative_time=v["conservative_time"],
                                         tsr_file=f"tsa/{date}/{r['tag']}.tsr", tsr_sha256=r["tsr_sha256"],
                                         valid=True, evidence=v["evidence"]))
    return recs


# ---------------------------------------------------------------- 主流程
def run_daily(env: Env, clock: Clock | None = None, http_get=urllib_get, tsa_post=TS.urllib_post,
              crl_fetch=TS.urllib_get_bytes, publish: bool = True, push: bool = True, registered: dict | None = None,
              trust=None, today: str | None = None, require_registered: bool = True) -> dict:
    clock = clock or Clock()
    P = env.params
    if P.get("chain_genesis") is None:
        raise RuntimeError("链起始值未登记（签发前不得正式运行）")
    now = clock.now()
    run_date = today or str(now.astimezone(ET).date())
    log = Logger(env.data_dir, run_date)
    from . import closures as CL
    trust = trust or load_trust(env)
    from .evaluate import load_compromised            # 同一次日更只读一次泄露登记：休市判断、取证、台账共用（I4-B01、I5-I02）
    comp, comp_sha = load_compromised(P)
    if comp:
        log(f"泄露登记（SHA-256 {comp_sha}）：{comp}")
    shut, cprobs = CL.local_valid(P, *trust, compromised=comp)
    for prob in cprobs:
        log(f"【非计划休市登记无效，已忽略】{prob}")
    cal = Calendar.load(shut=shut)
    if not cal.is_session(run_date):
        log(f"{run_date} 不是 NYSE 交易日，不记录"); return dict(status="not_session")
    if now < at_et(run_date, P["start_time"]):
        raise ClockError(f"当前 ET 时间早于启动时点 {P['start_time']}（时区或计划任务设置错误？）")
    if P.get("T0") is None or run_date < P["T0"]:
        raise RuntimeError(f"{run_date} 早于登记的 T0（{P.get('T0')}）：正式记录尚未开始")
    code = check_frozen(env, registered, require=require_registered)
    engine, run_mod = import_engine(P)
    RP = run_mod.PARAMS
    with RunLock(env.data_dir):
        check_local(env, log)
        from .sm import LEDGER
        paths = [RC.path(env.data_dir), os.path.join(env.data_dir, LEDGER),
                 os.path.join(env.data_dir, "rwarn_forward_revisions.csv")]
        if publish and env.site_dir:
            paths.append(PB.day_list_path(env.site_dir, P["site_repo"]["attest_dir"]))
        errors = []
        for path in paths:
            try:
                stream = open(path, "rb")
            except FileNotFoundError:
                continue
            with stream:
                size = stream.seek(0, os.SEEK_END)
                if size:
                    stream.seek(-1, os.SEEK_END)
                    if stream.read(1) != b"\n":
                        errors.append(f"{path} 末尾位置 {size} 缺 LF")
        if errors:
            msg = "【停止，需人工处置】" + "、".join(errors)
            log(msg)
            raise LocalStoreError(msg)
        idx = SnapshotIndex(env.data_dir)
        seed = load_seed(env.data_dir, P["seed_end"])
        store = Store(seed, idx, P["seed_end"])
        existing = {p["date"] for p in PL.load(env.data_dir)}
        result = dict(date=run_date, backfilled=[], status=None)
        new_day = run_date not in existing
        if new_day:
            # 校时（C2 第 1.2 版）：取数前申请校时令牌；偏差超出 ±max_clock_skew_seconds 或取不到 → 照常记录、该日不按时
            from . import clockcheck as CK
            ck_start = CK.probe(env.data_dir, P, clock, run_date, "start", tsa_post, *trust, comp, log)
            if ck_start["status"] != "ok":                     # 不拒绝运行（C2 替代 v5 验收 9 的"时钟异常拒绝"）：照常记录，该日不按时
                log(f"【时钟未能确认】校时（start）状态 {ck_start['status']}：本日照常记录，但不会判为按时")
            # market-risk 文件与快照绑定同一冻结边界（I2-B01）：每轮取数开始时读一次，冻结时若仍在截止之前再读一次；
            # 采用截止之前的最后一次读取。截止之后才写入文件的行不进入当日快照。
            snap = freeze_snapshot(env, clock, http_get, cal, run_date, log,
                                   mr_reader=lambda: read_mr(env.mr_file, P["mr"], run_date, P["mr_computed_cutoff"],
                                                             tool_path=env.mr_tool))
            ck_freeze = CK.probe(env.data_dir, P, clock, run_date, "freeze", tsa_post, *trust, comp, log)
            # 取数阶段各事件的墙上时刻与单调经过时间（C2 第 1.2 版）：评价时检验墙上时钟在两次校时之间是否跳变
            trace = [dict(event="input:" + n, wall=iso(c["received_at"]), mono=c["received_mono"], seq=c["received_seq"])
                     for n, c in sorted(snap["cand"].items())]
            if snap["mr"] and snap["mr"].get("read_mono") is not None:
                trace.append(dict(event="mr_read", wall=snap["mr"]["read_at"], mono=snap["mr"]["read_mono"],
                                  seq=snap["mr"]["read_seq"]))
            trace.append(dict(event="frozen", wall=iso(snap["frozen_at"]), mono=snap["frozen_mono"], seq=snap["frozen_seq"]))
            trace.sort(key=lambda e: e["seq"])
            clock_check = dict(start=ck_start, freeze=ck_freeze, trace=trace, monotonic_impl=clock.monotonic_impl())
            recs = save_snapshot(env, idx, run_date, snap)
            snap_hash = canon.hash_obj([{k: r[k] for k in ("source", "sha256", "received_at", "file")} for r in recs])
            mr_info = snap["mr"] or dict(file_lines=None, last_line_hash=None, chain_first_break=None,
                                         status="not_read", read_at=None, A=dict(status="not_read", level=None),
                                         B=dict(status="not_read", level=None))
            for ver in ("A", "B"):
                st = mr_info[ver]["status"]
                if st in ("invalid", "bad_chain", "bad_value", "bad_header", "bad_meta"):
                    log(f"【异常，请报 market-risk】{run_date} {ver} 行状态 {st}（按缺失处理）")
            for r in recs:
                for rv in store.revisions(r["source"], r):
                    _revision(env, rv, log)
            # 补写漏跑日
            prev_hash, last_date, n = PL.tail(env.data_dir, P["chain_genesis"])
            first_day = P["T0"]
            gap_start = max(pd.Timestamp(last_date) + pd.Timedelta(days=1), pd.Timestamp(first_day)) if last_date else pd.Timestamp(first_day)
            pending = []   # 补写日的存证放在当日之后（I1-S01：先取得当日的时间证明）
            for m in cal.sessions(gap_start, pd.Timestamp(run_date) - pd.Timedelta(days=1)):
                md = str(m.date())
                mi = read_mr(env.mr_file, P["mr"], md, P["mr_computed_cutoff"], tool_path=env.mr_tool)   # Gemini-B2
                pay = build_payload(env, engine, RP, store, cal, md, snap["frozen_at"], recs, mi, True, prev_hash,
                                    clock.now(), snap["frozen_at"], code, run_started_at=now, late_start=True,
                                    clock_check=clock_check)
                prev_hash, n = PL.append(env.data_dir, pay, P["chain_genesis"])
                result["backfilled"].append(md)
                pending.append((md, prev_hash, n, mi))
                log(f"补写 {md}（is_backfill=true）")
            pay = build_payload(env, engine, RP, store, cal, run_date, snap["frozen_at"], recs, mr_info, False,
                                prev_hash, clock.now(), snap["frozen_at"], code, run_started_at=now,
                                late_start=snap["late"], clock_check=clock_check)
            ph, n = PL.append(env.data_dir, pay, P["chain_genesis"])
            log(f"载荷 {run_date} {ph} W={pay['W']} n={pay['n_lit']}/{pay['n_available']} PU={pay['PU']}")
            _attest_and_record(env, clock, run_date, ph, n, mr_info, snap_hash, tsa_post, crl_fetch, log, trust, comp)
            for md, h, k, mi in pending:
                _attest_and_record(env, clock, md, h, k, mi, snap_hash, tsa_post, crl_fetch, log, trust, comp)
        # 旧日子若尚无任何有效令牌：只重试同一摘要（本次已处理的日子除外）
        handled = set(result["backfilled"]) | ({run_date} if new_day else set())   # 本次刚请求过的日子
        rows = RC.load(env.data_dir)
        lines = PL.read_lines(env.data_dir)
        for i, l in enumerate(lines):
            p = json.loads(l)
            d = p["date"]
            if d in handled:
                continue
            got = AT.read(env.data_dir, d)
            if not got:
                # 载荷已入链、存证摘要未写出（上次运行在两者之间中断，Gemini-B1）：摘要的全部字段都能由载荷行
                # 确定性地还原（与 attest_day 生成时逐字段相同），据此写出同一摘要并取证；期限后取得的令牌照常不按时
                summ = AT.rebuild_from_payload(p, PL._h(l), i + 1, P, sha256_file(PARAMS_FILE))
                log(f"{d} 载荷已记录但缺存证摘要（上次运行中断）：按载荷还原同一摘要并取证")
                _attest_and_record(env, clock, d, summ["payload_hash"], summ["payload_file_lines"],
                                   dict(file_lines=summ["mr_file_lines"], last_line_hash=summ["mr_last_line_hash"]),
                                   summ["snapshot_manifest_hash"], tsa_post, crl_fetch, log, trust, comp)
                continue
            mine = [r for r in rows if r["date"] == d and r["attest_hash"] == got[0]]
            before = clock.now() <= at_et(d, P["attest_deadline"])
            # 合格 = 与评价相同的已保存证据复核（含泄露登记）；被泄露服务的令牌不算合格，会继续向其他服务取证（I5-I02）
            from . import ontime as _ot
            has_qualified = bool(mine) and _ot.token_qualified(env.data_dir, d, got[0], P, *trust, comp)[0]
            # 期限内：尚无合格令牌（含"有效但证据不足"）就重试；期限后：只在连一张有效令牌都没有时取一张作记录
            if (before and not has_qualified) or (not before and not mine):
                summ = json.loads(got[1])
                log(f"{d} 尚无{'合格' if before else '有效'}令牌，重试同一摘要")
                _attest_and_record(env, clock, d, summ["payload_hash"], summ["payload_file_lines"],
                                   dict(file_lines=summ["mr_file_lines"], last_line_hash=summ["mr_last_line_hash"]),
                                   summ["snapshot_manifest_hash"], tsa_post, crl_fetch, log, trust, comp,
                                   params_hash=p["code"]["params_sha256"])
        # 状态机派生台账
        try:
            from . import sm
            sm.update_ledger(env, engine, RP, store, cal, trust=trust, compromised=comp)
        except (LocalStoreError, OSError):
            raise
        except Exception as e:
            log(f"状态机台账更新失败（不影响载荷）：{type(e).__name__}: {e}")
        if publish and env.site_dir:
            result["publish"] = publish_all(env, run_date, push, log)
            state = result["publish"].get("state")
            if state in ("commit_failed", "push_failed", "push_unconfirmed"):
                result["status"] = state
                return result
        result["status"] = "ok"
        return result


def _attest_and_record(env, clock, date, ph, n, mr_info, snap_hash, tsa_post, crl_fetch, log, trust, comp=None,
                       *, params_hash=None):
    try:
        roots, inter = trust if trust else (None, None)
        recs = attest_day(env, clock, date, ph, n, mr_info, snap_hash, tsa_post, crl_fetch, log, roots, inter, comp,
                          params_hash=params_hash)
        ok = [r for r in recs if r.get("ok")]
        log(f"{date} 令牌：{len(ok)} 张有效 / 共 {len(recs)} 次请求")
    except (LocalStoreError, OSError):
        raise
    except Exception as e:
        log(f"{date} 存证失败（只影响该日）：{type(e).__name__}: {e}\n{traceback.format_exc()}")


def _revision(env, rv: dict, log):
    import csv
    p = os.path.join(env.data_dir, "rwarn_forward_revisions.csv")
    def identity(row):
        return row["source"], row["obs_date"], float(row["first_value"]), float(row["new_value"])

    if os.path.exists(p):
        with open(p, newline="", encoding="utf-8") as f:
            if any(identity(row) == identity(rv) for row in csv.DictReader(f)):
                return
    lines = PL.read_lines(env.data_dir)
    hmap = {json.loads(l)["date"]: PL._h(l) for l in lines}
    rv = dict(rv, affected_payload_hash=hmap.get(rv["obs_date"]))
    RC._writer(p, list(rv)).writerow(rv)
    log(f"修订：{rv['source']} {rv['obs_date']} {rv['first_value']} → {rv['new_value']}（只记差异，不改载荷）")


def publish_all(env: Env, run_date: str, push: bool, log) -> dict:
    import hashlib
    import subprocess
    from pathlib import Path
    from .closures import FILE as CLOSURES, EVID

    P = env.params
    site, ad = env.site_dir, P["site_repo"]["attest_dir"]

    def exists(path):
        # 仅允许可选来源缺失，权限、读盘等错误须上抛。
        try:
            os.stat(path)
        except FileNotFoundError:
            return False
        return True

    def fail_walk(error):
        raise error

    def add_tree(directory, prefix):
        if exists(directory):
            for dp, dirs, names in os.walk(directory, onerror=fail_walk):
                dirs[:] = [d for d in dirs if not d.startswith(".")]
                for name in names:
                    if not name.startswith("."):
                        src = Path(dp, name)
                        files[f"{ad}/{prefix}/{src.relative_to(directory).as_posix()}"] = src

    try:
        refs = PB.git(site, "for-each-ref", "refs/replace/", check=False)
        if refs.returncode or refs.stdout:
            raise LocalStoreError("公开克隆存在替换引用或查询失败")
        parent = PB.git(site, "rev-parse", "--verify", "HEAD").stdout.strip()
        status = PB.git_bytes(site, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        if status != b"":
            raise LocalStoreError("公开克隆状态查询失败或工作区、暂存区不干净")

        days = []
        files = {f"{ad}/{PL.FILE}": PL.path(env.data_dir)}
        if exists(RC.path(env.data_dir)):
            files[f"{ad}/{RC.FILE}"] = RC.path(env.data_dir)
        for i, line in enumerate(PL.read_lines(env.data_dir), 1):
            d = json.loads(line)["date"]
            got = AT.read(env.data_dir, d)
            if not got:
                continue
            files[f"{ad}/attest/{d}.attest.json"] = AT.file_path(env.data_dir, d)
            for kind in ("tsa", "clock"):
                directory = Path(env.data_dir, kind, d)
                if exists(directory):
                    for name in os.listdir(directory):
                        if not name.startswith("."):
                            files[f"{ad}/{kind}/{d}/{name}"] = directory / name
            digest = PL._h(line)
            days.append(dict(date=d, attest_hash=got[0], payload_hash=digest, chain_tail=digest, n_lines=i))

        add_tree(Path(env.data_dir, "snapshots"), "snapshots")
        if exists(CLOSURES):
            files[f"{ad}/calendar/closures.json"] = CLOSURES
        add_tree(EVID, "calendar/evidence")
        add_tree(Path(HERE, "trust"), "trust")
        for rel, src in (env.backup or {}).items():
            if src and exists(src):
                files[f"{ad}/{rel}"] = src

        written = {}
        day_rel = f"{ad}/day_list.csv"
        if days and not PB.match_current(day_rel, P):
            raise LocalStoreError("日清单路径不符")
        changes = PB.checked_files(site, files, P, parent, day_rel if days else None)
        if PB.git(site, "rev-parse", "HEAD").stdout.strip() != parent:
            raise LocalStoreError("写入前 HEAD 已变化")
        added = False
        for row in days:
            if PB.append_day(site, row, ad):
                added = True
        if added:
            written[day_rel] = hashlib.sha256(Path(site, day_rel).read_bytes()).digest()
        written.update(PB.copy_files(site, changes))
        result = PB.commit_push(site, f"attest {run_date}", P["site_repo"]["branch"], push, written, parent)
    except (OSError, UnicodeError, subprocess.CalledProcessError) as exc:
        raise LocalStoreError(f"公开发布读写或 Git 核对失败：{exc}") from exc
    log(f"公开仓库：{result}")
    return result
