"""非计划休市登记（设计补充 C1 第 2 版）。

登记项 {date, announced_at, source, registered_at}；身份 = 日期；内容 = 规范 JSON 字节。
时间证据：每个登记项在追加前取得 RFC 3161 时间戳（摘要 = 登记项规范字节的 SHA-256），保守时间
genTime + accuracy 必须早于该日记录器启动时刻（ET 18:05）。Git 提交顺序不作为时间证据。
有效条件（本地与公开同一套）：
  1. 字段齐全、时间带时区、announced_at ≤ registered_at；
  2. 有合格时间戳令牌（绑定该登记项字节，保守时间 < 该日 18:05，按登记的根核验）；
  3. （仅公开评价基准）在可达的完整提交历史中，同一日期的登记项从首次出现起从未被修改或删除。
有效项从冻结日历中剔除。评价用"评价基准提交中的完整 closures.json + 有效性检查"构造唯一日历，
期限、评价、状态机与运行报告共用这一份。
"""
from __future__ import annotations
import hashlib, json, os
from . import canon, tsa as TS
from .timeutil import parse_iso, at_et

HERE = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(HERE, "closures.json")
EVID = os.path.join(HERE, "closures_evidence")
FIELDS = ("date", "announced_at", "source", "registered_at")


def entry_digest(e: dict) -> bytes:
    return hashlib.sha256(canon.line_bytes({k: e.get(k) for k in FIELDS})).digest()


def fields_ok(e: dict) -> str | None:
    try:
        if set(e) != set(FIELDS):
            return f"字段应恰为 {FIELDS}"
        a, r = parse_iso(e["announced_at"]), parse_iso(e["registered_at"])
        if not e["source"]:
            return "缺少公告来源"
        if a > r:
            return "公告时刻晚于登记时刻"
    except Exception as ex:
        return f"字段不全或时间无时区（{type(ex).__name__}）"
    return None


def token_ok(e: dict, files: dict[str, bytes], P: dict, roots_by: dict, inter_by: dict,
             compromised: dict | None = None) -> tuple[bool, str]:
    """与每日存证到期复核同一条路径（tsa.evaluate_saved，含已保存 CRL 与密钥泄露，I3-B02）：
    须至少一张合格令牌——请求摘要 = 登记项摘要，有效、证据充足、保守时间严格早于该日 18:05，且不早于 registered_at。"""
    dig = entry_digest(e).hex()
    cands = TS.evaluate_saved(files, dig, at_et(e["date"], P["start_time"]), P, roots_by, inter_by, compromised,
                              strict=True)
    for c in cands:
        if c.get("ok") and parse_iso(e["registered_at"]) <= parse_iso(c["conservative_time"]):
            return True, "ok"
    errs = sorted({x for c in cands for x in (c.get("errors") or [])})
    return False, "没有合格的时间戳令牌" + (f"（{'；'.join(errs)}）" if errs else "")


def _local_files(date: str, evid_dir: str) -> dict:
    d = os.path.join(evid_dir, date)
    if not os.path.isdir(d):
        return {}
    out = {}
    for fn in os.listdir(d):
        if fn.startswith("."):
            continue
        with open(os.path.join(d, fn), "rb") as f:
            out[fn] = f.read()
    return out


def local_valid(P: dict, roots_by: dict, inter_by: dict, path: str | None = None, evid_dir: str | None = None,
                compromised: dict | None = None) -> tuple[set, list]:
    import sys as _s
    m = _s.modules[__name__]
    path = path or m.FILE; evid_dir = evid_dir or m.EVID
    if not os.path.exists(path):
        return set(), []
    with open(path, encoding="utf-8") as f:
        entries = json.load(f)
    ok, probs, seen, dup = set(), [], set(), set()
    for e in entries:
        d = e.get("date")
        if d in seen:
            dup.add(d); probs.append(f"{d} 重复登记：该日登记无效"); continue
        seen.add(d)
        why = fields_ok(e)
        if not why:
            ok_, msg = token_ok(e, _local_files(d, evid_dir), P, roots_by, inter_by, compromised)
            why = None if ok_ else msg
        if why:
            probs.append(f"{d}：{why}")
        else:
            ok.add(d)
    return ok - dup, probs


def public_valid(site_dir: str, sha: str, P: dict, roots_by: dict, inter_by: dict,
                 compromised: dict | None = None) -> tuple[set, dict]:
    """评价基准提交 sha 中的登记文件与证据；遍历可达完整提交图检查修改、删除与同版本重复。"""
    from .publish import git, git_bytes
    ad = P["site_repo"]["attest_dir"]
    rel = f"{ad}/calendar/closures.json"
    raw = git_bytes(site_dir, "show", f"{sha}:{rel}")      # 二进制读取 blob：文件字节哈希不受换行转换影响（I3-I02）
    if raw is None:
        return set(), dict(entries=[], problems=[], file_sha256=None)
    entries = json.loads(raw.decode("utf-8"))
    report = dict(entries=entries, problems=[], file_sha256=hashlib.sha256(raw).hexdigest())
    # 历史：每个提交与每个父提交比对
    revs = git(site_dir, "rev-list", "--topo-order", sha).stdout.split()
    parents = {l.split()[0]: l.split()[1:] for l in git(site_dir, "rev-list", "--parents", sha).stdout.splitlines()}

    def at(c):
        """该提交中的登记文件：返回 ({日期: 第一项}, 同一版本内重复的日期)。不先折叠再验证（I3-B03）。"""
        x = git_bytes(site_dir, "show", f"{c}:{rel}")
        if x is None:
            return {}, set()
        try:
            out, dup = {}, set()
            for e in json.loads(x.decode("utf-8")):
                d = e.get("date")
                if d in out:
                    dup.add(d)
                else:
                    out[d] = e
            return out, dup
        except Exception:
            return {}, set()
    cache = {c: at(c) for c in revs}
    tampered = set()
    for c in revs:
        cur, dup = cache[c]
        for d in dup:                       # 任何可达版本内同日两项：该日永久无效（恢复也不抵消）
            if d not in tampered:
                report["problems"].append(f"{d}：提交 {c[:8]} 中同一日期登记了不止一项")
            tampered.add(d)
        for p in parents.get(c, []):
            for d, e in cache.get(p, ({}, set()))[0].items():
                if d not in cur:
                    tampered.add(d); report["problems"].append(f"{d}：登记项在提交 {c[:8]} 中被删除")
                elif cur[d] != e:
                    tampered.add(d); report["problems"].append(f"{d}：登记项在提交 {c[:8]} 中被修改")
    ok, seen = set(), set()
    for e in entries:
        d = e.get("date")
        if d in seen:
            report["problems"].append(f"{d} 重复登记"); tampered.add(d); continue
        seen.add(d)
        if d in tampered:
            continue
        why = fields_ok(e)
        if not why:
            files = {}
            ls = git(site_dir, "ls-tree", "--name-only", f"{sha}:{ad}/calendar/evidence/{d}", check=False)
            for fn in ls.stdout.split():
                files[fn] = git_bytes(site_dir, "show", f"{sha}:{ad}/calendar/evidence/{d}/{fn}") or b""
            ok_, msg = token_ok(e, files, P, roots_by, inter_by, compromised)
            if not ok_:
                why = msg
        if why:
            report["problems"].append(f"{d}：{why}")
        else:
            ok.add(d)
    return ok, report


def register(entry: dict, P: dict, roots_by: dict, inter_by: dict, clock, post=TS.urllib_post,
             fetch=TS.urllib_get_bytes, path: str | None = None, evid_dir: str | None = None, log=print,
             compromised: dict | None = None) -> bool:
    """追加一个登记项：先取得合格时间戳令牌（期限 = 该日 18:05），成功才追加到文件；不合格则不登记。
    泄露登记与每日运行同一来源（Gemini-B3）：未传入时读取 fwd/trust/compromised.json；已泄露服务不请求，
    其令牌也不算合格。"""
    import sys as _s
    m = _s.modules[__name__]
    path = path or m.FILE; evid_dir = evid_dir or m.EVID
    why = fields_ok(entry)
    if why:
        raise ValueError(why)
    entries = []
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            entries = json.load(f)
    if any(e["date"] == entry["date"] for e in entries):
        raise ValueError(f"{entry['date']} 已有登记，不得修改或重复登记")
    if compromised is None:
        from .evaluate import load_compromised
        compromised = load_compromised(P)[0]
    outdir = os.path.join(evid_dir, entry["date"])
    TS.acquire(entry_digest(entry), P["tsa"], roots_by, inter_by, at_et(entry["date"], P["start_time"]), outdir, clock,
               post=post, fetch=fetch, timeout=P["tsa_timeout_seconds"], attempts=P["tsa_attempts"], log=log,
               compromised=compromised)
    if not token_ok(entry, _local_files(entry["date"], evid_dir), P, roots_by, inter_by, compromised)[0]:
        log("没有取得合格时间戳令牌：不登记（该日按冻结日历视为交易日）")
        return False
    entries.append({k: entry[k] for k in FIELDS})
    with open(path, "w", encoding="utf-8") as f:
        json.dump(entries, f, ensure_ascii=False, indent=1)
    return True
