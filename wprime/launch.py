"""上线：补充登记 A 令牌前置核验、暖机证据归档、warmup.json、启动完成标志 launch.json（设计 §5.1、§7；补充登记 A §0）。

- 前置核验：`python -m wprime daily` 在创建 launch.json 或计算任何前瞻主行之前，先核验补充登记 A 签发版
  SHA-256 的 RFC 3161 令牌（只读复用 fwd.tsa 的核验与记录器信任根）绑定该 SHA-256 且合格；不通过即退出、不写任何文件。
- 暖机证据截点：首次正式运行开始时取得公开仓库完整历史，`git bundle` 归档到 warmup_evidence/，记录头 SHA 与归档 SHA-256，
  以这份证据一次性判定 L′ 前各日的源资格（§4 规则，含哈希绑定）。取不到完整历史 → 启动未完成，不写 warmup.json 与主行。
- 两套前态（W′、W）及逐日来源写 warmup.json（附输入文件 SHA-256），之后不重算；launch.json 含 D_launch 与
  warmup.json、暖机证据归档的 SHA-256；无 launch.json 即启动未完成（即使 warmup.json 已存在，也重新核验后再写标志）。
- 已有 launch.json（审查修复 R1 B03）：每次运行先核对 schema、固定日期（D_launch 与上线日志一致、L′）、设计与预登记哈希、
  warmup.json 的 SHA-256 与内容、证据 bundle 的 SHA-256 与头提交；不符 → LaunchIncident（事故、保留现场、不重建不重算）。
  launch.json 缺失而已有主行或上线日志记载已写出 → 同样是事故，不得以新的 D_launch 重建。
"""
from __future__ import annotations
import datetime as dt
import json, os, subprocess
import numpy as np
import pandas as pd
from fwd import canon, tsa as TS
from fwd.ontime import load_dir
from fwd.timeutil import at_et
from . import constants as K, source as SRC
from .calc import Ctx, compute_from_payload, frame_at
from .records import Paths, append_log


class LaunchIncomplete(RuntimeError):
    pass


class LaunchIncident(RuntimeError):
    """已上线的冻结文件（launch.json、warmup.json、证据 bundle）缺失或绑定不符：事故，保留现场，不重建不重算。"""


# ---------------------------------------------------------------- 补充登记 A 令牌
def check_supplement_token(P: dict, roots: dict, inter: dict, now: dt.datetime, token_dir: str = K.SUPPLEMENT_A_TOKEN_DIR,
                           compromised: dict | None = None) -> dict:
    """核验 token_dir 中保存的令牌（<服务>_<序号>.tsq/.tsr，fwd.tsa.acquire 的保存格式）：
    请求摘要 = 补充登记 A 签发版 SHA-256、密码学有效、证据充足、保守时间 ≤ 核验时刻。至少一张合格 → ok。"""
    files = load_dir(token_dir)
    res = dict(ok=False, expected_sha256=K.SUPPLEMENT_A_SHA256, token_dir=os.path.relpath(token_dir, K.ROOT)
               if token_dir.startswith(K.ROOT) else token_dir, checked_at=now.isoformat(), tokens=[], reasons=[])
    if not files:
        res["reasons"].append("没有保存的令牌")
        return res
    cands = TS.evaluate_saved(files, K.SUPPLEMENT_A_SHA256, now, P, roots, inter, compromised)
    res["tokens"] = [{k: c.get(k) for k in ("tag", "tsa", "ok", "valid", "evidence", "gen_time", "conservative_time",
                                            "other_digest", "request_digest")} for c in cands]
    ok = [c for c in cands if c.get("ok")]
    if not cands:
        res["reasons"].append("没有可核验的令牌（.tsr）")
    elif not ok:
        res["reasons"].append("没有绑定签发版 SHA-256 的合格令牌")
    else:
        res["ok"] = True
        res["gen_time"] = ok[0]["gen_time"]
        res["conservative_time"] = ok[0]["conservative_time"]
        res["tag"] = ok[0]["tag"]
    return res


# ---------------------------------------------------------------- 暖机证据
def _git(site_dir, *args, check=True):
    return subprocess.run(["git", "-C", site_dir, *args], capture_output=True, text=True, encoding="utf-8", check=check)


def archive_evidence(paths: Paths, site_dir: str | None, ref: str, fetch: bool, now: dt.datetime) -> dict:
    """取得公开仓库完整历史并 git bundle 归档。失败 → LaunchIncomplete。"""
    if not site_dir or not os.path.isdir(site_dir):
        raise LaunchIncomplete("公开仓库本地克隆不可用")
    if fetch:
        r = _git(site_dir, "fetch", "origin", check=False)
        if r.returncode != 0:
            raise LaunchIncomplete(f"无法取得公开仓库完整历史（fetch 失败）：{r.stderr.strip()[:200]}")
    if _git(site_dir, "rev-parse", "--is-shallow-repository", check=False).stdout.strip() != "false":
        raise LaunchIncomplete("公开仓库为浅克隆或不可读：不是完整历史")
    head = _git(site_dir, "rev-parse", "--verify", ref + "^{commit}", check=False).stdout.strip()
    if not head:
        raise LaunchIncomplete(f"无法解析公开仓库 {ref}")
    os.makedirs(paths.evid, exist_ok=True)
    fn = f"site_{head}.bundle"
    fp = os.path.join(paths.evid, fn)
    if not os.path.exists(fp):
        tmp = fp + ".tmp"
        r = _git(site_dir, "bundle", "create", os.path.abspath(tmp), ref, check=False)
        if r.returncode != 0 or not os.path.exists(tmp):
            raise LaunchIncomplete(f"git bundle 失败：{r.stderr.strip()[:200]}")
        v = subprocess.run(["git", "bundle", "list-heads", os.path.abspath(tmp)], capture_output=True, text=True,
                           encoding="utf-8")
        if v.returncode != 0 or head not in v.stdout:
            os.remove(tmp)
            raise LaunchIncomplete("归档的 bundle 不含头提交")
        os.replace(tmp, fp)
    return dict(ref=ref, head_sha=head, bundle_file=f"{K.WARMUP_EVID}/{fn}", bundle_sha256=K.sha256_file(fp),
                archived_at=now.isoformat())


# ---------------------------------------------------------------- 暖机与前态
def _last_non_missing(seq: list[tuple[str, object]]) -> dict:
    for d, v in reversed(seq):
        if v is not None:
            return dict(value=int(v), date=d)
    return dict(value="unknown", date=None)


def pre_t0_series(ctx: Ctx, T0: str) -> tuple[list, list, dict]:
    """记录器 T0 之前（暖机期）：与记录器暖机同一算法（compute_day，视图 = T0 当日输入截止）逐日计算 W′ 与 W。"""
    t0_cut = at_et(T0, ctx.P["input_cutoff"])
    last = str(ctx.cal.prev(T0).date())
    df, g, _ = frame_at(ctx, last, t0_cut)
    f = lambda s: s.map(lambda v: np.nan if v is None else float(v)).astype(float)
    Ls = pd.DataFrame(dict(L1=df["L1"], L2=df["L2"], L3=df["L3"], L4=f(g["G2"]), L5=df["L5"]))
    Kp = ctx.engine.combine(Ls, ctx.RP)
    idx = df.index[df.index < pd.Timestamp(T0)]
    wp = [(str(d.date()), canon.flag(Kp.loc[d, "W"])) for d in idx]
    w = [(str(d.date()), canon.flag(df.loc[d, "W"])) for d in idx]
    meta = dict(cut=t0_cut.isoformat(), first=wp[0][0] if wp else None, last=wp[-1][0] if wp else None,
                W_prime_series_sha256=canon.hash_obj(wp), W_series_sha256=canon.hash_obj(w),
                W_prime_last=_last_non_missing(wp), W_last=_last_non_missing(w))
    return wp, w, meta


def compute_warmup(ctx: Ctx, fwd_data_dir: str, day_list: dict, roots: dict, inter: dict,
                   compromised: dict | None, evidence: dict, now: dt.datetime) -> dict:
    P = ctx.P
    T0 = P["T0"]
    wp, w, pre = pre_t0_series(ctx, T0)
    rfwd = SRC.rfwd_results(fwd_data_dir, P, day_list, roots, inter, compromised)
    pays = SRC.load_payloads(fwd_data_dir)
    days = []
    end = ctx.cal.prev(K.L_PRIME)
    for m in ctx.cal.sessions(T0, end):
        d = str(m.date())
        src = pays.get(d)
        el = SRC.classify(rfwd, d, src["hash"] if src else None)
        rec = dict(date=d, source_payload_hash=src["hash"] if src else None,
                   upto=src["payload"]["snapshot_frozen_at"] if src else None,
                   eligibility=el["eligibility"], group=el["group"], reasons=el["reasons"], W=None, W_prime=None,
                   L4_selfcheck=None)
        if src and el["eligibility"] == SRC.SRC_ONTIME:
            c = compute_from_payload(ctx, src["payload"])
            rec["L4_selfcheck"] = c["status"] == "computed"
            rec["W_prime"] = c["W_prime"] if c["status"] == "computed" else None
            rec["W"] = src["payload"].get("W")
        days.append(rec)
        wp.append((d, rec["W_prime"])); w.append((d, rec["W"]))
    seed_man = os.path.join(fwd_data_dir, "seed", "seed_manifest.json")
    inputs = {"seed/seed_manifest.json": K.sha256_file(seed_man) if os.path.exists(seed_man) else None,
              "rwarn_forward_payloads.jsonl": K.sha256_file(os.path.join(fwd_data_dir, "rwarn_forward_payloads.jsonl"))
              if os.path.exists(os.path.join(fwd_data_dir, "rwarn_forward_payloads.jsonl")) else None,
              "snapshots/index.jsonl": K.sha256_file(os.path.join(fwd_data_dir, "snapshots", "index.jsonl"))
              if os.path.exists(os.path.join(fwd_data_dir, "snapshots", "index.jsonl")) else None}
    return dict(schema="mw-wprime-warmup/1", L_prime=K.L_PRIME, T0=T0, evidence=evidence, pre_t0=pre, days=days,
                prestate=dict(W_prime=_last_non_missing(wp), W=_last_non_missing(w)), inputs=inputs,
                design_sha256=K.DESIGN_SHA256, prereg_sha256s=list(K.PREREG_SHA256S),
                wprime_code_sha256=K.code_sha256(), created_at=now.isoformat())


def _atomic_write(path: str, b: bytes):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(b); f.flush(); os.fsync(f.fileno())
    with open(tmp, "rb") as f:
        if f.read() != b:
            raise RuntimeError(f"{path} 回读不一致")
    os.replace(tmp, path)


def verify_warmup(paths: Paths) -> dict | None:
    """warmup.json 存在且规范、其证据归档存在且哈希相符 → 返回内容；否则 None。"""
    if not os.path.exists(paths.warmup):
        return None
    with open(paths.warmup, "rb") as f:
        b = f.read()
    if not canon.is_canonical_line(b):
        return None
    w = json.loads(b)
    ev = w.get("evidence") or {}
    fp = os.path.join(paths.dir, ev.get("bundle_file") or "")
    if not ev.get("bundle_file") or not os.path.exists(fp) or K.sha256_file(fp) != ev.get("bundle_sha256"):
        return None
    return w


def read_launch(paths: Paths) -> dict | None:
    if not os.path.exists(paths.launch):
        return None
    with open(paths.launch, "rb") as f:
        b = f.read()
    try:
        return json.loads(b)
    except ValueError as e:
        raise LaunchIncident(f"launch.json 无法解析：{e}")


def _launch_log_events(paths: Paths, event: str) -> list[dict]:
    from .chain import read_complete_lines
    out = []
    for l in read_complete_lines(paths.launch_log)[0]:
        try:
            o = json.loads(l)
        except ValueError:
            continue
        if isinstance(o, dict) and o.get("event") == event:
            out.append(o)
    return out


def _bundle_heads(fp: str) -> str | None:
    r = subprocess.run(["git", "bundle", "list-heads", os.path.abspath(fp)], capture_output=True, text=True,
                       encoding="utf-8")
    return r.stdout if r.returncode == 0 else None


def check_launch(paths: Paths) -> list[str]:
    """已有 launch.json 时的绑定核对（R1 B03）。返回问题列表（空 = 一致）。只读。"""
    import re
    probs = []
    if not os.path.exists(paths.launch):
        return ["launch.json 缺失"]
    with open(paths.launch, "rb") as f:
        lb = f.read()
    try:
        L = json.loads(lb)
    except ValueError:
        return ["launch.json 无法解析"]
    if not isinstance(L, dict) or not canon.is_canonical_line(lb):
        return ["launch.json 不是规范 JSON 对象"]
    if L.get("schema") != "mw-wprime-launch/1":
        probs.append(f"launch.json schema 不符：{L.get('schema')!r}")
    d = L.get("D_launch")
    if not isinstance(d, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", d) or d < K.L_PRIME:
        probs.append(f"launch.json 上线日不合规：{d!r}")
    if L.get("L_prime") != K.L_PRIME:
        probs.append(f"launch.json 的 L′ 不符：{L.get('L_prime')!r}")
    ev_log = _launch_log_events(paths, "launch_written")
    if ev_log and ev_log[0].get("D_launch") != d:
        probs.append(f"launch.json 上线日 {d!r} 与上线日志首次写出的 {ev_log[0].get('D_launch')!r} 不符")
    if L.get("design_sha256") != K.DESIGN_SHA256 or L.get("prereg_sha256s") != list(K.PREREG_SHA256S):
        probs.append("launch.json 的设计或预登记 SHA-256 不符")
    if not os.path.exists(paths.warmup):
        probs.append("warmup.json 缺失")
        return probs
    if K.sha256_file(paths.warmup) != L.get("warmup_sha256"):
        probs.append("warmup.json 的 SHA-256 与 launch.json 绑定值不符")
    with open(paths.warmup, "rb") as f:
        wb = f.read()
    try:
        w = json.loads(wb)
    except ValueError:
        probs.append("warmup.json 无法解析")
        return probs
    if not isinstance(w, dict) or not canon.is_canonical_line(wb) or w.get("schema") != "mw-wprime-warmup/1" \
            or w.get("L_prime") != K.L_PRIME:
        probs.append("warmup.json 不是规范的暖机记录（schema 或 L′ 不符）")
        return probs
    ev = w.get("evidence") or {}
    if ev.get("bundle_sha256") != L.get("evidence_bundle_sha256") or ev.get("head_sha") != L.get("evidence_head_sha"):
        probs.append("warmup.json 的证据 bundle SHA-256／头与 launch.json 不符")
    rel = ev.get("bundle_file") or ""
    fp = os.path.normpath(os.path.join(paths.dir, rel))
    head = L.get("evidence_head_sha")
    if not rel or os.path.dirname(fp) != os.path.normpath(paths.evid) \
            or os.path.basename(fp) != f"site_{head}.bundle":
        probs.append(f"证据 bundle 路径不符：{rel!r}")
    elif not os.path.isfile(fp):
        probs.append("证据 bundle 缺失")
    elif K.sha256_file(fp) != L.get("evidence_bundle_sha256"):
        probs.append("证据 bundle 的 SHA-256 与 launch.json 不符")
    else:
        heads = _bundle_heads(fp)
        if heads is None:
            probs.append("证据 bundle 无法读取（git bundle list-heads 失败）")
        elif not isinstance(head, str) or not re.fullmatch(r"[0-9a-f]{40}", head) or head not in heads.split():
            probs.append("证据 bundle 不含 launch.json 记录的头提交")
    return probs


def ensure_launch(paths: Paths, ctx: Ctx, fwd_data_dir: str, run_date: str, now_fn, site_dir, ref, fetch,
                  roots, inter, compromised, token_check: dict, log) -> dict:
    """已有 launch.json → 核对绑定（R1 B03）后原样返回（D_launch 不改）；不符 → LaunchIncident。
    否则：已有主行或上线日志记载 launch.json 已写出 → LaunchIncident（不重建）；
    其余：暖机证据 → warmup.json（已存在则核验后沿用）→ 原子写 launch.json。"""
    got = read_launch(paths)
    if got is not None:
        probs = check_launch(paths)
        if probs:
            raise LaunchIncident("；".join(probs))
        return got
    from .chain import read_complete_lines
    if read_complete_lines(paths.main)[0] or read_complete_lines(paths.main)[1] \
            or _launch_log_events(paths, "launch_written"):
        raise LaunchIncident("launch.json 缺失，但已有主行或上线日志记载已写出：不得以新的上线日重建")
    if not ctx.cal.is_session(run_date):
        raise LaunchIncomplete(f"{run_date} 不是交易日：不启动")
    w = verify_warmup(paths)
    if w is None:
        ev = archive_evidence(paths, site_dir, ref, fetch, now_fn())
        from fwd.publish import day_list_history
        dl = day_list_history(site_dir, ev["head_sha"], ctx.P["site_repo"]["attest_dir"])
        w = compute_warmup(ctx, fwd_data_dir, dl, roots, inter, compromised, ev, now_fn())
        os.makedirs(paths.dir, exist_ok=True)
        _atomic_write(paths.warmup, canon.line_bytes(w))
        log(f"warmup.json 已冻结（证据头 {ev['head_sha'][:12]}）")
        if verify_warmup(paths) is None:
            raise LaunchIncomplete("warmup.json 写出后核验失败")
    launch = dict(schema="mw-wprime-launch/1", D_launch=run_date, L_prime=K.L_PRIME,
                  warmup_sha256=K.sha256_file(paths.warmup), evidence_bundle_sha256=w["evidence"]["bundle_sha256"],
                  evidence_head_sha=w["evidence"]["head_sha"], supplement_a_token=token_check,
                  design_sha256=K.DESIGN_SHA256, prereg_sha256s=list(K.PREREG_SHA256S))
    written_at = now_fn().isoformat()
    launch["written_at"] = written_at
    _atomic_write(paths.launch, canon.line_bytes(launch))
    append_log(paths.launch_log, dict(event="launch_written", at=written_at, D_launch=run_date))
    log(f"启动完成：D_launch = {run_date}")
    return launch
