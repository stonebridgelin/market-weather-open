"""前瞻起点后移与历史补齐：重设件的授权核对、制备、封存与激活（两级预警展示设计 v9 补充 B 合并版 §3、§4、§6）。

- 授权：日期登记（CSV 带前缀授权行 → 证据提交 E → 机器登记提交 R）只允许制备；批准文件才允许激活。
  核对一律读 HEAD 中的 Git 对象内容，与检出行尾无关。
- 制备（§4.4）：核对登记 → 先处理旧 seq 残留（满足封存条件才封存）→ 按当前 seq 做幂等检查 → 计算并写 staging。
- 计算（§4.2）：沿用 enable-display 的回测路径（固定快照视图、compute_day、逐字段缺失），不改 backtest.py。
- 激活（§4.5）：以同一字节把 staging 提升到 data/forward/wprime/display_rebase.json；生成器不读 staging。
本模块只放行或拒绝；撤回未发布的 /3 属人工恢复（§1 第 4 条）。不联网；封存条件中的远端核对由调用方注入。
"""
from __future__ import annotations
import datetime as dt
import hashlib, json, os, re, secrets, subprocess
from fwd import canon
from . import backtest as BT, constants as K, launch as LA, records as R
from .chain import read_complete_lines, verify_chain
from .lock import LockBusy

SCHEMA = "mw-wprime-display-rebase/1"
REBASE_FILE = "display_rebase.json"
STAGING_DIR = "rebase_staging"
OLD_DIR = "_old"
ARCHIVE_LOG = "archive_log.jsonl"
REG_REL = "wprime/forward_start_registered.json"
APPROVED_REL = "wprime/display_rebase_approved.json"
CSV_REL = "docs/前瞻记录修改登记.csv"
PREREG_REL = "docs/design/W换灯_G2替换L4_预登记_补充B.md"
REG_KEYS = ["csv_row", "csv_row_sha256", "forward_start", "prereg_blob", "prereg_path", "registered_commit", "seq"]
APPROVED_KEYS = ["display_rebase_sha256", "forward_start", "registration_sha256", "release_manifest_sha256", "seq",
                 "verify_output_sha256"]
# 审查 R1 M05：迁移发布清单（constants.py 冻结，rebase.py 不进每日代码哈希，由本清单追溯整条迁移链）
RELEASE_REL = "wprime/display_rebase_release.json"
RELEASE_SCHEMA = "mw-wprime-display-rebase-release/1"
RELEASE_FILES = {"rebase_sha256": "wprime/rebase.py", "verifier_sha256": "tools/verify_display_rebase.py",
                 "generator_sha256": "web_build/build.py"}
DOC_KEYS = ["created_at", "display_backtest_sha256", "display_switch_sha256", "extension_rows", "forward_start",
            "inputs", "launch_sha256", "old_switch_record_date", "row_count", "row_sha256s", "schema", "seq"]
FIRST_ROW_STATUS = ("computed", "sealed_missing", "selfcheck_fail")
_PREFIX = "【W′前瞻起点登记"
_CARRIER = re.compile(r"【W′前瞻起点登记 seq=([1-9][0-9]*)】L″=([0-9]{4}-[0-9]{2}-[0-9]{2})(?:；.*)?", re.S)   # 勘误 A 第 1 条
_HEX64 = re.compile(r"[0-9a-f]{64}")
_STAGED = re.compile(r"^display_rebase_seq([1-9]\d*)\.json$")


class RebaseRefused(RuntimeError):
    """拒绝：不改任何文件（封存事务已完成的步骤除外），保留现场。"""


def _sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _stamp() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------- Git 对象读取（与检出行尾无关）
class GitView:
    def __init__(self, root: str, git_exe: str = "git"):
        self.root, self.git_exe = root, git_exe

    def _run(self, *a):
        return subprocess.run([self.git_exe, "--no-optional-locks", "-C", self.root, *a], capture_output=True)

    def head(self) -> str:
        r = self._run("rev-parse", "--verify", "HEAD^{commit}")
        if r.returncode != 0:
            raise RebaseRefused("代码仓库没有可读的 HEAD")
        return r.stdout.decode().strip()

    def blob(self, rev: str, path: str) -> bytes | None:
        r = self._run("cat-file", "blob", f"{rev}:{path}")     # 对象原文，不经过行尾转换
        return r.stdout if r.returncode == 0 else None

    def blob_id(self, rev: str, path: str) -> str | None:
        r = self._run("rev-parse", "--verify", "-q", f"{rev}:{path}")
        return r.stdout.decode().strip() if r.returncode == 0 else None

    def is_ancestor(self, a: str, b: str) -> bool:
        return self._run("merge-base", "--is-ancestor", a, b).returncode == 0

    def commits_touching(self, path: str) -> list[str]:
        r = self._run("log", "--format=%H", "HEAD", "--", path)
        if r.returncode != 0:
            raise RebaseRefused(f"无法读取 {path} 的提交历史")
        return r.stdout.decode().split()


# ---------------------------------------------------------------- §3.1 日期登记
def _carrier(text: str, what: str) -> tuple[int, str]:
    """勘误 A 第 1 条：严格解析一条登记；任何变体 → 拒绝，不做容错。"""
    m = _CARRIER.fullmatch(text)
    if not m:
        raise RebaseRefused(f"{what}登记行格式不符（勘误 A）")
    try:
        dt.date.fromisoformat(m.group(2))
    except ValueError:
        raise RebaseRefused(f"{what}登记行的日期不是合法日期")
    return int(m.group(1)), m.group(2)


def _top(rows: list[dict], what: str) -> dict:
    """勘误 A 第 3 条：seq 须为 1..N 连续且不重复；取最高一条。"""
    seqs = sorted(r["seq"] for r in rows)
    if len(seqs) != len(set(seqs)):
        raise RebaseRefused(f"{what}授权行 seq 重复")
    if seqs != list(range(1, len(seqs) + 1)):
        raise RebaseRefused(f"{what}授权行 seq 缺号")
    return max(rows, key=lambda r: r["seq"])


def auth_rows(csv_bytes: bytes) -> list[dict]:
    """CSV 授权行：第二列以前缀开头的行，该列须是勘误 A 的合法载体，且恰好一个 L″= 赋值（§3.1）。无前缀行不授权。"""
    try:
        text = csv_bytes.decode("utf-8-sig")
    except UnicodeDecodeError as e:
        raise RebaseRefused(f"登记 CSV 不是合法 UTF-8（字节位置 {e.start}）")
    out = []
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        parts = line.split(",", 1)
        if len(parts) < 2 or not parts[1].startswith(_PREFIX):
            continue
        if "," not in parts[1]:
            raise RebaseRefused("CSV 授权行缺少列")
        field = parts[1].rsplit(",", 1)[0]
        if field.count("L″=") != 1:
            raise RebaseRefused("CSV 授权行须恰好一个 L″= 赋值")
        seq, date = _carrier(field, "CSV ")
        out.append(dict(seq=seq, forward_start=date, line=line))
    return out


def prereg_rows(b: bytes) -> list[dict]:
    """预登记补充 B 的整行登记；不在行首的 L″ 字样一律忽略（勘误 A 第 2 条）。"""
    try:
        text = b.decode("utf-8")
    except UnicodeDecodeError as e:
        raise RebaseRefused(f"预登记补充 B 不是合法 UTF-8（字节位置 {e.start}）")
    out = []
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        if line.startswith(_PREFIX):
            seq, date = _carrier(line, "预登记补充 B ")
            out.append(dict(seq=seq, forward_start=date))
    if not out:
        raise RebaseRefused("预登记补充 B 没有整行登记")
    return out


def _json_obj(b: bytes, what: str) -> dict:
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise RebaseRefused(f"{what} 无法解析")
    if not isinstance(o, dict):
        raise RebaseRefused(f"{what} 不是对象")
    return o


def check_registration(git: GitView, cal) -> dict:
    """§3.1 全部核对。返回 dict(seq, forward_start, reg, reg_sha256)；不符 → RebaseRefused。"""
    head = git.head()
    rb = git.blob(head, REG_REL)
    if rb is None:
        raise RebaseRefused("机器登记不存在")
    reg = _json_obj(rb, "机器登记")
    if sorted(reg) != REG_KEYS or not isinstance(reg["seq"], int) or isinstance(reg["seq"], bool) or reg["seq"] < 1 \
            or not all(isinstance(reg[k], str) for k in REG_KEYS if k != "seq"):
        raise RebaseRefused("机器登记字段不符")
    e = reg["registered_commit"]
    if not (isinstance(e, str) and re.fullmatch(r"[0-9a-f]{40}", e)) or e == head or not git.is_ancestor(e, head):
        raise RebaseRefused("registered_commit 不是 HEAD 的真祖先")
    if e in git.commits_touching(REG_REL):
        raise RebaseRefused("registered_commit 不得是修改机器登记的提交")
    if reg["prereg_path"] != PREREG_REL or git.blob_id(e, PREREG_REL) != reg["prereg_blob"]:
        raise RebaseRefused("机器登记的预登记路径或 blob 与证据提交不符")
    csv_b = git.blob(head, CSV_REL)
    if csv_b is None:
        raise RebaseRefused("登记 CSV 不存在")
    rows = auth_rows(csv_b)
    if not rows:
        raise RebaseRefused("登记 CSV 没有带前缀的授权行")
    top = _top(rows, "登记 CSV ")
    if top["line"] != reg["csv_row"] or _sha(top["line"].encode("utf-8")) != reg["csv_row_sha256"] \
            or top["seq"] != reg["seq"] or top["forward_start"] != reg["forward_start"]:
        raise RebaseRefused("机器登记与 CSV 中 seq 最大的授权行不符")
    e_csv = git.blob(e, CSV_REL)
    e_rows = auth_rows(e_csv) if e_csv is not None else []
    if not e_rows or _top(e_rows, "证据提交 CSV ")["line"] != top["line"]:
        raise RebaseRefused("授权行不是证据提交 E 的 CSV 中 seq 最大的一行")
    for rev, what in ((head, "HEAD"), (e, "证据提交")):
        pb = git.blob(rev, PREREG_REL)
        if pb is None:
            raise RebaseRefused(f"{what}中没有预登记补充 B")
        p = _top(prereg_rows(pb), f"{what}预登记补充 B ")
        if (p["seq"], p["forward_start"]) != (reg["seq"], reg["forward_start"]):
            raise RebaseRefused(f"{what}预登记补充 B 最高 seq 的登记与机器登记不符")
    if not cal.is_session(reg["forward_start"]):
        raise RebaseRefused(f"forward_start {reg['forward_start']} 不是记录器日历交易日")
    return dict(seq=reg["seq"], forward_start=reg["forward_start"], reg=reg, reg_sha256=_sha(rb))


# ---------------------------------------------------------------- 三份旧原件与首行前提
def read_originals(paths: R.Paths) -> dict:
    """同一次读取三份旧原件的字节并核对相互绑定（§7.1）。"""
    got = {}
    for k, p in (("launch", paths.launch), ("backtest", paths.display_backtest), ("switch", paths.display_switch)):
        try:
            with open(p, "rb") as f:
                got[k] = f.read()
        except OSError:
            raise RebaseRefused(f"旧原件缺失：{os.path.basename(p)}")
    L, sw = _json_obj(got["launch"], "launch.json"), _json_obj(got["switch"], "display_switch.json")
    o, probs = BT.check_frozen(got["backtest"])
    if probs:
        raise RebaseRefused("冻结回测核对未通过：" + "；".join(probs))
    D = L.get("D_launch")
    if sw.get("D_launch") != D or o["manifest"].get("D_launch") != D or sw.get("launch_sha256") != _sha(got["launch"]) \
            or sw.get("backtest_sha256") != _sha(got["backtest"]):
        raise RebaseRefused("三份旧原件的相互绑定不符")
    return dict(D_launch=D, launch_sha256=_sha(got["launch"]), display_backtest_sha256=_sha(got["backtest"]),
                display_switch_sha256=_sha(got["switch"]))


def first_row_problem(paths: R.Paths, date: str) -> str | None:
    """§4.3：L″ 当日正式主行及其盐、摘要全部提升且能通过承诺核对。"""
    try:
        chk = verify_chain(R.main_lines(paths))
        if chk["first_break"] is not None:
            return f"主记录链第 {chk['first_break'] + 1} 行起不可信：{chk['reason']}"
        row = {r["date"]: r for r in chk["rows"]}.get(date)
        if row is None or row.get("status") not in FIRST_ROW_STATUS:
            return f"L″（{date}）当日主行不存在或状态不符"
        if os.path.exists(paths.staging_file(date)):
            return f"L″（{date}）当日主行仍在暂存，尚未全部提升"
        sl = R.salts_by_date(paths).get(date)
        if sl is None:
            return f"L″（{date}）当日盐缺失"
        s = json.loads(sl)
        if s.get("row_hash") != row["row_hash"]:
            return f"L″（{date}）当日盐与主行不符"
        got = R.read_summary(paths, date)
        if got is None:
            return f"L″（{date}）当日存证摘要缺失"
        summ = json.loads(got[1])
        if summ.get("commit") != R.commit_of(bytes.fromhex(s["salt_hex"]), row["row_hash"]) or summ.get("date") != date \
                or summ.get("source_payload_hash") != row.get("source_payload_hash"):
            return f"L″（{date}）当日承诺核对未通过"
    except (ValueError, KeyError, TypeError, RuntimeError) as e:
        return f"L″（{date}）当日主行核对失败：{type(e).__name__}: {e}"
    return None


# ---------------------------------------------------------------- §4.1–§4.2 计算
def build_bytes(paths: R.Paths, ctx, fwd_dir: str, reg: dict, upto: dt.datetime, created_at: str) -> bytes:
    upto = upto.astimezone(dt.timezone.utc)
    orig = read_originals(paths)
    D, L2 = orig["D_launch"], reg["forward_start"]
    if not D < L2:
        raise RebaseRefused(f"forward_start {L2} 须晚于 D_launch {D}")
    end = str(ctx.cal.prev(L2).date())
    want = [str(x.date()) for x in ctx.cal.sessions(D, end)]
    try:
        fctx, entries = BT.fixed_ctx(ctx, upto)
        fp = BT.fingerprint(fctx, fwd_dir, upto, entries)
        rows, dates = BT.backtest_rows(fctx, D, end, upto)
        if dates != want:
            raise RebaseRefused("延伸段日期与记录器日历 [D_launch, L″) 不符")
        BT.recheck_inputs(ctx, fwd_dir, upto, fp["inputs"])
    except BT.FreezeError as e:
        raise RebaseRefused(f"延伸计算失败：{e}")
    code = dict(fp["code"])
    code["wprime/rebase.py"] = K.sha256_file(os.path.abspath(__file__))
    inputs = dict(upto=upto.isoformat(), seed=fp["inputs"]["seed"],
                  snapshots=[dict(e, used=True) for e in fp["inputs"]["snapshots"]],
                  calendar=fp["calendar"], code=code, params=fp["params"])
    return canon.line_bytes(dict(schema=SCHEMA, seq=reg["seq"], forward_start=L2, old_switch_record_date=D,
                                 extension_rows=rows, row_count=len(rows),
                                 row_sha256s=[canon.hash_obj(r) for r in rows], inputs=inputs,
                                 launch_sha256=orig["launch_sha256"],
                                 display_backtest_sha256=orig["display_backtest_sha256"],
                                 display_switch_sha256=orig["display_switch_sha256"], created_at=created_at))


def doc_problem(b: bytes) -> str | None:
    """重设件自身结构与文件内哈希。"""
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "无法解析"
    if not isinstance(o, dict) or sorted(o) != DOC_KEYS or o["schema"] != SCHEMA or not canon.is_canonical_line(b):
        return "结构不符"
    rows = o["extension_rows"]
    if not isinstance(rows, list) or o["row_count"] != len(rows) or o["row_sha256s"] != [canon.hash_obj(r) for r in rows]:
        return "逐行哈希或行数不符"
    return None


# ---------------------------------------------------------------- 写入
def _fsync_dir(d: str):
    if os.name == "nt":
        return
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _rename_exclusive(a: str, b: str):
    """排他改名：目标已存在 → FileExistsError（硬链接在 Linux 与 NTFS 上都是原子且不覆盖）。"""
    os.link(a, b)
    os.remove(a)


def _write_tmp(tmp: str, b: bytes):
    with open(tmp, "wb") as f:
        f.write(b); f.flush(); os.fsync(f.fileno())
    with open(tmp, "rb") as f:
        if f.read() != b:
            raise RebaseRefused(f"{os.path.basename(tmp)} 回读不一致")


def exclusive_write(dst: str, b: bytes):
    """临时文件 → fsync → 回读 → 排他改名。目标已存在 → FileExistsError，不留临时文件。"""
    d = os.path.dirname(dst)
    os.makedirs(d, exist_ok=True)
    tmp = os.path.join(d, f".{os.path.basename(dst)}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        _write_tmp(tmp, b)
        _rename_exclusive(tmp, dst)
        _fsync_dir(d)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


# ---------------------------------------------------------------- §6.2 封存事务
def _old_dir(paths: R.Paths) -> str:
    return os.path.join(paths.dir, STAGING_DIR, OLD_DIR)


def _archive_records(log_path: str) -> list[dict]:
    out = []
    for l in read_complete_lines(log_path)[0]:
        try:
            o = json.loads(l)
        except ValueError:
            raise RebaseRefused("封存日志有无法解析的行")
        if isinstance(o, dict):
            out.append(o)
    return out


def archive_file(paths: R.Paths, source: str, path: str, seq: int) -> str:
    """把一个旧件封存到 _old/。重试只按同来源、同 seq、同哈希匹配本笔事务。返回最终文件名。"""
    with open(path, "rb") as f:
        b = f.read()
    h = _sha(b)
    d = _old_dir(paths)
    os.makedirs(d, exist_ok=True)
    log_path = os.path.join(d, ARCHIVE_LOG)
    recs = _archive_records(log_path)
    done = {r.get("final") for r in recs if r.get("status") == "done"}
    rel = os.path.relpath(path, paths.dir).replace(os.sep, "/")
    open_tx = [r for r in recs if r.get("status") == "started" and r.get("final") not in done
               and (r.get("source"), r.get("seq"), r.get("sha256")) == (source, seq, h)]
    if open_tx:
        final = open_tx[-1]["final"]
    else:
        final = f"display_rebase_{source}_seq{seq}_{_stamp()}_{secrets.token_hex(4)}.json"
        R.append_log(log_path, dict(path=rel, source=source, seq=seq, sha256=h, final=final, status="started"))
    fp = os.path.join(d, final)
    if os.path.exists(fp):
        with open(fp, "rb") as f:
            if _sha(f.read()) != h:
                raise RebaseRefused(f"封存最终文件 {final} 的哈希与源件不一致：保留现场")
    else:
        tmp = fp + ".tmp"
        _write_tmp(tmp, b)
        _rename_exclusive(tmp, fp)
    _fsync_dir(d)
    R.append_log(log_path, dict(path=rel, source=source, seq=seq, sha256=h, final=final, status="done"))
    os.remove(path)
    return final


# ---------------------------------------------------------------- §4.4 制备
def _staged_path(paths: R.Paths, seq: int) -> str:
    return os.path.join(paths.dir, STAGING_DIR, f"display_rebase_seq{seq}.json")


def _active_path(paths: R.Paths) -> str:
    return os.path.join(paths.dir, REBASE_FILE)


def _read(p: str) -> bytes | None:
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        return f.read()


def _existing(paths: R.Paths) -> list[tuple[str, str, int]]:
    """staging 与激活路径上的现有件：[(来源, 路径, seq)]。文件名或内容无法确定 seq → 拒绝。"""
    out = []
    sd = os.path.join(paths.dir, STAGING_DIR)
    if os.path.isdir(sd):
        for fn in sorted(os.listdir(sd)):
            m = _STAGED.match(fn)
            if m:
                out.append(("staging", os.path.join(sd, fn), int(m.group(1))))
    ap = _active_path(paths)
    if os.path.exists(ap):
        why = doc_problem(_read(ap))
        if why:
            raise RebaseRefused(f"激活路径的重设件无效（{why}）：保留现场")
        out.append(("active", ap, json.loads(_read(ap))["seq"]))
    return out


def prepare(paths: R.Paths, ctx, git: GitView, fwd_dir: str, now: dt.datetime, seal_gate, published_gate, log=print) -> dict:
    """§4.4（调用方持锁）。seal_gate()：§6.1 封存条件，满足 → None，否则返回原因。
    published_gate()（审查 R1 B03）：任何写入之前检查 rebase_published 与已确认 /3 基线；已发布或无法排除 → 返回原因。"""
    why = published_gate()
    if why:
        raise RebaseRefused(f"已发布 /3 或无法排除，不得重新制备：{why}")
    reg = check_registration(git, ctx.cal)                       # 第 1 步
    seq = reg["seq"]
    cur = _existing(paths)
    newer = [x for x in cur if x[2] > seq]
    if newer:
        raise RebaseRefused(f"存在 seq 大于当前登记（{seq}）的重设件：{[os.path.basename(x[1]) for x in newer]}")
    old = [x for x in cur if x[2] < seq]
    if old:                                                      # 第 2 步：先处理旧件
        why = seal_gate()
        if why:
            raise RebaseRefused(f"旧 seq 重设件不满足封存条件：{why}")
        for source, p, s in old:
            log(f"封存旧重设件：{archive_file(paths, source, p, s)}")
    sp, ap = _staged_path(paths, seq), _active_path(paths)       # 第 3 步：幂等检查
    sb, ab = _read(sp), _read(ap)
    if sb is not None and ab is not None and _sha(sb) != _sha(ab):
        raise RebaseRefused("staging 与激活路径同 seq 文件哈希不同：保留现场")
    have = ab if ab is not None else sb
    if have is not None:
        why = doc_problem(have)
        if why:
            raise RebaseRefused(f"已有重设件无效（{why}）：保留现场")
        o = json.loads(have)
        if o["seq"] != seq or o["forward_start"] != reg["forward_start"]:
            raise RebaseRefused("已有重设件的 seq 或 forward_start 与当前登记不符")
        again = build_bytes(paths, ctx, fwd_dir, reg, dt.datetime.fromisoformat(o["inputs"]["upto"]), o["created_at"])
        if again != have:
            raise RebaseRefused("按原截点与绑定输入复核的结果与已有重设件不同：保留现场")
        return dict(status="unchanged", seq=seq, forward_start=reg["forward_start"], sha256=_sha(have))
    sd = os.path.dirname(sp)                                     # 第 4 步
    if os.path.isdir(sd):
        for fn in os.listdir(sd):
            if fn.endswith(".tmp"):
                os.remove(os.path.join(sd, fn))
    why = first_row_problem(paths, reg["forward_start"])
    if why:
        raise RebaseRefused(f"首行前提不满足，不制备：{why}")
    now = now.astimezone(dt.timezone.utc)
    b = build_bytes(paths, ctx, fwd_dir, reg, now, now.isoformat())
    try:
        exclusive_write(sp, b)
    except FileExistsError:
        raise RebaseRefused("staging 文件已被另一运行写出")
    log(f"重设件已写入 staging：seq={seq}，{json.loads(b)['row_count']} 行")
    return dict(status="created", seq=seq, forward_start=reg["forward_start"], sha256=_sha(b))


# ---------------------------------------------------------------- §3.2、§4.5 激活
def read_approval(git: GitView, reg: dict) -> dict:
    b = git.blob(git.head(), APPROVED_REL)
    if b is None:
        raise RebaseRefused("批准文件不存在")
    o = _json_obj(b, "批准文件")
    if sorted(o) != APPROVED_KEYS:
        raise RebaseRefused("批准文件字段不符")
    if o["seq"] != reg["seq"] or o["forward_start"] != reg["forward_start"]:
        raise RebaseRefused("批准文件的 seq 或 forward_start 与当前登记不符：批准已失效")
    if o["registration_sha256"] != reg["reg_sha256"]:
        raise RebaseRefused("批准文件绑定的机器登记哈希与当前不符")
    v = o["verify_output_sha256"]
    if not (isinstance(v, str) and _HEX64.fullmatch(v)):
        raise RebaseRefused("批准文件的独立核对摘要不是完整的 64 位十六进制 SHA-256")
    why = release_problem(git, o["release_manifest_sha256"])
    if why:
        raise RebaseRefused(f"迁移发布清单核对未通过：{why}")
    return o


def _norm_sha(b: bytes) -> str:
    """跨平台身份：换行归一后的 SHA-256（Git 对象与检出文件行尾可能不同）。"""
    return _sha(b.replace(b"\r\n", b"\n"))


def release_problem(git: GitView, want_sha) -> str | None:
    """M05：清单字节 = 批准值；deploy_commit 是 HEAD 或其祖先；三个文件在 deploy_commit、HEAD 与实际运行的磁盘文件上都等于清单。"""
    head = git.head()
    b = git.blob(head, RELEASE_REL)
    if b is None:
        return "清单不存在"
    if _sha(b) != want_sha:
        return "清单字节与批准文件的引用不符"
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "清单无法解析"
    if not isinstance(o, dict) or sorted(o) != sorted(["schema", "deploy_commit", *RELEASE_FILES]) or o["schema"] != RELEASE_SCHEMA:
        return "清单字段或 schema 不符"
    c = o["deploy_commit"]
    if not (isinstance(c, str) and re.fullmatch(r"[0-9a-f]{40}", c)) or not git.is_ancestor(c, head):
        return "deploy_commit 不是 HEAD 或其祖先"
    for k, rel in RELEASE_FILES.items():
        for rev in (c, head):
            x = git.blob(rev, rel)
            if x is None or _norm_sha(x) != o[k]:
                return f"{rel} 在 {rev[:12]} 的哈希与清单不符"
        try:
            with open(os.path.join(K.ROOT, *rel.split("/")), "rb") as f:
                if _norm_sha(f.read()) != o[k]:
                    return f"实际运行的 {rel} 与清单不符"
        except OSError:
            return f"实际运行的 {rel} 不可读"
    return None


def activate(paths: R.Paths, ctx, git: GitView, log=print) -> dict:
    """§4.5（调用方持锁）：只有批准值与 staging 字节相符才提升。目标已存在且相同 → 无操作；不同 → 拒绝。"""
    reg = check_registration(git, ctx.cal)
    ok = read_approval(git, reg)
    want = ok["display_rebase_sha256"]
    ap = _active_path(paths)
    ab = _read(ap)
    if ab is not None:
        if _sha(ab) != want:
            raise RebaseRefused("激活路径已有文件且与批准值不符：保留现场")
        return dict(status="unchanged", seq=reg["seq"], sha256=want)
    sb = _read(_staged_path(paths, reg["seq"]))
    if sb is None:
        raise RebaseRefused("staging 中没有当前 seq 的重设件")
    if _sha(sb) != want:
        raise RebaseRefused("staging 文件哈希与批准值不符")
    why = doc_problem(sb) or first_row_problem(paths, reg["forward_start"])
    if why:
        raise RebaseRefused(f"激活前核对未通过：{why}")
    o = json.loads(sb)
    if (o["seq"], o["forward_start"]) != (reg["seq"], reg["forward_start"]):   # 勘误 A 第 4 条
        raise RebaseRefused("重设件的 seq 或日期与当前登记不符")
    orig = read_originals(paths)
    if any(o[k] != orig[k] for k in ("launch_sha256", "display_backtest_sha256", "display_switch_sha256")):
        raise RebaseRefused("三份旧原件与重设件绑定的哈希不符")
    try:
        exclusive_write(ap, sb)
    except FileExistsError:
        raise RebaseRefused("激活路径已被另一运行写出")
    log(f"重设件已激活：seq={reg['seq']}")
    return dict(status="activated", seq=reg["seq"], sha256=want)


# ---------------------------------------------------------------- 服务器串行锁
class SerialLock:
    """服务器串行锁 /srv/lock/run.lock（与 scripts/linux/_common.sh 同一把 flock）：只打开已存在的文件，取不到即退出。
    path 为 None（电脑端没有这把锁）→ 不加锁。"""

    def __init__(self, path: str | None):
        self.path, self.fd = path, None

    def __enter__(self):
        if self.path is None:
            return self
        if os.name == "nt":
            raise RebaseRefused("Windows 上没有服务器串行锁：不要传 --serial-lock")
        import fcntl
        self.fd = os.open(self.path, os.O_RDONLY)
        try:
            fcntl.flock(self.fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(self.fd); self.fd = None
            raise LockBusy("服务器串行锁被占用")
        return self

    def __exit__(self, *a):
        if self.fd is not None:
            os.close(self.fd); self.fd = None
