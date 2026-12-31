"""补充 B 测试用合成世界：在 W′ 合成世界上加真实快照索引、代码仓库（E／R 提交）与批准文件。不联网。"""
from __future__ import annotations
import datetime as dt, hashlib, json, os, shutil, subprocess

from fwd.store import SnapshotIndex, Store
from fwd.timeutil import at_et, iso

D_LAUNCH = "2026-11-12"
L2 = "2026-11-20"
DAYS = ["2026-11-09", "2026-11-10", "2026-11-11", "2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17",
        "2026-11-18", "2026-11-19", "2026-11-20"]
EXT_DAYS = ["2026-11-12", "2026-11-13", "2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"]
CSV_REL = "docs/前瞻记录修改登记.csv"
PREREG_REL = "docs/design/W换灯_G2替换L4_预登记_补充B.md"
REG_REL = "wprime/forward_start_registered.json"
APPROVED_REL = "wprime/display_rebase_approved.json"
CSV_HEAD = "修改日,修改内容,修改前已发布的预测条数\n"


def canon(o) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def sha(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def git(root, *a, check=True, **kw):
    return subprocess.run(["git", "-C", str(root), *a], capture_output=True, check=check, **kw)


def auth_line(seq=1, date=L2, tail="运行环境迁移", day="2026-11-19", n=104) -> str:
    return f"{day},【W′前瞻起点登记 seq={seq}】L″={date}；{tail},{n}"


def carrier(seq=1, date=L2, tail="发起人签字") -> str:
    """勘误 A 的唯一合法载体：整行登记。"""
    return f"【W′前瞻起点登记 seq={seq}】L″={date}；{tail}"


def prereg_text(date=L2, appended=(), seq=1) -> str:
    out = f"# W′ 预登记补充 B\n- 原 §3 前瞻起点改为服务器首个正式交易日（若顺延，追加一条登记行）。\n{carrier(seq, date)}\n"
    for i, d in enumerate(appended):
        out += carrier(seq + 1 + i, d) + "\n"
    return out


def write(root, rel, data):
    p = os.path.join(str(root), *rel.split("/"))
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "wb") as f:
        f.write(data if isinstance(data, bytes) else data.encode("utf-8"))


def commit(root, msg):
    git(root, "add", "-A")
    git(root, "-c", "user.name=t", "-c", "user.email=fixture", "commit", "-q", "--allow-empty", "-m", msg)
    return git(root, "rev-parse", "HEAD").stdout.decode().strip()


def registration(root, e: str, line: str, seq=1, date=L2) -> dict:
    blob = git(root, "rev-parse", f"{e}:{PREREG_REL}").stdout.decode().strip()
    return dict(seq=seq, forward_start=date, csv_row=line, csv_row_sha256=sha(line.encode("utf-8")),
                prereg_path=PREREG_REL, prereg_blob=blob, registered_commit=e)


def make_code_repo(root, seq=1, date=L2, autocrlf=None) -> dict:
    """E（CSV 授权行、预登记补充 B）→ R（机器登记）。返回 dict(root, e, r, line, reg)。"""
    os.makedirs(root, exist_ok=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True, capture_output=True)
    if autocrlf is not None:
        git(root, "config", "core.autocrlf", autocrlf)
    line = auth_line(seq, date)
    write(root, "README.md", "code\n")
    write(root, CSV_REL, CSV_HEAD + "2026-11-16,无关的旧登记,104\n" + line + "\n")
    write(root, PREREG_REL, prereg_text(date))
    e = commit(root, "E")
    reg = registration(root, e, line, seq, date)
    write(root, REG_REL, canon(reg) + b"\n")
    r = commit(root, "R")
    return dict(root=str(root), e=e, r=r, line=line, reg=reg)


def re_register(repo: dict, seq: int, date: str, appended=True) -> dict:
    """顺延：追加 CSV 授权行（已在 HEAD 中则不重复追加）与预登记追加行（新 E），再写机器登记（新 R）。"""
    root = repo["root"]
    old_csv = git(root, "show", f"HEAD:{CSV_REL}").stdout
    line = auth_line(seq, date)
    if line.encode("utf-8") not in old_csv:
        write(root, CSV_REL, old_csv + line.encode("utf-8") + b"\n")
    if appended:
        old = git(root, "show", f"HEAD:{PREREG_REL}").stdout.decode("utf-8")
        write(root, PREREG_REL, old + carrier(seq, date) + "\n")
    e = commit(root, "E2")
    reg = registration(root, e, line, seq, date)
    write(root, REG_REL, canon(reg) + b"\n")
    r = commit(root, "R2")
    return dict(repo, e=e, r=r, line=line, reg=reg)


RELEASE_REL = "wprime/display_rebase_release.json"
RELEASE_FILES = dict(rebase_sha256="wprime/rebase.py", verifier_sha256="tools/verify_display_rebase.py",
                     generator_sha256="web_build/build.py")
_REPO = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))


def norm_sha(b: bytes) -> str:
    return sha(b.replace(b"\r\n", b"\n"))


def write_release(root, **over) -> bytes:
    """M05：把实际代码放进合成代码仓库并写迁移发布清单（deploy_commit = 含这些代码的提交）。"""
    vals = {}
    for k, rel in RELEASE_FILES.items():
        with open(os.path.join(_REPO, *rel.split("/")), "rb") as f:
            b = f.read()
        write(root, rel, b)
        vals[k] = norm_sha(b)
    deploy = commit(root, "deploy")
    o = dict(schema="mw-wprime-display-rebase-release/1", deploy_commit=deploy, **vals)
    o.update(over)
    b = canon(o) + b"\n"
    write(root, RELEASE_REL, b)
    return b


def approve(repo: dict, rebase_sha: str, verify_sha: str = "a" * 64, **over) -> dict:
    root = repo["root"]
    reg_b = git(root, "show", f"HEAD:{REG_REL}").stdout
    o = dict(seq=repo["reg"]["seq"], forward_start=repo["reg"]["forward_start"], display_rebase_sha256=rebase_sha,
             registration_sha256=sha(reg_b), verify_output_sha256=verify_sha,
             release_manifest_sha256=sha(write_release(root)))
    o.update(over)
    write(root, APPROVED_REL, canon(o) + b"\n")
    commit(root, "approve")
    return o


def write_snapshots(w, upto_day: str = "2026-11-21", skip: dict | None = None):
    """把合成真值写成真实快照索引（每观测日一个已用快照；cboe_csv 格式三序列通用）。skip：{序列: {日期}}。"""
    import pandas as pd
    idx = SnapshotIndex(w.fwd_dir)
    os.makedirs(idx.dir, exist_ok=True)
    if os.path.exists(idx.path):
        return idx
    se = pd.Timestamp(w.P["seed_end"])
    for name in ("spx", "vix", "oas"):
        s = w.truth[name]
        for d, v in s[(s.index > se) & (s.index <= pd.Timestamp(upto_day))].items():
            ds = str(d.date())
            if skip and ds in (skip.get(name) or ()):
                continue
            body = f"DATE,CLOSE\n{d.strftime('%m/%d/%Y')},{float(v)!r}\n".encode()
            idx.save(ds, name, "cboe_csv", body, iso(w.store.avail[name][d]), None, True, tag=ds)
    return idx


def real_ctx(w, idx=None):
    from wprime.calc import Ctx
    idx = idx or SnapshotIndex(w.fwd_dir)
    return Ctx(P=w.P, engine=w.engine, RP=w.RP, store=Store(w.store.seed, idx, w.P["seed_end"]), cal=w.cal)


def copy_world(w, tmp):
    """复制数据目录，得到可独立改写的 W′ 世界（共享不可变的合成真值与引擎）。"""
    import copy
    dst = os.path.join(str(tmp), "forward")
    shutil.copytree(w.fwd_dir, dst)
    c = copy.copy(w)
    c.fwd_dir = dst
    c.wdir = os.path.join(dst, "wprime")
    from fwd.config import Env
    c.env = Env(params=w.P, data_dir=dst)
    return c


UPTO = at_et("2026-11-20", "23:30:00")
LATER = UPTO + dt.timedelta(days=1)
