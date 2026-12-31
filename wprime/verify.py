"""`python -m wprime verify`：本地完整性核对（链、盐与承诺、摘要、收据、暂存残留、上线文件）与按源载荷重算核对。
只读，不写任何文件。"""
from __future__ import annotations
import json, os
from . import constants as K, records as R, publish as PB
from .chain import read_complete_lines, verify_chain


def launch_problems(paths: R.Paths) -> list[str]:
    """上线文件核对（R1 B03）：已有 launch.json，或上线日志记载已写出（应已上线）时，核对 launch.json、warmup.json 与
    证据 bundle 的绑定；都没有（尚未上线，或 dryrun 产物）→ 无问题。"""
    from .launch import check_launch, _launch_log_events
    if not os.path.exists(paths.launch) and not _launch_log_events(paths, "launch_written"):
        return []
    return check_launch(paths)


def integrity(paths: R.Paths) -> dict:
    out = dict(problems=[], rows=0)
    lines, tail = read_complete_lines(paths.main)
    if tail:
        out["problems"].append("主记录末行不完整")
    chk = verify_chain(lines)
    out["rows"] = len(lines)
    if chk["first_break"] is not None:
        out["problems"].append(f"主记录链第 {chk['first_break'] + 1} 行起不可信：{chk['reason']}")
    sl, stail = read_complete_lines(paths.salts)
    if stail:
        out["problems"].append("盐文件末行不完整")
    salts = {}
    for l in sl:
        o = json.loads(l)
        if o["date"] in salts:
            out["problems"].append(f"{o['date']} 盐记录重复")
        salts[o["date"]] = o
    for row in chk["rows"]:
        d = row["date"]
        s = salts.get(d)
        got = R.read_summary(paths, d)
        if s is None or got is None:
            out["problems"].append(f"{d} 缺盐或缺摘要"); continue
        summ = json.loads(got[1])
        c = R.commit_of(bytes.fromhex(s["salt_hex"]), row["row_hash"])
        if s["row_hash"] != row["row_hash"] or summ.get("commit") != c:
            out["problems"].append(f"{d} 承诺不能由盐复算")
        if sorted(summ) != sorted(K.SUMMARY_KEYS) or summ.get("source_payload_hash") != row.get("source_payload_hash"):
            out["problems"].append(f"{d} 摘要字段或源载荷哈希不符")
    try:
        R.load_receipts(paths)
    except Exception as e:
        out["problems"].append(f"收据：{e}")
    st = R.staged_dates(paths)
    if st:
        out["problems"].append(f"存在未完成的暂存：{st}")
    probs = PB.scan(PB.manifest(paths), paths)
    out["problems"] += [f"公开清单：{p}" for p in probs]
    out["problems"] += [f"上线文件：{p}" for p in launch_problems(paths)]
    return out


def recompute(paths: R.Paths, ctx, fwd_data_dir: str) -> list[str]:
    """computed / selfcheck_fail 行：按绑定的源载荷重算，逐字段核对。"""
    from . import source as SRC
    from .calc import compute_from_payload
    pays = SRC.load_payloads(fwd_data_dir)
    probs = []
    for l in R.main_lines(paths):
        row = json.loads(l)
        if row["status"] == "sealed_missing":
            continue
        src = pays.get(row["date"])
        if src is None or src["hash"] != row["source_payload_hash"]:
            probs.append(f"{row['date']} 源载荷缺失或哈希不符"); continue
        c = compute_from_payload(ctx, src["payload"])
        for k, v in c.items():
            if row.get(k) != v:
                probs.append(f"{row['date']} 字段 {k}：记录 {row.get(k)!r} ≠ 重算 {v!r}")
    return probs
