"""受控归档文件：主记录、盐、存证摘要、暂存、收据、诊断档、初判档、事故（设计 §5.1–§5.3、§5.5）。

写入顺序（暂存先行）：计算完成 → 主行、盐、摘要规范字节一起写入 staging/<日期>.json（临时文件 + 回读校验 +
原子替换）→ 依次提升：追加主行 → 追加盐 → 写摘要文件（临时文件 → fsync → 回读校验 → os.replace，审查修复 R1 B02：
摘要文件一出现在最终路径即为完整字节）→ 回读核对 → 删除暂存（删除失败不影响）。
W′ 自写的整文件（暂存、摘要、warmup.json、launch.json）一律原子写；只追加档（主行、盐、收据、日志）按半行修复唯一规则。
恢复：存在暂存时先核验（row_hash、承诺由盐复算、摘要哈希），一致则补完未完成的提升；不一致或缺件 → 事故。
不得重新计算或生成新盐。
摘要残缺（审查修复 R1 M01；旧版直接写最终路径时被中断）：最终路径的字节是暂存摘要的严格前缀、暂存核验一致、且该摘要
从未公开（残缺字节不能解析，生成器从不公开它；该日也还没有任何存证材料或收据——令牌只在摘要完整写出后申请，
完整摘要才可能被公开）→ 由暂存原子替换，并记修复日志 wprime_repairs.jsonl；完整但不同、不是前缀、或该日已有
存证材料 → 事故（不变）。
"""
from __future__ import annotations
import datetime as dt
import json, os, secrets
from fwd import canon
from . import constants as K
from .chain import Incident, append_line, read_complete_lines, repair_tail, row_hash_of, sha


class Paths:
    def __init__(self, wdir: str):
        self.dir = wdir
        self.main = os.path.join(wdir, K.MAIN_FILE)
        self.salts = os.path.join(wdir, K.SALT_FILE)
        self.receipts = os.path.join(wdir, K.RECEIPT_FILE)
        self.diag = os.path.join(wdir, K.DIAG_FILE)
        self.prelim = os.path.join(wdir, K.PRELIM_FILE)
        self.incidents = os.path.join(wdir, K.INCIDENT_FILE)
        self.repairs = os.path.join(wdir, K.REPAIR_FILE)
        self.launch = os.path.join(wdir, K.LAUNCH_FILE)
        self.launch_log = os.path.join(wdir, K.LAUNCH_LOG)
        self.warmup = os.path.join(wdir, K.WARMUP_FILE)
        self.evid = os.path.join(wdir, K.WARMUP_EVID)
        self.staging = os.path.join(wdir, K.STAGING)
        self.attest = os.path.join(wdir, K.ATTEST)
        self.tsa = os.path.join(wdir, K.TSA_DIR)
        self.lock = os.path.join(wdir, K.LOCK)
        self.logs = os.path.join(wdir, K.LOG_DIR)
        self.display_switch = os.path.join(wdir, K.DISPLAY_SWITCH_FILE)
        self.display_backtest = os.path.join(wdir, K.DISPLAY_BACKTEST_FILE)

    def staging_file(self, date):
        return os.path.join(self.staging, f"{date}.json")

    def summary_file(self, date):
        return os.path.join(self.attest, f"{date}.json")

    def summary_tmp(self, date):
        """摘要临时文件放在 staging/（不在公开目录 attest/ 下，生成器不会列举到它）。"""
        return os.path.join(self.staging, f"{date}.summary.tmp")

    def tsa_dir(self, date):
        return os.path.join(self.tsa, date)


# ---------------------------------------------------------------- 盐、承诺、摘要
def new_salt() -> bytes:
    return secrets.token_bytes(32)


def commit_of(salt: bytes, row_hash: str) -> str:
    """公开承诺 commit = SHA-256(盐 ‖ row_hash 的 32 字节)。"""
    return sha(salt + bytes.fromhex(row_hash))


def salt_line(date: str, row_hash: str, salt: bytes) -> bytes:
    return canon.line_bytes(dict(date=date, row_hash=row_hash, salt_hex=salt.hex()))


def build_summary(row: dict, commit: str) -> bytes:
    """存证摘要规范字节（无结尾换行）：只含承诺与哈希，不含任何方向字段。"""
    return canon.line_bytes(dict(date=row["date"], commit=commit, source_payload_hash=row.get("source_payload_hash"),
                                 design_sha256=K.DESIGN_SHA256, prereg_sha256s=list(K.PREREG_SHA256S),
                                 code_sha256=row["wprime_code_sha256"]))


# ---------------------------------------------------------------- 暂存
def make_stage(row_line: bytes, salt: bytes) -> dict:
    row = json.loads(row_line)
    c = commit_of(salt, row["row_hash"])
    sb = build_summary(row, c)
    return dict(date=row["date"], row=row_line.decode("utf-8"),
                salt=salt_line(row["date"], row["row_hash"], salt).decode("utf-8"),
                summary=sb.decode("utf-8"), attest_hash=sha(sb))


def verify_stage(st: dict) -> list[str]:
    """暂存核验：主行 row_hash、承诺由盐复算、摘要哈希与字段。返回问题列表（空 = 一致）。"""
    why = []
    try:
        rl, sl, sb = st["row"].encode(), st["salt"].encode(), st["summary"].encode()
        row, s, summ = json.loads(rl), json.loads(sl), json.loads(sb)
    except Exception as e:
        return [f"暂存缺件或无法解析：{type(e).__name__}"]
    if not canon.is_canonical_line(rl) or row.get("row_hash") != row_hash_of(row):
        why.append("主行 row_hash 不符")
    if not canon.is_canonical_line(sl) or s.get("row_hash") != row.get("row_hash") or s.get("date") != row.get("date"):
        why.append("盐记录与主行不符")
    try:
        salt = bytes.fromhex(s["salt_hex"])
        c = commit_of(salt, row["row_hash"]) if len(salt) == 32 else None
    except Exception:
        c = None
    if c is None:
        why.append("盐无效")
    if summ.get("commit") != c:
        why.append("承诺不能由盐复算")
    if sha(sb) != st.get("attest_hash") or sorted(summ) != sorted(K.SUMMARY_KEYS) or not canon.is_canonical_line(sb):
        why.append("摘要哈希或字段不符")
    if summ.get("date") != row.get("date") or st.get("date") != row.get("date") \
            or summ.get("source_payload_hash") != row.get("source_payload_hash"):
        why.append("摘要日期或源载荷哈希与主行不符")
    return why


def atomic_write(path: str, b: bytes, tmp: str | None = None, what: str = ""):
    """临时文件 → fsync → 回读校验 → os.replace。tmp 缺省为 path + '.tmp'（须与 path 同一文件系统）。"""
    tmp = tmp or path + ".tmp"
    os.makedirs(os.path.dirname(tmp), exist_ok=True)
    with open(tmp, "wb") as f:
        f.write(b); f.flush(); os.fsync(f.fileno())
    with open(tmp, "rb") as f:
        if f.read() != b:
            raise Incident(f"{what or os.path.basename(path)} 回读不一致")
    os.replace(tmp, path)


def write_stage(paths: Paths, st: dict):
    os.makedirs(paths.staging, exist_ok=True)
    p = paths.staging_file(st["date"])
    if os.path.exists(p):
        raise Incident(f"{st['date']} 已有暂存，不得另写（须先恢复）")
    atomic_write(p, canon.line_bytes(st), what=f"{st['date']} 暂存")


def read_stage(paths: Paths, date: str) -> dict | None:
    p = paths.staging_file(date)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        b = f.read()
    try:
        return json.loads(b)
    except Exception:
        return {"date": date, "_bad": True}


def staged_dates(paths: Paths) -> list[str]:
    if not os.path.isdir(paths.staging):
        return []
    return sorted(f[:-5] for f in os.listdir(paths.staging) if f.endswith(".json"))


# ---------------------------------------------------------------- 主行与盐的读取
def main_lines(paths: Paths) -> list[bytes]:
    lines, tail = read_complete_lines(paths.main)
    if tail:
        raise Incident("主记录末行不完整：须由暂存修复")
    return lines


def rows_by_date(paths: Paths) -> dict:
    return {json.loads(l)["date"]: l for l in main_lines(paths)}


def salts_by_date(paths: Paths) -> dict:
    lines, tail = read_complete_lines(paths.salts)
    if tail:
        raise Incident("盐文件末行不完整：须由暂存修复")
    return {json.loads(l)["date"]: l for l in lines}


def read_summary(paths: Paths, date: str) -> tuple[str, bytes] | None:
    p = paths.summary_file(date)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        b = f.read()
    return sha(b), b


# ---------------------------------------------------------------- 提升
def _summary_repair_blocker(paths: Paths, date: str, have: bytes, want: bytes) -> str | None:
    """最终路径已有摘要字节 have（≠ 预期 want）时，能否由暂存修复（M01）。可修复 → None；否则返回原因。"""
    if not (len(have) < len(want) and want.startswith(have)):
        return "不是预期字节的严格前缀"
    try:
        json.loads(have)
        return "已有字节可解析"
    except ValueError:
        pass
    if os.path.isdir(paths.tsa_dir(date)) and os.listdir(paths.tsa_dir(date)):
        return "该日已有存证材料，摘要可能已公开"
    lines, tail = read_complete_lines(paths.receipts)
    if any(l.startswith(date.encode() + b",") for l in lines) or tail.startswith(date.encode()):
        return "该日已有收据，摘要可能已公开"
    return None


def promote(paths: Paths, st: dict) -> str:
    """从已核验的暂存依次提升主行 → 盐 → 摘要；回读核对后删除暂存。返回 attest_hash。"""
    why = verify_stage(st)
    if why:
        raise Incident(f"{st.get('date')} 暂存不一致：{'；'.join(why)}")
    d = st["date"]
    rl, sl, sb = st["row"].encode(), st["salt"].encode(), st["summary"].encode()
    row = json.loads(rl)
    # 1. 主行
    repair_tail(paths.main, [rl])
    lines, _ = read_complete_lines(paths.main)
    have = {json.loads(l)["date"]: l for l in lines}
    if d in have:
        if have[d] != rl:
            raise Incident(f"{d} 主记录已有不同的行")
    else:
        prev = json.loads(lines[-1])["row_hash"] if lines else K.GENESIS
        last = json.loads(lines[-1])["date"] if lines else None
        if row["prev_hash"] != prev or (last is not None and not d > last):
            raise Incident(f"{d} 暂存主行的 prev_hash/日期与当前链尾不符")
        append_line(paths.main, rl)
    # 2. 盐
    repair_tail(paths.salts, [sl])
    sls, _ = read_complete_lines(paths.salts)
    hs = {json.loads(l)["date"]: l for l in sls}
    if d in hs:
        if hs[d] != sl:
            raise Incident(f"{d} 盐文件已有不同的记录")
    else:
        append_line(paths.salts, sl)
    # 3. 摘要（首次写出后不改）
    got = read_summary(paths, d)
    if got is not None and got[1] != sb:
        why = _summary_repair_blocker(paths, d, got[1], sb)
        if why:
            raise Incident(f"{d} 已有不同的存证摘要（{why}）")
        atomic_write(paths.summary_file(d), sb, tmp=paths.summary_tmp(d), what=f"{d} 存证摘要")
        append_log(paths.repairs, dict(date=d, what="摘要残缺：由已核验暂存原子替换（从未公开）",
                                       partial_len=len(got[1]), partial_sha256=sha(got[1]),
                                       attest_hash=st["attest_hash"],
                                       at=dt.datetime.now(dt.timezone.utc).isoformat()))
    elif got is None:
        os.makedirs(paths.attest, exist_ok=True)
        atomic_write(paths.summary_file(d), sb, tmp=paths.summary_tmp(d), what=f"{d} 存证摘要")
    # 4. 回读核对
    if rows_by_date(paths).get(d) != rl or salts_by_date(paths).get(d) != sl or (read_summary(paths, d) or (0, b""))[1] != sb:
        raise Incident(f"{d} 提升后回读不一致")
    try:
        os.remove(paths.staging_file(d))
    except OSError:
        pass                                   # 删除失败不影响：下次核对一致即清理
    return st["attest_hash"]


# ---------------------------------------------------------------- 收据（只追加 CSV，固定列、无引号）
def receipt_header() -> bytes:
    return ",".join(K.RECEIPT_COLS).encode("ascii")


def receipt_line(r: dict) -> bytes:
    vals = [str(r[c]) for c in K.RECEIPT_COLS]
    for v in vals:
        if any(ch in v for ch in ",\"\r\n"):
            raise ValueError("收据字段含分隔符")
    return ",".join(vals).encode("utf-8")


def load_receipts(paths: Paths) -> list[dict]:
    lines, tail = read_complete_lines(paths.receipts)
    if tail:
        raise Incident("收据末行不完整：须由已核验令牌修复")
    if not lines:
        return []
    if lines[0] != receipt_header():
        raise Incident("收据列名行不符")
    return [dict(zip(K.RECEIPT_COLS, l.decode("utf-8").split(","))) for l in lines[1:]]


def append_receipt(paths: Paths, r: dict) -> bool:
    """同一 (date, attest_hash, tsr_sha256) 只记一次（幂等）。返回是否新写。"""
    rows = load_receipts(paths)
    if any((x["date"], x["attest_hash"], x["tsr_sha256"]) == (r["date"], r["attest_hash"], r["tsr_sha256"]) for x in rows):
        return False
    if not os.path.exists(paths.receipts) or os.path.getsize(paths.receipts) == 0:
        append_line(paths.receipts, receipt_header())
    append_line(paths.receipts, receipt_line(r))
    return True


# ---------------------------------------------------------------- 日志型只追加档（诊断、初判、事故、上线日志）
def append_log(path: str, rec: dict):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _, tail = read_complete_lines(path)
    with open(path, "ab") as f:
        if tail:
            f.write(b"\n")                    # 日志档容忍残尾：另起一行，不改已写字节
        f.write(canon.line_bytes(rec) + b"\n")
        f.flush(); os.fsync(f.fileno())


def incident(paths: Paths, date: str | None, what: str, now: dt.datetime | None = None):
    append_log(paths.incidents, dict(date=date, what=what,
                                     at=(now or dt.datetime.now(dt.timezone.utc)).isoformat()))
