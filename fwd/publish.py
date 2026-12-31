"""公开仓库 market-weather-site（设计 4.3）：日清单 attest/day_list.csv 只追加，并推送载荷、收据、
存证摘要与令牌。GitHub 只承担"公开的日清单与备份"，不用作时间证明。

评价时读取完整提交历史：每个日期以首次出现的行为准；之后任何提交修改或删除已有行 → 冲突。
"""
from __future__ import annotations
import csv, datetime, hashlib, io, json, os, re, subprocess
from pathlib import Path
from . import fsio
from .fsio import LocalStoreError
from .sources import EXT

DAY_COLS = ["date", "attest_hash", "payload_hash", "chain_tail", "n_lines"]


def git(site_dir: str, *args, check=True) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", site_dir, *args], capture_output=True, text=True, check=check,
                          encoding="utf-8", env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1"))


def git_bytes(site_dir: str, *args) -> bytes | None:
    """以二进制读取 git 输出（blob 原字节，不做换行转换）；失败返回 None。"""
    r = subprocess.run(["git", "-C", site_dir, *args], capture_output=True, env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1"))
    return r.stdout if r.returncode == 0 else None


def day_list_path(site_dir: str, attest_dir: str = "attest") -> str:
    return os.path.join(site_dir, attest_dir, "day_list.csv")


def read_day_list_text(text: str) -> list[dict]:
    if not text.strip():
        return []
    return list(csv.DictReader(io.StringIO(text)))


def append_day(site_dir: str, row: dict, attest_dir: str = "attest") -> bool:
    """追加一行；该日期已存在且五列一致则返回 False，冲突时停止。不改写已有行。"""
    p = day_list_path(site_dir, attest_dir)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    rows = []
    if os.path.exists(p):
        with open(p, encoding="utf-8", newline="") as f:
            rows = read_day_list_text(f.read())
    from .fsio import LocalStoreError
    from .receipts import _writer
    same = [r for r in rows if r["date"] == row["date"]]
    if same:
        if any(r[k] != str(row[k]) for r in same for k in DAY_COLS):
            raise LocalStoreError(f"{p} {row['date']} 日清单冲突")
        return False
    _writer(p, DAY_COLS).writerow({k: row[k] for k in DAY_COLS})
    return True


APPEND_FILES = {
    "rwarn_forward_payloads.jsonl", "rwarn_forward_receipts.csv", "snapshots/index.jsonl",
    "market_risk/market_risk_v2_0_AB_forward.csv", "market_risk/prices_forward.csv",
}
STATIC_FILES = APPEND_FILES | {
    "day_list.csv", "calendar/closures.json", "market_risk/market_risk_v2_0_AB_forward.meta.json",
    "trust/globalsign/intermediates/GlobalSign_Offline_R45_Timestamping_CA_2025.pem",
    "trust/globalsign/intermediates/GlobalSign_Timestamping_Root_R45_cross_R6.pem",
    "trust/globalsign/roots/GlobalSign_Root_CA_R6.pem",
    "trust/sslcom/intermediates/SSLcom_Timestamping_Issuing_RSA_CA_R1.pem",
    "trust/sslcom/roots/SSLcom_Root_CA_RSA.pem",
}


def match_current(path, params):
    """与外层守卫独立的现行路径核对。历史文件只允许原样保留。"""
    if (any(not s or s.startswith(".") for s in path.split("/")) or "\\" in path
            or path.lower().endswith(("~", ".tmp", ".part", ".swp", ".lock", ".env", ".bak", ".orig", ".pyc"))):
        return False
    if path == "README.md":
        return True
    prefix = params["site_repo"]["attest_dir"].strip("/") + "/"
    if not path.startswith(prefix):
        return False
    rel = path[len(prefix):]
    if rel in STATIC_FILES:
        return True
    sources = {name: EXT[s["kind"]] for name, s in params["sources"].items()}
    if rel in {f"snapshots/bootstrap/{name}_first.{ext}" for name, ext in sources.items()}:
        return True
    services = "|".join(re.escape(s["name"]) for s in params["tsa"])
    tag = rf"(?:{services})_[1-9][0-9]*"
    snapshots = "|".join(rf"{re.escape(n)}_[0-9a-f]{{12}}\.{ext}" for n, ext in sources.items())
    day = r"([0-9]{4}-[0-9]{2}-[0-9]{2})"
    for pattern in (
        rf"attest/{day}\.attest\.json",
        rf"(?:tsa|calendar/evidence)/{day}/{tag}(?:\.tsq|\.tsr|_resp_certs\.pem|_chain_used\.pem|_crl(?:0|[1-9][0-9]*)\.crl|\.verify\.json)",
        rf"clock/{day}/(?:start|freeze)_{tag}\.ts[qr]",
        rf"snapshots/{day}/(?:{snapshots})",
    ):
        m = re.fullmatch(pattern, rel)
        if m:
            try:
                datetime.date.fromisoformat(m[1])
            except ValueError:
                return False
            return True
    return False


def _checked_old(site_dir, rel, parent, tracked):
    """路径缺失以固定提交的树为准，不能把读取对象失败当作新增。"""
    try:
        old = Path(site_dir, rel).read_bytes()
    except FileNotFoundError:
        old = None
    if rel in tracked:
        blob = git_bytes(site_dir, "cat-file", "blob", f"{parent}:{rel}")
        if blob is None or blob != old:
            raise LocalStoreError(f"原提交无法读取或与工作区不符 {rel}")
    elif old is not None:
        raise LocalStoreError(f"公开克隆存在未跟踪目标 {rel}")
    return old


def checked_files(site_dir, files, params, parent, day_rel=None):
    """保存核对时读到的原字节和待发布字节，所有路径通过后才能写入。"""
    paths = git_bytes(site_dir, "ls-tree", "-r", "-z", "--name-only", parent)
    if paths is None:
        raise LocalStoreError("无法读取原提交文件清单")
    tracked = set(os.fsdecode(paths).split("\0"))
    if day_rel:
        _checked_old(site_dir, day_rel, parent, tracked)
    changes = {}
    prefix = params["site_repo"]["attest_dir"] + "/"
    for rel, src in files.items():
        new = Path(src).read_bytes()
        old = _checked_old(site_dir, rel, parent, tracked)
        if old == new:
            continue
        if not match_current(rel, params):
            raise LocalStoreError(f"不允许发布路径 {rel}")
        if old is not None:
            name = rel.removeprefix(prefix)
            if name == "calendar/closures.json":
                try:
                    a, b = json.loads(old), json.loads(new)
                    # JSON 布尔与数字须区分，对象的键序不影响条目内容。
                    valid = (isinstance(a, list) and isinstance(b, list)
                             and json.dumps(a, sort_keys=True, allow_nan=False)
                             == json.dumps(b[:len(a)], sort_keys=True, allow_nan=False))
                except ValueError as exc:
                    raise LocalStoreError(f"休市登记解析失败 {rel}") from exc
            else:
                valid = name in APPEND_FILES and new.startswith(old)
            if not valid:
                raise LocalStoreError(f"公开历史冲突 {rel}")
        changes[rel] = old, new
    return changes


def copy_files(site_dir, changes):
    """只落位已核对的版本，返回写入路径及其预期哈希。"""
    written = {}
    for rel, (old, new) in changes.items():
        target = Path(site_dir, rel)
        target.parent.mkdir(parents=True, exist_ok=True)
        if old is None:
            fsio.write_new(target, new)
        else:
            fsio.replace_checked(target, old, new)
        written[rel] = hashlib.sha256(new).digest()
    return written


def _check_blobs(site, ref, written):
    for rel, expected in written.items():
        data = git_bytes(site, "show", f"{ref}:{rel}")
        if data is None or hashlib.sha256(data).digest() != expected:
            raise LocalStoreError(f"{ref or '暂存区'} 内容不符 {rel}")


def _paths(site, *args):
    raw = git_bytes(site, "diff", "--no-renames", "--name-only", "-z", *args)
    if raw is None:
        raise LocalStoreError("无法核对改动路径")
    return set(os.fsdecode(raw).split("\0")) - {""}


def commit_push(site_dir, message, branch, push, written, parent):
    """核对暂存区和提交对象，推送固定提交并向拉取端确认。"""
    out = dict(committed=False, pushed=False, error=None, head=None, state="local_only")
    if written:
        git(site_dir, "add", "--", *written)
        if _paths(site_dir, "--cached") != set(written):
            raise LocalStoreError("暂存路径不符")
        _check_blobs(site_dir, "", written)
        if git(site_dir, "rev-parse", "HEAD").stdout.strip() != parent:
            raise LocalStoreError("提交前 HEAD 已变化")
        result = git(site_dir, "-c", "core.hooksPath=/dev/null", "commit", "-m", message, check=False)
        if result.returncode:
            out.update(state="commit_failed", error="commit 失败")
            return out
        out["committed"] = True
    sha = git(site_dir, "rev-parse", "HEAD").stdout.strip()
    if not written and sha != parent:
        raise LocalStoreError("发布前 HEAD 已变化")
    out["head"] = sha
    if written:
        if git(site_dir, "rev-list", "-1", "--parents", sha).stdout.split() != [sha, parent]:
            raise LocalStoreError("提交父节点不符")
        if _paths(site_dir, parent, sha) != set(written):
            raise LocalStoreError("提交路径不符")
        _check_blobs(site_dir, sha, written)
    if push:
        ref = f"refs/heads/{branch}"
        result = git(site_dir, "push", "origin", f"{sha}:{ref}", check=False)
        if result.returncode:
            out.update(state="push_failed", error="push 失败")
            return out
        out["pushed"] = True
        remote = git(site_dir, "ls-remote", "origin", ref, check=False)
        if remote.returncode or remote.stdout.split() != [sha, ref]:
            out.update(state="push_unconfirmed", error="未确认远端提交")
        else:
            out["state"] = "confirmed"
    return out


def day_list_history(site_dir: str, ref: str = "origin/main", attest_dir: str = "attest") -> dict:
    """读取评价基准提交可达的**完整提交图**（不只第一父提交，I1-B02）。

    - 每个提交与它的**每个父提交**比对：已有的日期行被删除或修改 → 冲突（之后恢复原样也不抵消）；
    - 同一日期在整个可达历史中出现过不止一个不同的行版本 → 冲突（覆盖互无祖先关系的两条支线各自首次声明）；
    - 同一版本内同日两行不同 → 冲突；
    - 每个日期的"首次出现"按拓扑顺序（父先于子）取第一个含该日期的提交；有冲突的日期不按时，不依赖首次的取法。
    不使用提交时间。"""
    rel = f"{attest_dir}/day_list.csv"
    revs = git(site_dir, "rev-list", "--reverse", "--topo-order", ref).stdout.split()
    parents = {}
    for line in git(site_dir, "rev-list", "--parents", ref).stdout.splitlines():
        parts = line.split()
        parents[parts[0]] = parts[1:]
    versions_rows = {}
    conflicts = []

    def rows_of(c):
        if c in versions_rows:
            return versions_rows[c]
        r = git(site_dir, "show", f"{c}:{rel}", check=False)
        rows = read_day_list_text(r.stdout) if r.returncode == 0 else []
        cur = {}
        for row in rows:
            key = {k: row.get(k) for k in DAY_COLS}
            if row["date"] in cur and cur[row["date"]] != key:
                conflicts.append(dict(commit=c, date=row["date"], kind="同一版本内重复且不同"))
            cur.setdefault(row["date"], key)
        versions_rows[c] = cur
        return cur

    first, seen_versions = {}, {}
    for c in revs:
        cur = rows_of(c)
        for p in parents.get(c, []):
            prev = rows_of(p)
            for d, row in prev.items():
                if d not in cur:
                    conflicts.append(dict(commit=c, parent=p, date=d, kind="已公开的行被删除"))
                elif cur[d] != row:
                    kind = "同一日期出现不同的 attest_hash" if cur[d]["attest_hash"] != row["attest_hash"] else "已公开的行被修改"
                    conflicts.append(dict(commit=c, parent=p, date=d, kind=kind))
        for d, row in cur.items():
            seen_versions.setdefault(d, set()).add(tuple(row[k] for k in DAY_COLS))
            if d not in first:
                first[d] = (row, c)
    for d, vs in seen_versions.items():
        if len(vs) > 1:
            conflicts.append(dict(commit=None, date=d, kind="可达历史中出现多个不同版本"))
    seen, uniq = set(), []
    for x in conflicts:
        k = (x.get("commit"), x.get("parent"), x["date"], x["kind"])
        if k not in seen:
            seen.add(k); uniq.append(x)
    return dict(first={d: dict(row=r, commit=c) for d, (r, c) in first.items()}, conflicts=uniq,
                n_commits=len(revs))

