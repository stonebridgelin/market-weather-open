"""命令行：
  python -m wprime daily      每日运行（晚间网站任务或截止前补跑）；先核验补充登记 A 令牌
  python -m wprime verify     本地完整性与重算核对（只读）
  python -m wprime enable-display
                              两级预警展示启用（展示设计 v9 §A.4）：核对前提 → 冻结 W′ 回测 → 写启用标志（标志不可改写）
  python -m wprime rebase-display --web-config <web_local.json> [--activate]
                              前瞻起点后移（展示设计 v9 补充 B）：持发布锁制备重设件；--activate 按批准文件提升
  python -m wprime dryrun --fwd-dir <data/forward 的只读副本> --out <临时目录> [--from 日期]
                              只读干跑：在副本上逐日计算（不申请 TSA、不发布、不写正式目录），只报告 L4 自检与 W′ 可否计算
"""
from __future__ import annotations
import argparse, json, os, sys


def _env(data_dir=None):
    from fwd.config import default_env
    env = default_env()
    if data_dir:
        env.data_dir = os.path.abspath(data_dir)
    return env


def cmd_daily(a):
    from .daily import run_daily
    from fwd.timeutil import Clock, ET
    try:
        env = _env()
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        r = dict(status="incident", date=str(Clock().now().astimezone(ET).date()),
                 incidents=["配置读取失败：" + type(exc).__name__])
    else:
        r = run_daily(env, site_dir=env.site_dir)
    public = {k: v for k, v in r.items() if k != "token"}
    print(json.dumps(public, ensure_ascii=False, allow_nan=False))
    return 0 if r["status"] == "ok" and not r["incidents"] else 1


def _ctx_with_cal(env):
    from fwd.daily import load_trust
    from fwd.evaluate import load_compromised
    from fwd import closures as CL
    from fwd.cal import Calendar
    from .daily import default_ctx
    roots, inter = load_trust(env)
    comp, _ = load_compromised(env.params)
    ctx = default_ctx(env)
    shut, _ = CL.local_valid(env.params, roots, inter, compromised=comp)
    ctx.cal = Calendar.load(shut=shut)
    return ctx


def cmd_verify(a):
    from . import records as R, verify as V, constants as K
    env = _env(a.fwd_dir)
    paths = R.Paths(a.wdir or os.path.join(env.data_dir, K.SUBDIR))
    out = V.integrity(paths)
    if a.recompute:
        out["recompute"] = V.recompute(paths, _ctx_with_cal(env), env.data_dir)
    print(json.dumps(out, ensure_ascii=False, indent=1))
    return 0 if not out["problems"] and not out.get("recompute") else 1


def cmd_dryrun(a):
    """只读干跑：fwd-dir 必须是副本（不得是正式 data/forward），输出只写 out。"""
    from fwd.config import ROOT
    from . import records as R, source as SRC, constants as K
    from .daily import computed_row, write_row, _chain_tail
    from fwd.timeutil import Clock
    fwd_dir = os.path.abspath(a.fwd_dir)
    if os.path.normcase(fwd_dir) == os.path.normcase(os.path.join(ROOT, "data", "forward")) \
            or os.path.isdir(os.path.join(fwd_dir, "..", "..", "fwd")):
        print("dryrun 只能在 data/forward 的副本上运行（不得指向仓库内的正式目录）"); return 2
    out = os.path.abspath(a.out)
    if os.path.normcase(out).startswith(os.path.normcase(os.path.join(ROOT, "data"))):
        print("dryrun 输出不得写入仓库 data/ 目录"); return 2
    env = _env(fwd_dir)
    ctx = _ctx_with_cal(env)
    paths = R.Paths(os.path.join(out, K.SUBDIR))
    pays = SRC.load_payloads(fwd_dir)
    rep = []
    for d in sorted(pays):
        if d < a.start:
            continue
        prev, _ = _chain_tail(paths)
        row = computed_row(ctx, pays[d], "prelaunch_backfill", prev, Clock().now())
        write_row(paths, row)
        rep.append(dict(date=d, status=row["status"], L4_selfcheck_equal=row["L4_payload"] == row["L4_recomputed"],
                        W_prime_computable=row["W_prime"] is not None, A_prime=row["A_prime"]))
    res = dict(fwd_dir=fwd_dir, out=out, start=a.start, days=rep,
               n_days=len(rep), all_selfcheck_equal=all(r["L4_selfcheck_equal"] for r in rep))
    with open(os.path.join(out, "dryrun_report.json"), "w", encoding="utf-8") as f:
        json.dump(res, f, ensure_ascii=False, indent=1)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    return 0


def cmd_enable_display(a):
    """两级预警展示启用（展示设计 v9 §A.4）：前提核对 → 冻结回测 → 写标志。由发起人在上线卡中运行。"""
    import datetime as dt
    from fwd.daily import load_trust
    from fwd.evaluate import load_compromised
    from . import records as R, constants as K, launch as LA, backtest as BT
    from .lock import LockBusy, WLock
    env = _env()
    paths = R.Paths(os.path.join(env.data_dir, K.SUBDIR))
    roots, inter = load_trust(env)
    comp, _ = load_compromised(env.params)
    now = dt.datetime.now(dt.timezone.utc)
    tok = LA.check_supplement_token(env.params, roots, inter, now, K.SUPPLEMENT_A_TOKEN_DIR, comp)
    try:
        lk = WLock(paths.lock)
        lk.__enter__()
    except LockBusy:
        print("另一运行持有锁（data/forward/wprime/.lock）：本次不做任何写入，退出。")
        return 1
    try:
        r = BT.enable_display(paths, _ctx_with_cal(env), env.data_dir, now, tok)
    finally:
        lk.__exit__()
    print(json.dumps(r, ensure_ascii=False, indent=1, default=str))
    return 0 if r["status"] in ("enabled", "noop") else 1


def cmd_rebase_display(a):
    """补充 B（合并版 §4.4、§4.5）：持网站发布所用的同一组锁，制备重设件；--activate 时按批准文件提升。"""
    import datetime as dt
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "web_build"))
    import build as B
    from . import records as R, constants as K, rebase as RB
    from .lock import LockBusy, WLock
    env = _env(a.fwd_dir)
    paths = R.Paths(os.path.join(env.data_dir, K.SUBDIR))
    serial = a.serial_lock if a.serial_lock is not None else ("/srv/lock/run.lock" if os.name != "nt" else "")
    cfg = B.load_cfg(a.web_config)
    real = lambda p: os.path.normcase(os.path.realpath(p))
    if real(env.data_dir) != real(cfg.data_dir):               # 审查 R1 M02：两份配置必须指向同一数据目录
        print("拒绝：记录器与生成器配置的数据目录不同，本次不做任何写入。")
        return 2
    git = RB.GitView(cfg.code_repo_dir)
    note = lambda m: print(m, file=sys.stderr)                 # 过程日志走 stderr，stdout 只有结果 JSON
    try:
        B.check_repo(cfg)
        with RB.SerialLock(serial or None), B.BuildLock(cfg), WLock(paths.lock):
            if a.activate:
                r = RB.activate(paths, _ctx_with_cal(env), git, log=note)   # 激活不需要对账，不写发布状态
            else:
                st0 = B.load_state(cfg)                    # PM 裁定（R2 须改 B03）：先只读判断，拒绝之前不做任何对账写入
                why = B.rebase_published_problem(cfg, st0)
                if why:
                    raise RB.RebaseRefused(f"已发布 /3 或无法排除，不得重新制备：{why}")
                st = B.reconcile(cfg, st0)
                ctx = _ctx_with_cal(env)
                r = RB.prepare(paths, ctx, git, env.data_dir, dt.datetime.now(dt.timezone.utc),
                               seal_gate=lambda: B.rebase_seal_problem(cfg, st),
                               published_gate=lambda: B.rebase_published_problem(cfg, st), log=note)
    except (LockBusy, B.Abandon) as e:
        print(f"未取得发布锁或放弃当次：{e}。本次不做任何写入。")
        return 1
    except (RB.RebaseRefused, B.Refuse) as e:
        print(f"拒绝：{e}")
        return 2
    except OSError as e:                                       # 审查 R2：文件系统错误按拒绝处理，不以未处理异常退出
        print(f"拒绝：文件系统错误（{type(e).__name__}: {e}）")
        return 2
    print(json.dumps(r, ensure_ascii=False, indent=1))
    return 0


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m wprime")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("daily")
    sp.add_parser("enable-display")
    rb = sp.add_parser("rebase-display")
    rb.add_argument("--web-config", required=True, help="网站生成器配置（web_local.json）")
    rb.add_argument("--serial-lock", help="服务器串行锁路径；Linux 缺省 /srv/lock/run.lock，电脑端缺省不加")
    rb.add_argument("--activate", action="store_true", help="按批准文件把 staging 提升为激活件")
    rb.add_argument("--fwd-dir", help="记录器数据目录；缺省取记录器配置，须与生成器配置的 data_dir 相同")
    v = sp.add_parser("verify")
    v.add_argument("--fwd-dir"); v.add_argument("--wdir"); v.add_argument("--recompute", action="store_true")
    d = sp.add_parser("dryrun")
    d.add_argument("--fwd-dir", required=True); d.add_argument("--out", required=True)
    d.add_argument("--from", dest="start", default="2026-11-12")
    a = ap.parse_args(argv)
    return {"daily": cmd_daily, "verify": cmd_verify, "dryrun": cmd_dryrun, "enable-display": cmd_enable_display,
            "rebase-display": cmd_rebase_display}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
