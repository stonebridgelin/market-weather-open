"""W′ 按时承诺（评价时由文件推导，设计 §5.2）与公开历史唯一性核对（§5.5）。

按时 = 全部满足：⓪ status = computed 且 phase = live；① 主行规范字节与 row_hash 一致且链从首行到该行连续可信；
② 摘要 commit 由归档的盐与 row_hash 复算一致；③ 摘要唯一且公开（公开历史首次出现的摘要 = 受控归档中的唯一摘要，
历史中无其他版本、无删改）；④ 存在绑定该 attest_hash 的合格令牌，genTime + accuracy ≤ C_d；⑤ 源资格 src_ontime（§4）。
失败传播：链断或主行与哈希不符 → 该日及其后全部不按时；单日无合格令牌 → 只该日。
评价时无法取得公开历史（history = None 或 Unavailable：浅克隆、部分克隆、git 失败、仓库身份不符）→ 不产出任何按时资格。
"""
from __future__ import annotations
import json, os, re, subprocess
from urllib.parse import urlsplit
from . import constants as K, records as R, source as SRC, attest as AT
from .chain import read_complete_lines, verify_chain, sha

SUMMARY_DIR = f"{K.PUBLIC_PREFIX}/attest/"


class Unavailable:
    """"历史不可得"哨兵（审查修复 R1 B01）：与空历史（无任何公开摘要）区分；evaluate 据此不产出任何按时资格。"""

    def __init__(self, reason: str):
        self.reason = reason

    def __bool__(self):
        return False

    def __repr__(self):
        return f"Unavailable({self.reason!r})"


def unavailable(history) -> str | None:
    """history 为 None 或 Unavailable → 返回原因；否则 None。"""
    if history is None:
        return "无法取得公开历史"
    if isinstance(history, Unavailable):
        return f"无法取得完整公开历史（{history.reason}）"
    return None


class _GitFail(RuntimeError):
    pass


def _git(site, *a):
    env = dict(os.environ, GIT_NO_REPLACE_OBJECTS="1")         # 不采信 replace 引用改写的历史
    return subprocess.run(["git", "-C", site, *a], capture_output=True, env=env)


def _git_ok(site, *a) -> bytes:
    r = _git(site, *a)
    if r.returncode != 0:
        raise _GitFail(f"git {a[0]} 失败（{r.returncode}）：{r.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return r.stdout


_SCP_RE = re.compile(r"^(?:[^@/:]+@)?(?P<host>[^@/:]+):(?!/)(?P<path>.+)$")


def repo_identity(u: str) -> tuple[str, str, str] | None:
    """把仓库地址解析为身份三元组（主机小写, owner, repo）；不认识的写法 → None（审查修复 R2 M04）。
    认可：https://host/owner/repo、scp 式 SSH user@host:owner/repo、ssh://user@host/owner/repo；
    均去末尾 `/` 与 `.git`，忽略用户名与端口。owner、repo 保持原大小写；路径必须恰好两段。"""
    u = u.strip()
    if "://" in u:
        sp = urlsplit(u)
        if sp.scheme.lower() not in ("https", "ssh") or not sp.hostname or sp.query or sp.fragment:
            return None
        host, path = sp.hostname, sp.path
    else:
        m = _SCP_RE.match(u)
        if not m or len(m["host"]) == 1:                    # 单字母"主机"是 Windows 盘符（本地路径）
            return None
        host, path = m["host"], m["path"]
    path = path.strip("/").removesuffix(".git")
    parts = path.split("/")
    if len(parts) != 2 or any(p in ("", ".", "..") or "\\" in p for p in parts):
        return None
    return host.lower(), parts[0], parts[1]


def check_identity(site_dir: str, expected_url: str) -> str | None:
    """克隆的 origin（取回地址，全部）解析出的仓库身份必须等于登记值的身份。
    不符、不认识的写法或取不到 → 返回原因；相符 → None。"""
    want = repo_identity(expected_url)
    if want is None:
        return f"登记的网站仓库地址无法解析：{expected_url!r}"
    r = _git(site_dir, "remote", "get-url", "--all", "origin")
    urls = [u for u in r.stdout.decode("utf-8", "replace").splitlines() if u.strip()]
    if r.returncode != 0 or not urls:
        return "克隆没有 origin 地址"
    if any(repo_identity(u) != want for u in urls):
        return f"克隆的 origin 地址与登记值不符：{urls}"
    return None


def public_history(site_dir: str, ref: str = "origin/main", prefix: str = SUMMARY_DIR,
                   expected_url: str = K.WEB_REPO_URL) -> dict | Unavailable:
    """遍历 ref 可达的完整提交图中 prefix 下全部摘要文件的所有版本。
    返回 dict(head, first={date: dict(attest_hash, commit)}, conflicts={date: [原因]}, n_commits)。
    取不到或不能确认是完整历史 → Unavailable（不是空集合）：目录不是克隆、origin 与登记值（网站仓库）不符、
    浅克隆、部分克隆、任一 git 子命令失败（审查修复 R1 B01）。"""
    if not site_dir or not os.path.isdir(site_dir):
        return Unavailable("公开仓库克隆不可用")
    why = check_identity(site_dir, expected_url)
    if why:
        return Unavailable(why)
    try:
        sh = _git_ok(site_dir, "rev-parse", "--is-shallow-repository").decode().strip()
        if sh != "false":
            return Unavailable("浅克隆：不是完整历史" if sh == "true" else f"无法确认是否浅克隆（{sh!r}）")
        pc = _git(site_dir, "config", "--get", "extensions.partialClone")
        if pc.returncode == 0 and pc.stdout.strip():
            return Unavailable("部分克隆：对象可能缺失")
        r = _git(site_dir, "rev-parse", "--verify", ref + "^{commit}")
        if r.returncode != 0:
            return Unavailable(f"无法解析 {ref}")
        head = r.stdout.decode().strip()
        revs = _git_ok(site_dir, "rev-list", "--reverse", "--topo-order", head).decode().split()
        parents = {}
        for line in _git_ok(site_dir, "rev-list", "--parents", head).decode().splitlines():
            p = line.split()
            parents[p[0]] = p[1:]
        if not revs or set(revs) != set(parents) or any(q not in parents for ps in parents.values() for q in ps):
            return Unavailable("提交图不完整")
        blobs, trees = {}, {}

        def tree(c):
            if c not in trees:
                out = _git_ok(site_dir, "ls-tree", "-r", c, "--", prefix).decode().splitlines()
                m = {}
                for ln in out:
                    meta, path = ln.split("\t", 1)
                    fn = path[len(prefix):]
                    if fn.endswith(".json") and "/" not in fn:
                        m[fn[:-5]] = meta.split()[2]
                trees[c] = m
            return trees[c]

        def content_hash(b):
            if b not in blobs:
                blobs[b] = sha(_git_ok(site_dir, "cat-file", "blob", b))
            return blobs[b]

        first, versions, conflicts = {}, {}, {}
        for c in revs:
            cur = tree(c)
            for p in parents.get(c, []):
                for d, b in tree(p).items():
                    if d not in cur:
                        conflicts.setdefault(d, []).append("已公开的摘要被删除")
                    elif cur[d] != b:
                        conflicts.setdefault(d, []).append("已公开的摘要被改写")
            for d, b in cur.items():
                h = content_hash(b)
                versions.setdefault(d, set()).add(h)
                if d not in first:
                    first[d] = dict(attest_hash=h, commit=c)
    except _GitFail as e:
        return Unavailable(str(e))
    for d, vs in versions.items():
        if len(vs) > 1:
            conflicts.setdefault(d, []).append("公开历史中出现多个不同摘要")
    return dict(head=head, first=first, conflicts={d: sorted(set(v)) for d, v in conflicts.items()},
                n_commits=len(revs))


def evaluate(paths: R.Paths, cal, P: dict, roots: dict, inter: dict, history: dict | Unavailable | None,
             rfwd_results: list[dict] | None, compromised: dict | None = None) -> list[dict]:
    from .daily import cutoff
    lines, tail = read_complete_lines(paths.main)
    chk = verify_chain(lines)
    fb = chk["first_break"]
    salts_lines, _ = read_complete_lines(paths.salts)
    salts = {}
    for l in salts_lines:
        try:
            o = json.loads(l); salts.setdefault(o["date"], []).append(o)
        except Exception:
            pass
    try:
        rec_rows = R.load_receipts(paths)
    except Exception:
        rec_rows = []
    out = []
    for i, l in enumerate(lines):
        why = []
        try:
            row = json.loads(l)
        except Exception:
            out.append(dict(date=None, on_time=False, reasons=["主行无法解析"])); continue
        d = row.get("date")
        if row.get("status") != "computed" or row.get("phase") != "live":
            why.append(f"不适用存证（status={row.get('status')}, phase={row.get('phase')}）")
        if fb is not None and i >= fb:
            why.append(f"W′ 链不可信（第 {fb + 1} 行起：{chk['reason']}）")
        ss = salts.get(d, [])
        got = R.read_summary(paths, d)
        ah = got[0] if got else None
        if got is None:
            why.append("没有存证摘要")
        else:
            summ = json.loads(got[1])
            if len(ss) != 1:
                why.append("盐记录缺失或不唯一")
            else:
                try:
                    c = R.commit_of(bytes.fromhex(ss[0]["salt_hex"]), row["row_hash"])
                except Exception:
                    c = None
                if ss[0].get("row_hash") != row.get("row_hash") or summ.get("commit") != c:
                    why.append("摘要承诺不能由盐与 row_hash 复算")
            if summ.get("source_payload_hash") != row.get("source_payload_hash"):
                why.append("摘要的源载荷哈希与主行不符")
        # ③ 唯一且公开
        hu = unavailable(history)
        if hu:
            why.append(f"{hu}：不产出按时资格")
        else:
            f = history["first"].get(d)
            if f is None:
                why.append("未公开")
            elif ah is not None and f["attest_hash"] != ah:
                why.append("冲突：公开首次摘要与受控归档摘要不同")
            if d in history["conflicts"]:
                why.append("冲突：" + "、".join(history["conflicts"][d]))
        if ah is not None:
            others = {x["attest_hash"] for x in rec_rows if x["date"] == d and x["attest_hash"] != ah}
            if others:
                why.append("冲突：收据中出现该日的其他摘要")
        # ④ 令牌
        if ah is not None:
            C = cutoff(cal, d)
            cands = AT.saved_candidates(paths, d, ah, C, P, roots, inter, compromised)
            if not any(c.get("ok") for c in cands):
                mine = [c for c in cands if not c.get("other_digest")]
                done = [c for c in mine if not c.get("incomplete")]
                why.append("没有合格令牌" if not any(c.get("valid") for c in done) else "令牌证据不足或晚于 C_d")
                if any(c.get("valid") and c.get("incomplete") for c in mine):
                    why.append("有效令牌未越过完成边界（核验记录缺失或不完整），不计入合格")
            if any(c.get("other_digest") and c.get("valid") for c in cands):
                why.append("冲突：为该日其他摘要取得了有效令牌")
        # ⑤ 源资格
        el = SRC.classify(rfwd_results, d, row.get("source_payload_hash"))
        if el["eligibility"] != SRC.SRC_ONTIME:
            why.append(f"源资格 {el['eligibility']}（{el['group']}）：" + "；".join(el["reasons"]))
        out.append(dict(date=d, on_time=not why, reasons=why, attest_hash=ah,
                        source_eligibility=el["eligibility"], source_group=el["group"]))
    if tail:
        out.append(dict(date=None, on_time=False, reasons=["主记录末行不完整"]))
    return out
