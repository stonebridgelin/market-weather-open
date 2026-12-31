"""命令：python -m ai prepare|analyze|translate --config <路径> [--trial] [--retry] [--date YYYY-MM-DD]。

退出码：0 完成或按规则跳过；1 放弃（原因见日志）；2 配置或密钥问题，未发请求。
"""
import argparse
import datetime as dt
import fcntl
import hashlib
import json
import os
import stat
import sys
import time
from pathlib import Path

from . import client, output, package, translate as translate_mod
from .common import (ET, ROOT, Calendar, Stop, atomic_write, dumps, load_config, log, now_et)

RETRY_DEADLINE = dt.time(9, 30)
AUTO_DEADLINE = dt.time(6, 0)


class Paths:
    def __init__(self, data_dir, trial):
        self.root = Path(data_dir) / "trial" if trial else Path(data_dir)

    def file(self, kind, date):
        return self.root / kind / f"{date}.json"


def within(target, cal, now, retry):
    """自动调用：目标日当天至次日 06:00 前；人工 --retry：至下一个交易日 09:30。"""
    if retry:
        day, limit = cal.shift(target, 1), RETRY_DEADLINE
    else:
        day, limit = str(dt.date.fromisoformat(target) + dt.timedelta(days=1)), AUTO_DEADLINE
    return now <= dt.datetime.combine(dt.date.fromisoformat(day), limit, ET)


def gate(paths, target, cal, now, trial, retry):
    """固定顺序：先看是否已有成功结果，再看时间。返回 False 表示本次不做。"""
    if target not in cal.set or target > now.date().isoformat():
        raise Stop(1, f"最新记录日 {target} 不是交易日或晚于今天")
    if paths.file("days", target).exists():
        log(f"{target} 已有成功结果，不调用")
        return False
    if not trial and not within(target, cal, now, retry):
        if retry:
            raise Stop(1, f"{target} 已超过人工重跑时限")
        log(f"{target} 已过自动调用时间，不补跑")
        return False
    return True


def prepare(cfg, args, now):
    cal = Calendar.load()
    paths = Paths(cfg["data_dir"], args.trial)
    target = package.target_date(cfg["source_dir"])
    if not gate(paths, target, cal, now, args.trial, args.retry):
        return
    out = paths.file("packages", target)
    if paths.file("attempts", target).exists() and out.exists():
        log(f"{target} 已有调用登记，沿用原资料包")
        return
    data = dumps(package.build(cfg, cal, paths.root, target))
    atomic_write(out, data)
    log(f"资料包 {target} 已生成，SHA-256 {hashlib.sha256(data).hexdigest()}")


def read_key(path):
    try:
        info = os.stat(path)
        if info.st_mode & (stat.S_IRWXG | stat.S_IRWXO):
            raise Stop(2, "密钥文件对其他用户可读，不发请求")
        key = Path(path).read_text(encoding="utf-8").rstrip("\r\n")
    except (OSError, UnicodeDecodeError) as e:
        raise Stop(2, f"密钥文件缺失或不可读（{type(e).__name__}），不发请求")
    if not key or not all("!" <= c <= "~" for c in key):
        raise Stop(2, "密钥文件为空或格式无效，不发请求")
    return key


def keep_old(paths, target):
    """人工重跑：旧登记和原始回答改名保留。"""
    n = 1
    while any((paths.root / kind / f"{target}.{n}.json").exists() for kind in ("attempts", "raw")):
        n += 1
    for kind in ("attempts", "raw"):
        old = paths.file(kind, target)
        if old.exists():
            old.rename(paths.root / kind / f"{target}.{n}.json")


def analyze(cfg, args, now, sleep=time.sleep):
    cal = Calendar.load()
    paths = Paths(cfg["data_dir"], args.trial)
    paths.root.mkdir(parents=True, exist_ok=True)
    with open(paths.root / ".ai.lock", "w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise Stop(1, "另一个 analyze 正在运行")
        packages = sorted((paths.root / "packages").glob("????-??-??.json"))
        if not packages:
            log("没有资料包，不调用")
            return
        target = packages[-1].stem
        if not gate(paths, target, cal, now, args.trial, args.retry):
            return
        attempt = paths.file("attempts", target)
        if attempt.exists() and not args.retry:
            raise Stop(1, f"{target} 已有调用登记且没有成功结果，不自动调用（人工核对后用 --retry）")
        key = read_key(cfg["key_file"])
        raw_bytes = packages[-1].read_bytes()
        pack = json.loads(raw_bytes)
        if pack["date"] != target:
            raise Stop(1, "资料包日期与文件名不一致")
        if "HY_OAS（百分数）" in pack["message"]:
            raise Stop(1, "旧资料包含信用利差，禁止发送")
        if key in pack["message"]:
            raise Stop(1, "资料包含实际密钥，不发请求")
        if not attempt.exists():
            try:
                updated = package.supplement(pack, cal, now)
                if updated is not None and key not in updated["message"]:
                    data = dumps(updated)
                    atomic_write(packages[-1], data)
                    pack, raw_bytes = updated, data
            except Exception as exc:
                log(f"快版行业数据不可用（{type(exc).__name__}），沿用原资料包")
        if attempt.exists():
            keep_old(paths, target)
        record = dict(date=target, package_sha256=hashlib.sha256(raw_bytes).hexdigest(), model=cfg["model"],
                      started_at=now_et().isoformat(timespec="seconds"), result="sending")
        atomic_write(attempt, dumps(record), exclusive=True)
        call(cfg, cal, paths, target, pack, record, key, sleep)


def call(cfg, cal, paths, target, pack, record, key, sleep):
    attempt = paths.file("attempts", target)
    started = time.monotonic()

    def finish(result, raw=()):
        record.update(result=result, finished_at=now_et().isoformat(timespec="seconds"))
        if raw:
            atomic_write(paths.file("raw", target), dumps(dict(responses=list(raw))))
        atomic_write(attempt, dumps(record))

    def report(result, responses=()):
        u = client.usage(responses)
        log(f"model={cfg['model']} input_tokens={u['input_tokens']} output_tokens={u['output_tokens']} "
            f"searches={u['web_search_requests']} seconds={time.monotonic() - started:.0f} result={result}")

    try:
        responses, raw = client.converse(cfg["model"], pack["message"], [client.SEARCH_TOOL, output.TOOL], key, sleep)
    except client.CallFailed as e:
        if e.billed is False:
            attempt.unlink()
            note = "；未计费，已删除登记"
        else:
            finish(e.reason, e.raw)
            note = "；保留登记"
        report(e.reason)
        raise Stop(1, e.reason + note)
    finish("received", raw)
    try:
        data = client.submitted(responses)
        if data is None:
            raise output.Invalid("没有调用 submit_analysis 或调用多次")
        body = output.validate(data, pack, client.search_urls(responses), cal)
        if key in json.dumps(body, ensure_ascii=False):
            raise output.Invalid("结果含实际密钥")
        day = dict(body, schema="mw-ai-day/1", date=target, model=cfg["model"],
                   generated_at=now_et().isoformat(timespec="seconds"),
                   prompt_sha256=pack["prompt_sha256"], package_sha256=record["package_sha256"],
                   system=pack["system"], prev_ai=pack["prev_ai"], lamps=pack["lamps"], spx_close=pack["spx_close"])
        atomic_write(paths.file("days", target), dumps(day), exclusive=True)
    except (output.Invalid, ValueError, KeyError, TypeError, AttributeError, RecursionError) as e:
        reason = f"结果校验不过：{e}" if isinstance(e, output.Invalid) else f"结果校验不过（{type(e).__name__}）"
        if key in reason:
            reason = "结果校验不过"
        finish(reason)
        report(reason, responses)
        raise Stop(1, reason + "；保留登记")
    finish("ok")
    report("ok", responses)


def translate(cfg, args, now=None, sleep=time.sleep, clock=time.monotonic):
    paths = Paths(cfg["data_dir"], args.trial)
    translate_mod.run(cfg, paths, read_key, date_arg=getattr(args, "date", None), sleep=sleep, clock=clock)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m ai")
    ap.add_argument("command", choices=["prepare", "analyze", "translate"])
    ap.add_argument("--config", default=str(ROOT / "ai_local.json"))
    ap.add_argument("--trial", action="store_true", help="本机试跑：不受时间限制，只在 <data_dir>/trial/ 读写")
    ap.add_argument("--retry", action="store_true", help="人工重跑（仅限没有成功结果时）")
    ap.add_argument("--date", default=None, help="translate 专用：指定要翻译的日期（YYYY-MM-DD）")
    args = ap.parse_args(argv)
    try:
        cfg = load_config(args.config)
        if args.command == "prepare":
            prepare(cfg, args, now_et())
        elif args.command == "analyze":
            analyze(cfg, args, now_et())
        else:
            translate(cfg, args, now_et())
        return 0
    except Stop as e:
        log(str(e))
        return e.code


if __name__ == "__main__":
    sys.exit(main())
