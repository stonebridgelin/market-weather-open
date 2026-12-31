"""经 run_revise.sh 串行锁保护的单标的修订。批准和第二来源核对见部署手册。"""
import argparse
import csv
import datetime as dt
import io
import json
import math
import re
import secrets
import statistics
import sys
import tempfile
from pathlib import Path

import pandas as pd

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT)]
import stocks_job
import wx_job
from job_common import create_exclusive, sha256_bytes
from stocks import config as sc
from stocks.data import group_status
from wx import config as wc, source_yahoo as yahoo
from wx.fs_primitives import atomic_write_bytes, atomic_write_text, ensure_directory, fsync_parent

# 按落盘顺序，行情必须最后写。
KEYS = {"splits": "execution_date", "dividends": "ex_dividend_date", "aggs": "date"}
CORE = {"splits": ("split_from", "split_to"), "dividends": ("cash_amount",),
        "aggs": (*yahoo.PRICES, "volume")}


class Refusal(ValueError):
    """可向操作人展示的拒绝原因。"""


def encode(obj):
    return json.dumps(obj, ensure_ascii=False, allow_nan=False, indent=2).encode()


def save(path, data):
    ensure_directory(path.parent)
    create_exclusive(path, data)
    fsync_parent(path)
    if path.read_bytes() != data:
        raise Refusal("修订证据回读失败")


def hashes(files):
    return {kind: sha256_bytes(data) for kind, data in files.items()}


def paths(store, ticker):
    return {kind: store / kind / f"{ticker}.csv" for kind in KEYS}


def snapshot(targets):
    if any(p.is_symlink() or not p.is_file() for p in targets.values()):
        raise Refusal("三件组缺失或不是普通文件")
    return {kind: p.read_bytes() for kind, p in targets.items()}


def history(files, now):
    tables = {}
    for kind, key in KEYS.items():
        frame = yahoo._read_table(io.BytesIO(files[kind]), key, now.date())
        # 日期列已由 _read_table 校验。正式读取分红还需要类型列。
        if kind == "dividends" and "dividend_type" not in frame.columns:
            raise Refusal("分红缺少类型列")
        numbers = frame[list(CORE[kind])].astype(float)
        if kind == "aggs":
            if numbers.empty:
                raise Refusal("空行情")
            yahoo._check_bars(numbers)
        else:
            yahoo._check_values(numbers, CORE[kind])
        tables[kind] = frame.set_index(key).to_dict("index")
    return tables


def rewrite(data, key, patches):
    """按原始 CSV 记录切片，只替换指定字段，保留其余引号、精度、换行和元数据。"""
    lines = io.StringIO(data.decode(), newline="").readlines()
    reader = csv.reader(lines, strict=True)
    names = next(reader)
    names[0] = names[0].removeprefix("\ufeff")
    if len(set(names)) != len(names):
        raise Refusal("重复表头")
    out = lines[:reader.line_num]
    eol = "\r\n" if out[-1].endswith("\r\n") else "\n"
    pending = sorted(patches, reverse=True)
    pos = reader.line_num
    for row in reader:
        raw = "".join(lines[pos:reader.line_num])
        pos = reader.line_num
        if not row:
            out.append(raw)
            continue
        if len(row) != len(names):
            raise Refusal("数据列数与表头不符")
        day = row[names.index(key)]
        while pending and pending[-1] < day:
            new_day = pending.pop()
            values = {**patches[new_day], key: new_day}
            buf = io.StringIO(newline="")
            csv.writer(buf, lineterminator=eol).writerow(values.get(col, "") for col in names)
            out.append(buf.getvalue())
        if pending and pending[-1] == day:
            changes = patches[pending.pop()]
            body = raw.rstrip("\r\n")
            fields = re.findall(r'(?:^|,)((?:"(?:[^"]|"")*")|[^,]*)', body)
            if len(fields) != len(names) or ",".join(fields) != body:
                raise Refusal("无法保留原始字段")
            for i, col in enumerate(names):
                if col in changes:
                    fields[i] = str(changes[col])
            raw = ",".join(fields) + raw[len(body):]
        out.append(raw)
    if pending:
        raise Refusal("不允许追加日期")
    return "".join(out).encode()


def split_risk(old, new, unchanged, day, factor):
    ratios = []
    for date in unchanged:
        if date >= day:
            continue
        a, b = old[date], new[date]
        for col in ("open", "high", "low"):
            if abs(float(a[col]) - b[col]) > yahoo.close_tol(a[col]):
                return True
        if float(a["volume"]) > 0:
            ratios.append(b["volume"] / float(a["volume"]))
    if factor == 1:
        return False
    if not ratios:
        return True
    median = statistics.median(ratios)
    if median <= 0:
        return True
    # 拆股还原时量除以比例，同时检查原倍数与倒数在对数轴上的距离。
    observed = math.log(median)
    change = math.log(factor)
    return min(abs(observed - change), abs(observed + change)) < abs(observed)


def compare(old, restored, start, plan):
    diffs, reasons = plan["differences"], plan["reasons"]
    patches = {kind: {} for kind in KEYS}
    new = {k: restored[k].set_index(key).to_dict("index") for k, key in KEYS.items()}
    last = max(old["aggs"])
    dates = {d for d in old["aggs"] if d >= start}
    incoming = {d for d in new["aggs"] if d <= last}

    def record(kind, day, column, a, b, required):
        ratio = None if a in (None, 0) or b is None else b / a - 1
        diffs.append(dict(table=kind, date=day, column=column, old=a, new=b, ratio=ratio,
                          category="须修订" if required else "仅供参考"))

    if dates != incoming:
        reasons.append("比较区间有单边缺日")
        for day in sorted(dates ^ incoming):
            record("aggs", day, "date", day if day in dates else None, day if day in incoming else None, False)

    for day in sorted(dates & incoming):
        a, b = old["aggs"][day], new["aggs"][day]
        replace = abs(float(a["close"]) - b["close"]) > yahoo.close_tol(a["close"])
        if replace:
            patches["aggs"][day] = {col: b[col] for col in CORE["aggs"]}
        for col in CORE["aggs"]:
            value = float(a[col])
            if value != b[col]:
                record("aggs", day, col, value, b[col], replace)
    if len(patches["aggs"]) > 5:
        reasons.append("收盘价不一致超过 5 日")

    for kind in ("splits", "dividends"):
        end = min(last, max(old[kind], default=""))
        for day in sorted(old[kind].keys() | new[kind].keys()):
            if not start <= day <= end:
                continue
            a, b = old[kind].get(day), new[kind].get(day)
            changes = {}
            for col in CORE[kind]:
                prev = float(a[col]) if a else None
                value = b[col] if b else None
                if prev == value:
                    continue
                required = b is not None and (a is None or not math.isclose(prev, value, rel_tol=1e-6))
                record(kind, day, col, prev, value, required)
                if required:
                    changes[col] = value
            if not changes:
                continue
            patches[kind][day] = changes if a else b
            if kind == "splits":
                prior = float(a["split_to"]) / float(a["split_from"]) if a else 1
                factor = (b["split_to"] / b["split_from"]) / prior
                unchanged = (dates & incoming) - patches["aggs"].keys()
                if split_risk(old["aggs"], new["aggs"], unchanged, day, factor):
                    reasons.append(f"{day} 拆股前历史行情口径可能有误")
    if not any(patches.values()):
        reasons.append("没有须修订的差异")
    if any(start in patch for patch in patches.values()):
        reasons.append("比较区间最早一日不一致")
    return patches


def prepare(folder, plan, store, now):
    ticker = plan["ticker"]
    stocks = plan["store"] == "stocks"
    try:
        files = snapshot(paths(store, ticker))
        plan["before"] = hashes(files)
        if stocks and not group_status(store, ticker)[0]:
            raise Refusal("个股三件组无效")
        old = history(files, now)
    except (OSError, KeyError, ValueError, csv.Error, IndexError):
        plan["reasons"].append("STORE 三件组缺失或不合格")
        return
    dates = list(old["aggs"])
    start = plan["start"] = dates[max(0, len(dates) - 61)]
    symbol = sc.YAHOO_SYMBOL.get(ticker, ticker) if stocks else ticker
    tables = yahoo.fetch(symbol, start, now=now, drop_unclosed_today=False)
    saved = {}
    for kind, table in zip(("aggs", "splits", "dividends"), tables, strict=True):
        file = folder / "download" / f"{kind}.csv"
        data = table.to_csv(index=False).encode()
        save(file, data)
        plan["download"][kind] = sha256_bytes(data)
        # 用 Python 的 float 回读十进制文本，避免解析器舍入改变容差边界。
        saved[kind] = pd.read_csv(file, converters={
            col: float for col in (*CORE["aggs"], "ratio", "cash_amount") if col in table
        }) if len(table.columns) else table

    def replay(requested, since):
        if requested != symbol:
            raise Refusal("回放标的不符")
        return tuple(saved[k].loc[saved[k][KEYS[k]] >= str(since)].copy() if len(saved[k]) else saved[k]
                     for k in ("aggs", "splits", "dividends"))

    restored = yahoo._restored_download(replay, symbol, start, now)
    if restored is None:
        plan["reasons"].append("下载无可用行情")
        return
    patches = compare(old, restored, start, plan)
    try:
        after = {k: rewrite(files[k], key, patches[k]) for k, key in KEYS.items()}
    except (csv.Error, ValueError, IndexError):
        plan["reasons"].append("STORE 三件组不合格")
        return
    plan["after"] = hashes(after)
    for k in KEYS:
        save(folder / "candidate" / f"{k}.csv", after[k])
    with tempfile.TemporaryDirectory() as tmp:
        for k, path in paths(Path(tmp), ticker).items():
            atomic_write_bytes(path, after[k])
        log = {}
        options = dict(headers=sc.HEADERS, overlap_days=sc.OVERLAP_DAYS) if stocks else {}
        try:
            yahoo.update_group(Path(tmp), ticker, symbol, log, atomic_write_text,
                               download=replay, now=now, **options)
            plan["trial"] = log[ticker]
        except (ValueError, KeyError, OSError) as exc:
            plan["trial"] = type(exc).__name__
        if not plan["trial"].startswith("至 "):
            plan["reasons"].append("试跑未通过")


def summary(plan, digest):
    print(f"方案 {plan['id']}  {plan['store']} {plan['ticker']}  SHA-256 {digest}")
    for category in ("须修订", "仅供参考"):
        print(category, sum(d["category"] == category for d in plan["differences"]), "项")
    for row in plan["differences"]:
        if row["category"] == "须修订":
            old = "无" if row["old"] is None else row["old"]
            print(f"{row['table']} {row['date']} {row['column']} 旧值={old} 新值={row['new']}")
    print("试跑", plan["trial"])
    print("可应用" if plan["applicable"] else "不可应用：" + "；".join(plan["reasons"]))


def make_plan(base, args, now):
    if args.store == "stocks":
        rows = stocks_job.U.read_universe((ROOT / sc.UNIVERSE_REL).read_bytes())
        allowed = sc.BENCHMARKS + [r["ticker"] for r in rows]
        store = ROOT / sc.STORE_REL
    else:
        allowed, store = wc.UNITS, wc.STORE
    if args.ticker not in allowed:
        raise Refusal("标的不在受管清单内")
    ensure_directory(base)
    folder = base / secrets.token_hex(16)
    folder.mkdir()
    fsync_parent(folder)
    plan = dict(id=folder.name, store=args.store, ticker=args.ticker, at=now.isoformat(),
                before={}, after={}, download={}, differences=[], reasons=[], trial="未执行")
    prepare(folder, plan, store, now)
    plan["applicable"] = not plan["reasons"] and plan["trial"].startswith("至 ")
    data = encode(plan)
    save(folder / "plan.json", data)
    summary(plan, sha256_bytes(data))


def checked_files(folder, expected):
    files = snapshot({k: folder / f"{k}.csv" for k in KEYS})
    if hashes(files) != expected:
        raise Refusal("修订文件摘要不符")
    return files


def recorded(path):
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def approval_time(folder, digest):
    approval = json.loads((folder / "approval.json").read_text(encoding="utf-8"))
    at = dt.datetime.fromisoformat(approval["at"])
    run_id = approval.get("run_id")
    # strptime 允许不足六位的微秒，先限定包装器的固定宽度和 ASCII 数字。
    if not isinstance(run_id, str) or not re.fullmatch(r"[0-9]{8}T[0-9]{6}_[0-9]{6}", run_id):
        raise Refusal("批准记录无效")
    try:
        dt.datetime.strptime(run_id, "%Y%m%dT%H%M%S_%f")
    except ValueError as exc:
        raise Refusal("批准记录无效") from exc
    if at.tzinfo is None or approval["sha256"] != digest or not approval["approval"].strip():
        raise Refusal("批准记录无效或摘要不符")
    return at.astimezone(dt.timezone.utc)


def check_revert(folder, plan, digest):
    """持锁核对批准顺序。撤销生效后可能尚未来得及写入结果。"""
    if recorded(folder / "revert.json"):
        raise Refusal("方案已撤销")
    approved = approval_time(folder, digest)
    for other in folder.parent.iterdir():
        if other == folder:
            continue
        if other.is_symlink():
            raise Refusal("修订目录异常")
        if not other.is_dir():
            continue
        # apply 在开事务前先写批准记录，下载失败遗留的未批准目录可跳过。
        if not recorded(other / "approval.json"):
            continue
        data = (other / "plan.json").read_bytes()
        peer = json.loads(data.decode("utf-8"))
        if (peer["id"] != other.name or peer["store"] not in ("wx", "stocks")
                or not peer["ticker"].strip()):
            raise Refusal("修订方案记录无效")
        at = approval_time(other, sha256_bytes(data))
        if (peer["store"] == plan["store"] and peer["ticker"] == plan["ticker"]
                and at >= approved and not recorded(other / "revert.json")):
            raise Refusal("同库同标的另有同时或更晚批准的未撤销方案")


def transact(folder, plan, digest, args, job, ctx, now):
    if ctx.txn_path.is_symlink():
        raise Refusal("事务路径异常")
    try:
        txn = json.loads(ctx.txn_path.read_bytes().decode("utf-8"))
    except FileNotFoundError:
        pass
    else:
        if job._txn_structure_problem(txn) or txn["state"] != "closed":
            raise Refusal("事务损坏或未关闭，请交当晚任务或人工处理")
    applying = args.command == "apply"
    if plan["id"] != folder.name or not plan["applicable"] or (applying and digest != args.sha):
        raise Refusal("方案摘要不符或不可应用")
    if applying:
        if dt.datetime.fromisoformat(plan["at"]).astimezone(yahoo.ET).date() != now.date():
            raise Refusal("方案已跨美东日")
        if not args.approval.strip() or ctx.redact(args.approval) != args.approval:
            raise Refusal("批准记录缺失或含敏感信息")
        checked_files(folder / "download", plan["download"])
    else:
        check_revert(folder, plan, digest)
    ticker = plan["ticker"]
    if job is wx_job:
        manifest = job._resolve_paths(ctx)
        job._check_paths_free_of_secrets(ctx, manifest)
        store, allowed = manifest["store"], manifest["units"]
    else:
        job._check_paths_free_of_secrets(ctx)
        rows = job._check_universe(ctx)
        manifest = list(sc.BENCHMARKS) + [r["ticker"] for r in rows if r["ticker"] not in sc.BENCHMARKS]
        store, allowed = ctx.store, manifest
    if ticker not in allowed:
        raise Refusal("标的不在受管清单内")
    targets = paths(store, ticker)
    current = snapshot(targets)
    if hashes(current) != plan["before" if applying else "after"]:
        raise Refusal("STORE 已变化，停止写入")
    if applying:
        desired = checked_files(folder / "candidate", plan["after"])
        for name, files in (("before", current), ("after", desired)):
            for k, data in files.items():
                save(folder / name / f"{k}.csv", data)
        save(folder / "approval.json", encode(dict(sha256=digest, approval=args.approval,
                                                   run_id=ctx.run_id, at=now.isoformat())))
    else:
        checked_files(folder / "after", plan["after"])
        desired = checked_files(folder / "before", plan["before"])
    ctx.make_run_dir()
    backup = job._backup(ctx, manifest)
    # 包装器已经同步文件内容。开事务前再确保备份各级目录项持久化。
    for directory in backup["dir"].iterdir():
        if directory.is_dir():
            fsync_parent(directory / ".sync")
    for directory in (backup["dir"], ctx.run_dir, ctx.runs, ctx.jobdir):
        fsync_parent(directory / ".sync")
    if snapshot(targets) != current:
        raise Refusal("备份期间 STORE 已变化")
    if job is wx_job:
        job._txn_open(ctx, manifest, backup)
    else:
        job._txn_open(ctx, manifest, backup, "incremental", [])
    for k, path in targets.items():
        atomic_write_bytes(path, desired[k])
    if snapshot(targets) != desired:
        raise Refusal("STORE 回读核对失败")
    conclusion = {ticker: args.command}
    if job is wx_job:
        job._txn_close(ctx, conclusion, [])
    else:
        job._txn_close(ctx, conclusion, [ticker], [], [ticker])
    save(folder / f"{args.command}.json", encode(dict(result="成功", run_id=ctx.run_id,
                                                     completed=yahoo.et_now().isoformat())))
    print(f"{args.command} 成功，事务已关闭")


def execute(base, args):
    if not re.fullmatch("[0-9a-f]{32}", args.id):
        raise Refusal("方案编号无效")
    folder = base / args.id
    if folder.is_symlink():
        raise Refusal("方案路径异常")
    # 仅预读 STORE 类型用于选锁。持锁后重新读取并核对。
    path = folder / "plan.json"
    name = json.loads(path.read_bytes())["store"]
    job = {"wx": wx_job, "stocks": stocks_job}[name]
    ctx = job.Ctx(job.Options(ROOT))
    try:
        if not ctx.wrapper_lock.try_acquire() or not ctx.writer.try_acquire():
            raise Refusal("包装器锁或写入者锁被占用")
        data = path.read_bytes()
        plan = json.loads(data)
        if plan["store"] != name:
            raise Refusal("方案 STORE 变化")
        digest = sha256_bytes(data)
        summary(plan, digest)
        transact(folder, plan, digest, args, job, ctx, yahoo.et_now())
    finally:
        try:
            ctx.close()
        finally:
            ctx.wrapper_lock.release()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    plan = commands.add_parser("plan")
    plan.add_argument("--store", choices=["wx", "stocks"], required=True)
    plan.add_argument("--ticker", required=True)
    apply = commands.add_parser("apply")
    apply.add_argument("--plan", dest="id", required=True)
    apply.add_argument("--sha", required=True)
    apply.add_argument("--approval", required=True, help="发起人批准记录，须含 PM 第二来源核对依据")
    commands.add_parser("revert").add_argument("--id", required=True)
    args = parser.parse_args()
    base = ROOT / "data/store_revisions"
    try:
        if args.command == "plan":
            make_plan(base, args, yahoo.et_now())
        else:
            execute(base, args)
    except Exception as exc:
        # 不回显路径、下载异常正文或批准内容。
        message = str(exc) if isinstance(exc, Refusal) else ""
        print("未完成", type(exc).__name__, message, "请核对事务、STORE 和修订目录")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
