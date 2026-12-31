"""更新独立 STORE（设计 v1.4 第 3.1 节）。只由 tools/stocks_job_launch_update.py 在事务保护下调用：
    python -m stocks.update --plan <runs/<run_id>/plan.json>
计划文件由 stocks_job 写出，给出显式路径：mode（init / incremental）、store、universe、skip（初始化续做时
已完成、本轮跳过的组）、init_start（5 年起点）。本模块不读环境变量、不读 wx 的 STORE。

处理顺序（ChatGPT R2 I01、R3 I01）：
① 用更新前 STORE 中 SPY 组的最新日 D_ref_prev 生成更新列表；D_ref_prev 不存在时：
   - 初始化：先只下载 SPY；SPY 不成功 → 本轮停止（_stop = spy_unavailable），不下载其他代码；
     成功 → 以其最新日作为 D_ref_prev 继续；
   - 日常增量：停止（_stop = spy_unavailable），不得用系统日期代替。
② 逐个更新，单只校验失败记录并继续，写入故障交由包装器恢复。
日志 update_log.json：每个代码一条；只有以"至 "开头的条目是肯定成功（与 wx 同一正向判定格式）。
行情下载与拆股辅助函数只从 wx.source_yahoo 导入（fetch、unsplit、split_row、close_tol）。
"""
import argparse
import datetime as dt
import json
import sys
from pathlib import Path

from wx import source_yahoo as Y
from wx.source_yahoo import restore_dividend_units  # 兼容原有调用方
from wx.fs_primitives import atomic_write_text

from . import config as C
from . import data as D
from . import universe as U


def _atomic_write(path: Path, text: str):
    atomic_write_text(path, text)


def _sym(t: str) -> str:
    return C.YAHOO_SYMBOL.get(t, t)


def init_download(store: Path, t: str, start: str, fetch, log: dict, *, now=None):
    """空仓初始化不要求重叠。续做时保护已有历史。"""
    Y.update_group(store, t, _sym(t), log, _atomic_write, download=fetch, now=now,
                   init_start=start, headers=C.HEADERS)


def incremental_update(store: Path, t: str, fetch, log: dict, *, now=None):
    """仅对有效的既有三件组执行增量核对。"""
    if not D.group_status(store, t)[0]:
        log[t] = "失败：本地无有效历史（日常增量只追加，不建库）"
        return
    Y.update_group(store, t, _sym(t), log, _atomic_write, download=fetch, now=now,
                   overlap_days=C.OVERLAP_DAYS, headers=C.HEADERS)


def _one(store, t, mode, plan, fetch, log, now):
    try:
        if mode == "init":
            init_download(store, t, plan["init_start"], fetch, log, now=now)
        else:
            incremental_update(store, t, fetch, log, now=now)
    except Y.GroupWriteError:
        raise
    except Exception as ex:                              # 单个代码失败：记录并继续
        log[t] = f"失败：{type(ex).__name__} {str(ex)[:80]}"


def run(plan: dict, fetch=None, today=None, *, now=None) -> dict:
    now = Y.et_now(now)
    if fetch is None:
        fetch = Y.fetch
    store = Path(plan["store"])
    mode = plan["mode"]
    if mode not in ("init", "incremental"):
        raise ValueError(f"未知模式 {mode!r}")
    skip = set(plan.get("skip", []))
    rows = U.read_universe(Path(plan["universe"]).read_bytes())
    log = {"_mode": mode, "_price_source": "yahoo"}
    d_ref_prev = D.store_last_date(store, C.SPY)
    done = set()
    if d_ref_prev is None:
        if mode == "init" and C.SPY not in skip:
            _one(store, C.SPY, mode, plan, fetch, log, now)
            done.add(C.SPY)
            d_ref_prev = D.store_last_date(store, C.SPY) if str(log.get(C.SPY, "")).startswith("至 ") else None
        if d_ref_prev is None:
            log["_stop"] = "spy_unavailable"
    if d_ref_prev is not None:
        order = U.update_list(rows, d_ref_prev)
        log["_d_ref_prev"] = d_ref_prev
        log["_update_list"] = order
        for t in order:
            if t in done:
                continue
            if t in skip:
                log[t] = "跳过：已完成（初始化续做）"
                continue
            _one(store, t, mode, plan, fetch, log, now)
    log["_run_at"] = (today or dt.datetime.now()).isoformat(timespec="seconds") if not isinstance(today, str) else today
    _atomic_write(store / "update_log.json", json.dumps(log, ensure_ascii=False, indent=1))
    return log


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="T05 stocks 更新（只由 stocks_job 调用）")
    ap.add_argument("--plan", required=True)
    a = ap.parse_args(argv)
    plan = json.loads(Path(a.plan).read_text(encoding="utf-8"))
    log = run(plan)
    for k, v in log.items():
        print(f"{k}: {v}", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
