"""补充 B 重设件的独立核对（合并版 §5；CLAUDE.md 第 7 条）。只读：不写状态、不发布、不联网。

允许导入：fwd 的只读加载与日历、wprime.calc、wprime.constants（纯函数／常量），以及本目录不导入 wprime 的核对工具。
禁止导入：wprime.rebase、wprime.backtest、wprime.publish、wprime.records、wprime.daily、web_build。
不读取候选 extension_rows 作为计算输入：先独立取得输入全集，与清单双向比对，再从独立全集重算全部延伸行逐字节比较。

用法：
  python tools/verify_display_rebase.py --fwd-dir <data/forward> --repo <代码仓库> --file <重设件>
  python tools/verify_display_rebase.py --activation-gate <wprime 目录> --repo <代码仓库>
    激活门：核对日期登记、L″ 交易日与延伸段日历；供网站生成器以子进程调用。
"""
from __future__ import annotations
import argparse, datetime as dt, hashlib, json, os, re, subprocess, sys

REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
if REPO not in sys.path:
    sys.path.insert(0, REPO)
HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

SERIES = ("spx", "vix", "oas")
ENTRY = ("source", "kind", "file", "sha256", "received_at", "used")
DOC_KEYS = ["created_at", "display_backtest_sha256", "display_switch_sha256", "extension_rows", "forward_start",
            "inputs", "launch_sha256", "old_switch_record_date", "row_count", "row_sha256s", "schema", "seq"]
REG_REL, CSV_REL = "wprime/forward_start_registered.json", "docs/前瞻记录修改登记.csv"
PREREG_REL = "docs/design/W换灯_G2替换L4_预登记_补充B.md"
TIER = {(1, 1): "red", (1, 0): "red", (1, None): "red", (0, 1): "yellow", (0, 0): "none", (0, None): "missing",
        (None, 1): "yellow_red_unknown", (None, 0): "missing", (None, None): "missing"}


def canon_bytes(o) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def file_sha(p):
    if not os.path.isfile(p):
        return None
    with open(p, "rb") as f:
        return sha(f.read())


# ---------------------------------------------------------------- 独立重算
def recompute_rows(ctx, start: str, end: str, upto) -> list[dict]:
    import pandas as pd
    from fwd import canon
    from wprime.calc import combine_prime, frame_at
    last, _, _ = frame_at(ctx, end, upto)
    out = []
    for d in [str(x.date()) for x in last.index if start <= str(x.date()) <= end]:
        df, g, _ = frame_at(ctx, d, upto)
        t = pd.Timestamp(d)
        L1, L2, L3 = (canon.flag(df.loc[t, k]) for k in ("L1", "L2", "L3"))
        G2 = canon.clean(g.loc[t, "G2"])
        c = combine_prime(ctx, L1, L2, L3, G2, None)
        C = df.loc[t, "C"]
        out.append(dict(date=d, w_prime=c["W_prime"], g2=G2, a_prime=c["A_prime"], n_prime=c["n_prime"],
                        tier=TIER[(c["W_prime"], G2)], source="backtest",
                        spx_close=None if C is None or pd.isna(C) else round(float(C), 6)))
    return out


class IndependentIndex:
    """由当前快照索引独立筛出的输入全集（只读；原文按 SHA-256 核验）。"""

    def __init__(self, base: str, recs: list):
        self.dir, self._recs, self._cache = base, [dict(r) for r in recs], {}

    def records(self):
        return [dict(r) for r in self._recs]

    def parsed(self, rec):
        from fwd.sources import parse_body
        k = (rec["source"], rec["sha256"])
        if k not in self._cache:
            with open(os.path.join(self.dir, rec["file"]), "rb") as f:
                b = f.read()
            if sha(b) != rec["sha256"]:
                raise ValueError(f"快照 {rec['file']} 原文 SHA-256 不符")
            self._cache[k] = parse_body(rec["kind"], b, rec["source"])
        return self._cache[k]


def input_universe(index, upto) -> list[dict]:
    """截点前应纳入的输入全集：已用、三序列、取得时刻不晚于截点。"""
    from fwd.timeutil import parse_iso
    recs = [r for r in index.records() if r.get("used") and r.get("source") in SERIES
            and parse_iso(r["received_at"]) <= upto]
    return sorted(recs, key=lambda r: (SERIES.index(r["source"]), parse_iso(r["received_at"])))   # 稳定排序：同刻保持索引顺序


def _key(e):
    return tuple(e.get(k) for k in ENTRY)


def input_problems(doc_entries: list, universe: list, base: str) -> list[str]:
    probs = []
    have, want = {_key(e) for e in doc_entries}, {_key(r) for r in universe}
    if len(have) != len(doc_entries):
        probs.append("清单快照条目重复")
    for k in sorted(want - have, key=str):
        probs.append(f"清单缺少截点前应纳入的快照：{k[2]}")
    for k in sorted(have - want, key=str):
        probs.append(f"清单含不应纳入的快照（截点后、未使用或索引中不存在）：{k[2]}")
    if have == want and [_key(e) for e in doc_entries] != [_key(r) for r in universe]:
        probs.append("清单快照条目的顺序与索引顺序不符")
    for r in universe:
        if file_sha(os.path.join(base, r["file"])) != r["sha256"]:
            probs.append(f"快照原文 SHA-256 不符：{r['file']}")
    return probs


# ---------------------------------------------------------------- 日期登记（独立实现）
def _git(repo, *a):
    return subprocess.run(["git", "--no-optional-locks", "-C", repo, *a], capture_output=True)


def _blob(repo, rev, path):
    r = _git(repo, "cat-file", "blob", f"{rev}:{path}")
    return r.stdout if r.returncode == 0 else None


REG_FIELDS = {"seq": int, "forward_start": str, "csv_row": str, "csv_row_sha256": str, "prereg_path": str, "prereg_blob": str,
              "registered_commit": str}
LINE_HEAD = "【W′前瞻起点登记"
LINE_RX = re.compile(r"^【W′前瞻起点登记 seq=([1-9][0-9]*)】L″=([0-9]{4}-[0-9]{2}-[0-9]{2})(?:；.*)?\Z", re.S)


def parse_line(s: str) -> tuple[int, str] | None:
    """勘误 A 第 1 条（本脚本独立实现）。合法 → (seq, 日期)；任何变体 → None。"""
    m = LINE_RX.match(s)
    if not m:
        return None
    try:
        dt.date.fromisoformat(m.group(2))
    except ValueError:
        return None
    return int(m.group(1)), m.group(2)


def csv_lines(b: bytes | None) -> tuple[list, list[str]]:
    rows, probs = [], []
    try:
        text = (b or b"").decode("utf-8-sig")
    except UnicodeDecodeError as e:                              # 审查 R2：不替换坏字节，直接拒绝并给诊断
        return [], [f"CSV 不是合法 UTF-8（字节位置 {e.start}）"]
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        head, sep, rest = line.partition(",")
        if not sep or not rest.startswith(LINE_HEAD):
            continue
        body, sep2, _ = rest.rpartition(",")
        got = parse_line(body) if sep2 else None
        if got is None or body.count("L″=") != 1:
            probs.append("CSV 授权行格式不符（勘误 A）")
            continue
        rows.append((got[0], got[1], line))
    return rows, probs


def prereg_lines(b: bytes | None) -> tuple[list, list[str]]:
    rows, probs = [], []
    try:
        text = (b or b"").decode("utf-8")
    except UnicodeDecodeError as e:
        return [], [f"预登记补充 B 不是合法 UTF-8（字节位置 {e.start}）"]
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        if line.startswith(LINE_HEAD):
            got = parse_line(line)
            if got is None:
                probs.append("预登记补充 B 的登记行格式不符（勘误 A）")
            else:
                rows.append((got[0], got[1], line))
    return rows, probs


def seq_problems(rows: list, what: str) -> list[str]:
    seqs = sorted(r[0] for r in rows)
    if not seqs:
        return [f"{what}没有登记行"]
    if len(set(seqs)) != len(seqs):
        return [f"{what} seq 重复"]
    return [] if seqs == list(range(1, len(seqs) + 1)) else [f"{what} seq 缺号"]


def registration_problems(repo: str, cal) -> tuple[dict | None, list[str]]:
    h = _git(repo, "rev-parse", "HEAD").stdout.decode().strip()
    rb = _blob(repo, h, REG_REL) if h else None
    if rb is None:
        return None, ["机器登记不存在"]
    try:
        reg = json.loads(rb.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, ["机器登记无法解析"]
    if not isinstance(reg, dict) or set(reg) != set(REG_FIELDS) \
            or any(type(reg[k]) is not t for k, t in REG_FIELDS.items()) or reg["seq"] < 1:
        return None, ["机器登记的键或类型不符"]
    seq, L2, e, row = reg["seq"], reg["forward_start"], reg["registered_commit"], reg["csv_row"]
    probs = []
    if reg["prereg_path"] != PREREG_REL:
        probs.append("机器登记的 prereg_path 不符")
    if not re.fullmatch(r"[0-9a-f]{40}", e) or e == h or _git(repo, "merge-base", "--is-ancestor", e, h).returncode != 0:
        return None, probs + ["registered_commit 不是 HEAD 的真祖先"]
    if e in _git(repo, "log", "--format=%H", "HEAD", "--", REG_REL).stdout.decode().split():
        probs.append("registered_commit 是修改机器登记的提交")
    if _git(repo, "rev-parse", "-q", "--verify", f"{e}:{PREREG_REL}").stdout.decode().strip() != reg["prereg_blob"]:
        probs.append("预登记 blob 与证据提交不符")
    if sha(row.encode("utf-8")) != reg["csv_row_sha256"]:
        probs.append("csv_row 的 SHA-256 不符")
    for rev, what in ((h, "HEAD"), (e, "证据提交 E")):
        rows, bad = csv_lines(_blob(repo, rev, CSV_REL))
        probs += [f"{what} {x}" for x in bad] + seq_problems(rows, f"{what} CSV")
        if rows and max(rows)[:3] != (seq, L2, row):
            probs.append(f"{what} CSV 中 seq 最大的授权行与机器登记不符")
        pre, bad = prereg_lines(_blob(repo, rev, PREREG_REL))
        probs += [f"{what} {x}" for x in bad] + seq_problems(pre, f"{what} 预登记补充 B")
        if pre and max(pre)[:2] != (seq, L2):
            probs.append(f"{what} 预登记补充 B 最高 seq 的登记与机器登记不符")
    try:
        if not cal.is_session(L2):
            probs.append(f"forward_start {L2} 不是记录器日历交易日")
    except (ValueError, TypeError):
        probs.append(f"forward_start {L2} 不是合法日期")
    return dict(seq=seq, forward_start=L2, registration_sha256=sha(rb)), probs


def release_manifest(repo: str, commit: str) -> dict:
    """M05：按指定部署提交的 Git 对象给出迁移发布清单内容（只读，换行归一后取 SHA-256）。"""
    c = _git(repo, "rev-parse", "--verify", f"{commit}^{{commit}}").stdout.decode().strip()
    if not c:
        raise ValueError(f"无法解析提交 {commit}")
    out = dict(schema="mw-wprime-display-rebase-release/1", deploy_commit=c)
    for k, rel in (("rebase_sha256", "wprime/rebase.py"), ("verifier_sha256", "tools/verify_display_rebase.py"),
                   ("generator_sha256", "web_build/build.py")):
        b = _blob(repo, c, rel)
        if b is None:
            raise ValueError(f"{c[:12]} 中没有 {rel}")
        out[k] = sha(b.replace(b"\r\n", b"\n"))
    return out


# ---------------------------------------------------------------- 主核对
def identity_problems(doc: dict, P, RP, cal) -> list[str]:
    from fwd import canon, cal as FC, closures as CL, config as CF
    inp, probs = doc["inputs"], []
    want = {f"wprime/{f}": file_sha(os.path.join(REPO, "wprime", f)) for f in ("backtest.py", "calc.py", "constants.py", "rebase.py")}
    want.update({f"fwd/{f}": h for f, h in CF.code_hashes().items()})
    want["engine"] = file_sha(os.path.join(CF.ROOT, P["engine_file"]))
    if inp.get("code") != want:
        probs.append("代码身份与当前不符")
    pm = inp.get("params") or {}
    if pm.get("fwd_params_sha256") != canon.hash_obj(P) or pm.get("rwarn_params_sha256") != canon.hash_obj(RP) \
            or pm.get("engine_sha256") != P.get("engine_sha256"):
        probs.append("参数身份与当前不符")
    if inp.get("calendar") != dict(sessions_file_sha256=file_sha(FC._F), closures_file_sha256=file_sha(CL.FILE),
                                   sessions_sha256=canon.hash_obj([str(d.date()) for d in cal.idx])):
        probs.append("日历或休市登记身份与当前不符")
    return probs


def seed_problems(seed, fwd_dir: str) -> list[str]:
    sm = os.path.join(fwd_dir, "seed", "seed_manifest.json")
    if seed is None:
        return ["清单未列种子，而种子清单存在"] if os.path.exists(sm) else []
    if file_sha(sm) != seed.get("seed_manifest_sha256"):
        return ["种子清单 SHA-256 不符"]
    with open(sm, encoding="utf-8") as f:
        man = json.load(f)
    want = {m["file"]: m["sha256"] for m in man.values()}
    probs = [] if seed.get("files") == want else ["种子文件集合或哈希与种子清单不符"]
    for fn, h in want.items():
        if file_sha(os.path.join(fwd_dir, "seed", fn)) != h:
            probs.append(f"种子文件 {fn} 的 SHA-256 不符")
    return probs


def verify(wdir: str, fwd_dir: str, repo: str, path: str, deps: dict | None = None) -> dict:
    from fwd.store import Store
    from wprime.calc import Ctx
    deps = deps or default_deps(fwd_dir)
    P, engine, RP, cal = deps["P"], deps["engine"], deps["RP"], deps["cal"]
    with open(path, "rb") as f:
        raw = f.read()
    probs = []
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return dict(problems=["重设件无法解析"], rows=0, output_sha256=None)
    if not isinstance(doc, dict) or sorted(doc) != DOC_KEYS or canon_bytes(doc) != raw:
        return dict(problems=["重设件结构不符或不是规范 JSON"], rows=0, output_sha256=None)
    reg, rp = registration_problems(repo, cal)
    probs += rp
    if reg and (reg["seq"], reg["forward_start"]) != (doc["seq"], doc["forward_start"]):
        probs.append("重设件的 seq 或 forward_start 与当前登记不符")
    # ④ 三份旧原件：同一次读取的字节
    orig, raws = {}, {}
    for k, fn in (("launch_sha256", "launch.json"), ("display_backtest_sha256", "display_backtest.json"),
                  ("display_switch_sha256", "display_switch.json")):
        try:
            with open(os.path.join(wdir, fn), "rb") as f:        # M01：每份只读一次，哈希与解析用同一份字节
                raws[fn] = f.read()
        except OSError:
            return dict(problems=probs + [f"旧原件 {fn} 不可读"], rows=0, output_sha256=None)
        orig[k] = sha(raws[fn])
        if orig[k] != doc[k]:
            probs.append(f"旧原件 {fn} 的 SHA-256 与重设件不符")
    D = json.loads(raws["launch.json"])["D_launch"]
    if doc["old_switch_record_date"] != D:
        probs.append("old_switch_record_date 与 D_launch 不符")
    # ③ 两段日历、代码与参数身份
    L2 = doc["forward_start"]
    end = str(cal.prev(L2).date())
    want_dates = [str(x.date()) for x in cal.sessions(D, end)]
    frozen = json.loads(raws["display_backtest.json"])
    if frozen["rows"][-1]["date"] != str(cal.prev(D).date()):
        probs.append("冻结段终点不是 prev_session(D_launch)")
    if [r.get("date") for r in doc["extension_rows"]] != want_dates:
        probs.append("延伸段日期与记录器日历 [D_launch, L″) 不符")
    probs += identity_problems(doc, P, RP, cal)
    probs += seed_problems(doc["inputs"].get("seed"), fwd_dir)
    # ① 独立取得输入全集，双向比对
    upto = dt.datetime.fromisoformat(doc["inputs"]["upto"])
    base = deps["index"].dir
    universe = input_universe(deps["index"], upto)
    probs += input_problems(doc["inputs"].get("snapshots") or [], universe, base)
    # ② 从独立全集重算，逐字节比较（不读候选行作为输入）
    ctx = Ctx(P=P, engine=engine, RP=RP, store=Store(deps["store"].seed, IndependentIndex(base, universe), P["seed_end"]),
              cal=cal)
    rows = recompute_rows(ctx, D, end, upto)
    if canon_bytes(rows) != canon_bytes(doc["extension_rows"]):
        bad = [a["date"] for a, b in zip(rows, doc["extension_rows"]) if canon_bytes(a) != canon_bytes(b)]
        probs.append(f"延伸行与独立重算不一致：{bad[:10]}（行数 {len(rows)} / {len(doc['extension_rows'])}）")
    if doc["row_count"] != len(rows) or doc["row_sha256s"] != [sha(canon_bytes(r)) for r in rows]:
        probs.append("行数或逐行哈希与独立重算不符")
    summary = dict(file_sha256=sha(raw), seq=doc["seq"], forward_start=L2, rows_sha256=sha(canon_bytes(rows)),
                   n_inputs=len(universe), originals=orig)
    return dict(problems=probs, rows=len(rows), output_sha256=sha(canon_bytes(summary)), summary=summary)


def default_deps(fwd_dir: str) -> dict:
    from fwd.config import load_params, import_engine
    from fwd.store import SnapshotIndex, Store, load_seed
    from wprime_check import load_calendar
    P = load_params()
    engine, run_mod = import_engine(P)
    cal, _, _ = load_calendar(P, fwd_dir)
    idx = SnapshotIndex(fwd_dir)
    return dict(P=P, engine=engine, RP=run_mod.PARAMS, cal=cal, index=idx,
                store=Store(load_seed(fwd_dir, P["seed_end"]), idx, P["seed_end"]))


def activation_gate(wdir: str, repo: str, cal=None) -> dict:
    """激活门：日期登记、L″ 交易日、延伸段日期 = [D_launch, L″) 全部交易日。"""
    if cal is None:
        from fwd.config import load_params
        from wprime_check import load_calendar
        P = load_params()
        cal, _, _ = load_calendar(P, os.path.dirname(os.path.abspath(wdir)))
    reg, probs = registration_problems(repo, cal)
    with open(os.path.join(wdir, "display_rebase.json"), "rb") as f:
        doc = json.loads(f.read())
    with open(os.path.join(wdir, "launch.json"), "rb") as f:
        D = json.loads(f.read())["D_launch"]
    L2 = doc["forward_start"]
    if reg and (reg["seq"], reg["forward_start"]) != (doc["seq"], L2):      # 勘误 A 第 4 条
        probs.append("重设件的 seq 或日期与当前登记不符")
    if not cal.is_session(L2):
        probs.append(f"forward_start {L2} 不是记录器日历交易日")
    else:
        want =[str(x.date()) for x in cal.sessions(D, str(cal.prev(L2).date()))]
        if [r["date"] for r in doc["extension_rows"]] != want:
            probs.append("延伸段日期与记录器日历 [D_launch, L″) 不符")
    return dict(gate="activation", ok=not probs, problems=probs, registration=reg)


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--fwd-dir")
    ap.add_argument("--wdir")
    ap.add_argument("--repo", default=REPO)
    ap.add_argument("--file")
    ap.add_argument("--activation-gate", metavar="WPRIME_DIR")
    ap.add_argument("--release-manifest", metavar="COMMIT", help="按部署提交输出迁移发布清单内容（只读）")
    a = ap.parse_args(argv)
    if a.release_manifest:
        print(json.dumps(release_manifest(a.repo, a.release_manifest), ensure_ascii=False, sort_keys=True, separators=(",", ":")))
        return 0
    if a.activation_gate:
        try:
            out = activation_gate(a.activation_gate, a.repo)
        except Exception as e:                                   # 无法核定即不通过
            out = dict(gate="activation", ok=False, problems=[f"激活门无法核定：{type(e).__name__}: {e}"], registration=None)
        print(json.dumps(out, ensure_ascii=False))
        return 0 if out["ok"] else 1
    if not a.fwd_dir or not a.file:
        ap.error("需要 --fwd-dir 与 --file（或 --activation-gate）")
    out = verify(a.wdir or os.path.join(a.fwd_dir, "wprime"), a.fwd_dir, a.repo, a.file)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not out["problems"] else 1


if __name__ == "__main__":
    sys.exit(main())
