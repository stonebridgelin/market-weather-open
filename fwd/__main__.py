"""命令行：python -m fwd <命令>

  bootstrap   一次性：存档种子、首次取数（2026-09-26 起）、2026-09 衔接记录、覆盖率检查
  daily       每日记录（计划任务 ET 18:05）
  verify      本地完整性检查（链、摘要、收据）
  coverage    T0 前 252 日各输入覆盖率（验收 8）
  register    打印签发记录需要的哈希与版本
  ops-report  252 日运行报告（只报运行完整性）
  evaluate    到期评价（T_M 之后才允许）
  splice-vix  一次性：前瞻 VIX 由 CBOE 改为 Yahoo ^VIX 前的来源切换核对（设计补充 C3 第 3 节）
"""
from __future__ import annotations
import argparse, json, os, platform, sys
import pandas as pd
from . import canon, payload as PL
from .cal import Calendar, master_calendar
from .config import default_env, code_hashes, import_engine, sha256_file, PARAMS_FILE, HERE, ROOT
from .timeutil import Clock, ET, iso


def _dump(o):
    print(json.dumps(o, ensure_ascii=False, indent=1, default=str))


def cmd_bootstrap(env, a):
    from .store import check_local
    check_local(env, print)
    from .store import archive_seed, load_seed, SnapshotIndex, Store
    from .sources import urllib_get, parse_body, sanity, SourceError, EXT
    from .compute import compute_frame
    from .timeutil import http_date, check_skew
    P = env.params
    engine, run_mod = import_engine(P)
    man = archive_seed(run_mod, ROOT, env.data_dir)
    seed = load_seed(env.data_dir, P["seed_end"])
    idx = SnapshotIndex(env.data_dir)
    # 首次取数按来源逐个完成：已取得的来源不重复（首次取值不得改写），失败的来源下次运行再取（上线验收发现：
    # 原实现一个来源失败后整体被当作"已做过"）。HTTP Date 只记录偏差，不用于取舍（同 C2）。
    done = {r["source"] for r in idx.records() if r.get("run_date") == "bootstrap"}
    clock = Clock()
    failed = {}
    for n, s in P["sources"].items():
        if n in done:
            print(f"{n}：已做过首次取数，不重复"); continue
        # 首次快照文件已存在却没有索引记录：上次在写文件与追加索引之间中断。不自动续做、不覆盖旧字节，
        # 停下由人工留痕恢复（V8-I02）
        fp = os.path.join(idx.dir, "bootstrap", f"{n}_first.{EXT[s['kind']]}")
        if os.path.exists(fp):
            failed[n] = f"首次快照文件 {fp} 已存在但没有索引记录（上次中断）：须人工核对后恢复，不得删除后重取"
            print(f"{n}：{failed[n]}"); continue
        url = s["url"].replace("range=3mo", "range=1y")
        try:
            st, hd, body = urllib_get(url, 60)
            rt = clock.now()
            ser = parse_body(s["kind"], body, n); sanity(n, ser, since=env.params["seed_end"])
            if ser.empty:                                   # 空响应不算取得（V8-I01）
                raise SourceError("响应没有任何观测")
            last = ser.index.max().date()
        except Exception as e:
            failed[n] = f"{type(e).__name__}: {e}"; print(f"{n}：首次取数失败 {failed[n]}"); continue
        hdt = http_date(hd.get("date"))
        if hdt is not None:
            print(f"{n}：本机与 HTTP Date 相差 {(rt - hdt).total_seconds():+.0f} 秒（只记录）")
        idx.save("bootstrap", n, s["kind"], body, iso(rt), hd.get("date"), used=True, tag="first")
        print(f"{n}：首次取数完成，最新观测日 {last}")
    if failed:
        print("有来源首次取数失败，请稍后重新运行 bootstrap（已取得的来源不会重取）：", failed); sys.exit(2)
    store = Store(seed, idx, P["seed_end"])
    rep = splice_report(env, engine, run_mod.PARAMS, store, seed)
    with open(os.path.join(env.data_dir, "splice_2026-09.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1, default=str)
    _dump(dict(seed_manifest=man, splice=rep["summary"]))
    if rep["stop"]:
        print("衔接检查：停止 ——", rep["stop"]); sys.exit(2)


def splice_report(env, engine, RP, store, seed) -> dict:
    """2026-09 全部共同日：记录数值相对差与灯差（设计 4.4）。日期、单位或字段错误即停。"""
    from .compute import compute_frame
    P = env.params
    cal = Calendar.load()
    month = P["splice_month"]
    out = dict(rows={}, summary={}, stop=None)
    rec = [r for r in store.index.records() if r["run_date"] == "bootstrap"]
    for n in ("spx", "vix", "oas"):
        r = next((x for x in rec if x["source"] == n), None)
        if r is None:
            out["stop"] = f"{n} 没有首次取数"; return out
        fetched = store.index.parsed(r)
        s = seed[n]
        com = [d for d in s.index if str(d.date()).startswith(month) and d in fetched.index]
        if not com:
            out["stop"] = f"{n} 在 {month} 没有共同日（日期错误？）"; return out
        rel = [(fetched[d] - s[d]) / s[d] for d in com]
        out["rows"][n] = [dict(date=str(d.date()), seed=float(s[d]), fetched=float(fetched[d]), rel=float(x)) for d, x in zip(com, rel)]
        med = float(pd.Series(rel).abs().median())
        out["summary"][n] = dict(common_days=len(com), max_abs_rel=float(pd.Series(rel).abs().max()), median_abs_rel=med)
        if med > 0.01:
            out["stop"] = f"{n} 两源中位相对差 {med:.4f} > 1%（单位或字段错误？）"
    # 灯差：用首次取值替换该月种子值后，各灯在该月的差异
    end = max(pd.Timestamp(d) for d in [store.obs(n).index.max() for n in ("spx", "vix", "oas")])
    master = master_calendar(seed["spx"].index, cal, P["seed_end"], min(end, pd.Timestamp(P["seed_end"])))
    base = compute_frame(engine, RP, master, seed["spx"], seed["vix"], seed["oas"])
    alt_in = {}
    for n in ("spx", "vix", "oas"):
        s = seed[n].copy()
        f = store.index.parsed(next(x for x in rec if x["source"] == n))
        for d in s.index:
            if str(d.date()).startswith(month) and d in f.index:
                s[d] = f[d]
        alt_in[n] = s
    alt = compute_frame(engine, RP, master, alt_in["spx"], alt_in["vix"], alt_in["oas"])
    m = [d for d in master if str(d.date()).startswith(month)]
    diffs = {}
    for k in ("L1", "L2", "L3", "L4", "W", "W3"):
        a, b = base.loc[m, k], alt.loc[m, k]
        diffs[k] = [str(d.date()) for d in m if not ((pd.isna(a[d]) and pd.isna(b[d])) or a[d] == b[d])]
    out["summary"]["light_diff_days"] = {k: len(v) for k, v in diffs.items()}
    out["light_diffs"] = diffs
    return out


def coverage_report(env, T0, store=None, threshold=0.98) -> dict:
    """验收 8：T0 前 252 个交易日，各输入与各灯的非缺失比例（R-warn F1 的教训：发现被截断的输入）。"""
    from .store import load_seed, SnapshotIndex, Store
    from .daily import compute_day
    P = env.params
    engine, run_mod = import_engine(P)
    cal = Calendar.load()
    T0 = pd.Timestamp(T0)
    if store is None:
        store = Store(load_seed(env.data_dir, P["seed_end"]), SnapshotIndex(env.data_dir), P["seed_end"])
    df = compute_day(env, engine, run_mod.PARAMS, store, cal, str(cal.prev(T0).date()), None)
    win = df.index[df.index < T0][-252:]
    cov = {k: float(df.loc[win, k].notna().mean()) for k in ("C", "vix_avail", "oas_avail", "L1", "L2", "L3", "L4", "W")}
    bad = {k: v for k, v in cov.items() if v < threshold}
    return dict(window=[str(win[0].date()), str(win[-1].date())], coverage=cov, below_threshold=bad, ok=not bad)


def cmd_coverage(env, a):
    r = coverage_report(env, a.t0 or env.params["T0"])
    _dump(r)
    if not r["ok"]:
        sys.exit(2)


def cmd_daily(env, a):
    from .daily import run_daily
    from .config import load_registered
    result = run_daily(env, registered=load_registered(), push=not a.no_push)
    _dump(result)
    if result["status"] in ("commit_failed", "push_failed", "push_unconfirmed"):
        sys.exit(3)


def cmd_verify(env, a):
    from . import attest as AT, receipts as RC
    P = env.params
    lines = PL.read_lines(env.data_dir)
    chk = PL.verify(lines, P["chain_genesis"])
    rows = RC.load(env.data_dir)
    probs = []
    for i, l in enumerate(lines):
        d = json.loads(l)["date"]; ph = PL._h(l)
        got = AT.read(env.data_dir, d)
        if not got:
            probs.append(f"{d} 没有存证摘要"); continue
        if json.loads(got[1])["payload_hash"] != ph:
            probs.append(f"{d} 摘要中的 payload_hash 与载荷不符")
        if not any(r["date"] == d and r["attest_hash"] == got[0] for r in rows):
            probs.append(f"{d} 没有有效令牌收据")
    _dump(dict(lines=len(lines), first_break=chk["first_break"], reason=chk["reason"], problems=probs))


def cmd_register(env, a):
    from .config import runtime_versions, REGISTERED_FILE, DEPS
    P = env.params
    rv = runtime_versions()
    files = code_hashes()
    reg = dict(files=files, python=rv["python"], deps=rv["deps"])
    if a.write:
        if any(v is None for v in rv["deps"].values()):
            print("依赖不全，拒绝写入登记：", rv["deps"]); sys.exit(2)
        with open(REGISTERED_FILE, "w", encoding="utf-8") as f:
            json.dump(reg, f, ensure_ascii=False, indent=1, sort_keys=True)
    genesis_src = dict(schema="rfwd-genesis-1", design_sha256=P["design_sha256"], site_repo=P["site_repo"]["url"],
                       site_start_commit=P["site_repo"]["start_commit"], T0=P["T0"])
    trust = {}
    tdir = os.path.join(HERE, "trust")
    if os.path.isdir(tdir):
        for dp, _, fns in os.walk(tdir):
            for fn in sorted(fns):
                q = os.path.join(dp, fn)
                trust[os.path.relpath(q, HERE).replace(os.sep, "/")] = sha256_file(q)
    _dump(dict(genesis_suggested=canon.hash_obj(genesis_src), genesis_source=genesis_src,
               registered_hashes_file_sha256=sha256_file(REGISTERED_FILE) if os.path.exists(REGISTERED_FILE) else None,
               design_sha256=sha256_file(os.path.join(ROOT, P["design_file"])),
               engine_sha256=sha256_file(os.path.join(ROOT, P["engine_file"])),
               fwd_params_sha256=sha256_file(PARAMS_FILE), recorder_files=files, trust_files=trust,
               calendar=dict(file_sha256=sha256_file(os.path.join(HERE, "nyse_sessions.json")), source=Calendar.load().source),
               python=rv["python"], deps=rv["deps"], chain_genesis=P["chain_genesis"], T0=P["T0"]))


def cmd_splice_vix(env, a):
    """C3 第 3 节：用一份 Yahoo ^VIX 快照（--file 指定；不指定则取一次并存档）核对来源切换，
    结果写 data/forward/splice_vix_source.json。停止或核对未完成时以非零退出。"""
    from .store import load_seed, SnapshotIndex, Store
    from .splice import splice_vix_report
    from .sources import urllib_get
    P = env.params
    engine, run_mod = import_engine(P)
    seed = load_seed(env.data_dir, P["seed_end"])
    store = Store(seed, SnapshotIndex(env.data_dir), P["seed_end"])
    received = None
    if getattr(a, "file", None):
        with open(a.file, "rb") as f:
            body = f.read()
        fname = a.file
    else:                                            # 与 bootstrap 相同：取 range=1y，共同日更多
        url = P["sources"]["vix"]["url"].replace("range=3mo", "range=1y")
        st, hd, body = urllib_get(url, 60)
        rt = Clock().now(); received = iso(rt)
        d = os.path.join(env.data_dir, "splice_vix"); os.makedirs(d, exist_ok=True)
        fname = os.path.join(d, f"yahoo_VIX_{rt.astimezone(ET).strftime('%Y%m%dT%H%M%S')}.json")
        with open(fname, "xb") as f:                 # 原文存档，不覆盖
            f.write(body)
    rep = splice_vix_report(env, engine, run_mod.PARAMS, store, seed, Calendar.load(), body,
                            yahoo_file=fname, received_at=received)
    with open(os.path.join(env.data_dir, "splice_vix_source.json"), "w", encoding="utf-8") as f:
        json.dump(rep, f, ensure_ascii=False, indent=1, default=str)
    _dump({k: rep[k] for k in ("status", "reason", "n_common", "max_abs_diff", "max_rel_diff", "n_identical")} |
          dict(items={k: dict(comparable_days=v["comparable_days"], differ=v["differ"]) for k, v in rep["items"].items()},
               cboe_reference=rep["sources"]["cboe_reference"].get("status")))
    if rep["status"] != "通过":
        print(f"切换核对：{rep['status']} —— {rep['reason']}"); sys.exit(2)
    return rep


def cmd_ops(env, a):
    from .evaluate import ops_report, resolve_context
    from .config import check_frozen, load_registered
    check_frozen(env, load_registered(), require=True)
    if not env.site_dir:
        print("运行报告须读取公开仓库（site_dir 未配置）"); sys.exit(2)
    ctx = resolve_context(env, env.site_dir, "origin/main")     # 放行门槛与报告共用同一上下文（I3-I03、I4-B01）
    H = ctx["H"]
    if pd.Timestamp.now(tz=ET).normalize().tz_localize(None) <= H["T_ops"]:
        print(f"运行报告日为 {H['T_ops'].date()} 之后"); sys.exit(1)
    _dump(ops_report(env, env.site_dir, ctx=ctx))


def cmd_eval(env, a):
    """正式评价只一次（evaluation.json 只新建不覆盖）；--audit 另写审计文件；期限与价格版本见 evaluate.official_evaluate。
    外部补价文件须有列 date, close, received_at（带时区）, source。"""
    from .evaluate import official_evaluate
    from .config import load_registered
    from .timeutil import Clock
    fill = None
    if a.fill_prices:
        with open(a.fill_prices, "rb") as f:          # 只读一次：哈希与解析来自同一份字节
            fill = f.read()
    path = official_evaluate(env, Clock().now(), fill, after_deadline=a.after_deadline, audit=a.audit,
                             registered=load_registered())
    print("写入", path)


def cmd_register_closure(env, a):
    """设计补充 C1：登记 NYSE 正式公告的全天休市。先取得时间戳令牌（须早于该日 ET 18:05），成功才追加。"""
    from . import closures as CL
    from .daily import load_trust
    from .timeutil import Clock, iso
    clock = Clock()
    e = dict(date=a.date, announced_at=a.announced_at, source=a.source, registered_at=iso(clock.now()))
    from .evaluate import load_compromised
    comp, comp_sha = load_compromised(env.params)
    if comp:
        print(f"泄露登记（SHA-256 {comp_sha}）：{comp}；已泄露服务不请求")
    ok = CL.register(e, env.params, *load_trust(env), clock, compromised=comp)
    print("已登记" if ok else "未登记（没有取得合格时间戳）", e)
    print("请随下一次每日运行推送公开仓库，或手动提交 fwd/closures.json 与 fwd/closures_evidence/")
    if not ok:
        sys.exit(2)


def preflight(env, today=None) -> list[tuple[bool, str, str]]:
    """签发前自检：逐项返回 (通过, 项目, 说明)。只读、不联网；git 命令带 --no-optional-locks，不刷新索引缓存。"""
    import subprocess
    from .config import load_registered, check_frozen, sha256_file, PARAMS_FILE, CODE_FILES, runtime_versions, DEPS
    from .timeutil import Clock
    from .daily import load_trust
    from . import mr as MR, closures as CL
    P = env.params
    out = []
    add = lambda ok, k, msg="": out.append((bool(ok), k, msg))
    cal = Calendar.load()
    today = pd.Timestamp(today or pd.Timestamp.now(tz="America/New_York").date())
    T0 = P.get("T0")
    add(T0 is not None and cal.is_session(T0) and pd.Timestamp(T0) > today, "T0",
        f"T0 = {T0}（须为 NYSE 交易日且晚于今天）")
    gsrc = dict(schema="rfwd-genesis-1", design_sha256=P["design_sha256"], site_repo=P["site_repo"]["url"],
                site_start_commit=P["site_repo"]["start_commit"], T0=T0)
    add(P.get("chain_genesis") == canon.hash_obj(gsrc), "链起始值", "须等于 register 给出的建议值（含 T0）")
    reg = load_registered()
    try:
        check_frozen(env, reg, require=True); add(True, "签发登记与冻结文件", "registered_hashes.json 完整且与当前文件一致")
    except Exception as e:
        add(False, "签发登记与冻结文件", f"{type(e).__name__}: {e}")
    trust, comp = None, None                    # 信任根、补链与泄露登记只读一次，休市核验复用同一份（V8-B04）
    try:
        trust = load_trust(env)
        roots = trust[0]
        for svc in P["tsa"]:
            n = svc["name"]
            add(len(roots.get(n, [])) >= 1, f"信任根 {n}", f"已登记并找到 {len(roots.get(n, []))} 张根证书")
        from .evaluate import load_compromised
        comp, _ = load_compromised(P)
        add(True, "泄露登记", f"{comp or '无'}")
    except Exception as e:
        trust = None
        add(False, "信任材料", f"{type(e).__name__}: {e}")
    impl = Clock().monotonic_impl()
    add(impl in P.get("monotonic_allowed", []), "单调计时实现", impl)
    sd = env.site_dir
    if sd and os.path.isdir(os.path.join(sd, ".git")):
        # 普通检查须返回 0 且语义满足；配置查询返回 1 表示未设置、按该项规则处理，其他返回码一律不通过（V8-B02、V8R3-S01）
        def g(*a):
            r = subprocess.run(["git", "--no-optional-locks", "-C", sd, *a], capture_output=True, text=True,
                               env=dict(os.environ, GIT_NO_REPLACE_OBJECTS="1"))
            return r.returncode, r.stdout.strip(), r.stderr.strip()[:200]
        norm = lambda u: u.rstrip("/").removesuffix(".git")
        want = norm(P["site_repo"]["url"])
        # 核对 git 实际解析出的全部拉取地址与推送地址（含 pushurl、insteadOf / pushInsteadOf 改写）；
        # 发布用的是 `git push origin <分支>`，推送目标必须全部等于登记地址（V8-B01）
        for kind, args in (("拉取", ("remote", "get-url", "--all", "origin")),
                           ("推送", ("remote", "get-url", "--push", "--all", "origin"))):
            rc, so, se = g(*args)
            urls = [u for u in so.splitlines() if u.strip()]
            add(rc == 0 and urls and all(norm(u) == want for u in urls), f"公开仓库{kind}地址",
                f"{urls}" if rc == 0 else f"git 失败（{rc}）：{se}")
        # remote.origin.vcs 会强制使用 git-remote-<vcs> 辅助程序，可在地址相符时把推送送往别处（V8R2-B01）：
        # 登记的是普通 HTTPS 仓库，生效配置中（含全局、系统与 include）出现任何 vcs 值即不通过
        rc, so, se = g("config", "--get-all", "remote.origin.vcs")
        add(rc == 1, "公开仓库传输方式", "普通 Git 传输（未设置 remote.origin.vcs）" if rc == 1 else
            (f"设置了远端辅助程序 remote.origin.vcs = {so}，不允许" if rc == 0 else f"git 失败（{rc}）：{se}"))
        # HTTPS 身份验证环境（V8R3-B01）：关闭证书验证、自定义 CA 或代理都能让地址相符的推送落到别处。按登记地址取生效配置
        # （--get-urlmatch 覆盖 URL 特定项、include、GIT_CONFIG_* 覆盖）；返回 1 = 未设置。CA 文件只接受 Git 安装目录内自带的。
        # 只防误配置；替换 Git 程序或系统信任库不在预检范围，实际发布身份由签发当天在 GitHub 网页人工核对（见签发记录）。
        probs, notes = [], []
        def cfg(key, typ=None):
            rc, so, se = g("config", *(["--type=" + typ] if typ else []), "--get-urlmatch", key, P["site_repo"]["url"])
            if rc not in (0, 1):
                probs.append(f"读取 {key} 失败（{rc}）：{se}")
            return so if rc == 0 else None
        v = cfg("http.sslVerify", "bool")       # 由 Git 规范化为 true/false；非法写法返回非 0/1 → 读取失败（V8R4-S02）
        if v is not None and v != "true":
            probs.append(f"http.sslVerify = {v}（关闭了证书验证）")
        for k in ("http.proxy", "remote.origin.proxy"):
            v = cfg(k) if k.startswith("http.") else (lambda r: r[1] if r[0] == 0 else None)(g("config", "--get", k))
            if v:
                probs.append(f"{k} = {v}（未登记代理）")
        rc, so, se = g("--exec-path")              # 例：C:/…/Git/mingw64/libexec/git-core → 安装根 C:/…/Git；/usr/lib/git-core → /usr
        inst = None
        if rc == 0:
            q = os.path.dirname(os.path.dirname(os.path.abspath(so)))
            if os.path.basename(q).lower() in ("mingw64", "mingw32", "clangarm64"):
                q = os.path.dirname(q)
            q = os.path.normcase(q)
            inst = q if os.path.dirname(q) != q else None          # 不接受文件系统根
        for k in ("http.sslCAInfo", "http.sslCAPath"):
            v = cfg(k)
            if v:
                inside = False
                if os.path.isabs(v) and inst:                  # 相对路径一律不接受（V8R4-S01）
                    try:
                        inside = os.path.commonpath([os.path.normcase(os.path.abspath(v)), inst]) == inst
                    except ValueError:                         # 不同盘符：必在安装目录外
                        inside = False
                if inside:                                     # Git 安装目录自带的 CA 包
                    notes.append(f"{k} = {v}（Git 安装目录自带）")
                else:
                    probs.append(f"{k} = {v}（不在 Git 安装目录 {inst} 内的自定义 CA，或为相对路径）")
        for k in ("GIT_SSL_NO_VERIFY", "GIT_SSL_CAINFO", "GIT_SSL_CAPATH", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
            if os.environ.get(k):
                probs.append(f"环境变量 {k} 已设置")
        add(not probs, "公开仓库 HTTPS 身份验证",
            ("证书验证开启，无代理" + (f"；{'；'.join(notes)}" if notes else "")) if not probs else "；".join(probs))
        rc, so, se = g("merge-base", "--is-ancestor", P["site_repo"]["start_commit"], "HEAD")
        add(rc == 0, "公开仓库起始提交", "HEAD 包含登记的起始提交" if rc == 0 else f"不包含或 git 失败（{rc}）：{se}")
        rc, so, se = g("status", "--porcelain")
        add(rc == 0 and so == "", "公开仓库工作区", "干净" if rc == 0 and so == "" else
            (f"有未提交改动：{so[:200]}" if rc == 0 else f"git 失败（{rc}）：{se}"))
        rc, so, se = g("rev-parse", "--abbrev-ref", "HEAD")
        add(rc == 0 and so == P["site_repo"]["branch"], "公开仓库分支",
            so if rc == 0 else f"git 失败（{rc}）：{se}")
    else:
        add(False, "公开仓库", f"site_dir 未配置或不是 git 仓库：{sd}")
    req = P["mr"]["meta_required_sha256"]
    add(env.mr_file and os.path.exists(env.mr_file), "market-risk 前瞻文件", str(env.mr_file))
    if env.mr_file and os.path.exists(env.mr_file):
        ok, msg = MR.meta_check(env.mr_file, req); add(ok, "market-risk 说明文件", msg)
    ok, msg = MR.tool_check(env.mr_tool, req); add(ok and bool(env.mr_tool), "market-risk 工具哈希", msg or str(env.mr_tool))
    pf = (env.backup or {}).get("market_risk/prices_forward.csv")
    add(pf and os.path.exists(pf), "market-risk 价格日志", str(pf))
    from .store import SnapshotIndex
    boot = {r["source"] for r in SnapshotIndex(env.data_dir).records() if r.get("run_date") == "bootstrap"}
    add(boot >= set(P["sources"]), "首次取数", f"已取得：{sorted(boot)}")
    # 衔接：用当前存档的首次快照只读重算，不信任保存的报告；保存的报告须存在且摘要与重算一致（V8-B03）
    sp = os.path.join(env.data_dir, "splice_2026-09.json")
    try:
        from .store import load_seed, Store
        engine, run_mod = import_engine(P)
        seed = load_seed(env.data_dir, P["seed_end"])
        rep = splice_report(env, engine, run_mod.PARAMS, Store(seed, SnapshotIndex(env.data_dir), P["seed_end"]), seed)
        srcs = ("spx", "vix", "oas")
        complete = all(rep["summary"].get(n, {}).get("common_days", 0) > 0 for n in srcs) \
            and "light_diff_days" in rep["summary"]
        saved = None
        if os.path.exists(sp):
            with open(sp, encoding="utf-8") as f:
                saved = json.load(f)
        same = isinstance(saved, dict) and saved.get("stop") is None and \
            saved.get("summary") == json.loads(json.dumps(rep["summary"], default=str))
        ok = rep["stop"] is None and complete and same
        msg = ("通过（按当前存档重算，与保存的报告一致）：" + json.dumps(rep["summary"], ensure_ascii=False, default=str)
               if ok else f"重算 stop={rep['stop']}；完整={complete}；保存的报告"
               + ("不存在" if saved is None else ("与重算一致" if same else "与重算不一致或含 stop")))
        add(ok, "2026-09 衔接检查", msg)
    except Exception as e:
        add(False, "2026-09 衔接检查", f"{type(e).__name__}: {e}")
    if T0:
        try:
            r = coverage_report(env, T0); add(r["ok"], "T0 前 252 日覆盖率", json.dumps(r["coverage"]))
        except Exception as e:
            add(False, "T0 前 252 日覆盖率", f"{type(e).__name__}: {e}")
    else:
        add(False, "T0 前 252 日覆盖率", "未执行（T0 未填）")
    if trust is None:
        add(False, "非计划休市登记", "信任材料未能加载，不作判断")
    else:
        try:
            shut, probs = CL.local_valid(P, *trust, compromised=comp)       # 与每日运行同一调用（V8-B04）
            add(not probs, "非计划休市登记", f"有效 {sorted(shut)}；问题 {probs}")
        except Exception as e:
            add(False, "非计划休市登记", f"{type(e).__name__}: {e}")
    add(not os.path.exists(PL.path(env.data_dir)), "载荷文件", "签发前不应已有正式载荷")
    return out


def cmd_preflight(env, a):
    rows = preflight(env)
    for ok, k, msg in rows:
        print(f"{'✔' if ok else '✘'} {k}：{msg}")
    bad = [k for ok, k, _ in rows if not ok]
    print(f"\n{'全部通过' if not bad else '未通过：' + '、'.join(bad)}")
    if bad:
        sys.exit(2)


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m fwd")
    sp = ap.add_subparsers(dest="cmd", required=True)
    sp.add_parser("bootstrap")
    d = sp.add_parser("daily"); d.add_argument("--no-push", action="store_true")
    sp.add_parser("verify")
    c = sp.add_parser("coverage"); c.add_argument("--t0")
    g = sp.add_parser("register"); g.add_argument("--write", action="store_true", help="写 fwd/registered_hashes.json")
    sp.add_parser("ops-report")
    sp.add_parser("preflight", help="签发前自检（只读）")
    rc = sp.add_parser("register-closure", help="登记非计划全天休市（设计补充 C1）")
    rc.add_argument("--date", required=True); rc.add_argument("--announced-at", required=True, help="带时区的 ISO 时间")
    rc.add_argument("--source", required=True, help="NYSE 公告网址或编号")
    sv = sp.add_parser("splice-vix", help="VIX 来源切换核对（设计补充 C3 第 3 节）")
    sv.add_argument("--file", help="已保存的 Yahoo ^VIX 应答；不给则取一次并存档")
    e = sp.add_parser("evaluate"); e.add_argument("--fill-prices")
    e.add_argument("--audit", action="store_true", help="复核重算：写单独的审计文件，不改正式评价")
    e.add_argument("--after-deadline", action="store_true", help="已过 T_M+20 期限仍出具正式评价（结果标注超期）")
    a = ap.parse_args(argv)
    env = default_env()
    {"bootstrap": cmd_bootstrap, "daily": cmd_daily, "verify": cmd_verify, "coverage": cmd_coverage,
     "register": cmd_register, "ops-report": cmd_ops, "evaluate": cmd_eval,
     "register-closure": cmd_register_closure, "preflight": cmd_preflight, "splice-vix": cmd_splice_vix}[a.cmd](env, a)


if __name__ == "__main__":
    main()
