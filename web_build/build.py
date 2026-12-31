"""T03 最小网站的数据生成器（设计：docs/design/T03_最小网站_设计_v1.3.md，发起人 2026-10-27 签发）。
T04 行业现状面板（docs/design/T04_行业现状面板_设计_v1.6.md，发起人 2026-10-28 签发）：可选输入 wx 正式目录的
latest.json / latest.meta.json，独立快照后投影为 data/sectors.json；未配置 wx 时 T03 行为不变（第 5 节）。
T04 附注 D（docs/design/T04_附注D_13单元60日走势图_v3.md，发起人 2026-11-02 签发）：可选输入 wx 正式目录的
history60.json，独立快照后投影为 data/sectors_history.json（13 单元 60 日走势；摘要与 llms.txt 不加走势内容）。

只读记录器的载荷、台账、收据与参数文件，原样转述；不计算灯、W、PU、状态机、按时、交易日年龄或 T_R/T_M 日期。
只用 Python 标准库，不导入 fwd/，不使用记录器的 .venv。

用法：  python web_build/build.py [--config web_build/web_local.json] [--no-push]
退出码：0 = 远端已是最新；1 = 放弃当次（下次再试）；2 = 停止发布（需要人工核对）；3 = 本地已提交、尚未推送成功。
"""
from __future__ import annotations
import copy, errno, signal, stat
import argparse, csv, datetime as dt, decimal, hashlib, html, io, json, math, os, re, shutil, subprocess, sys, tempfile, time
from fractions import Fraction

CONTRACT_VERSION = "t03-contract-1"
HERE = os.path.dirname(os.path.abspath(__file__))

PAYLOAD_FILE = "rwarn_forward_payloads.jsonl"
LEDGER_FILE = "sm_forward.csv"
RECEIPTS_FILE = "rwarn_forward_receipts.csv"
RECORDER_BUSY = ".run.busy"         # 记录器运行期间持有的系统锁（T03 附注 B）；网站只做瞬时非阻塞探测
SM_NAMES = ["SM1", "SM2", "SM3", "SM4"]
ANGLES = ["A1", "A2", "A3", "A4", "A5"]
RECEIPT_COLS = ["tsa", "gen_time", "conservative_time", "valid", "evidence", "tsr_file"]

# 发布文件清单（第 3.1 节）。生成器只管理这些文件，提交时只 git add 它们。
PUBLISHED = ["index.html", "llms.txt", "summary.md", "data/latest.json", "data/history.json",
             "data/ledger.json", "data/schema.json", "data/build.json", "data/sectors.json", "data/stocks.json",
             "data/sectors_history.json", "data/ai.json"]

V2_TEXT_FILES = ["llms-en.txt", "summary-en.md"]

COMPANION = "four-lights/index.html"
ASSET_RX = re.compile(r"^assets/(?:[A-Za-z0-9_][A-Za-z0-9._-]*/)*[A-Za-z0-9_][A-Za-z0-9._-]*$")


def _list_dist(d) -> list[str]:
    out = []
    for dp, dns, fns in os.walk(d):
        for fn in fns + [x for x in dns if os.path.islink(os.path.join(dp, x))]:
            out.append(os.path.relpath(os.path.join(dp, fn), d).replace(os.sep, "/"))
    return sorted(out)


def load_frontend(cfg) -> dict | None:
    """前端构建产物的固定字节快照（R-W1-B01、I03）：只允许 index.html、four-lights/index.html 与 assets/ 命名空间下的普通文件；
    一次读入内存，读完后重新列举与哈希，期间有变化即放弃当次。之后的哈希、模板与发布都只用这份字节。"""
    d = cfg.frontend_dist
    if not d:
        return None
    rels = _list_dist(d)
    if "index.html" not in rels:
        raise Refuse(f"前端构建目录缺少 index.html")
    bad = [r for r in rels if r not in ("index.html", COMPANION) and not ASSET_RX.fullmatch(r)]
    if bad:
        raise Refuse(f"前端构建目录含 assets/ 以外或不合规的文件，拒绝：{bad[:5]}")
    fe = {}
    for r in rels:
        p = os.path.join(d, *r.split("/"))
        if os.path.islink(p) or not os.path.isfile(p) or not _inside(p, d):
            raise Refuse(f"前端文件不是目录内的普通文件：{r}")
        with open(p, "rb") as f:
            fe[r] = f.read()
    if _list_dist(d) != rels or any(_fp(os.path.join(d, *r.split("/"))) != [len(b), hashlib.sha256(b).hexdigest()]
                                    for r, b in fe.items()):
        raise Abandon("前端构建目录在读取期间发生变化（可能正在重新构建），放弃当次")
    return fe


def frontend_sha(fe) -> str | None:
    if fe is None:
        return None
    h = hashlib.sha256()
    for rel in sorted(fe):
        h.update(rel.encode() + b"\0" + hashlib.sha256(fe[rel]).digest())
    return h.hexdigest()


def published(fe) -> list[str]:
    return PUBLISHED + sorted(r for r in (fe or {}) if r != "index.html")


# 角色（常量，取自已签设计 v5 第 2 节与 R-sm2；第 3.2 节）
ROLES = {
    "W": "唯一按设计可在到期后升级的系统（4 灯降级版）；目前没有任何前瞻成绩",
    "W3": "描述", "PU": "描述", "PU_B": "描述",
    "S1": "对照", "mr_A": "对照（market-risk v2.0 原版 A）", "mr_B": "对照（market-risk v2.0 变体 B）",
    "SM": "只报告（解除状态机 SM-1–4）",
}
NOT_METRICS = ("本网站不含任何表现指标（命中率、预警后涨跌或回撤等），不构成投资建议。前瞻记录页只转述记录；"
               "行业页含一项限定资格的 SPY 未来 20 日波动候选预报，不是涨跌预测。")       # T04 4.5 批准的全站声明


class Abandon(RuntimeError):
    """放弃当次：输入暂不可用或正在被写入（退出码 1）。"""


class Refuse(RuntimeError):
    """停止发布：输入不一致或校验失败，需要人工核对（退出码 2）。已发布版本保持不变。"""


# ---------------------------------------------------------------- 时间（不依赖 tzdata：美东夏令时规则写死）
def _nth_sunday(y, m, n):
    d = dt.date(y, m, 1)
    d += dt.timedelta(days=(6 - d.weekday()) % 7)
    return d + dt.timedelta(weeks=n - 1)


def to_et(t_utc: dt.datetime) -> dt.datetime:
    """UTC → 美东（2007 年起的规则：3 月第二个周日 2:00 至 11 月第一个周日 2:00 为 UTC−4，否则 UTC−5）。"""
    t = t_utc.astimezone(dt.timezone.utc)
    y = t.year
    start = dt.datetime.combine(_nth_sunday(y, 3, 2), dt.time(7), dt.timezone.utc)    # 2:00 EST = 7:00 UTC
    end = dt.datetime.combine(_nth_sunday(y, 11, 1), dt.time(6), dt.timezone.utc)     # 2:00 EDT = 6:00 UTC
    off = -4 if start <= t < end else -5
    return t.astimezone(dt.timezone(dt.timedelta(hours=off)))


# ---------------------------------------------------------------- 配置与路径保护（第 2 节，R1-S02）
class Cfg:
    def __init__(self, d: dict, now=None, sleep=None, monotonic=None, git=None):
        self.data_dir = d["data_dir"]
        self.params_file = d["params_file"]
        self.repo_dir = d["repo_dir"]
        self.work_dir = d["work_dir"]
        self.repo_url = d["repo_url"]
        self.site_repo_url = d["site_repo_url"].rstrip("/").removesuffix(".git")
        self.pages_base = d.get("pages_base", "https://stonebridgelin.github.io/market-weather-web/")
        self.wprime_effective_date = d.get("wprime_effective_date")  # /4：实际部署日，由部署卡提供
        # R 上网站试运行（V2.2 任务卡 §4）：缺失或非法一律视为关闭；不读 early_local.json；字段类型异常只记录不抛错（N02）
        self.trend_display_enabled = d.get("trend_display_enabled") is True
        self._trend_r_cfg_error: str | None = None

        def _opt_str(key: str) -> str | None:
            val = d.get(key)
            if val is None or val == "":
                return None
            if not isinstance(val, str):
                if self._trend_r_cfg_error is None:
                    self._trend_r_cfg_error = f"R 配置项 {key} 类型非法（期望字符串）"
                return None
            return val

        self.trend_r_source = _opt_str("trend_r_source")     # S19：未设置 = 回算文件＋研究输入；"site_closes" = 网站标普收盘
        self.trend_r_effective_date = _opt_str("trend_r_effective_date")
        self.trend_r_backfill_path = _opt_str("trend_r_backfill_path")
        self.trend_r_backfill_sha256 = _opt_str("trend_r_backfill_sha256")
        self.shadow_research_inputs_path = _opt_str("shadow_research_inputs_path")
        self.trend_r_shadow_root = _opt_str("trend_r_shadow_root")
        self.frontend_dist = d.get("frontend_dist")          # Vue 构建产物目录（web/dist）；没有时用内置最小模板
        self.wx_data_dir = d.get("wx_data_dir")              # T04：wx 正式目录（含 latest.json、latest.meta.json）；可选
        self.wx_registered = d.get("wx_registered_params_sha256")   # T04 3.3：签发参照，只从配置读
        self.stocks_data_dir = d.get("stocks_data_dir") or None      # T05：stocks 正式目录（含 stocks_latest.json）；可选
        self.ai_data_dir = d.get("ai_data_dir")                      # S19：AI 结果目录（含 days/）；可选，类型错误只影响 AI 页
        self.wprime_python = d.get("wprime_python") or None          # 两级预警展示日历门所用 Python（含 fwd 依赖）；缺省 = 项目 .venv
        self.code_repo_dir = d.get("code_repo_dir") or os.path.dirname(HERE)   # 补充 B：读批准文件与机器登记的代码仓库
        self.stocks_universe_dir = d.get("stocks_universe_dir") or os.path.join(os.path.dirname(HERE), "stocks")
        self.stocks_registered_universe = d.get("stocks_registered_universe_sha256")          # T05 第 2 节：签发登记值
        self.stocks_registered_ca = d.get("stocks_registered_corporate_actions_sha256")
        self.forbidden = [p for p in (d.get("recorder_root"), d.get("recorder_site_dir"), self.data_dir,
                                      self.wx_data_dir, self.stocks_data_dir) if p]
        self.wait_budget_s = d.get("wait_budget_s", 1800)
        self.retry_wait_s = d.get("retry_wait_s", 60)
        self.now = now or (lambda: dt.datetime.now(dt.timezone.utc))
        self.sleep = sleep or time.sleep
        self.monotonic = monotonic or time.monotonic
        self.git_exe = git or "git"


def load_cfg(path: str) -> Cfg:
    with open(path, encoding="utf-8") as f:
        return Cfg(json.load(f))


def _real(p):
    return os.path.normcase(os.path.realpath(p))


def _inside(p, root):
    p, root = _real(p), _real(root)
    try:
        return os.path.commonpath([p, root]) == root
    except ValueError:
        return False


def _overlaps(a, b):
    """双向交叠（Gemini T03 R1-B02）：a 在 b 内，或 b 在 a 内（含相同）。"""
    return _inside(a, b) or _inside(b, a)


class GitUncertain(Refuse):
    """写操作超时或异常退出，不可自动恢复。"""


class Unconfirmed(RuntimeError):
    """有合规待推，但未能确认发布。"""


LOCAL_LIMIT = 30
NETWORK_LIMIT = 60


def _stop_git(proc):
    # 直接子进程已退出时其后代仍可能占用管道。
    try:
        if os.name == "posix":
            os.killpg(proc.pid, signal.SIGKILL)
        else:
            proc.kill()
    except ProcessLookupError:
        pass
    finally:
        proc.wait()


_GIT_OPERATIONS = frozenset("remote symbolic-ref status rev-parse ls-tree rev-list cat-file show merge-base "
                            "log ls-remote fetch push diff-tree add rm diff commit restore".split())


def _sanitize_git_text(text):
    """诊断只输出固定类别。先看完整流，不截取可能含凭据、编码内容或路径的原文。"""
    if not text:
        return ""
    return "git_error"


def _run_git(cfg, args, *, repo=None, timeout=None, data=None):
    """按原始字节读取，迟返、异常与启动失败均不能提供有效输出。"""
    op = "commit" if args[0] == "-c" else args[0]
    limit = NETWORK_LIMIT if op in ("fetch", "ls-remote", "push") else LOCAL_LIMIT
    if timeout is not None:
        limit = min(limit, timeout)
    cmd = [cfg.git_exe, "--no-optional-locks", "-C", repo or cfg.repo_dir, *args]
    env = dict(os.environ, GIT_TERMINAL_PROMPT="0", GCM_INTERACTIVE="Never",
               GIT_ASKPASS="", SSH_ASKPASS_REQUIRE="never", LC_ALL="C")
    env.setdefault("GIT_SSH_COMMAND", "ssh -o BatchMode=yes")
    end = time.monotonic() + limit
    try:
        with subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env,
                              stdin=subprocess.DEVNULL if data is None else subprocess.PIPE,
                              start_new_session=os.name == "posix") as proc:
            try:
                out, err = proc.communicate(data, timeout=max(0, end - time.monotonic()))
                if time.monotonic() >= end:
                    raise subprocess.TimeoutExpired(op, limit)
            except BaseException:
                _stop_git(proc)
                raise
            rc = proc.returncode
    except (OSError, subprocess.TimeoutExpired):
        rc, out, err = -1, b"", b""
    if rc < 0 and (op in ("commit", "add", "rm", "restore") or (op == "diff" and "--cached" in args)):
        raise GitUncertain(f"git {op} 超时或异常终止：保留现场，须人工核对")
    raw = err.decode("utf-8", errors="replace")
    rejected = op == "push" and rc > 0 and PUSH_REJECTED.search(raw) is not None
    try:
        category = _sanitize_git_text(raw)
    except Exception:
        category = "git_error"
    if rejected:
        category = "non-fast-forward"
    label = op if op in _GIT_OPERATIONS else "unknown"
    return subprocess.CompletedProcess([label], rc, out if not rc else b"", category[:200].encode("ascii"))


def git(cfg: Cfg, *args, check=False):
    r = _run_git(cfg, args)
    r.stdout = r.stdout.decode("utf-8", errors="replace")
    r.stderr = r.stderr.decode("utf-8", errors="replace")
    if check and r.returncode != 0:
        raise Refuse(f"git {r.args[0]} 失败（{r.returncode}，{r.stderr or 'git_error'}）")
    return r


def check_repo(cfg: Cfg):
    """输出根必须是登记的网站克隆，且与记录器的任何目录互不包含（含目录联接）。纯只读：在取锁、建工作目录之前执行。"""
    if _overlaps(cfg.repo_dir, cfg.work_dir):
        raise Refuse("网站克隆与工作目录互相包含，拒绝")
    for root in cfg.forbidden:
        if _overlaps(cfg.repo_dir, root) or _overlaps(cfg.work_dir, root):
            raise Refuse("网站克隆或工作目录与记录器目录互相包含，拒绝")
    if not os.path.isdir(os.path.join(cfg.repo_dir, ".git")):
        raise Refuse("网站克隆不存在或不是 git 仓库")
    norm = lambda u: u.strip().rstrip("/").removesuffix(".git")
    for args in (("remote", "get-url", "--all", "origin"), ("remote", "get-url", "--push", "--all", "origin")):
        r = git(cfg, *args)
        urls = [u for u in r.stdout.splitlines() if u.strip()]
        if r.returncode != 0 or not urls or any(norm(u) != norm(cfg.repo_url) for u in urls):
            raise Refuse("网站克隆的 origin 地址与登记不符")
    r = git(cfg, "symbolic-ref", "-q", "HEAD")                     # 只在 main 分支上生成与提交（R-W1-I01）
    if r.returncode != 0 or r.stdout.strip() != "refs/heads/main":
        raise Refuse("网站克隆当前不在 main 分支")
    if head(cfg) is None:                                               # 尚无提交的 main（Gemini T03 R1-S02）
        raise Refuse("网站克隆尚无初始提交，请先创建初始基线提交")


def repo_clean(cfg: Cfg) -> bool:
    r = git(cfg, "status", "--porcelain")
    if r.returncode != 0:
        raise Refuse(f"git status 失败（{r.returncode}）")
    return r.stdout.strip() == ""


# ---------------------------------------------------------------- 锁与一致性读取（第 5 节）
class BuildLock:
    """网站生成器之间的互斥（Gemini R2-I1）：对 `work_dir/.build.lock` 偏移 0 起 1 字节加操作系统独占锁（非阻塞），
    取不到即放弃当次。进程结束（含被强制结束、断电后重启）即由操作系统释放；锁文件保留、不删除，
    存在与否不代表是否在运行。"""

    def __init__(self, cfg: Cfg):
        os.makedirs(cfg.work_dir, exist_ok=True)
        self.p = os.path.join(cfg.work_dir, ".build.lock")
        self.f = None

    def __enter__(self):
        f = open(self.p, "a+b")
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            f.close()
            raise Abandon(f"另一个网站生成器正在运行（{self.p} 已被另一进程锁定）")
        self.f = f
        return self

    def __exit__(self, *a):
        f, self.f = self.f, None
        try:
            f.seek(0)
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()


def _fp(path):
    if not os.path.exists(path):
        return None
    with open(path, "rb") as f:
        b = f.read()
    return [len(b), hashlib.sha256(b).hexdigest()]


def input_paths(cfg: Cfg) -> dict:
    return {"payloads": os.path.join(cfg.data_dir, PAYLOAD_FILE), "ledger": os.path.join(cfg.data_dir, LEDGER_FILE),
            "receipts": os.path.join(cfg.data_dir, RECEIPTS_FILE), "params": cfg.params_file}


def recorder_busy(data_dir: str) -> bool:
    """T03 附注 B：记录器在运行期间对 `.run.busy` 持有操作系统锁。这里以只读写方式打开（不创建），对偏移 0 的 1 字节
    做一次非阻塞加锁：取不到 → 正在运行；取到 → 立即释放，未运行。文件不存在 → 未运行（记录器从未以新版本运行）。
    打不开（权限等异常）→ 按正在运行处理（保守）。从不触碰记录器互斥锁 `.run.lock`，也不删除任何文件。"""
    p = os.path.join(data_dir, RECORDER_BUSY)
    try:
        f = open(p, "r+b")
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        f.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        f.seek(0)
        if os.name == "nt":
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        return False
    finally:
        f.close()


def snapshot(cfg: Cfg, deadline: float) -> tuple[dict, dict]:
    """返回 ({名称: 已核对的字节串或 None}, 指纹)。所有等待共用 deadline（单调时钟）。"""
    paths = input_paths(cfg)
    stage = os.path.join(cfg.work_dir, "stage")
    while True:
        if cfg.monotonic() > deadline:
            raise Abandon("等待记录器或一致快照超过总期限，放弃当次")
        if recorder_busy(cfg.data_dir):
            cfg.sleep(min(cfg.retry_wait_s, max(0.0, deadline - cfg.monotonic()))); continue
        f1 = {k: _fp(p) for k, p in paths.items()}
        shutil.rmtree(stage, ignore_errors=True); os.makedirs(stage)
        for k, p in paths.items():
            if os.path.exists(p):
                shutil.copyfile(p, os.path.join(stage, k))
        f2 = {k: _fp(p) for k, p in paths.items()}
        got, ok = {}, (f1 == f2 and not recorder_busy(cfg.data_dir))
        if ok:
            for k in paths:
                sp = os.path.join(stage, k)
                if f1[k] is None:
                    ok = ok and not os.path.exists(sp); got[k] = None; continue
                with open(sp, "rb") as f:
                    b = f.read()                                  # 副本只读一次；用这份字节串核对与解析
                ok = ok and [len(b), hashlib.sha256(b).hexdigest()] == f1[k]
                got[k] = b
        shutil.rmtree(stage, ignore_errors=True)
        if ok:
            return got, f1
        cfg.sleep(min(cfg.retry_wait_s, max(0.0, deadline - cfg.monotonic())))


# ---------------------------------------------------------------- 解析（原样）
def parse_payloads(b: bytes | None) -> list[tuple[int, bytes, dict]]:
    if not b:
        return []
    if not b.endswith(b"\n"):
        raise Abandon("载荷文件末行不完整（没有换行结尾），放弃当次")
    out, seen = [], set()
    for i, line in enumerate(b.split(b"\n")[:-1], start=1):
        try:
            p = json.loads(line)
        except ValueError:
            raise Abandon(f"载荷第 {i} 行无法解析，放弃当次")
        d = p.get("date")
        if d in seen:
            raise Refuse(f"载荷日期重复：{d}")
        if out and not d > out[-1][2]["date"]:
            raise Refuse(f"载荷日期不递增：{d}")
        seen.add(d)
        out.append((i, line, p))
    return out


def _csv_rows(b: bytes | None) -> list[dict]:
    if not b:
        return []
    return list(csv.DictReader(io.StringIO(b.decode("utf-8"))))


def parse_ledger(b) -> dict:
    rows = _csv_rows(b)
    out = {}
    for r in rows:
        if r["date"] in out:
            raise Refuse(f"台账日期重复：{r['date']}")
        out[r["date"]] = r
    return out


def parse_receipts(b) -> dict:
    out = {}
    for r in _csv_rows(b):
        out.setdefault(r["date"], []).append(r)
    return out


def _bool_csv(s):
    if s == "True":
        return True
    if s == "False":
        return False
    if s in ("", None):
        return None
    raise Refuse(f"台账布尔值无法识别：{s!r}")


def _int_or_none(s):
    return None if s in ("", None) else int(s)


def _get(p, *path):
    for k in path:
        if not isinstance(p, dict):
            return None
        p = p.get(k)
    return p


# ---------------------------------------------------------------- 组装行（第 3.2 节；业务值原样）
def build_rows(pays, ledger: dict, receipts: dict, site_url: str) -> tuple[list[dict], str | None, list[str]]:
    """返回 (history 行, 完整前缀截至日, 本机日志信息)。"""
    pay_dates = {p["date"]: h for _, line, p in pays for h in [hashlib.sha256(line).hexdigest()]}
    for d, r in ledger.items():
        if d not in pay_dates:
            raise Refuse(f"台账有载荷中不存在的日期：{d}")
        if r["payload_hash"] != pay_dates[d]:
            raise Refuse(f"台账 {d} 的 payload_hash 与载荷原行不符")
    for d, rs in receipts.items():
        if d not in pay_dates:
            raise Refuse(f"收据有载荷中不存在的日期：{d}")
        if any(r.get("payload_hash") != pay_dates[d] for r in rs):
            raise Refuse(f"收据 {d} 的 payload_hash 与载荷原行不符")
    rows, prefix_end, truncated, notes = [], None, False, []
    for n, line, p in pays:
        d = p["date"]
        h = hashlib.sha256(line).hexdigest()
        lr = None if truncated else ledger.get(d)
        if lr is None and not truncated:
            truncated = True
        if truncated and d in ledger:
            notes.append(f"台账内部缺行：{d} 的台账行在截断点之后，不发布")
        row = dict(
            date=d, is_backfill=p.get("is_backfill"), chain_line=n, payload_hash=h,
            W=p.get("W"), W3=p.get("W3"), S1=p.get("S1"),
            **{f"L{i}": p.get(f"L{i}") for i in range(1, 6)},
            n_lit=p.get("n_lit"), n_available=p.get("n_available"), spx_close=p.get("spx_close"),
            mr_A=p.get("mr_A"), mr_B=p.get("mr_B"), PU=p.get("PU"), PU_B=p.get("PU_B"),
            mr_status=_get(p, "mr", "status"), mr_A_status=_get(p, "mr", "A", "status"),
            mr_B_status=_get(p, "mr", "B", "status"),
            obs_spx=_get(p, "inputs", "spx", "observation_date"), obs_vix=_get(p, "inputs", "vix", "observation_date"),
            obs_oas=_get(p, "inputs", "oas", "observation_date"),
            clock_start=_get(p, "clock_check", "start", "status"), clock_freeze=_get(p, "clock_check", "freeze", "status"),
            ledger_pending=lr is None,
        )
        for s in SM_NAMES:
            row[f"{s}_state"] = None if lr is None else int(lr[f"{s}_state"])
            row[f"{s}_counter"] = None if lr is None else int(lr[f"{s}_counter"])
            row[f"{s}_event"] = None if lr is None else lr[f"{s}_event"]
        ang = None if lr is None else lr.get("SM4_angles", "")
        row["SM4_angles"] = None if not ang else ang.split(" ")
        row["SM4_n_available"] = None if lr is None else _int_or_none(lr.get("SM4_n_available"))
        row["SM4_n_good"] = None if lr is None else _int_or_none(lr.get("SM4_n_good"))
        row["on_time_local"] = None if lr is None else _bool_csv(lr.get("on_time_local"))
        row["receipts"] = [{c: r.get(c, "") for c in RECEIPT_COLS} for r in receipts.get(d, [])]
        row["links"] = dict(
            payload=f"{site_url}/blob/main/attest/{PAYLOAD_FILE}#L{n}",
            day_list=f"{site_url}/blob/main/attest/day_list.csv",
            tsa=f"{site_url}/tree/main/attest/tsa/{d}", clock=f"{site_url}/tree/main/attest/clock/{d}")
        if lr is not None:
            prefix_end = d
        rows.append(row)
    return rows, prefix_end, notes


# ---------------------------------------------------------------- 独立回读核对（与 build_rows 不同的代码路径）
PAYLOAD_PATHS = {
    "date": ("date",), "is_backfill": ("is_backfill",), "W": ("W",), "W3": ("W3",), "S1": ("S1",),
    **{f"L{i}": (f"L{i}",) for i in range(1, 6)}, "n_lit": ("n_lit",), "n_available": ("n_available",),
    "spx_close": ("spx_close",), "mr_A": ("mr_A",), "mr_B": ("mr_B",), "PU": ("PU",), "PU_B": ("PU_B",),
    "mr_status": ("mr", "status"), "mr_A_status": ("mr", "A", "status"), "mr_B_status": ("mr", "B", "status"),
    "obs_spx": ("inputs", "spx", "observation_date"), "obs_vix": ("inputs", "vix", "observation_date"),
    "obs_oas": ("inputs", "oas", "observation_date"),
    "clock_start": ("clock_check", "start", "status"), "clock_freeze": ("clock_check", "freeze", "status"),
}
LEDGER_FIELDS = [f"{s}_{k}" for s in SM_NAMES for k in ("state", "counter", "event")] + \
    ["SM4_angles", "SM4_n_available", "SM4_n_good", "on_time_local"]


DATE_RX = re.compile(r"^\d{4}-\d{2}-\d{2}$")
HEX64_RX = re.compile(r"^[0-9a-f]{64}$")
_flag = lambda x: x in (0, 1, None) and not isinstance(x, bool)
_int_n = lambda x: x is None or (isinstance(x, int) and not isinstance(x, bool))
_num_n = lambda x: x is None or (isinstance(x, (int, float)) and not isinstance(x, bool))
_str_n = lambda x: x is None or isinstance(x, str)
_date_n = lambda x: x is None or (isinstance(x, str) and bool(DATE_RX.match(x)))
_bool_n = lambda x: x is None or isinstance(x, bool)
# 字段类型（第 3.2 节；schema.json 的 type 与此同源，回读时逐行强制）
TYPES = {
    "date": ("date", lambda x: isinstance(x, str) and bool(DATE_RX.match(x))),
    "is_backfill": ("boolean|null", _bool_n),
    **{k: ("0|1|null", _flag) for k in ("W", "W3", "S1", "L1", "L2", "L3", "L4", "L5")},
    "n_lit": ("integer|null", _int_n), "n_available": ("integer|null", _int_n), "spx_close": ("number|null", _num_n),
    "mr_A": ("integer|null", _int_n), "mr_B": ("integer|null", _int_n), "PU": ("0|1|null", _flag), "PU_B": ("0|1|null", _flag),
    "mr_status": ("string|null", _str_n), "mr_A_status": ("string|null", _str_n), "mr_B_status": ("string|null", _str_n),
    "obs_spx": ("date|null", _date_n), "obs_vix": ("date|null", _date_n), "obs_oas": ("date|null", _date_n),
    "clock_start": ("string|null", _str_n), "clock_freeze": ("string|null", _str_n),
    **{f"{s}_state": ("0|1|null", _flag) for s in SM_NAMES},
    **{f"{s}_counter": ("integer|null", _int_n) for s in SM_NAMES},
    **{f"{s}_event": ("string|null（'' = 无转换）", _str_n) for s in SM_NAMES},
    "SM4_angles": ("array of '1'|'0'|'-' (length 5) | null",
                   lambda x: x is None or (isinstance(x, list) and len(x) == 5 and all(a in ("1", "0", "-") for a in x))),
    "SM4_n_available": ("integer|null", _int_n), "SM4_n_good": ("integer|null", _int_n),
    "on_time_local": ("boolean|null", _bool_n),
    "chain_line": ("integer", lambda x: isinstance(x, int) and not isinstance(x, bool) and x >= 1),
    "payload_hash": ("hex64", lambda x: isinstance(x, str) and bool(HEX64_RX.match(x))),
    "ledger_pending": ("boolean", lambda x: isinstance(x, bool)),
    "receipts": ("array of {" + ", ".join(f"{c}: string" for c in RECEIPT_COLS) + "}",
                 lambda x: isinstance(x, list) and all(isinstance(r, dict) and sorted(r) == sorted(RECEIPT_COLS) and
                                                      all(isinstance(v, str) for v in r.values()) for r in x)),
    "links": ("object {payload, day_list, tsa, clock}: url",
              lambda x: isinstance(x, dict) and sorted(x) == ["clock", "day_list", "payload", "tsa"]),
}
ROW_KEYS = sorted(TYPES)


def _read_json(out_dir, rel):
    with open(os.path.join(out_dir, *rel.split("/")), encoding="utf-8") as f:
        return json.load(f)


def readback(out_dir: str, src: dict, fe: dict | None, cfg, info: dict):
    """回读全部输出（R-W1-B01）：文件集合恰为发布清单；每行字段集合与类型合规且等于已核对的源字节；
    ledger / build / schema 与 history 一致；文本由回读的数据重新渲染后逐字节相同；前端资源等于快照字节。"""
    try:                                                               # T0 按 params 原字节独立核对（Gemini T03 R1-I03）
        want_t0 = json.loads(src["params"]).get("T0") if src["params"] else None
    except (ValueError, AttributeError) as e:
        raise Refuse(f"回读：params 无法解析：{e}")
    if info["T0"] != want_t0:
        raise Refuse("回读：T0 与 params 原件不符")
    files = all_published(fe, src)
    got = sorted(os.path.relpath(os.path.join(dp, f), out_dir).replace(os.sep, "/")
                 for dp, _, fns in os.walk(out_dir) for f in fns)
    if got != sorted(files):
        raise Refuse(f"回读：输出文件集合与发布清单不符：多 {sorted(set(got) - set(files))[:5]}，缺 {sorted(set(files) - set(got))[:5]}")
    H, L = _read_json(out_dir, "data/history.json"), _read_json(out_dir, "data/latest.json")
    hist, latest = H["rows"], L["row"]
    switched = bound_switch(src) is not None
    lkeys = ["contract", "roles", "row", "version"] + (["wprime"] if switched else [])
    for name, j, keys in (("history", H, ["contract", "rows", "version"]), ("latest", L, lkeys)):
        if sorted(j) != keys:                                          # 顶层字段白名单（R-W2-I01）
            raise Refuse(f"回读：{name}.json 顶层字段不在白名单内：{sorted(j)}")
        if j.get("contract") != CONTRACT_VERSION or j.get("version") != info["version"]:
            raise Refuse(f"回读：{name}.json 的契约或版本不符")
    for row in hist:
        if sorted(row) != ROW_KEYS:
            raise Refuse(f"回读：{row.get('date')} 字段集合不在白名单内")
        for k, (_, ok) in TYPES.items():
            if not ok(row[k]):
                raise Refuse(f"回读：{row['date']} 字段 {k} 类型不合规：{row[k]!r}")
    lines = src["payloads"].split(b"\n")[:-1] if src["payloads"] else []
    if len(hist) != len(lines):
        raise Refuse("回读：history 行数与载荷行数不符")
    led = {r["date"]: r for r in _csv_rows(src["ledger"])}
    rec = {}
    for r in _csv_rows(src["receipts"]):
        rec.setdefault(r["date"], []).append(r)
    site = cfg.site_repo_url
    for n, (line, row) in enumerate(zip(lines, hist), start=1):
        p = json.loads(line)
        if row["payload_hash"] != hashlib.sha256(line).hexdigest():
            raise Refuse(f"回读：{row['date']} payload_hash 不符")
        d = p.get("date")                                              # 技术出处也须正确（R-W2-I02）
        if row["chain_line"] != n or row["links"] != dict(
                payload=f"{site}/blob/main/attest/{PAYLOAD_FILE}#L{n}", day_list=f"{site}/blob/main/attest/day_list.csv",
                tsa=f"{site}/tree/main/attest/tsa/{d}", clock=f"{site}/tree/main/attest/clock/{d}"):
            raise Refuse(f"回读：{row['date']} 行号或出处链接与原始载荷不符")
        for k, path in PAYLOAD_PATHS.items():
            v = p
            for key in path:
                v = v.get(key) if isinstance(v, dict) else None
            if row[k] != v or type(row[k]) is not type(v):
                raise Refuse(f"回读：{row['date']} 字段 {k} 与载荷不符")
        lr = led.get(row["date"])
        if not row["ledger_pending"] and lr is None:
            raise Refuse(f"回读：{row['date']} 不是待更新却没有台账行")
        if row["ledger_pending"]:
            if any(row[k] is not None for k in LEDGER_FIELDS):
                raise Refuse(f"回读：{row['date']} 台账待更新却有台账值")
        else:
            for s in SM_NAMES:
                if (row[f"{s}_state"] != int(lr[f"{s}_state"]) or row[f"{s}_counter"] != int(lr[f"{s}_counter"])
                        or row[f"{s}_event"] != lr[f"{s}_event"]):
                    raise Refuse(f"回读：{row['date']} {s} 与台账不符")
            exp = {"True": True, "False": False, "": None}[lr["on_time_local"]]
            if row["on_time_local"] is not exp:
                raise Refuse(f"回读：{row['date']} on_time_local 与台账不符")
            for k in ("SM4_n_available", "SM4_n_good"):
                if row[k] != (None if lr.get(k, "") == "" else int(lr[k])):
                    raise Refuse(f"回读：{row['date']} {k} 与台账不符")
            if (" ".join(row["SM4_angles"]) if row["SM4_angles"] else "") != lr.get("SM4_angles", ""):
                raise Refuse(f"回读：{row['date']} SM4_angles 与台账不符")
        want = [{c: r.get(c, "") for c in RECEIPT_COLS} for r in rec.get(row["date"], [])]
        if row["receipts"] != want:
            raise Refuse(f"回读：{row['date']} 收据与源不符")
    if (latest != hist[-1]) if hist else (latest is not None):
        raise Refuse("回读：latest 与 history 最后一行不符")
    if L.get("roles") != (dict(ROLES, **ROLES_WPRIME) if switched else ROLES):
        raise Refuse("回读：latest.json 的角色常量不符")
    wpl = L.get("wprime") if switched else None
    wdisp = readback_display(out_dir, src, hist, wpl, info) if switched else None
    led = _read_json(out_dir, "data/ledger.json")
    want_led = [{k: r[k] for k in ["date", "payload_hash"] + LEDGER_FIELDS} for r in hist if not r["ledger_pending"]]
    if led != dict(contract=CONTRACT_VERSION, version=info["version"], note=LEDGER_NOTE, rows=want_led):
        raise Refuse("回读：ledger.json 与 history 的完整前缀投影不符")
    if _read_json(out_dir, "data/schema.json") != dict(schema_json(), version=info["version"]):
        raise Refuse("回读：schema.json 与生成器内置 schema 不符")
    b = _read_json(out_dir, "data/build.json")
    prefix = [r for r in hist if not r["ledger_pending"]]
    exp_b = dict(contract=CONTRACT_VERSION, generator_sha256=gen_sha(), version=info["version"],
                 frontend_sha256=frontend_sha(fe), input_fingerprint=info["fp"], phase=info["phase"], T0=info["T0"],
                 latest_record_date=latest and latest["date"], prefix_end_date=prefix[-1]["date"] if prefix else None,
                 payload_lines=len(hist), ledger_rows_published=len(prefix),
                 last_payload_hash=latest and latest["payload_hash"], generated_at_et=info["gen_et"],
                 trend_display=bool(cfg.trend_display_enabled),
                 **wprime_build_fields(info.get("wprime_launch_date")),
                 **({"wprime_display_sha256": info["wprime_display_sha256"]} if switched else {}),
                 **({"display_rebase_sha256": src["rebase_use"]["sha256"]} if src.get("rebase_use") else {}))
    if b != json.loads(json.dumps(exp_b)):
        raise Refuse("回读：build.json 与 history / 输入不一致")
    if type(b.get("trend_display")) is not bool or b["trend_display"] is not bool(cfg.trend_display_enabled):
        raise Refuse("回读：build.json 的 trend_display 开关类型或值不符")
    tr_path = os.path.join(out_dir, *TREND_R_REL.split("/"))
    if cfg.trend_display_enabled:
        tr_doc, _ = bound_trend_r(cfg, src, hist)
        with open(tr_path, "rb") as f:
            got_tr = f.read()
        want_tr = trend_r_bytes(tr_doc, info["version"])
        if got_tr != want_tr or hashlib.sha256(got_tr).hexdigest() != info.get("trend_r_sha256"):
            raise Refuse("回读：trend_r.json 与按绑定字节重新投影的结果不符")
        try:
            check_trend_r_keys(json.loads(got_tr.decode("utf-8")))
        except ValueError as e:
            raise Refuse(f"回读：trend_r.json 白名单校验失败：{e}")
    elif os.path.exists(tr_path):
        raise Refuse("回读：trend_display 关闭时不得输出 data/trend_r.json")
    if switched:
        check_rebase_triple(wdisp, b, (src.get("rebase_use") or {}).get("sha256"))
    sec, wx_conf = bound_sectors(src)                   # T04 3.4：按绑定字节重新投影，与发布的 sectors.json 逐字节比较
    with open(os.path.join(out_dir, "data", "sectors.json"), "rb") as f:
        got_sb = f.read()
    if got_sb != sectors_bytes(sec) or hashlib.sha256(got_sb).hexdigest() != info.get("sectors_sha256"):
        raise Refuse("回读：sectors.json 与按绑定字节重新投影的结果不符")
    try:
        check_sectors_keys(json.loads(got_sb.decode("utf-8")))
    except ValueError as e:
        raise Refuse(f"回读：sectors.json 无法解析：{e}")
    stk = bound_stocks(src)                              # T05 第 6 节：(stocks_bound, wx_bound) 重新投影，逐字节比较
    with open(os.path.join(out_dir, "data", "stocks.json"), "rb") as f:
        got_kb = f.read()
    if got_kb != stocks_bytes(stk) or hashlib.sha256(got_kb).hexdigest() != info.get("stocks_sha256"):
        raise Refuse("回读：stocks.json 与按绑定字节重新投影的结果不符")
    try:
        check_stocks_keys(json.loads(got_kb.decode("utf-8")))
    except ValueError as e:
        raise Refuse(f"回读：stocks.json 无法解析：{e}")
    h60 = bound_sectors_history(src)                     # 附注 D §4：按绑定字节重新投影，逐字节比较
    with open(os.path.join(out_dir, "data", "sectors_history.json"), "rb") as f:
        got_hb = f.read()
    if got_hb != sectors_history_bytes(h60) or hashlib.sha256(got_hb).hexdigest() != info.get("sectors_history_sha256"):
        raise Refuse("回读：sectors_history.json 与按绑定字节重新投影的结果不符")
    try:
        check_sectors_history_keys(json.loads(got_hb.decode("utf-8")))
    except ValueError as e:
        raise Refuse(f"回读：sectors_history.json 无法解析：{e}")
    ai = bound_ai(cfg, src, hist)                        # S19：按绑定字节重新投影，逐字节比较
    with open(os.path.join(out_dir, *AI_REL.split("/")), "rb") as f:
        got_ai = f.read()
    if got_ai != ai_bytes(ai) or hashlib.sha256(got_ai).hexdigest() != info.get("ai_sha256"):
        raise Refuse("回读：ai.json 与按绑定字节重新投影的结果不符")
    for rel, text in render_texts(latest, info["T0"], info["gen_et"], info["phase"], cfg, fe, sec, wx_conf, stk,
                                  wpl, wdisp and wdisp["launch_date"], wdisp and wdisp.get("forward_start"),
                                  wdisp and wdisp.get("effective_date")).items():
        with open(os.path.join(out_dir, rel), encoding="utf-8", newline="") as f:
            if f.read() != text:
                raise Refuse(f"回读：{rel} 与由回读数据重新渲染的文本不符")
    for rel in published(fe)[len(PUBLISHED):]:
        with open(os.path.join(out_dir, *rel.split("/")), "rb") as f:
            if f.read() != fe[rel]:
                raise Refuse(f"回读：前端资源 {rel} 与快照字节不符")
    wp = bound_wprime(src)                               # W′：按绑定字节重新核对，逐字节比较
    if wprime_sha(wp) != info.get("wprime_sha256") or wp["launch_date"] != info.get("wprime_launch_date"):
        raise Refuse("回读：W′ 材料与绑定字节不符")
    for rel, want in wp["files"].items():
        with open(os.path.join(out_dir, *rel.split("/")), "rb") as f:
            if f.read() != want:
                raise Refuse(f"回读：W′ 公开文件 {rel} 与绑定字节不符")


# ---------------------------------------------------------------- T04 行业现状（设计 T04 v1.6 第 3–5 节，发起人 2026-10-28 签发）
# 可选输入：wx 正式目录的 latest.json 与 latest.meta.json（tools/wx_job.py 写出）。核心快照完成后作为一组独立快照，
# 一次绑定（src["wx"]）；投影、摘要、版本与回读只用绑定字节，之后不再访问活动文件。
SECTORS_SCHEMA = "mw-sectors/1"
WX_LATEST_SCHEMA = "wx-latest/1"
WX_META_SCHEMA = "wx-job-meta/1"
WX_SIGNED_VERSION = "wx2_20261024_01"                 # 3.3 第 4 条：签发版本
SECTOR_UNITS = ["SPY", "QQQ", "IWM", "SMH", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]   # 固定顺序
SECTORS9 = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
WX_FILES = ("latest.json", "latest.meta.json")
WX_ROUNDS = 3                                         # 3.4：最多 3 轮
WX_BUDGET_S = 60.0                                    # 3.4：两个文件共用总时限（单调时钟）
WX_ROUND_WAIT_S = 1.0                                 # 轮间等待（设计未定，见实现说明问题清单）
MODEL_CANDIDATE = "B1+VIX"
MODEL_DEGRADED = "B1（VIX缺失，降级）"
WIND_LEVELS = ("平静", "正常", "偏高", "风暴")
# 原因短句（3.1 不可用原因 + 3.3 预报资格原因）；页面 web/src/sectors.js 的 REASON_TEXT 与此逐字一致（测试核对）
REASON_TEXT = {
    "missing": "未找到行业数据文件",
    "unstable": "行业数据文件在读取期间持续变化",
    "timeout": "读取行业数据超过时限",
    "read_error": "读取行业数据文件出错",
    "empty": "行业数据文件为空",
    "json_error": "行业数据文件无法解析",
    "schema_mismatch": "行业数据的数据契约不符",
    "field_invalid": "行业数据字段不合规",
    "units_invalid": "行业数据的单元集合不合规",
    "meta_missing": "缺少资格旁注",
    "meta_unreadable": "资格旁注无法读取",
    "meta_invalid": "资格旁注不合规",
    "meta_stale": "资格旁注与当前数据不配套",
    "params_unregistered": "模型参数与签发登记不符或未登记",
    "version_mismatch": "模型版本与签发版本不符",
    "vix_missing_degraded": "VIX 缺失，模型降级运行",
    "model_unknown": "模型名称无法识别",
}
SECTOR_UNIT_KEYS = ["unit", "name", "date", "close", "temp_score", "temp_change_5d", "above_ma50", "above_ma200",
                    "pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d"]
SECTOR_MARKET_KEYS = ["sectors_total", "sectors_above_ma50", "sectors_above_ma200", "vix", "vix3m", "vix_term",
                      "vix_date", "hy_oas", "ig_oas", "credit_date"]
FORECAST_BASE_KEYS = ["status", "reason", "date", "vol_now_22d", "vol_normal_1y"]
FORECAST_CAND_KEYS = FORECAST_BASE_KEYS + ["level", "vol20_forecast", "ratio_vs_normal", "model"]
SECTORS_TOP_AVAIL = ["schema", "available", "reason", "source_sha256", "as_of", "model_version", "model_train_end",
                     "data_through", "forecast", "market", "units"]
SECTORS_TOP_UNAVAIL = ["schema", "available", "reason", "source_sha256"]
META_KEYS = ["schema", "run_id", "status", "latest_sha256", "params_sha256", "code_sha256", "log_appended_rows"]
# 6.6③：被禁业务标识，对全部发布的 JSON 与 JS 资产检查（不用 direction、tails 等通用词）
BANNED_IDS = ("cold20_prob", "warm20_prob", "shock1_prob", "cold20_rank_vs_dev", "warm20_rank_vs_dev", "cold_alert",
              "sectors_cold_alert", "sectors_storm_or_high", "vol5_forecast", "vol20_realized_later", "level_index",
              "absorption_ratio", "absorption_change_z", "turbulence_log")


def _wx_fingerprint(path):
    """(大小, 修改时间纳秒, SHA-256)；不存在 → None。"""
    try:
        st = os.stat(path)
    except FileNotFoundError:
        return None
    with open(path, "rb") as f:
        b = f.read()
    return (st.st_size, st.st_mtime_ns, hashlib.sha256(b).hexdigest())


def _wx_copy(path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _wx_round(path):
    """一个文件的一轮：前指纹 → 副本 → 后指纹。返回 (状态, 字节)：absent / stable / unstable / error。"""
    try:
        f1 = _wx_fingerprint(path)
        if f1 is None:
            return ("absent", None) if _wx_fingerprint(path) is None else ("unstable", None)
        b = _wx_copy(path)
        f2 = _wx_fingerprint(path)
    except Exception:                                  # 可选读取的异常全部在此捕获并映射（3.4）
        return ("error", None)
    if f2 == f1 and len(b) == f1[0] and hashlib.sha256(b).hexdigest() == f1[2]:
        return ("stable", b)
    return ("unstable", None)


def wx_snapshot(cfg) -> dict:
    """3.4 独立快照：latest.json 与 latest.meta.json 作为一组；同一轮里两个文件前后指纹一致且副本哈希相同才算稳定；
    最多 3 轮，共用 60 秒单调时钟。返回绑定 wx_bound（只含字节与失败原因，之后不再访问活动文件）。"""
    b = dict(configured=bool(cfg.wx_data_dir), latest=None, latest_reason=None, meta=None, meta_reason=None,
             registered=cfg.wx_registered)
    if not cfg.wx_data_dir:
        b.update(latest_reason="missing", meta_reason="meta_missing")
        return b
    try:
        pl, pm = (os.path.join(cfg.wx_data_dir, n) for n in WX_FILES)
        deadline = cfg.monotonic() + WX_BUDGET_S
        last_latest, timed_out = None, False
        for i in range(WX_ROUNDS):
            if i:
                cfg.sleep(min(WX_ROUND_WAIT_S, max(0.0, deadline - cfg.monotonic())))
            if cfg.monotonic() >= deadline:
                timed_out = True
                break
            sl, bl = _wx_round(pl)
            if sl == "absent":
                b["latest_reason"] = "missing"
                return b
            if sl == "error":
                b["latest_reason"] = "read_error"
                return b
            sm, bm = _wx_round(pm)
            if sl == "stable":
                last_latest = bl
                if sm in ("stable", "absent"):
                    b["latest"] = bl
                    if sm == "absent":
                        b["meta_reason"] = "meta_missing"
                    else:
                        b["meta"] = bm
                    return b
        if last_latest is None:                         # Gemini-B3：从未取得一轮稳定的 latest
            b["latest_reason"] = "timeout" if timed_out else "unstable"
        else:                                           # 已有稳定的 latest，只是旁注未稳定
            b["latest"], b["meta_reason"] = last_latest, "meta_unreadable"
        return b
    except Exception:
        b.update(latest=None, latest_reason="read_error", meta=None, meta_reason=None)
        return b


def wx_unconfigured() -> dict:
    return dict(configured=False, latest=None, latest_reason="missing", meta=None, meta_reason="meta_missing",
                registered=None)


class _Bad(Exception):
    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


def _fin(x):
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def _fin_n(x):
    return x is None or _fin(x)


def _int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def _date_ok(x):
    if not (isinstance(x, str) and DATE_RX.match(x)):
        return False
    try:
        dt.date.fromisoformat(x)
    except ValueError:
        return False
    return True


def _need(ok, reason="field_invalid"):
    if not ok:
        raise _Bad(reason)


def _has(d, keys):
    _need(isinstance(d, dict) and all(k in d for k in keys))


def _unit_proj(U) -> dict:
    """3.2 单元字段：白名单逐个取值，类型核对；Gemini-B2 一致性（比例 > 0 ⇒ 站上，< 0 ⇒ 未站上，= 0 不判）。"""
    _has(U, ["unit", "name", "date", "close", "temperature"])
    T = U["temperature"]
    _has(T, ["score", "change_5d", "above_ma50", "above_ma200", "pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d"])
    _need(isinstance(U["name"], str) and _date_ok(U["date"]) and _fin(U["close"]))
    _need(_int(T["score"]) and -4 <= T["score"] <= 4)
    _need(T["change_5d"] is None or _int(T["change_5d"]))
    for k in ("above_ma50", "above_ma200"):
        _need(isinstance(T[k], bool))
    for k in ("pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d"):
        _need(_fin(T[k]))
    for n in ("50", "200"):
        p, a = T[f"pct_vs_ma{n}"], T[f"above_ma{n}"]
        _need(not (p > 0 and a is not True) and not (p < 0 and a is not False))
    return dict(unit=U["unit"], name=U["name"], date=U["date"], close=U["close"], temp_score=T["score"],
                temp_change_5d=T["change_5d"], above_ma50=T["above_ma50"], above_ma200=T["above_ma200"],
                pct_vs_ma50=T["pct_vs_ma50"], pct_vs_ma200=T["pct_vs_ma200"], ret_22d=T["ret_22d"],
                drawdown_252d=T["drawdown_252d"])


def _market_proj(M, units) -> dict:
    _has(M, SECTOR_MARKET_KEYS)
    _need(_int(M["sectors_total"]) and M["sectors_total"] == 9)
    by = {u["unit"]: u for u in units}
    for n in ("50", "200"):
        c = M[f"sectors_above_ma{n}"]
        _need(_int(c) and 0 <= c <= 9)
        _need(c == sum(1 for s in SECTORS9 if by[s][f"above_ma{n}"]))      # 只作一致性核对，不替换原值
    _need(_fin(M["vix"]) and _fin_n(M["vix3m"]) and _fin_n(M["vix_term"]) and _date_ok(M["vix_date"]))
    _need(_fin_n(M["hy_oas"]) and _fin_n(M["ig_oas"]) and (M["credit_date"] is None or _date_ok(M["credit_date"])))
    return {k: None if k in ("hy_oas", "ig_oas") else M[k] for k in SECTOR_MARKET_KEYS}


def _meta_ok(m) -> bool:
    return (isinstance(m, dict) and sorted(m) == sorted(META_KEYS) and m["schema"] == WX_META_SCHEMA
            and m["status"] == "complete" and isinstance(m["run_id"], str) and bool(m["run_id"])
            and all(isinstance(m[k], str) and bool(HEX64_RX.match(m[k])) for k in ("latest_sha256", "params_sha256", "code_sha256"))
            and _int(m["log_appended_rows"]) and m["log_appended_rows"] >= 0)


def _eligibility(L, model, lb: bytes, b: dict):
    """3.3 判定顺序（第一条命中即定）。返回 (status, reason)。"""
    if b.get("meta_reason"):
        return "unqualified", b["meta_reason"]
    try:
        m = json.loads(b["meta"].decode("utf-8"))
    except Exception:
        return "unqualified", "meta_unreadable"
    if not _meta_ok(m):
        return "unqualified", "meta_invalid"
    if m["latest_sha256"] != hashlib.sha256(lb).hexdigest():
        return "unqualified", "meta_stale"
    reg = b.get("registered")
    if not (isinstance(reg, str) and HEX64_RX.match(reg)) or m["params_sha256"] != reg:
        return "unqualified", "params_unregistered"
    if L["version"] != WX_SIGNED_VERSION:
        return "unqualified", "version_mismatch"
    if model == MODEL_CANDIDATE:
        return "candidate", None
    if model == MODEL_DEGRADED:
        return "degraded", "vix_missing_degraded"
    return "unqualified", "model_unknown"


def _unavailable(reason, lb=None) -> dict:
    return dict(schema=SECTORS_SCHEMA, available=False, reason=reason,
                source_sha256=None if lb is None else hashlib.sha256(lb).hexdigest())


def project_sectors(b: dict) -> dict:
    """3.1–3.3：由绑定字节投影 sectors 对象（白名单逐字段；不重算、不重新舍入）。"""
    if b.get("latest_reason"):
        return _unavailable(b["latest_reason"])
    lb = b["latest"]
    if len(lb) == 0:
        return _unavailable("empty", lb)
    try:
        L = json.loads(lb.decode("utf-8"))
    except Exception:
        return _unavailable("json_error", lb)
    if not isinstance(L, dict) or L.get("schema") != WX_LATEST_SCHEMA:
        return _unavailable("schema_mismatch", lb)
    try:
        raw = L.get("units")
        _need(isinstance(raw, list) and len(raw) == 13 and all(isinstance(u, dict) and isinstance(u.get("unit"), str)
                                                                 for u in raw), "units_invalid")
        names = [u["unit"] for u in raw]
        _need(len(set(names)) == 13 and set(names) == set(SECTOR_UNITS), "units_invalid")
        by = {u["unit"]: u for u in raw}
        units = [_unit_proj(by[u]) for u in SECTOR_UNITS]
        _need(isinstance(L.get("version"), str) and bool(L["version"]))
        _need(_date_ok(L.get("model_train_end")) and _date_ok(L.get("as_of")))
        dth = L.get("data_through")
        _need(isinstance(dth, dict) and set(dth) == set(SECTOR_UNITS) and all(_date_ok(v) for v in dth.values()))
        market = _market_proj(L.get("market"), units)
        spy = by["SPY"]
        st = spy.get("storm")
        _has(st, ["level", "vol20_forecast", "vol_now_22d", "vol_normal_1y", "ratio_vs_normal", "model"])
        _need(all(_fin(st[k]) for k in ("vol20_forecast", "vol_now_22d", "vol_normal_1y", "ratio_vs_normal")))
        _need(st["level"] in WIND_LEVELS and isinstance(st["model"], str))
    except _Bad as e:
        return _unavailable(e.reason, lb)
    status, reason = _eligibility(L, st["model"], lb, b)
    fc = dict(status=status, reason=reason, date=spy["date"], vol_now_22d=st["vol_now_22d"],
              vol_normal_1y=st["vol_normal_1y"])
    if status == "candidate":                          # 除 candidate 外，四个预报字段一律不发布
        fc.update(level=st["level"], vol20_forecast=st["vol20_forecast"], ratio_vs_normal=st["ratio_vs_normal"],
                  model=st["model"])
    return dict(schema=SECTORS_SCHEMA, available=True, reason=None, source_sha256=hashlib.sha256(lb).hexdigest(),
                as_of=L["as_of"], model_version=L["version"], model_train_end=L["model_train_end"],
                data_through={u: dth[u] for u in SECTOR_UNITS}, forecast=fc, market=market, units=units)


def check_sectors_keys(s):
    """6.6①：键集合恰等于第 3 节白名单（结构化检查，不靠子串）。不符 → 停止发布。"""
    def need(ok, what):
        if not ok:
            raise Refuse(f"sectors.json 键集合不在白名单内：{what}")
    need(isinstance(s, dict) and s.get("schema") == SECTORS_SCHEMA and isinstance(s.get("available"), bool), "顶层")
    if not s["available"]:
        need(sorted(s) == sorted(SECTORS_TOP_UNAVAIL) and s["reason"] in REASON_TEXT, "不可用顶层")
        return
    need(sorted(s) == sorted(SECTORS_TOP_AVAIL) and s["reason"] is None, "顶层")
    need(isinstance(s["data_through"], dict) and sorted(s["data_through"]) == sorted(SECTOR_UNITS), "data_through")
    need(isinstance(s["market"], dict) and sorted(s["market"]) == sorted(SECTOR_MARKET_KEYS), "market")
    need(s["market"]["hy_oas"] is None and s["market"]["ig_oas"] is None, "信用利差必须为空")
    need(isinstance(s["units"], list) and [u.get("unit") if isinstance(u, dict) else None for u in s["units"]] == SECTOR_UNITS, "units")
    for u in s["units"]:
        need(sorted(u) == sorted(SECTOR_UNIT_KEYS), f"units.{u.get('unit')}")
    f = s["forecast"]
    need(isinstance(f, dict) and f.get("status") in ("candidate", "degraded", "unqualified"), "forecast")
    want = FORECAST_CAND_KEYS if f["status"] == "candidate" else FORECAST_BASE_KEYS
    need(sorted(f) == sorted(want), "forecast")
    need((f["reason"] is None) == (f["status"] == "candidate") and (f["reason"] is None or f["reason"] in REASON_TEXT), "forecast.reason")


def sectors_bytes(s) -> bytes:
    return (json.dumps(s, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def _pct1(x) -> str:
    """比例 → 一位小数百分数（不含 %）。W3-I01：与页面 web/src/sectors.js 的 pct1 为同一算法——
    v = x*100（float64）；取 v 的最短往返十进制字符串；对该十进制字符串做一位小数半偶舍入；-0.0 记为 0.0。
    共用向量：web_build/tests/fixtures/pct1_vectors.json。"""
    t = format(decimal.Decimal(repr(float(x) * 100)).quantize(decimal.Decimal("0.1"), rounding=decimal.ROUND_HALF_EVEN), "f")
    return "0.0" if t == "-0.0" else t


def sector_lines(s, configured: bool) -> list[str]:
    """4.5 两段固定模板（Gemini-S1）。未配置 wx 时不加段落（第 5 节兼容，见实现说明问题清单）。"""
    if not configured:
        return []
    if not s["available"]:
        return [f"行业数据暂不可用（{REASON_TEXT[s['reason']]}）。"]
    m, by = s["market"], {u["unit"]: u for u in s["units"]}
    aligned = len({by[u]["date"] for u in SECTORS9}) == 1      # 只比较日期是否相同，不重算个数（4.3）
    temps = "；".join(f"{u} {by[u]['temp_score']}（{by[u]['date']}）" for u in SECTOR_UNITS)
    l1 = (f"行业现状（观察，自身历史分位，非预测）：9 个行业中 {m['sectors_above_ma200']} 个站上 200 日线、"
          f"{m['sectors_above_ma50']} 个站上 50 日线{'' if aligned else '，按各行业列示日期（日期不齐）'}。"
          f"温度（−4 极冷…+4 极热）：{temps}。")
    f = s["forecast"]
    if f["status"] == "candidate":
        l2 = (f"SPY 风力（候选预报，已观察留出期上的检验，不是盲测）：{f['level']}；未来 20 日年化波动预报 "
              f"{_pct1(f['vol20_forecast'])}%，过去一年常态 {_pct1(f['vol_normal_1y'])}%，记录日 {f['date']}。")
    else:
        l2 = (f"SPY 风力预报今日不可用（{REASON_TEXT[f['reason']]}）。观察：近 22 日年化波动 {_pct1(f['vol_now_22d'])}%，"
              f"过去一年常态 {_pct1(f['vol_normal_1y'])}%，记录日 {f['date']}。")
    return [l1, l2]


def bound_sectors(src) -> tuple[dict, bool]:
    """由绑定（src["wx"]）得到 (sectors 对象, 是否配置了 wx)。生成与回读共用。"""
    wb = src.get("wx") or wx_unconfigured()
    s = project_sectors(wb)
    check_sectors_keys(s)
    return s, bool(wb.get("configured"))


# ---------------------------------------------------------------- T04 附注 D：13 单元 60 日走势（附注 D v3 §4，发起人 2026-11-02 签发）
# 第三个可选输入：wx 正式目录的 history60.json（tools/wx_job.py 写出，单文件）。在 stocks 快照之后做独立快照
# （最多 3 轮、独立的 60 秒单调时钟），一次绑定（src["history60"]）；投影、版本与回读只用绑定字节（含已绑定的 wx 字节）。
SECTORS_HISTORY_SCHEMA = "mw-sectors-history/1"
WX_HISTORY60_SCHEMA = "wx-history60/1"
HISTORY60_FILE = "history60.json"
HISTORY60_ROUNDS = 3                                  # §4：独立的最多 3 轮
HISTORY60_BUDGET_S = 60.0                             # §4：独立的 60 秒总时限，与 sectors / stocks 互不挤占
HISTORY60_ROUND_WAIT_S = WX_ROUND_WAIT_S
HISTORY60_MAX_ROWS = 60
HISTORY_ROW_KEYS = ["date", "close", "temp"]
HISTORY60_KEYS = ["schema", "as_of", "source_latest_sha256", "units"]
HISTORY_TOP_AVAIL = ["schema", "available", "as_of", "source_sha256", "latest_sha256", "units"]
HISTORY_TOP_UNAVAIL = ["schema", "available", "reason", "source_sha256"]
# §4 reason 闭集：T04 §3.1 的 9 项 + 3 项
HISTORY_REASONS = ["missing", "unstable", "timeout", "read_error", "empty", "json_error", "schema_mismatch",
                   "field_invalid", "units_invalid", "as_of_mismatch", "latest_sha_mismatch", "latest_unavailable"]


def _h60_copy(path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _h60_round(path):
    """单文件一轮：前指纹 → 副本 → 后指纹（同 _wx_round，副本函数独立以便核对）。"""
    try:
        f1 = _wx_fingerprint(path)
        if f1 is None:
            return ("absent", None) if _wx_fingerprint(path) is None else ("unstable", None)
        b = _h60_copy(path)
        f2 = _wx_fingerprint(path)
    except Exception:
        return ("error", None)
    if f2 == f1 and len(b) == f1[0] and hashlib.sha256(b).hexdigest() == f1[2]:
        return ("stable", b)
    return ("unstable", None)


def history60_unconfigured() -> dict:
    return dict(configured=False, data=None, reason="missing")


def history60_snapshot(cfg) -> dict:
    """§4 独立快照：单文件，前后指纹一致且副本哈希相同才算稳定；最多 3 轮，本函数自己的 60 秒单调时钟。
    返回绑定 history60_bound（只含字节与失败原因；之后不再访问活动文件）。"""
    b = dict(configured=bool(cfg.wx_data_dir), data=None, reason=None)
    if not cfg.wx_data_dir:
        b["reason"] = "missing"
        return b
    try:
        p = os.path.join(cfg.wx_data_dir, HISTORY60_FILE)
        deadline = cfg.monotonic() + HISTORY60_BUDGET_S
        timed_out = False
        for i in range(HISTORY60_ROUNDS):
            if i:
                cfg.sleep(min(HISTORY60_ROUND_WAIT_S, max(0.0, deadline - cfg.monotonic())))
            if cfg.monotonic() >= deadline:
                timed_out = True
                break
            st, data = _h60_round(p)
            if st == "absent":
                b["reason"] = "missing"
                return b
            if st == "error":
                b["reason"] = "read_error"
                return b
            if st == "stable":
                b["data"] = data
                return b
        b["reason"] = "timeout" if timed_out else "unstable"
        return b
    except Exception:
        b.update(data=None, reason="read_error")
        return b


def _h_unavailable(reason, hb=None) -> dict:
    return dict(schema=SECTORS_HISTORY_SCHEMA, available=False, reason=reason,
                source_sha256=None if hb is None else hashlib.sha256(hb).hexdigest())


def _no_constant(name):
    raise ValueError(f"非标准 JSON 常量 {name}")


def _h_row_ok(r, as_of) -> bool:
    return (isinstance(r, dict) and sorted(r) == sorted(HISTORY_ROW_KEYS) and _date_ok(r["date"]) and r["date"] <= as_of
            and (r["close"] is None or (_fin(r["close"]) and r["close"] > 0))
            and (r["temp"] is None or (_int(r["temp"]) and -4 <= r["temp"] <= 4)))


def project_sectors_history(hb: dict, wb: dict) -> dict:
    """§4：由绑定字节投影 sectors_history 对象。原因按固定顺序取第一个命中：① 未配置 wx → missing；
    ② 绑定的 sectors 不可用 → latest_unavailable；③ 快照问题；④ schema_mismatch；⑤ units_invalid；⑥ field_invalid；
    ⑦ as_of_mismatch；⑧ latest_sha_mismatch。不可用时只含四键，不保留旧序列。"""
    if not wb.get("configured"):
        return _h_unavailable("missing")
    data = hb.get("data")
    sec = project_sectors(wb)
    if not sec["available"]:
        return _h_unavailable("latest_unavailable", data)
    if hb.get("reason"):
        return _h_unavailable(hb["reason"])
    if len(data) == 0:
        return _h_unavailable("empty", data)
    try:
        H = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except Exception:
        return _h_unavailable("json_error", data)
    if not isinstance(H, dict) or H.get("schema") != WX_HISTORY60_SCHEMA:
        return _h_unavailable("schema_mismatch", data)
    U = H.get("units")
    if not (isinstance(U, dict) and sorted(U) == sorted(SECTOR_UNITS)):
        return _h_unavailable("units_invalid", data)
    as_of = H.get("as_of")
    if not (sorted(H) == sorted(HISTORY60_KEYS) and _date_ok(as_of) and isinstance(H["source_latest_sha256"], str)
            and HEX64_RX.match(H["source_latest_sha256"])
            and all(isinstance(U[u], list) and len(U[u]) <= HISTORY60_MAX_ROWS and all(_h_row_ok(r, as_of) for r in U[u])
                    and all(a["date"] < b["date"] for a, b in zip(U[u], U[u][1:])) for u in SECTOR_UNITS)):
        return _h_unavailable("field_invalid", data)
    if as_of != sec["as_of"]:
        return _h_unavailable("as_of_mismatch", data)
    if H["source_latest_sha256"] != sec["source_sha256"]:
        return _h_unavailable("latest_sha_mismatch", data)
    units = {u: [dict(date=r["date"], close=r["close"], temp=r["temp"]) for r in U[u]] for u in SECTOR_UNITS}
    return dict(schema=SECTORS_HISTORY_SCHEMA, available=True, as_of=as_of, source_sha256=hashlib.sha256(data).hexdigest(),
                latest_sha256=H["source_latest_sha256"], units=units)


def check_sectors_history_keys(s):
    """§4、§6.6①：键集合恰等于白名单（结构化检查）。不符 → 停止发布。"""
    def need(ok, what):
        if not ok:
            raise Refuse(f"sectors_history.json 键集合不在白名单内：{what}")
    need(isinstance(s, dict) and s.get("schema") == SECTORS_HISTORY_SCHEMA and isinstance(s.get("available"), bool), "顶层")
    if not s["available"]:
        need(sorted(s) == sorted(HISTORY_TOP_UNAVAIL) and s["reason"] in HISTORY_REASONS, "不可用顶层")
        return
    need(sorted(s) == sorted(HISTORY_TOP_AVAIL), "顶层")
    need(isinstance(s["units"], dict) and sorted(s["units"]) == sorted(SECTOR_UNITS), "units")
    for u, rows in s["units"].items():
        need(isinstance(rows, list) and len(rows) <= HISTORY60_MAX_ROWS
             and all(isinstance(r, dict) and sorted(r) == sorted(HISTORY_ROW_KEYS) for r in rows), f"units.{u}")


def sectors_history_bytes(s) -> bytes:
    return (json.dumps(s, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def bound_sectors_history(src) -> dict:
    """由绑定（src["history60"]、src["wx"]）得到 sectors_history 对象。生成与回读共用。"""
    s = project_sectors_history(src.get("history60") or history60_unconfigured(), src.get("wx") or wx_unconfigured())
    check_sectors_history_keys(s)
    return s


# ---------------------------------------------------------------- T05 个股现状（设计 T05 v1.4 第 4–6 节，发起人 2026-10-31 签发）
# 第二个可选输入：stocks 正式目录的 stocks_latest.json（tools/stocks_job.py 写出，单文件）。在 wx 快照之后做独立快照
# （最多 3 轮、独立的 60 秒单调时钟），一次绑定（src["stocks"]，含同时读入的池文件字节）；投影、摘要、版本与回读
# 只用绑定字节。sector_temp / sector_temp_date 由已绑定的 wx 投影注入（不来自 stocks_latest.json）。
STOCKS_SCHEMA = "mw-stocks/2"
STOCKS_LATEST_SCHEMA = "mw-stocks-latest/2"
STOCKS_FILE = "stocks_latest.json"
STOCKS_ROUNDS = 3                                     # 第 6 节：独立的最多 3 轮
STOCKS_BUDGET_S = 60.0                                # 第 6 节：独立的 60 秒总时限，与 sectors 互不挤占
STOCKS_ROUND_WAIT_S = WX_ROUND_WAIT_S
STOCKS_DEFAULT_UNIVERSE_DIR = os.path.join(os.path.dirname(HERE), "stocks")
STOCK_SECTORS = ["信息技术", "金融", "医疗保健", "可选消费", "工业", "必需消费", "能源", "公用事业", "原材料", "通信服务", "房地产"]
UNIVERSE_VERSION_RX = re.compile(r"^v[0-9]+$")
# 原因短句：沿用 T04 的 REASON_TEXT（"行业数据"改称"个股数据"），新增 universe_invalid；页面 web/src/stocks.js 与此逐字一致
STOCKS_REASONS = ["missing", "unstable", "timeout", "read_error", "empty", "json_error", "schema_mismatch",
                  "field_invalid", "universe_invalid"]
STOCKS_REASON_TEXT = {k: REASON_TEXT[k].replace("行业数据", "个股数据") for k in STOCKS_REASONS[:-1]}
STOCKS_REASON_TEXT["universe_invalid"] = "股票池与签发登记不符，或个股数据与股票池不一致"
STOCK_IN_KEYS = ["ticker", "name", "gics_sector", "sector_etf", "status", "status_date", "date", "close", "temp_score", "temp_window_n",
                 "temp_change_5d", "above_ma50", "above_ma200", "pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d",
                 "beta_spy", "beta_sector"]
STOCK_KEYS = STOCK_IN_KEYS + ["sector_temp", "sector_temp_date"]
STOCK_NULL_NOT_OK = STOCK_IN_KEYS[6:]                 # 从 date 到 beta_sector（sector_temp* 由注入规则保证为 null）
STOCKS_TOP_AVAIL = ["schema", "available", "reason", "source_sha256", "universe_version", "corporate_actions_sha256",
                    "universe_sha256", "d_ref", "as_of", "summary", "stocks"]
STOCKS_TOP_UNAVAIL = ["schema", "available", "reason", "source_sha256"]
STOCK_COUNT_KEYS = ["n_total", "n_ok", "n_above_ma50", "n_above_ma200"]
STOCKS_SUMMARY_KEYS = STOCK_COUNT_KEYS + ["dates_mixed", "by_sector"]
POOL_COLUMNS = ["ticker", "name", "gics_sector", "sector_etf", "added_date", "status", "status_date", "approval_ref"]


def _stocks_copy(path) -> bytes:
    with open(path, "rb") as f:
        return f.read()


def _stocks_round(path):
    """单文件一轮：前指纹 → 副本 → 后指纹（同 _wx_round，副本函数独立以便核对）。"""
    try:
        f1 = _wx_fingerprint(path)
        if f1 is None:
            return ("absent", None) if _wx_fingerprint(path) is None else ("unstable", None)
        b = _stocks_copy(path)
        f2 = _wx_fingerprint(path)
    except Exception:
        return ("error", None)
    if f2 == f1 and len(b) == f1[0] and hashlib.sha256(b).hexdigest() == f1[2]:
        return ("stable", b)
    return ("unstable", None)


def _pool_for(cfg, latest_bytes):
    """与 stocks_latest.json 同时读入其声明版本的池文件字节（只读、一次）；版本号不合规或文件不存在 → None。"""
    try:
        v = json.loads(latest_bytes.decode("utf-8")).get("universe_version")
        if not (isinstance(v, str) and UNIVERSE_VERSION_RX.match(v)):
            return None
        with open(os.path.join(cfg.stocks_universe_dir, f"universe_{v}.csv"), "rb") as f:
            return f.read()
    except Exception:
        return None


def stocks_unconfigured() -> dict:
    return dict(configured=False, latest=None, reason="missing", pool=None, reg_universe=None, reg_ca=None)


def stocks_snapshot(cfg) -> dict:
    """第 6 节独立快照：单文件，前后指纹一致且副本哈希相同才算稳定；最多 3 轮，本函数自己的 60 秒单调时钟。
    返回绑定 stocks_bound（只含字节、池文件字节、登记值与失败原因；之后不再访问活动文件）。"""
    b = dict(configured=bool(cfg.stocks_data_dir), latest=None, reason=None, pool=None,
             reg_universe=cfg.stocks_registered_universe, reg_ca=cfg.stocks_registered_ca)
    if not cfg.stocks_data_dir:
        b["reason"] = "missing"
        return b
    try:
        p = os.path.join(cfg.stocks_data_dir, STOCKS_FILE)
        deadline = cfg.monotonic() + STOCKS_BUDGET_S
        timed_out = False
        for i in range(STOCKS_ROUNDS):
            if i:
                cfg.sleep(min(STOCKS_ROUND_WAIT_S, max(0.0, deadline - cfg.monotonic())))
            if cfg.monotonic() >= deadline:
                timed_out = True
                break
            st, data = _stocks_round(p)
            if st == "absent":
                b["reason"] = "missing"
                return b
            if st == "error":
                b["reason"] = "read_error"
                return b
            if st == "stable":
                b["latest"], b["pool"] = data, _pool_for(cfg, data)
                return b
        b["reason"] = "timeout" if timed_out else "unstable"
        return b
    except Exception:
        b.update(latest=None, pool=None, reason="read_error")
        return b


def _s_unavailable(reason, lb=None) -> dict:
    return dict(schema=STOCKS_SCHEMA, available=False, reason=reason,
                source_sha256=None if lb is None else hashlib.sha256(lb).hexdigest())


def _parse_pool(pb: bytes):
    """池文件（只为核对集合、属性与退市规则；字段按字符串读取，"null" → None）。不合规 → _Bad(universe_invalid)。"""
    try:
        rows = list(csv.reader(io.StringIO(pb.decode("utf-8"), newline="")))
    except Exception:
        raise _Bad("universe_invalid")
    _need(bool(rows) and rows[0] == POOL_COLUMNS and len(rows) > 1, "universe_invalid")
    out = []
    for r in rows[1:]:
        _need(len(r) == len(POOL_COLUMNS), "universe_invalid")
        d = dict(zip(POOL_COLUMNS, r))
        d["sector_etf"] = None if d["sector_etf"] == "null" else d["sector_etf"]
        _need(d["status"] in ("active", "delisted") and _date_ok(d["status_date"]) and bool(d["ticker"]), "universe_invalid")
        out.append(d)
    _need(len({d["ticker"] for d in out}) == len(out), "universe_invalid")
    return out


def _stock_entry_ok(x):
    """4.2 单条类型与单元内一致性（field_invalid）。"""
    _has(x, STOCK_IN_KEYS)
    _need(all(isinstance(x[k], str) and bool(x[k]) for k in ("ticker", "name", "gics_sector")))
    _need(x["sector_etf"] is None or (isinstance(x["sector_etf"], str) and bool(x["sector_etf"])))
    st = x["status"]
    _need(st in ("ok", "stale", "delisted"))
    if st != "ok":
        _need(all(x[k] is None for k in STOCK_NULL_NOT_OK))
        _need(_date_ok(x["status_date"]) if st == "delisted" else x["status_date"] is None)
        return
    _need(x["status_date"] is None and _date_ok(x["date"]) and _fin(x["close"]) and x["close"] > 0)
    _need(x["temp_score"] is None or (_int(x["temp_score"]) and -4 <= x["temp_score"] <= 4))
    _need(x["temp_change_5d"] is None or _int(x["temp_change_5d"]))
    _need(x["temp_score"] is not None or x["temp_change_5d"] is None)
    n = x["temp_window_n"]
    _need(type(n) is int and 0 <= n <= 756)
    _need(n < 756 if x["temp_score"] is None else n >= 252)
    for k in ("pct_vs_ma50", "pct_vs_ma200", "ret_22d", "drawdown_252d", "beta_spy", "beta_sector"):
        _need(_fin_n(x[k]))
    for n in ("50", "200"):
        a, p = x[f"above_ma{n}"], x[f"pct_vs_ma{n}"]
        _need(a is None or isinstance(a, bool))
        _need((a is None) == (p is None))
        if p is not None:
            _need(not (p > 0 and a is not True) and not (p < 0 and a is not False))
    _need(x["sector_etf"] is not None or x["beta_sector"] is None)


def _stock_counts(items):
    ok = [x for x in items if x["status"] == "ok"]
    return dict(n_total=len(items), n_ok=len(ok), n_above_ma50=sum(x["above_ma50"] is True for x in ok),
                n_above_ma200=sum(x["above_ma200"] is True for x in ok))


def stocks_summary(items) -> dict:
    sm = _stock_counts(items)
    sm["dates_mixed"] = len({x["date"] for x in items if x["status"] == "ok"}) > 1
    sm["by_sector"] = [dict(gics_sector=g, **_stock_counts([x for x in items if x["gics_sector"] == g]))
                       for g in STOCK_SECTORS]
    return sm


def _stocks_as_of(items):
    ds = [x["date"] for x in items if x["status"] == "ok"]
    top = max(ds.count(d) for d in ds)
    return max(d for d in set(ds) if ds.count(d) == top)


def valid_breadth(rows, stocks):
    sm = stocks["summary"]
    if not isinstance(rows, list) or not rows or sm["dates_mixed"] or stocks["as_of"] != stocks["d_ref"]:
        return False
    keys = {"date", "n_valid_ma50", "n_valid_ma200", "n_above_ma50", "n_above_ma200"}
    previous = ""
    for i, row in enumerate(rows):
        if not isinstance(row, dict) or set(row) != keys or not _date_ok(row["date"]) or row["date"] <= previous:
            return False
        previous = row["date"]
        for n in (50, 200):
            above, valid = row[f"n_above_ma{n}"], row[f"n_valid_ma{n}"]
            if type(above) is not int or type(valid) is not int or not 0 <= above <= valid <= sm["n_total"]:
                return False
            if i == 0 and valid < 95:
                return False
            if i == len(rows) - 1 and (valid != sm["n_ok"] or above != sm[f"n_above_ma{n}"]):
                return False
    return previous == stocks["as_of"]


def project_stocks(sb: dict, wb: dict) -> dict:
    """4.1–4.3：由绑定字节投影 stocks 对象（白名单逐字段；不重算、不重新舍入）；sector_temp* 由绑定的 wx 投影注入。"""
    if sb.get("reason"):
        return _s_unavailable(sb["reason"])
    lb = sb["latest"]
    if len(lb) == 0:
        return _s_unavailable("empty", lb)
    try:
        L = json.loads(lb.decode("utf-8"))
    except Exception:
        return _s_unavailable("json_error", lb)
    if not isinstance(L, dict) or L.get("schema") != STOCKS_LATEST_SCHEMA:
        return _s_unavailable("schema_mismatch", lb)
    try:
        _has(L, ["d_ref", "universe_version", "universe_sha256", "corporate_actions_sha256", "summary", "stocks"])
        _need(_date_ok(L["d_ref"]) and isinstance(L["universe_version"], str)
              and bool(UNIVERSE_VERSION_RX.match(L["universe_version"])))
        _need(all(isinstance(L[k], str) and bool(HEX64_RX.match(L[k])) for k in ("universe_sha256", "corporate_actions_sha256")))
        raw = L["stocks"]
        _need(isinstance(raw, list) and all(isinstance(x, dict) for x in raw))
        for x in raw:
            _stock_entry_ok(x)
        # 登记值只从配置读；池文件原字节须等于登记值；输出自报的哈希须等于登记值（第 2 节、4.1）
        ru, rc, pb = sb.get("reg_universe"), sb.get("reg_ca"), sb.get("pool")
        _need(isinstance(ru, str) and bool(HEX64_RX.match(ru)) and isinstance(rc, str) and bool(HEX64_RX.match(rc)),
              "universe_invalid")
        _need(L["universe_sha256"] == ru and L["corporate_actions_sha256"] == rc, "universe_invalid")
        _need(pb is not None and hashlib.sha256(pb).hexdigest() == ru, "universe_invalid")
        pool = _parse_pool(pb)
        tickers = [x["ticker"] for x in raw]
        _need(len(set(tickers)) == len(tickers) and set(tickers) == {r["ticker"] for r in pool}, "universe_invalid")
        src = {x["ticker"]: x for x in raw}
        d_ref = L["d_ref"]
        for r in pool:                                 # 属性逐项一致；状态按规则核对（ChatGPT R2 B01）
            x = src[r["ticker"]]
            _need((x["name"], x["gics_sector"], x["sector_etf"]) == (r["name"], r["gics_sector"], r["sector_etf"]),
                  "universe_invalid")
            if r["status"] == "delisted" and r["status_date"] <= d_ref:
                _need(x["status"] == "delisted" and x["status_date"] == r["status_date"], "universe_invalid")
            else:
                _need(x["status"] in ("ok", "stale"), "universe_invalid")
        items = [src[r["ticker"]] for r in pool]
        _need(any(x["status"] == "ok" for x in items))                    # n_ok = 0 → field_invalid
        _need(L["summary"] == stocks_summary(items))                     # 汇总与明细逐条重算一致
    except _Bad as e:
        return _s_unavailable(e.reason, lb)
    sec = project_sectors(wb)
    units = {u["unit"]: u for u in sec["units"]} if sec.get("available") else {}
    out = []
    for x in items:
        y = {k: x[k] for k in STOCK_IN_KEYS}
        u = units.get(x["sector_etf"]) if (x["status"] == "ok" and x["sector_etf"] is not None) else None
        y["sector_temp"], y["sector_temp_date"] = (u["temp_score"], u["date"]) if u else (None, None)
        out.append(y)
    result = dict(schema=STOCKS_SCHEMA, available=True, reason=None, source_sha256=hashlib.sha256(lb).hexdigest(),
                universe_version=L["universe_version"], corporate_actions_sha256=L["corporate_actions_sha256"],
                universe_sha256=L["universe_sha256"], d_ref=d_ref, as_of=_stocks_as_of(items),
                summary=stocks_summary(out), stocks=out)
    if valid_breadth(L.get("breadth_history"), result):
        result["breadth_history"] = L["breadth_history"]
    return result


def check_stocks_keys(s):
    """7.5①：键集合恰等于第 4 节白名单（结构化检查，不靠子串）。不符 → 停止发布。"""
    def need(ok, what):
        if not ok:
            raise Refuse(f"stocks.json 键集合不在白名单内：{what}")
    need(isinstance(s, dict) and s.get("schema") == STOCKS_SCHEMA and isinstance(s.get("available"), bool), "顶层")
    if not s["available"]:
        need(sorted(s) == sorted(STOCKS_TOP_UNAVAIL) and s["reason"] in STOCKS_REASON_TEXT, "不可用顶层")
        return
    need(set(s) - {"breadth_history"} == set(STOCKS_TOP_AVAIL) and s["reason"] is None, "顶层")
    if "breadth_history" in s:
        need(valid_breadth(s["breadth_history"], s), "breadth_history")
    sm = s["summary"]
    need(isinstance(sm, dict) and sorted(sm) == sorted(STOCKS_SUMMARY_KEYS), "summary")
    need(isinstance(sm["by_sector"], list) and [x.get("gics_sector") if isinstance(x, dict) else None
                                                 for x in sm["by_sector"]] == STOCK_SECTORS, "by_sector")
    for x in sm["by_sector"]:
        need(sorted(x) == sorted(["gics_sector"] + STOCK_COUNT_KEYS), "by_sector 条目")
    need(isinstance(s["stocks"], list) and all(isinstance(x, dict) and sorted(x) == sorted(STOCK_KEYS)
                                               for x in s["stocks"]), "stocks 条目")


def stocks_bytes(s) -> bytes:
    return (json.dumps(s, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def stock_lines(s) -> list[str]:
    """5.3 一段固定模板（不列 100 行）；不可用时一句。"""
    if not s["available"]:
        return [f"个股数据暂不可用（{STOCKS_REASON_TEXT[s['reason']]}）。"]
    sm = s["summary"]
    tail = "" if sm["n_ok"] == sm["n_total"] else f"（共 {sm['n_total']} 只，{sm['n_total'] - sm['n_ok']} 只停更或退市未计）"
    mixed = "，日期不齐" if sm["dates_mixed"] else ""
    secs = "；".join(f"{x['gics_sector']} {x['n_above_ma200']}/{x['n_ok']}" for x in sm["by_sector"])
    return [f"个股现状（标普 100 签发池，观察，非预测）：池内 {sm['n_ok']} 只中 {sm['n_above_ma200']} 只站上 200 日线、"
            f"{sm['n_above_ma50']} 只站上 50 日线{tail}{mixed}；按行业：{secs}。完整表见 data/stocks.json。"]


def bound_stocks(src) -> dict:
    """由绑定（src["stocks"]、src["wx"]）得到 stocks 对象。生成与回读共用。"""
    s = project_stocks(src.get("stocks") or stocks_unconfigured(), src.get("wx") or wx_unconfigured())
    check_stocks_keys(s)
    return s


# ---------------------------------------------------------------- S19/S20 AI 每日分析与多语言（任务卡 S19 第 8 节、S20 第 5–6 节）
# 第四个可选输入：ai_data_dir/days/日期.json 与可选 i18n/日期.json。一次绑定（src["ai"]）；
# 每一天和每种语言单独跑全部公开扫描，命中只去掉那一天或该日该语言。本节任何异常都只让 ai.json 不可用，不停发整站。
AI_REL = "data/ai.json"
AI_SCHEMA = "mw-ai/1"
AI_DAY_SCHEMA = "mw-ai-day/1"
AI_I18N_SCHEMA = "mw-ai-i18n/1"
AI_I18N_LANGS = ("en", "fr", "ja")
AI_DAYS = 20
AI_SCAN_LIMIT = 60                                     # 最多读取的最新文件数（给损坏或被扫掉的日子留余量）
AI_FILE_LIMIT = 1_000_000


def ai_snapshot(cfg) -> dict:
    d = getattr(cfg, "ai_data_dir", None)
    if d is None or d == "":
        return dict(reason="not_configured", files=[], i18n={})
    if not isinstance(d, str):
        return dict(reason="config_invalid", files=[], i18n={})
    try:
        days = os.path.join(d, "days")
        i18n_dir = os.path.join(d, "i18n")
        if not os.path.isdir(d):
            return dict(reason="missing", files=[], i18n={})
        names = sorted((n for n in os.listdir(days) if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.json", n)),
                       reverse=True) if os.path.isdir(days) else []
        files, i18n = [], {}
        for n in names[:AI_SCAN_LIMIT]:
            try:
                p = os.path.join(days, n)
                if os.path.islink(p) or os.path.getsize(p) > AI_FILE_LIMIT:
                    continue
                with open(p, "rb") as f:
                    files.append((n[:-5], f.read(AI_FILE_LIMIT + 1)))
            except OSError:
                continue
            ip = os.path.join(i18n_dir, n)
            try:
                if os.path.isfile(ip) and not os.path.islink(ip) and os.path.getsize(ip) <= AI_FILE_LIMIT:
                    with open(ip, "rb") as f:
                        raw_i = f.read(AI_FILE_LIMIT + 1)
                    if len(raw_i) <= AI_FILE_LIMIT:
                        i18n[n[:-5]] = raw_i
            except OSError:
                continue
        return dict(reason=None, files=files, i18n=i18n)
    except Exception:                                  # AI 数据的任何问题都不得让整站停发
        return dict(reason="read_error", files=[], i18n={})


def _ai_text(x):
    return isinstance(x, str)


def _ai_opt(x):
    return x is None or isinstance(x, str)


def _ai_list(check):
    return lambda x: isinstance(x, list) and all(check(v) for v in x)


def _ai_obj(**fields):
    return lambda x: isinstance(x, dict) and set(x) == set(fields) and all(f(x[k]) for k, f in fields.items())


def _ai_num(x):
    return x is None or (type(x) in (int, float) and x == x and abs(x) != float("inf"))


_AI_IDS = _ai_list(_ai_text)
_AI_VIEW = _ai_obj(level=_ai_text, reasons=_ai_list(_ai_text), wrong_if=_ai_list(_ai_text))
_AI_TABLE = _ai_obj(columns=_ai_list(_ai_text), rows=_ai_list(_ai_list(_ai_text)))
_AI_PREV = _ai_obj(date=_ai_text, is_previous_session=lambda x: type(x) is bool, one_line=_ai_text,
                   risk_view=_AI_VIEW)
_AI_DAY = dict(
    date=_ai_text, generated_at=_ai_text, model=_ai_text, prompt_sha256=_ai_text,
    package_sha256=_ai_text, one_line=_ai_text, environment=_ai_text, risk_view=_AI_VIEW,
    drivers=_ai_list(_ai_obj(text=_ai_text, source_ids=_AI_IDS)),
    changes=_ai_list(_ai_obj(topic=_ai_text, direction=_ai_text, text=_ai_text)),
    web_quotes=_ai_list(_ai_obj(name=_ai_text, value=_ai_text, change=_ai_opt, date=_ai_text,
                                source_ids=_AI_IDS)),
    observations=_ai_list(_ai_obj(id=_ai_text, from_date=_ai_text, text=_ai_text, item=_ai_opt, op=_ai_opt,
                                  threshold=_ai_num, mode=_ai_text, start_date=_ai_text, due_date=_ai_text,
                                  result=_ai_text, evidence=_ai_text, note=_ai_opt, manual_result=_ai_opt,
                                  source_ids=_AI_IDS)),
    watch=_ai_list(_ai_obj(id=_ai_text, text=_ai_text, item=_ai_opt, op=_ai_opt, threshold=_ai_num,
                           mode=_ai_text, start_date=_ai_text, due_date=_ai_text)),
    events=_ai_list(_ai_obj(date=_ai_text, time_et=_ai_opt, name=_ai_text, source_ids=_AI_IDS)),
    sources=_ai_list(_ai_obj(id=_ai_text, title=_ai_text,
                             url=lambda x: isinstance(x, str) and x.startswith("https://"))),
    gaps=_ai_list(_ai_text),
    system=_ai_obj(record_date=_ai_text, sector_date=_ai_opt, oas_date=_ai_opt, history=_AI_TABLE,
                   thresholds=_AI_TABLE, note=_ai_text, other=_ai_text, units=_AI_TABLE, gaps=_ai_list(_ai_text)),
    prev_ai=lambda x: x is None or _AI_PREV(x),
    lamps=_ai_list(_ai_obj(name=_ai_text, value=lambda x: x is None or type(x) is int)),
    spx_close=_ai_num,
)


def _ai_current(src, rows) -> dict:
    """现行正式数据：{日期: (灯值字典, 标普收盘)}，取法与资料包一致。"""
    out = {r["date"]: ({"L1": r.get("L1"), "L2": r.get("L2"), "L3": r.get("L3")}, r.get("spx_close")) for r in rows}
    return out


def _ai_revised(day, current, display) -> bool:
    lamps, spx = dict(current.get(day["date"], ({}, None))[0]), None
    known = day["date"] in current
    if known:
        spx = current[day["date"]][1]
    if display is not None:
        for r in display["backtest_rows"] + display["rows"]:
            if r["date"] == day["date"]:
                lamps.update({"红灯": r.get("red_display"), "黄灯": r.get("g2"), "W′": r.get("w_prime")})
                if not known and r.get("spx_close") is not None:
                    spx, known = r["spx_close"], True
    if any(x["name"] in lamps and lamps[x["name"]] != x["value"] for x in day["lamps"]):
        return True
    saved = day["spx_close"]
    return known and saved is not None and (spx is None or abs(spx - saved) > 1e-6)


def _ai_secrets(src):
    F = (src.get("wprime") or {}).get("files") or {}
    secrets, plain = set(), []
    for l in _wp_lines(F.get("#main")):
        try:
            secrets.add(str(json.loads(l)["row_hash"]).lower()); plain.append(l)
        except (ValueError, KeyError, TypeError):
            pass
    for l in _wp_lines(F.get("#salts")):
        try:
            secrets.add(str(json.loads(l)["salt_hex"]).lower())
        except (ValueError, KeyError, TypeError):
            pass
    return {h for h in secrets if re.fullmatch(r"[0-9a-f]{64}", h)}, [l for l in plain if l]


def _ai_scan_obj_ok(obj, lits, secrets, plain) -> bool:
    """与整站发布会做的全部公开扫描一致；任一命中返回 False。"""
    b = ai_bytes(obj)
    t = b.decode("utf-8")
    low = t.lower()

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k; yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)

    return not (any(rx.search(t) for rx in SCAN) or any(x in low for x in lits) or any(x in t for x in BANNED_IDS)
                or FORBIDDEN_FIELDS & set(keys(obj)) or any(h in low for h in secrets) or any(l in b for l in plain)
                or site_key_problems(AI_REL, json.loads(t)))


def _ai_scan_ok(day, lits, secrets, plain) -> bool:
    return _ai_scan_obj_ok(dict(schema=AI_SCHEMA, available=True, reason=None, days=[day]), lits, secrets, plain)


def _ai_i18n(date, raw_day, raw_i18n, lits, secrets, plain):
    """核对译文 SHA-256 与结构，对每种语言单独跑全部公开扫描。命中只去掉该日该语言。"""
    if not raw_i18n:
        return None
    try:
        io = json.loads(raw_i18n.decode("utf-8"), parse_constant=_no_constant)
    except Exception:
        return None
    if not (isinstance(io, dict) and io.get("schema") == AI_I18N_SCHEMA and io.get("date") == date
            and io.get("source_sha256") == hashlib.sha256(raw_day).hexdigest()
            and isinstance(io.get("langs"), dict)):
        return None
    out = {}
    for lang in AI_I18N_LANGS:
        entry = io["langs"].get(lang)
        if not (isinstance(entry, dict) and isinstance(entry.get("texts"), dict) and entry["texts"]):
            continue
        texts = entry["texts"]
        if not all(isinstance(k, str) and k and isinstance(v, str) and v.strip() for k, v in texts.items()):
            continue
        probe = dict(schema=AI_SCHEMA, available=True, reason=None, days=[dict(date=date, i18n={lang: texts})])
        if _ai_scan_obj_ok(probe, lits, secrets, plain):
            out[lang] = dict(texts)
    return out or None


# 原始日文件与译文先绑定、扫描，再只处理内存中的公开副本。上一日进入资料包时也复用。
_CREDIT = re.compile(
    r"利差|信用[价價息]差|息差|スプレッド|"
    r"(?<![a-z])OAS(?![a-z])|(?<![a-z])spreads?(?![a-z])|écarts? (?:de crédit|de rendement|HY|IG)", re.I)
# 只遮小数，或带百分号、基点、百分点单位的数。日期、天数、灯的 0/1 不动。
_CREDIT_NUMBER = re.compile(
    r"(?<![\d.,])[+−-]?(?:\d+[.,]\d+(?:\s*(?:[%％]|个?百分点|ポイント|percentage points?|points? de pourcentage|pp))?"
    r"|\d+\s*(?:[%％]|basis points?|bps?(?![a-z])|个?基点|個基點|ベーシスポイント|points? de base|个?百分点))(?!\d)", re.I)
_HIDDEN = dict(zh="（数值不公开）", en="(value not disclosed)", fr="(valeur non publiée)", ja="（数値非公開）")


def hide_credit(text, lang="zh", context=False):
    """按分句处理：只有提到信用利差的分句才遮；整条都在讲信用利差时（context）全条遮。"""
    parts = re.split(r"([。！？!?；;\n]|\.(?!\d))", text)
    return "".join(_CREDIT_NUMBER.sub(_HIDDEN[lang], s) if context or _CREDIT.search(s) else s for s in parts)


def public_ai_day(day):
    system = day.get("system") or {}
    if system:
        system["other"] = re.sub(r"；高收益利差 [^。]*。", "。", system["other"])
        system["gaps"] = [s for s in system["gaps"] if not s.startswith("HY_OAS ")]
        for row in system["thresholds"]["rows"]:
            if len(row) == 7 and row[0] == "G2" and row[1] != "三项须同时满足":
                # 旧表只有舍入后的前值，不能据此反推是否满足。
                if row[2] not in ("满足", "不满足", "缺失"):
                    row[2] = "—"
                row[3:5] = [row[5], "—"]

    # 行情名和数值、观察标准和依据可能分处不同字段，译文按原字段路径绑定。
    contexts = set()
    for group, label in (("web_quotes", "name"), ("changes", "topic"), ("watch", "text"),
                         ("observations", "text")):
        for i, row in enumerate(day.get(group, [])):
            path = f"{group}[{i}]"
            if row.get("item") == "HY_OAS":
                row.update(item=None, op=None, threshold=None)
                contexts.add(path)
            if _CREDIT.search(row[label]) or any(_CREDIT.search(t.get(f"{path}.{label}", ""))
                                                  for t in day.get("i18n", {}).values()):
                contexts.add(path)
            if group == "changes" and _CREDIT.search(row["text"]):      # 每条只讲一项，由利差算出的幅度一并遮
                contexts.add(path)

    def clean(obj, path="", lang="zh"):
        if isinstance(obj, list):
            return [clean(v, f"{path}[{i}]", lang) for i, v in enumerate(obj)]
        if isinstance(obj, dict):
            return {k: clean(v, f"{path}.{k}" if path else k, lang) for k, v in obj.items()}
        if isinstance(obj, str) and path.split(".")[-1] not in ("url", "id", "model", "prompt_sha256", "package_sha256"):
            return hide_credit(obj, lang, path.rpartition(".")[0] in contexts)
        return obj

    for key in day:
        if key == "i18n":
            day[key] = {lang: clean(texts, lang=lang) for lang, texts in day[key].items()}
        else:
            day[key] = clean(day[key], key)


def ai_bytes(doc) -> bytes:
    return (json.dumps(doc, ensure_ascii=False, indent=1, sort_keys=True, allow_nan=False) + "\n").encode("utf-8")


def bound_ai(cfg, src, rows) -> dict:
    """由绑定（src["ai"]）得到 ai.json 对象。生成与回读共用；不抛异常。"""
    ab = src.get("ai") or dict(reason="not_configured", files=[], i18n={})

    def unavailable(reason):
        return dict(schema=AI_SCHEMA, available=False, reason=reason, days=[])

    if ab["reason"]:
        return unavailable(ab["reason"])
    try:
        current = _ai_current(src, rows)
        pd_ = project_display(src, rows, switch_record_date(src.get("switch_state"), rows))
        display = pd_ and pd_["display"]
        lits = _local_paths(cfg)
        secrets, plain = _ai_secrets(src)
        i18n_map = ab.get("i18n") or {}
        days = []
        for date, raw in ab["files"]:
            if len(days) == AI_DAYS:
                break
            try:
                o = json.loads(raw.decode("utf-8"), parse_constant=_no_constant)
                if not (isinstance(o, dict) and o.get("schema") == AI_DAY_SCHEMA and o.get("date") == date
                        and set(o) == {"schema", *_AI_DAY} and all(f(o[k]) for k, f in _AI_DAY.items())):
                    continue
                day = {k: o[k] for k in _AI_DAY}
                day["revised"] = bool(_ai_revised(day, current, display))
                if _ai_scan_ok(day, lits, secrets, plain):
                    trans = _ai_i18n(date, raw, i18n_map.get(date), lits, secrets, plain)
                    if trans:
                        day["i18n"] = trans
                    public_ai_day(day)
                    days.append(day)
            except Exception:                          # 单日问题只去掉那一天
                continue
        if not days:
            return unavailable("field_invalid" if ab["files"] else "empty")
        return dict(schema=AI_SCHEMA, available=True, reason=None, days=days)
    except Exception:
        return unavailable("read_error")


# ---------------------------------------------------------------- 文本（第 4 节；固定句式）
MD_SPECIAL = re.compile(r"([\\`*_{}\[\]()#+\-.!|~>])")


# ---------------------------------------------------------------- W′ 存证材料公开与说明（设计 W换灯_G2替换L4 v7 §5.5、§6、§9）
# 输入：记录器数据目录下 wprime/（`python -m wprime daily` 写出，受控归档）。生成器只读，只公开白名单内的存证材料：
# 每日存证摘要（只含加盐承诺与哈希）、收据、令牌与证书链，放在发布提交的 attest/wprime/ 下，与页面同一提交。
# 主行明文、盐、诊断档、初判档、事故、暖机与上线文件不公开；launch.json 只取上线日填入说明页（不显示任何 W′ 状态）。
# 白名单与 wprime/publish.py 一致（测试核对）；本文件不导入 wprime（只用标准库）。
WPRIME_SUBDIR = "wprime"
WPRIME_PREFIX = "attest/wprime"
WPRIME_LAUNCH_FILE = "launch.json"
WPRIME_LAUNCH_SCHEMA = "mw-wprime-launch/1"
WPRIME_L_PRIME = "2026-11-12"                          # 前瞻起点 L′（预登记 §3）
WPRIME_MAIN_FILE = "wprime_forward.jsonl"              # 只用于泄露扫描，不公开
WPRIME_SALT_FILE = "wprime_salts.jsonl"                # 只用于泄露扫描，不公开
WPRIME_RECEIPT_FILE = "wprime_receipts.csv"
WPRIME_RECEIPT_COLS = ["date", "commit", "attest_hash", "tsa", "gen_time", "tsr_sha256"]
WPRIME_SUMMARY_KEYS = ["code_sha256", "commit", "date", "design_sha256", "prereg_sha256s", "source_payload_hash"]
_WP_DATE = r"\d{4}-\d{2}-\d{2}"
_WP_TAG = r"[a-z0-9]+_\d+"
WPRIME_WHITELIST = [
    re.compile(rf"^{WPRIME_PREFIX}/attest/{_WP_DATE}\.json$"),
    re.compile(rf"^{WPRIME_PREFIX}/{re.escape(WPRIME_RECEIPT_FILE)}$"),
    re.compile(rf"^{WPRIME_PREFIX}/tsa/{_WP_DATE}/{_WP_TAG}(\.tsq|\.tsr|\.verify\.json|_resp_certs\.pem|_chain_used\.pem|_crl\d+\.crl)$"),
]
WPRIME_FORBIDDEN_KEYS = {"G2", "W_prime", "W", "reb60", "mom20", "pull10", "L1", "L2", "L3", "L4", "L5", "L4_payload",
                         "L4_recomputed", "A_prime", "n_prime", "row_hash", "salt_hex", "prev_hash", "hy_obs_date", "upto"}
WPRIME_BINARY = (".tsq", ".tsr", ".crl")               # DER 字节：不做文本正则扫描（仍做泄露字节扫描）
# TSA 材料按 tag 判完成（审查修复 R1 B02）：tsa/<日期>/<tag><后缀>；fwd.tsa.acquire 最后写 <tag>.verify.json
_WP_TSA_FILE = re.compile(rf"^{WPRIME_PREFIX}/tsa/({_WP_DATE})/({_WP_TAG})(\.tsq|\.tsr|\.verify\.json|_resp_certs\.pem|_chain_used\.pem|_crl\d+\.crl)$")
WPRIME_ROUNDS = 3
WPRIME_ROUND_WAIT_S = 1.0
HEX64 = re.compile(r"^[0-9a-f]{64}$")
# 说明页文字（设计 §6 逐字；<上线日> 由生成器从 wprime/launch.json 填入）；web/src/pages/About.vue 逐字一致（测试核对）
WPRIME_NOTE = ("研究另记录一版主预警 W′（以'信用利差反弹'G2 代替 L4，其余规则不变）。前瞻起点为 2026-11-12；"
               "记录自 {D} 起每日计算并存证，此前的日子为补算，之后个别日子也可能缺失。W′ 尚无前瞻成绩，本站不显示其状态；"
               "是否切换主预警将在取得前瞻证据后另行决定。")


def _wp_dir(cfg) -> str:
    return os.path.join(cfg.data_dir, WPRIME_SUBDIR)


def _wp_sources(wdir) -> dict:
    """{名称: 本地路径}。公开候选用公开仓库内的相对路径为名（attest/ 与 tsa/ 下的全部文件都列出，以便白名单拒绝异物）；
    另含 launch.json、主记录、盐、展示启用标志与冻结回测（名称以 '#' 开头，永不公开；主记录与盐用于泄露扫描与
    两级预警展示的投影核对）。"""
    out = {}
    for sub in ("attest", "tsa"):
        root = os.path.join(wdir, sub)
        if os.path.isdir(root):
            for rel in _list_dist(root):
                out[f"{WPRIME_PREFIX}/{sub}/{rel}"] = os.path.join(root, *rel.split("/"))
    for name, fn in (("#launch", WPRIME_LAUNCH_FILE), ("#main", WPRIME_MAIN_FILE), ("#salts", WPRIME_SALT_FILE),
                     ("#switch", WPD_SWITCH_FILE), ("#backtest", WPD_BACKTEST_FILE),   # 两级预警展示：标志与冻结回测
                     ("#rebase", WPD_REBASE_FILE),                     # 补充 B：只读激活路径，从不读 staging
                     (f"{WPRIME_PREFIX}/{WPRIME_RECEIPT_FILE}", WPRIME_RECEIPT_FILE)):
        p = os.path.join(wdir, fn)
        if os.path.exists(p):
            out[name] = p
    return out


def wprime_published(cfg, base) -> list[str]:
    """基线提交（本地最新提交，即已公开或待推前缀）中 attest/wprime/ 下的文件路径。取不到 → 停止发布。"""
    if not base:
        return []
    r = git(cfg, "ls-tree", "-r", "-z", "--name-only", base, "--", f"{WPRIME_PREFIX}/", check=True)
    return sorted(x for x in r.stdout.split("\0") if x)


def wprime_snapshot(cfg, base: str | None = None) -> dict:
    """W′ 文件的一致快照：列举并读入全部文件，再重新列举与指纹核对，相同才用（W′ 写入期间的变化 → 重读，
    最多 WPRIME_ROUNDS 轮，仍不一致 → 放弃当次）。不触碰 W′ 的写锁。目录不存在 → 尚未上线，不公开任何 W′ 材料。
    一致快照只说明两次读取之间没有变化，不说明写入已完成；完成与否由 project_wprime 按完成边界判定（R1 B02）。
    base：基线提交，用于区分"已公开"与"从未公开"的材料（published，与文件字节一次绑定）。"""
    wdir = _wp_dir(cfg)
    if not os.path.isdir(wdir):
        return dict(present=False, files={}, published=[])
    published_rels = wprime_published(cfg, base)
    for k in range(WPRIME_ROUNDS):
        src = _wp_sources(wdir)
        got = {}
        for name, p in src.items():
            if os.path.islink(p) or not os.path.isfile(p):
                raise Refuse(f"W′ 文件不是普通文件：{name}")
            with open(p, "rb") as f:
                got[name] = f.read()
        if _wp_sources(wdir) == src and all(_fp(p) == [len(got[n]), hashlib.sha256(got[n]).hexdigest()]
                                            for n, p in src.items()):
            return dict(present=True, files=got, published=published_rels)
        if k + 1 < WPRIME_ROUNDS:
            cfg.sleep(WPRIME_ROUND_WAIT_S)
    raise Abandon("W′ 文件在读取期间发生变化（W′ 可能正在写入），放弃当次")


def _wp_keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _wp_keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from _wp_keys(v)


def _wp_canon(o) -> bytes:
    return json.dumps(o, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False).encode("utf-8")


def _wp_lines(b):
    """只追加档的完整行（末行不完整的残尾不计）。"""
    if not b:
        return []
    return b.split(b"\n")[:-1]


def _wp_tag_complete(files: dict, date: str, tag: str) -> str | None:
    """一个 tag 的 TSA 材料是否已越过完成边界（R1 B02）。fwd.tsa.acquire 依次写 .tsq → .tsr → 证书 → CRL →
    链 → .verify.json（最后写）。完成 = .verify.json 可完整解析为该 tag 的记录、.tsq 在、记录的 tsr_sha256 与 .tsr
    字节一致（无响应的失败记录则不得有 .tsr）、记录为已保存 CRL 时至少一个 CRL 在。返回未完成原因；完成 → None。"""
    pre = f"{WPRIME_PREFIX}/tsa/{date}/{tag}"
    vb = files.get(pre + ".verify.json")
    if vb is None:
        return "核验记录（.verify.json）尚未写出"
    try:
        rec = json.loads(vb.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "核验记录不完整或无法解析"
    if not isinstance(rec, dict) or rec.get("tag") != tag:
        return "核验记录不属于该 tag"
    if pre + ".tsq" not in files:
        return "缺请求（.tsq）"
    tsr = files.get(pre + ".tsr")
    if "tsr_sha256" in rec:
        if tsr is None:
            return "缺令牌（.tsr）"
        if hashlib.sha256(tsr).hexdigest() != rec["tsr_sha256"]:
            return "令牌字节与核验记录的 tsr_sha256 不符"
    elif tsr is not None:
        return "核验记录没有 tsr_sha256 而令牌存在"
    if rec.get("revocation") == "crl_saved" and not any(re.fullmatch(re.escape(pre) + r"_crl\d+\.crl", n) for n in files):
        return "核验记录称已保存 CRL 但没有 CRL 文件"
    return None


def project_wprime(wb: dict) -> dict:
    """由绑定字节得到 {launch_date, files: {公开相对路径: 字节}, notes}；逐项核对，不合格 → 停止发布（设计 §5.5 白名单与扫描）。
    完成边界（审查修复 R1 B02）：TSA 材料按 tag 判完成，未完成且从未公开 → 本次排除（记日志，完成后下次公开）；
    未完成而已公开 → 停止发布。从未公开的摘要不完整或无法解析 → 放弃当次；已公开的 → 停止发布。"""
    if not wb.get("present"):
        return dict(launch_date=None, files={}, notes=[])
    F = wb["files"]
    published_rels = set(wb.get("published") or [])
    notes = []
    launch_date = None
    if "#launch" in F:
        try:
            L = json.loads(F["#launch"].decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as e:
            raise Refuse(f"W′ launch.json 无法解析：{e}")
        d = L.get("D_launch") if isinstance(L, dict) else None
        if (not isinstance(L, dict) or L.get("schema") != WPRIME_LAUNCH_SCHEMA or L.get("L_prime") != WPRIME_L_PRIME
                or not isinstance(d, str) or not DATE_RX.match(d) or d < WPRIME_L_PRIME):
            raise Refuse("W′ launch.json 的 schema、L′ 或上线日不合规")
        launch_date = d
    pub = {n: b for n, b in F.items() if not n.startswith("#")}
    # 泄露源：主行 row_hash 与明文、盐（十六进制与原始字节）
    secrets_hex, plain = set(), []
    for l in _wp_lines(F.get("#main")):
        try:
            o = json.loads(l)
            secrets_hex.add(str(o["row_hash"]).lower()); plain.append(l)
        except (ValueError, KeyError, TypeError):
            pass
    for l in _wp_lines(F.get("#salts")):
        try:
            secrets_hex.add(str(json.loads(l)["salt_hex"]).lower())
        except (ValueError, KeyError, TypeError):
            pass
    secrets_hex = {h for h in secrets_hex if re.fullmatch(r"[0-9a-f]{64}", h)}
    for rel, b in sorted(pub.items()):                   # 白名单与泄露扫描：全部候选（含未完成的），命中即停发
        if not any(w.match(rel) for w in WPRIME_WHITELIST):
            raise Refuse(f"W′ 公开候选不在白名单内：{rel}")
        low = b.lower()
        if any(h.encode() in low or bytes.fromhex(h) in b for h in secrets_hex):
            raise Refuse(f"W′ 公开候选含未加盐的 row_hash 或盐：{rel}")
        if any(l and l in b for l in plain):
            raise Refuse(f"W′ 公开候选含主行明文：{rel}")
        if rel.endswith(".json"):                        # 可解析的 JSON 不论完成与否都做禁用字段扫描
            try:
                o = json.loads(b.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                o = None
            bad = sorted(set(_wp_keys(o)) & WPRIME_FORBIDDEN_KEYS)
            if bad:
                raise Refuse(f"W′ 公开候选含禁用字段 {bad}：{rel}")
    tags = {}                                            # TSA 完成边界：按 (日期, tag) 分组
    for rel in pub:
        m = _WP_TSA_FILE.match(rel)
        if m:
            tags.setdefault((m.group(1), m.group(2)), []).append(rel)
    for (date, tag), rels in sorted(tags.items()):
        why = _wp_tag_complete(pub, date, tag)
        if why is None:
            continue
        if any(r in published_rels for r in rels):
            raise Refuse(f"W′ 已公开的 TSA 材料不完整（{date} {tag}：{why}）")
        for r in rels:
            del pub[r]
        notes.append(f"W′ TSA 材料未完成，本次不公开（{date} {tag}：{why}）")
    for rel, b in sorted(pub.items()):
        if rel.endswith(".json"):
            try:
                o = json.loads(b.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                if rel.startswith(f"{WPRIME_PREFIX}/attest/") and rel not in published_rels:
                    raise Abandon(f"W′ 存证摘要不完整或无法解析（从未公开，可能正在写入）：{rel}，放弃当次")
                raise Refuse(f"W′ 公开候选 JSON 无法解析：{rel}")
            bad = sorted(set(_wp_keys(o)) & WPRIME_FORBIDDEN_KEYS)
            if bad:
                raise Refuse(f"W′ 公开候选含禁用字段 {bad}：{rel}")
            if rel.startswith(f"{WPRIME_PREFIX}/attest/"):
                date = rel.rsplit("/", 1)[1][:-5]
                ok = (isinstance(o, dict) and sorted(o) == WPRIME_SUMMARY_KEYS and _wp_canon(o) == b and o["date"] == date
                      and all(isinstance(o[k], str) and HEX64.match(o[k]) for k in ("commit", "code_sha256", "design_sha256"))
                      and (o["source_payload_hash"] is None
                           or (isinstance(o["source_payload_hash"], str) and HEX64.match(o["source_payload_hash"])))
                      and isinstance(o["prereg_sha256s"], list) and len(o["prereg_sha256s"]) == 2
                      and all(isinstance(x, str) and HEX64.match(x) for x in o["prereg_sha256s"]))
                if not ok:
                    raise Refuse(f"W′ 存证摘要不符合 schema：{rel}")
        elif rel.endswith(".csv"):
            if not b.endswith(b"\n"):
                raise Abandon("W′ 收据末行不完整（没有换行结尾），放弃当次（由 W′ 下次运行按唯一规则修复）")
            lines = b.split(b"\n")[:-1]
            if not lines or lines[0] != ",".join(WPRIME_RECEIPT_COLS).encode("ascii"):
                raise Refuse("W′ 收据列名不符")
            for l in lines[1:]:
                v = l.decode("utf-8", errors="replace").split(",")
                if (len(v) != len(WPRIME_RECEIPT_COLS) or not DATE_RX.match(v[0]) or not all(HEX64.match(x) for x in (v[1], v[2], v[5]))
                        or not v[3] or not v[4]):
                    raise Refuse("W′ 收据行格式不合规")
    return dict(launch_date=launch_date, files=pub, notes=notes)


def wprime_build_fields(launch_date) -> dict:
    """build.json 的 W′ 字段：只在已上线（launch.json 有效）时出现 wprime_launch_date；未上线时不加字段，
    使未上线时 T03 输出与此前相同（与 T04 6.8、T05 第 6 节"未配置可选输入时只有批准的变化"同一原则）。"""
    return {"wprime_launch_date": launch_date} if launch_date else {}


def wprime_sha(wp: dict) -> str:
    return hashlib.sha256(json.dumps(dict(launch=wp["launch_date"], files={r: hashlib.sha256(b).hexdigest()
                                                                           for r, b in wp["files"].items()}),
                                     sort_keys=True).encode()).hexdigest()


def bound_wprime(src) -> dict:
    return project_wprime(src.get("wprime") or dict(present=False, files={}, published=[]))


def wprime_rels(src) -> list[str]:
    return sorted(bound_wprime(src)["files"])


def all_published(fe, src) -> list[str]:
    switched = bound_switch(src) is not None
    bilingual = switched and src.get("rebase_use") and src.get("wprime_effective_date")
    trend_on = bool((src.get("trend_r") or {}).get("enabled"))
    return (published(fe) + wprime_rels(src) + ([WPD_REL] if switched else [])
            + (V2_TEXT_FILES if bilingual else []) + ([TREND_R_REL] if trend_on else []))


# ---------------------------------------------------------------- 长期趋势 R 试运行展示（V2.2 任务卡 §3、§4、§6）
TREND_R_REL = "data/trend_r.json"
TREND_R_SITE_CLOSES = "site_closes"
TREND_R_SCHEMA = "mw-trend-r/1"
TREND_R_BACKFILL_SCHEMA = "mw-trend-r-backfill/1"
TREND_R_FORMULA_SHA256 = "88c767324dac63a364739b3a83984e2f9844976b41d2c969d35b8eefb8900e7f"
TREND_R_TOP_KEYS = ["backfill_sha256", "degraded", "effective_date", "formula_sha256",
                    "review_date", "rows", "schema", "version"]
TREND_R_ROW_KEYS = ["date", "r", "source"]


def _path_segments_lower(p: str) -> list[str]:
    return [seg.lower() for seg in p.replace("\\", "/").split("/") if seg]


def _has_shadow_test_segment(path: object) -> bool:
    if not isinstance(path, str) or not path or "\x00" in path:
        return False
    try:
        raw_norm = os.path.normpath(os.path.abspath(path))
        real_norm = os.path.normpath(os.path.realpath(path))
    except (ValueError, OSError, TypeError):
        return False
    for cand in (raw_norm, real_norm):
        if "shadow_test" in _path_segments_lower(cand):
            return True
    return False


def _is_in_dir(path: str, root: str) -> bool:
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return rel not in (".", "..") and not rel.startswith(".." + os.sep)


def _default_trend_r_shadow_root(cfg: Cfg) -> str | None:
    """B03：从可信的正式记录器目录（解析真实路径后的父目录）推导唯一的可信 data/shadow/ 根目录。"""
    if not isinstance(getattr(cfg, "data_dir", None), str) or not cfg.data_dir or "\x00" in cfg.data_dir:
        return None
    try:
        real_d = os.path.normpath(os.path.realpath(cfg.data_dir))
    except (ValueError, OSError, TypeError):
        return None
    if os.path.basename(real_d).lower() == "data":
        return os.path.join(real_d, "shadow")
    return os.path.join(os.path.dirname(real_d), "shadow")


def _validate_trend_r_path(path: object, label: str, shadow_root: object = None, cfg: Cfg | None = None) -> tuple[str | None, str | None]:
    """同时校验原始配置路径与解析后真实路径（B03、N02）：
    1. 须为非空且不含 NUL 字节的字符串，禁止自身为符号链接；
    2. 原始路径与真实路径均不得含 shadow_test；
    3. 根目录本身不得为符号链接，且解析后的真实路径必须严格等于由正式记录器目录真实父目录推导出的可信 data/shadow/；
    4. 配置路径与真实路径均须落在该可信根目录内；任何路径解析异常一律捕获并返回校验失败（只降级 R，不阻断主站）。
    """
    try:
        if not isinstance(path, str) or not path or "\x00" in path:
            return None, f"缺少有效的 {label}"
        if _has_shadow_test_segment(path):
            return None, f"严禁读取 shadow_test 影子期测试目录（{label}）"
        if os.path.islink(path):
            return None, f"禁止通过符号链接读取 {label}"
        expected_real_root = _default_trend_r_shadow_root(cfg) if cfg is not None else None
        if not expected_real_root:
            return None, "无法从正式记录器目录确定可信 data/shadow/ 根目录"
        root = shadow_root if shadow_root is not None else expected_real_root
        if not isinstance(root, str) or not root or "\x00" in root:
            return None, "无法确定正式 data/shadow/ 根目录"
        if _has_shadow_test_segment(root):
            return None, "严禁将 shadow_test 用作正式目录"
        raw_root = os.path.normpath(os.path.abspath(root))
        if os.path.islink(raw_root):
            return None, "禁止将符号链接用作正式 data/shadow/ 根目录"
        real_root = os.path.normpath(os.path.realpath(root))
        if real_root != expected_real_root:
            return None, "data/shadow/ 真实路径与正式记录器可信根目录不符"
        for r in (raw_root, real_root):
            segs = _path_segments_lower(r)
            if len(segs) < 2 or segs[-2:] != ["data", "shadow"]:
                return None, "正式目录必须为 data/shadow/"
        raw_abs = os.path.normpath(os.path.abspath(path))
        real_abs = os.path.normpath(os.path.realpath(path))
        if not _is_in_dir(raw_abs, raw_root) or not _is_in_dir(real_abs, real_root):
            return None, f"{label} 越出正式 data/shadow/ 目录"
        return real_abs, None
    except (ValueError, OSError, TypeError):
        return None, f"{label} 路径解析失败"


def check_trend_r_keys(doc: object) -> None:
    """data/trend_r.json 独立发布门白名单校验（V2.2 §3、§6）。"""
    if not isinstance(doc, dict) or sorted(doc.keys()) != TREND_R_TOP_KEYS:
        raise ValueError("trend_r.json 顶层字段不在白名单内")
    if doc["schema"] != TREND_R_SCHEMA:
        raise ValueError("trend_r.json schema 不符")
    if type(doc["degraded"]) is not bool:
        raise ValueError("trend_r.json degraded 须为布尔值")
    if doc["formula_sha256"] != TREND_R_FORMULA_SHA256:
        raise ValueError("trend_r.json formula_sha256 不符")
    if doc["effective_date"] is not None and not _date_ok(doc["effective_date"]):
        raise ValueError("trend_r.json effective_date 格式非法")
    if doc["review_date"] is not None and not _date_ok(doc["review_date"]):
        raise ValueError("trend_r.json review_date 格式非法")
    if doc["backfill_sha256"] is not None and not re.fullmatch(r"[0-9a-f]{64}", str(doc["backfill_sha256"])):
        raise ValueError("trend_r.json backfill_sha256 格式非法")
    if not isinstance(doc["rows"], list):
        raise ValueError("trend_r.json rows 不是列表")
    prev_d = None
    for row in doc["rows"]:
        if not isinstance(row, dict) or sorted(row.keys()) != TREND_R_ROW_KEYS:
            raise ValueError("trend_r.json 行字段不在白名单内")
        d, r_val, src = row["date"], row["r"], row["source"]
        if not _date_ok(d) or (prev_d is not None and d <= prev_d):
            raise ValueError(f"trend_r.json 日期非法或非递增：{d}")
        if r_val is not None and (type(r_val) is not int or r_val not in (0, 1)):
            raise ValueError(f"trend_r.json r 取值非法：{r_val!r}")
        if src not in ("backfill", "forward"):
            raise ValueError(f"trend_r.json source 须为英文枚举 backfill/forward：{src!r}")
        prev_d = d


def _git_has_file(cfg: Cfg, rev: str, rel: str) -> tuple[bool, bool]:
    """用带退出码检查的 git ls-tree 判断文件是否存在，返回 (查询是否成功, 文件是否存在)（B01）。"""
    r = git(cfg, "ls-tree", "--name-only", rev, "--", rel)
    if r.returncode != 0:
        return False, False
    return True, any(line.strip() == rel for line in r.stdout.splitlines())


def _tracked(cfg, base, path):
    if git(cfg, "cat-file", "-e", f"{base}:{path}").returncode == 0:
        return True
    ok, exists = _git_has_file(cfg, base, path)
    if not ok:
        raise Refuse("无法核实基线文件清单")
    return exists


def _find_trend_r_baseline(cfg: Cfg, base: str | None) -> tuple[bytes | None, str | None, str | None]:
    """从已确认发布的提交历史（st['published']）中查找最近一份有效、非降级的 trend_r.json（B01）。

    返回 (prev_bytes, baseline_error, known_review_date)：
    - 使用带退出码检查的 git ls-tree 判断文件是否存在：只有查询成功且明确不存在才继续往前回溯；
    - 任何 git 查询失败或历史 trend_r.json 无法读取/损坏 -> 返回 baseline_error，只降级 R，绝不当作首次发布。
    """
    if not base:
        return None, None, None
    try:
        r = git(cfg, "rev-list", base, "--", TREND_R_REL)
    except Exception as exc:
        return None, f"历史 R 基线查询异常：{type(exc).__name__}", None
    if r.returncode != 0:
        return None, "无法查询已发布提交历史中的 R 基线", None
    commits = [c.strip() for c in r.stdout.splitlines() if c.strip()]
    if not commits:
        return None, None, None
    known_review_date: str | None = None
    for c in commits:
        ok, exists = _git_has_file(cfg, c, TREND_R_REL)
        if not ok:
            return None, f"历史提交 {c[:8]} 的 ls-tree 查询失败，无法确认历史 R 基线", known_review_date
        if not exists:
            # 查询成功且明确不存在该文件（关闭开关后移除），继续向更早提交回溯
            continue
        blob = _run_git(cfg, ("show", f"{c}:{TREND_R_REL}"))
        if blob.returncode != 0:
            return None, f"无法读取历史提交 {c[:8]} 的 trend_r.json", known_review_date
        try:
            doc = json.loads(blob.stdout.decode("utf-8"))
            check_trend_r_keys(doc)
        except (UnicodeDecodeError, ValueError, TypeError):
            return None, f"历史提交 {c[:8]} 的 trend_r.json 损坏或结构非法", known_review_date
        if known_review_date is None and doc.get("review_date"):
            known_review_date = doc["review_date"]
        if doc["degraded"]:
            continue
        return blob.stdout, None, known_review_date
    return None, None, known_review_date


def _pending_has_trend_r_enabled(cfg: Cfg, sha: str) -> bool:
    """B04：检查待推提交是否处于 R 开启状态（build.json.trend_display=True 或含 data/trend_r.json）。"""
    ok_tr, has_tr = _git_has_file(cfg, sha, TREND_R_REL)
    if not ok_tr:
        raise Refuse("待推 R 文件无法核实")
    if has_tr:
        return True
    ok_b, has_b = _git_has_file(cfg, sha, "data/build.json")
    if not ok_b:
        raise Refuse("待推 R 开关无法核实")
    if has_b:
        rb = _run_git(cfg, ("show", f"{sha}:data/build.json"))
        if rb.returncode != 0:
            raise Refuse("待推 R 开关不可读")
        try:
            b_doc = json.loads(rb.stdout.decode("utf-8"))
            if isinstance(b_doc, dict) and b_doc.get("trend_display") is True:
                return True
        except (UnicodeDecodeError, ValueError):
            raise Refuse("待推 R 开关不可读")
    return False


def base_trend_r_sig(cfg: Cfg, base: str | None) -> tuple[bool | None, str | None]:
    """读取基线提交的 (trend_display, trend_r_content_sha)，用于发布器在主站 version 不变时判定 R 是否变化（B02）。"""
    if not base:
        return None, None
    b_disp = None
    if _tracked(cfg, base, "data/build.json"):
        rb = _run_git(cfg, ("show", f"{base}:data/build.json"))
        if rb.returncode:
            raise Refuse("基线版本签名无法读取")
        try:
            b_doc = json.loads(rb.stdout.decode("utf-8"))
            if isinstance(b_doc, dict) and type(b_doc.get("trend_display")) is bool:
                b_disp = b_doc["trend_display"]
        except (UnicodeDecodeError, ValueError):
            b_disp = None
    tr_sha = None
    if _tracked(cfg, base, TREND_R_REL):
        rt = _run_git(cfg, ("show", f"{base}:{TREND_R_REL}"))
        if rt.returncode:
            raise Refuse("基线 R 签名无法读取")
        try:
            t_doc = json.loads(rt.stdout.decode("utf-8"))
            if isinstance(t_doc, dict):
                no_ver = {k: v for k, v in t_doc.items() if k != "version"}
                tr_sha = trend_r_content_sha(no_ver)
        except (UnicodeDecodeError, ValueError):
            tr_sha = "corrupt"
    return b_disp, tr_sha


def trend_r_snapshot(cfg: Cfg, base: str | None) -> dict:
    """只读一次绑定 R 回算文件、正式 research_inputs.jsonl 与历史非降级基线 trend_r.json（§3、§4、B01/B03/N02）。"""
    if not cfg.trend_display_enabled:
        return dict(enabled=False, backfill_bytes=None, forward_bytes=None, prev_bytes=None,
                    baseline_error=None, known_review_date=None, snap_error=None)
    try:
        prev_b, base_err, known_rev = _find_trend_r_baseline(cfg, base)
        if getattr(cfg, "_trend_r_cfg_error", None):
            return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=prev_b,
                        baseline_error=base_err, known_review_date=known_rev, snap_error=cfg._trend_r_cfg_error)
        source = getattr(cfg, "trend_r_source", None)
        if source == TREND_R_SITE_CLOSES:                    # 不读回算文件和 research_inputs.jsonl
            calendar_b, snap_err = None, None
            try:
                calendar_b = _trading_days(cfg)
            except (OSError, ValueError, KeyError, TypeError) as e:
                snap_err = f"交易日历不可读：{type(e).__name__}"
            return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=prev_b,
                        baseline_error=base_err, known_review_date=known_rev, snap_error=snap_err,
                        calendar=calendar_b)
        if source is not None:
            return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=prev_b,
                        baseline_error=base_err, known_review_date=known_rev, snap_error="trend_r_source 取值非法")
        shadow_root = getattr(cfg, "trend_r_shadow_root", None)
        bt_real, bt_err = _validate_trend_r_path(cfg.trend_r_backfill_path, "trend_r_backfill_path", shadow_root, cfg=cfg)
        if bt_err:
            return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=prev_b,
                        baseline_error=base_err, known_review_date=known_rev, snap_error=bt_err)
        ri_real = None
        if cfg.shadow_research_inputs_path is not None:
            ri_real, ri_err = _validate_trend_r_path(cfg.shadow_research_inputs_path, "shadow_research_inputs_path", shadow_root, cfg=cfg)
            if ri_err:
                return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=prev_b,
                            baseline_error=base_err, known_review_date=known_rev, snap_error=ri_err)
        bt_b = fwd_b = None
        snap_err = None
        if bt_real and os.path.isfile(bt_real):
            try:
                with open(bt_real, "rb") as f:
                    bt_b = f.read()
            except OSError as e:
                snap_err = f"回算文件不可读：{type(e).__name__}"
        else:
            snap_err = "缺少冻结回算文件 trend_r_backfill.json"
        if snap_err is None and ri_real and os.path.isfile(ri_real):
            try:
                with open(ri_real, "rb") as f:
                    fwd_b = f.read()
            except OSError as e:
                snap_err = f"正式研究输入文件不可读：{type(e).__name__}"
        return dict(enabled=True, backfill_bytes=bt_b, forward_bytes=fwd_b, prev_bytes=prev_b,
                    baseline_error=base_err, known_review_date=known_rev, snap_error=snap_err)
    except Exception as exc:
        return dict(enabled=True, backfill_bytes=None, forward_bytes=None, prev_bytes=None,
                    baseline_error=None, known_review_date=None,
                    snap_error=f"R 快照读取异常：{type(exc).__name__}")


def _degraded_trend_r(eff_date: str | None, note: str, review_date: str | None = None) -> tuple[dict, list[str]]:
    doc = dict(schema=TREND_R_SCHEMA, effective_date=eff_date if _date_ok(eff_date) else None,
               review_date=review_date if _date_ok(review_date) else None,
               backfill_sha256=None, formula_sha256=TREND_R_FORMULA_SHA256,
               degraded=True, rows=[])
    return doc, [f"长期趋势 R 降级显示（不影响网站发布）：{note}"]


def _bound_trend_r_inner(cfg: Cfg, src: dict, hist_rows: list[dict]) -> tuple[dict | None, list[str]]:
    tr = src.get("trend_r") or {}
    if not tr.get("enabled"):
        return None, []
    eff = cfg.trend_r_effective_date if isinstance(cfg.trend_r_effective_date, str) else None
    known_rev = tr.get("known_review_date") if _date_ok(tr.get("known_review_date")) else None
    if tr.get("snap_error"):
        return _degraded_trend_r(eff, tr["snap_error"], review_date=known_rev)
    if tr.get("baseline_error"):
        return _degraded_trend_r(eff, tr["baseline_error"], review_date=known_rev)
    if not _date_ok(eff):
        return _degraded_trend_r(None, "缺少有效的 trend_r_effective_date", review_date=known_rev)
    if getattr(cfg, "trend_r_source", None) == TREND_R_SITE_CLOSES:
        rows = _site_close_rows(src, hist_rows, tr["calendar"], eff)
        return _checked_trend_r(tr, eff, _year_after(eff), None, rows)
    want_sha = cfg.trend_r_backfill_sha256
    bt_b = tr.get("backfill_bytes")
    if not bt_b or not isinstance(want_sha, str) or not re.fullmatch(r"[0-9a-f]{64}", want_sha):
        return _degraded_trend_r(eff, "回算文件或配置 SHA-256 缺失/非法", review_date=known_rev)
    got_sha = hashlib.sha256(bt_b).hexdigest()
    if got_sha != want_sha:
        return _degraded_trend_r(eff, "回算文件 SHA-256 与配置不符", review_date=known_rev)
    try:
        bt_doc = json.loads(bt_b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return _degraded_trend_r(eff, "回算文件 JSON 损坏", review_date=known_rev)
    if (not isinstance(bt_doc, dict) or bt_doc.get("schema") != TREND_R_BACKFILL_SCHEMA
            or bt_doc.get("effective_date") != eff
            or bt_doc.get("formula_sha256") != TREND_R_FORMULA_SHA256
            or not isinstance(bt_doc.get("rows"), list) or not bt_doc["rows"]):
        return _degraded_trend_r(eff, "回算文件结构、生效日或公式哈希不符", review_date=known_rev)
    review_date = bt_doc.get("review_date")
    # N05：正常非降级文件必须具备有效的 review_date，缺失或非法即降级
    if not _date_ok(review_date):
        return _degraded_trend_r(eff, "回算文件缺少有效的 review_date", review_date=known_rev)
    known_rev = review_date

    backfill_rows = []
    prev_d = None
    for row in bt_doc["rows"]:
        if not isinstance(row, dict):
            return _degraded_trend_r(eff, "回算行结构非法", review_date=known_rev)
        d, rv, s = row.get("date"), row.get("r"), row.get("source")
        if not _date_ok(d) or d >= eff or (prev_d is not None and d <= prev_d):
            return _degraded_trend_r(eff, f"回算行日期非法或越过生效日：{d}", review_date=known_rev)
        if rv is not None and (type(rv) is not int or rv not in (0, 1)):
            return _degraded_trend_r(eff, f"回算行 r 取值非法：{rv!r}", review_date=known_rev)
        if s != "backfill":
            return _degraded_trend_r(eff, f"回算行 source 非 backfill：{s!r}", review_date=known_rev)
        backfill_rows.append(dict(date=d, r=rv, source="backfill"))
        prev_d = d

    # 解析正式 research_inputs.jsonl（严格只读；未知/缺失 status、缺 r_trend、布尔值、重复、乱序、损坏均降级 R，不影响其他灯；N01）
    fwd_map: dict[str, int | None] = {}
    fwd_b = tr.get("forward_bytes")
    if fwd_b is not None:
        try:
            lines = fwd_b.decode("utf-8").splitlines()
        except UnicodeDecodeError:
            return _degraded_trend_r(eff, "正式 research_inputs.jsonl UTF-8 解码失败", review_date=known_rev)
        last_fd = None
        for ln, line in enumerate(lines, 1):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl 第 {ln} 行 JSON 损坏", review_date=known_rev)
            if not isinstance(rec, dict) or not _date_ok(rec.get("date")):
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl 第 {ln} 行日期非法", review_date=known_rev)
            fd = rec["date"]
            if fd in fwd_map:
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl 存在重复日期：{fd}", review_date=known_rev)
            if last_fd is not None and fd <= last_fd:
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl 日期非递增：{last_fd} -> {fd}", review_date=known_rev)
            last_fd = fd
            status = rec.get("status")
            if status not in ("ok", "missing"):
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl {fd} status 缺失或非法：{status!r}", review_date=known_rev)
            if "r_trend" not in rec:
                return _degraded_trend_r(eff, f"正式 research_inputs.jsonl {fd} 缺少 r_trend 字段", review_date=known_rev)
            rv = rec["r_trend"]
            if status == "missing":
                if rv is not None:
                    return _degraded_trend_r(eff, f"正式 research_inputs.jsonl {fd} missing 记录的 r_trend 须为 null：{rv!r}", review_date=known_rev)
                fwd_map[fd] = None
            else:
                if rv is not None and (type(rv) is not int or rv not in (0, 1)):
                    return _degraded_trend_r(eff, f"正式 research_inputs.jsonl {fd} r_trend 取值非法：{rv!r}", review_date=known_rev)
                fwd_map[fd] = rv

    # 生效日起按记录器交易日期关联正式输入；缺失日记 null（绝不用回算文件补齐，绝不重算）
    fwd_dates = sorted({r["date"] for r in hist_rows if r["date"] >= eff} | {d for d in fwd_map if d >= eff})
    forward_rows = [dict(date=d, r=fwd_map.get(d, None), source="forward") for d in fwd_dates]
    rows = backfill_rows + forward_rows
    return _checked_trend_r(tr, eff, review_date, got_sha, rows)


def _checked_trend_r(tr: dict, eff: str, review_date: str, got_sha: str | None, rows: list[dict]):
    """与历史基线核对后组装文档（两种来源共用）。"""
    known_rev = review_date
    # 硬规则 2 & 4（B01）：与最近一份有效非降级历史基线核对生效日、历史日期、来源及有效值一致性
    prev_b = tr.get("prev_bytes")
    if prev_b is not None:
        try:
            prev_doc = json.loads(prev_b.decode("utf-8"))
            check_trend_r_keys(prev_doc)
        except (UnicodeDecodeError, ValueError, TypeError):
            return _degraded_trend_r(eff, "历史非降级 R 基线损坏或结构非法", review_date=known_rev)
        if prev_doc["degraded"]:
            return _degraded_trend_r(eff, "历史 R 基线处于降级状态，无法确认历史一致性", review_date=known_rev)
        if prev_doc["effective_date"] != eff:
            return _degraded_trend_r(
                eff, f"R 生效日与已公开历史基线不符（原 {prev_doc['effective_date']}，现 {eff}）", review_date=known_rev
            )
        new_by_date = {r["date"]: r for r in rows}
        for pr in prev_doc["rows"]:
            pd_, pv, ps = pr["date"], pr["r"], pr["source"]
            if pd_ not in new_by_date:
                return _degraded_trend_r(eff, f"已公开历史日期 {pd_} 缺失", review_date=known_rev)
            cur = new_by_date[pd_]
            if cur["source"] != ps:
                return _degraded_trend_r(
                    eff, f"已公开历史日期 {pd_} 的来源发生变动（原 {ps}，现 {cur['source']}）", review_date=known_rev
                )
            if pv in (0, 1) and cur["r"] != pv:
                return _degraded_trend_r(
                    eff, f"已公开历史日期 {pd_} 的 R 值发生变动（原 {pv}，现 {cur['r']}）", review_date=known_rev
                )

    doc = dict(schema=TREND_R_SCHEMA, effective_date=eff, review_date=review_date,
               backfill_sha256=got_sha, formula_sha256=TREND_R_FORMULA_SHA256,
               degraded=False, rows=rows)
    return doc, []


def _trading_days(cfg: Cfg) -> list[str]:
    """仓库冻结日历减去已登记的休市日（只读两个数据文件，不导入 fwd/）。"""
    base = os.path.join(cfg.code_repo_dir, "fwd")
    with open(os.path.join(base, "nyse_sessions.json"), encoding="utf-8") as f:
        sessions = json.load(f)["sessions"]
    with open(os.path.join(base, "closures.json"), encoding="utf-8") as f:
        shut = {e["date"] for e in json.load(f)}
    return [d for d in sessions if d not in shut]


def _year_after(d: str) -> str:
    day = dt.date.fromisoformat(d)
    try:
        return day.replace(year=day.year + 1).isoformat()
    except ValueError:                                       # 2 月 29 日
        return day.replace(year=day.year + 1, day=28).isoformat()


def _site_close_rows(src: dict, hist_rows: list[dict], calendar: list[str], eff: str) -> list[dict]:
    """网站自己的标普收盘：分界日之前取展示回测行，分界日起取逐日记录（与资料包、前端同一分界，不重复）。
    R = 收盘 < 200 日均线 且 200 日均线 < 20 个交易日前的 200 日均线；精确分数计算，窗口内缺收盘即为空。"""
    pd_ = project_display(src, hist_rows, switch_record_date(src.get("switch_state"), hist_rows))
    closes, split = {}, ""
    if pd_ is not None:
        disp = pd_["display"]
        split = disp.get("forward_start") or disp["launch_date"]
        closes = {r["date"]: r["spx_close"] for r in disp["backtest_rows"] if r["date"] < split}
    closes.update({r["date"]: r["spx_close"] for r in hist_rows if r["date"] >= split})
    closes = {d: Fraction(str(x)) for d, x in closes.items() if x is not None}
    if not closes:
        return []
    last = max([*closes, *(r["date"] for r in hist_rows)])
    days = sorted({d for d in calendar if min(closes) <= d <= last} | {d for d in closes})
    prices = [closes.get(d) for d in days]
    ma: list = [None] * len(days)
    total, valid, out = 0, 0, []
    for i, price in enumerate(prices):
        if price is not None:
            total, valid = total + price, valid + 1
        if i >= 200 and prices[i - 200] is not None:
            total, valid = total - prices[i - 200], valid - 1
        if valid == 200:
            ma[i] = total / 200
        r = None
        if ma[i] is not None and i >= 20 and ma[i - 20] is not None:
            r = int(price < ma[i] < ma[i - 20])
        out.append(dict(date=days[i], r=r, source="forward" if days[i] >= eff else "backfill"))
    return out


def bound_trend_r(cfg: Cfg, src: dict, hist_rows: list[dict]) -> tuple[dict | None, list[str]]:
    """按绑定字节投影 data/trend_r.json（不含 version）；任何 R 错误只降级 R 显示，绝不阻断网站发布（§3 硬规则 1–4、N02）。"""
    try:
        return _bound_trend_r_inner(cfg, src, hist_rows)
    except Exception as exc:
        eff = cfg.trend_r_effective_date if isinstance(getattr(cfg, "trend_r_effective_date", None), str) else None
        tr = src.get("trend_r") if isinstance(src, dict) else {}
        known_rev = tr.get("known_review_date") if isinstance(tr, dict) and _date_ok(tr.get("known_review_date")) else None
        return _degraded_trend_r(eff, f"R 投影异常：{type(exc).__name__}", review_date=known_rev)


def trend_r_bytes(doc: dict, version: str) -> bytes:
    full = dict(doc, version=version)
    check_trend_r_keys(full)
    return (json.dumps(full, ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def trend_r_content_sha(doc: dict) -> str:
    return hashlib.sha256(json.dumps(doc, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def check_wprime_public_prefix(cfg, base: str, files: dict):
    """回读核对已公开前缀不变（设计 §5.5）：基线提交中 attest/wprime/ 下的每个文件，本次仍须存在且字节相同；
    收据为只追加档，本次字节须以基线字节为前缀。删尾、改写或删除 → 停止发布。"""
    r = git(cfg, "ls-tree", "-r", "-z", "--name-only", base, "--", f"{WPRIME_PREFIX}/", check=True)
    for rel in sorted(x for x in r.stdout.split("\0") if x):
        b = _run_git(cfg, ("show", f"{base}:{rel}"))
        if b.returncode != 0:
            raise Refuse(f"W′ 已公开文件无法读取：{rel}")
        new = files.get(rel)
        if new is None:
            raise Refuse(f"W′ 已公开文件在本地缺失（删除）：{rel}")
        if rel == f"{WPRIME_PREFIX}/{WPRIME_RECEIPT_FILE}":
            if not new.startswith(b.stdout):
                raise Refuse("W′ 收据已公开前缀被删尾或改写")
        elif new != b.stdout:
            raise Refuse(f"W′ 已公开文件被改写：{rel}")


# ---------------------------------------------------------------- 两级预警展示（展示设计 v6 ＋ v9 变更单，已签；实现卡第 3 项）
# 切换由 `python -m wprime enable-display` 写出的启用标志 display_switch.json 决定：标志不存在 → 不投影、不加任何字段，
# 全部公开出口与切换前逐字节相同。标志存在 → 从 W′ 主记录、盐、已公开摘要与冻结回测 display_backtest.json 投影出
# data/wprime_display.json（schema /2）与 latest.json 的 wprime 对象，并按 v6 §2 与 v9 §B 强制核对，任一失败 → 停止发布。
# 本文件不导入 wprime 与 fwd（只用标准库）：主日历由冻结清单的 master_dates 提供（受标志 SHA-256 绑定），
# 由独立核对脚本 tools/wprime_display_check.py 按记录器日历复算。
WPD_REL = "data/wprime_display.json"
WPD_SCHEMA = "mw-wprime-display/2"
WPD_SWITCH_FILE = "display_switch.json"
WPD_BACKTEST_FILE = "display_backtest.json"
WPD_SWITCH_LOG = "display_switch_log.jsonl"
WPD_SWITCH_SCHEMA = "mw-wprime-display-switch/1"
WPD_BACKTEST_SCHEMA = "mw-wprime-display-backtest/1"
WPRIME_SCHEMA = "mw-wprime/1"
WPD_DESIGN_SHA256S = ["0298fb6d6d9037b862237af8379099fe9c87d5486972f678c5b2da6be95c7d05",     # 展示设计 v6
                      "817d2cdb81b971fa6a5d1e21ea891648a6a50db28c2629ac9fd4b1f4414c3fa2"]     # 展示设计 v9
WPD_SWITCH_KEYS = ["D_launch", "backtest_sha256", "design_sha256s", "enabled_at", "launch_sha256", "schema"]
WPD_TOP_KEYS = ["backtest_end", "backtest_rows", "backtest_start", "launch_date", "rows", "schema", "switch_record_date",
                "version"]
WPD_BT_KEYS = ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"]   # 补充 A：spx_close
WPD_ROW_KEYS = ["a_prime", "commit", "date", "g2", "n_prime", "phase", "reason", "reason_text", "status", "tier",
                "w_prime"]
WPD_LATEST_KEYS = ["a_prime", "date", "g2", "n_prime", "phase", "reason", "reason_text", "status", "tier", "w_prime"]
WPD_TIERS = ("red", "yellow", "yellow_red_unknown", "none", "missing")
# 公开原因只由 (status, phase) 映射（v6 §1）；表外组合 → 停止发布
WPD_REASONS = {("sealed_missing", "prelaunch_backfill"): ("prelaunch_no_source", "上线前补算：当日无源载荷"),
               ("sealed_missing", "live"): ("deadline_sealed", "当日未在截止前计算，已封存"),
               ("selfcheck_fail", "prelaunch_backfill"): ("selfcheck_fail", "当日自检未通过"),
               ("selfcheck_fail", "live"): ("selfcheck_fail", "当日自检未通过")}
WPD_NOT_COMPUTED = dict(status="not_computed", phase=None, reason="not_computed", reason_text="尚未计算",
                        w_prime=None, g2=None, a_prime=None, n_prime=None, tier="missing")
# 含义文字（v6 §1 逐字，全站统一）与常驻声明（v6 §3.5 逐字）
ROLES_WPRIME = {"w_prime_red": "至少两盏组成灯同时触发（组成灯涉及价格趋势、波动与信用）。",
                "g2_yellow": "信用利差从低位明显回升，表示信用环境在转差。"}
WPRIME_DECLARATION = "两级组合（红灯＋黄灯）未通过预先登记的统计检验；W′ 尚无前瞻验证结论；亮灯描述当前风险状态，不表示即将下跌。"
# 扫描例外（v9 §B.3 完整表，按"文件路径＋JSON 位置＋允许键"）；与 wprime/publish.py 同步（测试核对）。
# 受管键（W′ 专属）只允许出现在表内位置；穷举位置（显示文件全部位置、latest.json 的 wprime 对象）的每个键都须在表内。
WPD_SITE_EXCEPTIONS = {
    ("data/wprime_display.json", "$"): WPD_TOP_KEYS,
    ("data/wprime_display.json", "$.backtest_rows[*]"): WPD_BT_KEYS,
    ("data/wprime_display.json", "$.rows[*]"): WPD_ROW_KEYS,
    ("data/latest.json", "$"): ["wprime"],
    ("data/latest.json", "$.wprime"): WPD_LATEST_KEYS,
    ("data/latest.json", "$.roles"): ["g2_yellow", "w_prime_red"],
    ("data/build.json", "$"): ["wprime_display_sha256"],
}
WPD_SITE_EXHAUSTIVE = {("data/wprime_display.json", "$"), ("data/wprime_display.json", "$.backtest_rows[*]"),
                       ("data/wprime_display.json", "$.rows[*]"), ("data/latest.json", "$.wprime")}
WPD_SITE_POLICED = {"G2", "W_prime", "A_prime", "n_prime", "reb60", "mom20", "pull10", "L4_payload", "L4_recomputed",
                    "hy_obs_date", "g2", "w_prime", "a_prime", "tier", "wprime", "w_prime_red", "g2_yellow",
                    "wprime_display_sha256", "backtest_rows", "backtest_start", "backtest_end", "switch_record_date",
                    "reason_text", "source_payload_hash", "forward_start", "display_rebase_sha256"}
WPD_SITE_GLOBAL_BANNED = {"row_hash", "salt_hex", "prev_hash", "salt"}
# 补充 B §8：/3 的精确键表（/2 表不变；新键只在显示文件顶层与 build.json 顶层）
WPD_SCHEMA_3 = "mw-wprime-display/3"
WPD_SCHEMA_4 = "mw-wprime-display/4"
WPD_REBASED_SCHEMAS = (WPD_SCHEMA_3, WPD_SCHEMA_4)
B0_KEYS = ["red_display", "red_off_streak", "tier_display"]
WPD_LATEST_KEYS_4 = sorted(WPD_LATEST_KEYS + B0_KEYS)
WPD_NOT_COMPUTED_4 = dict(WPD_NOT_COMPUTED, red_display=None, red_off_streak=None, tier_display="missing")
WPD_REBASE_FILE = "display_rebase.json"
WPD_REBASE_SCHEMA = "mw-wprime-display-rebase/1"
WPD_REBASE_KEYS = ["created_at", "display_backtest_sha256", "display_switch_sha256", "extension_rows", "forward_start",
                   "inputs", "launch_sha256", "old_switch_record_date", "row_count", "row_sha256s", "schema", "seq"]
WPD_TOP_KEYS_3 = sorted(WPD_TOP_KEYS + ["display_rebase_sha256", "forward_start"])
WPD_SITE_EXCEPTIONS_3 = dict(WPD_SITE_EXCEPTIONS)
WPD_SITE_EXCEPTIONS_3[("data/wprime_display.json", "$")] = WPD_TOP_KEYS_3
WPD_SITE_EXCEPTIONS_3[("data/build.json", "$")] = ["display_rebase_sha256", "wprime_display_sha256"]
WPD_TOP_KEYS_4 = sorted(WPD_TOP_KEYS_3 + ["effective_date"])
WPD_SITE_EXCEPTIONS_4 = {
    **WPD_SITE_EXCEPTIONS_3,
    (WPD_REL, "$"): WPD_TOP_KEYS_4,
    (WPD_REL, "$.backtest_rows[*]"): sorted(WPD_BT_KEYS + B0_KEYS),
    (WPD_REL, "$.rows[*]"): sorted(WPD_ROW_KEYS + B0_KEYS),
    ("data/latest.json", "$.wprime"): WPD_LATEST_KEYS_4,
}
WPD_V4_ONLY_KEYS = set(B0_KEYS) | {"effective_date"}
REBASE_APPROVED_REL = "wprime/display_rebase_approved.json"
REBASE_REG_REL = "wprime/forward_start_registered.json"
REBASE_APPROVED_KEYS = ["display_rebase_sha256", "forward_start", "registration_sha256", "release_manifest_sha256", "seq",
                        "verify_output_sha256"]
REBASE_FIRST_STATUS = ("computed", "sealed_missing", "selfcheck_fail")
REBASE_BIND_KEYS = ("display_rebase_sha256", "launch_sha256", "display_backtest_sha256", "display_switch_sha256",
                    "approved_sha256", "release_manifest_sha256")      # 审查 R1 B04、M05：绑定批准原字节与迁移发布清单
REBASE_RELEASE_REL = "wprime/display_rebase_release.json"
REBASE_RELEASE_SCHEMA = "mw-wprime-display-rebase-release/1"
REBASE_RELEASE_FILES = {"rebase_sha256": "wprime/rebase.py", "verifier_sha256": "tools/verify_display_rebase.py",
                        "generator_sha256": "web_build/build.py"}
REBASE_CSV_REL = "docs/前瞻记录修改登记.csv"
REBASE_PREREG_REL = "docs/design/W换灯_G2替换L4_预登记_补充B.md"
REBASE_REG_KEYS = ["csv_row", "csv_row_sha256", "forward_start", "prereg_blob", "prereg_path", "registered_commit", "seq"]
REBASE_LINE_HEAD = "【W′前瞻起点登记"
REBASE_LINE = re.compile(r"【W′前瞻起点登记 seq=([1-9][0-9]*)】L″=([0-9]{4}-[0-9]{2}-[0-9]{2})(?:；.*)?", re.S)   # 勘误 A
CODE_GIT_TIMEOUT_S = 60
# 勘误 C（含补正）：首次 /3 由人工在场执行一次。远端确认收到首发提交后，首发记录排他写入生成器状态目录（只读，不再改写），
# 同样的字节由人工作为留档副本提交到代码仓库；日常 /3 发现任一缺失或与 Git 历史不符 → 停发告警，不自动重建。
REBASE_RECORD_FILE = "rebase_first_release.json"
REBASE_RECORD_REL = "wprime/display_rebase_first_release.json"
REBASE_RECORD_SCHEMA = "mw-wprime-display-rebase-first/1"
REBASE_RECORD_KEYS = ["approved_sha256", "base_commit", "first_commit", "release_manifest_sha256", "schema"]


def _sha_b(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def _flag01(x):
    return x in (0, 1, None) and not isinstance(x, bool)


def _int_or_null(x, lo=0, hi=5):
    return x is None or (isinstance(x, int) and not isinstance(x, bool) and lo <= x <= hi)


def wpd_tier(w, g) -> str:
    """v6 §1 层级真值表（与 wprime/backtest.py 的 tier_of 分别实现）。"""
    if w == 1:
        return "red"
    if w == 0:
        return "yellow" if g == 1 else "none" if g == 0 else "missing"
    return "yellow_red_unknown" if g == 1 else "missing"


def _canon_json(b: bytes, what: str):
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise Refuse(f"{what}无法解析")
    if _wp_canon(o) != b:
        raise Refuse(f"{what}不是规范 JSON")
    return o


def bound_switch(src) -> dict | None:
    """由绑定字节核对启用标志与冻结回测（v6 §4、v9 §A.4、§B.2）。无标志 → None（未切换）。不符 → 停止发布。"""
    F = (src.get("wprime") or {}).get("files") or {}
    if "#switch" not in F:
        return None
    sw = _canon_json(F["#switch"], "展示启用标志")
    if (not isinstance(sw, dict) or sorted(sw) != WPD_SWITCH_KEYS or sw["schema"] != WPD_SWITCH_SCHEMA
            or sw["design_sha256s"] != WPD_DESIGN_SHA256S or not isinstance(sw["D_launch"], str)
            or not DATE_RX.match(sw["D_launch"]) or not all(isinstance(sw[k], str) and HEX64.match(sw[k])
                                                            for k in ("backtest_sha256", "launch_sha256"))):
        raise Refuse("展示启用标志格式不符")
    if "#launch" not in F or _sha_b(F["#launch"]) != sw["launch_sha256"]:
        raise Refuse("展示启用标志与 launch.json 的 SHA-256 不符")
    L = _canon_json(F["#launch"], "W′ launch.json ")
    if not isinstance(L, dict) or L.get("D_launch") != sw["D_launch"]:
        raise Refuse("展示启用标志的 D_launch 与 launch.json 不符")
    if "#backtest" not in F or _sha_b(F["#backtest"]) != sw["backtest_sha256"]:
        raise Refuse("冻结回测文件缺失或与启用标志的 SHA-256 不符")
    bt = _canon_json(F["#backtest"], "冻结回测文件")
    if not isinstance(bt, dict) or sorted(bt) != ["manifest", "rows", "rows_sha256"]:
        raise Refuse("冻结回测文件顶层结构不符")
    m, rows = bt["manifest"], bt["rows"]
    if not isinstance(rows, list) or _sha_b(_wp_canon(rows)) != bt["rows_sha256"]:
        raise Refuse("冻结回测文件的 rows_sha256 与回测行不符")
    D = sw["D_launch"]
    if not isinstance(m, dict) or m.get("schema") != WPD_BACKTEST_SCHEMA or m.get("D_launch") != D:
        raise Refuse("冻结回测清单的 schema 或 D_launch 不符")
    md = m.get("master_dates")
    if not rows or not isinstance(md, list) or len(md) != len(rows) + 1 or md[-1] != D:
        raise Refuse("冻结回测清单的主日历与回测行数或上线日不符")
    prev = ""
    for i, r in enumerate(rows):
        if not isinstance(r, dict) or sorted(r) != WPD_BT_KEYS or r["source"] != "backtest":
            raise Refuse("回测行字段不符（只允许八个回测键，source = backtest）")
        if not (isinstance(r["date"], str) and DATE_RX.match(r["date"]) and r["date"] > prev and r["date"] == md[i]):
            raise Refuse(f"回测行日期与主日历不符：{r.get('date')}")
        if not (_flag01(r["w_prime"]) and _flag01(r["g2"]) and _int_or_null(r["a_prime"]) and r["a_prime"] is not None
                and _int_or_null(r["n_prime"]) and r["tier"] in WPD_TIERS and r["tier"] == wpd_tier(r["w_prime"], r["g2"])
                and (r["spx_close"] is None or (isinstance(r["spx_close"], (int, float)) and not isinstance(r["spx_close"], bool)
                                                and math.isfinite(r["spx_close"]) and r["spx_close"] > 0))):
            raise Refuse(f"回测行取值不合规：{r['date']}")
        prev = r["date"]
    if (m.get("start") != rows[0]["date"] or m.get("end") != rows[-1]["date"] or m.get("n_rows") != len(rows)
            or not rows[-1]["date"] < D):
        raise Refuse("回测起止日、行数与清单不符，或回测终点不是上线日的前一主日历交易日")
    return dict(D_launch=D, rows=rows, start=rows[0]["date"], end=rows[-1]["date"])


def _main_chain(F) -> list[dict]:
    """W′ 主记录整链验证（v6 §2 第 1 条；v9 §B.2：不因只投影部分日期而缩小）。"""
    b = F.get("#main") or b""
    if b and not b.endswith(b"\n"):
        raise Abandon("W′ 主记录末行不完整（W′ 可能正在写入或须由 W′ 修复），放弃当次")
    out, prev, last = [], "0" * 64, None
    for i, l in enumerate(_wp_lines(b), start=1):
        try:
            o = json.loads(l.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise Refuse(f"W′ 主记录第 {i} 行无法解析")
        if not isinstance(o, dict) or _wp_canon(o) != l or o.get("schema") != WPRIME_SCHEMA:
            raise Refuse(f"W′ 主记录第 {i} 行不是规范主行")
        if o.get("row_hash") != _sha_b(_wp_canon({k: v for k, v in o.items() if k != "row_hash"})):
            raise Refuse(f"W′ 主记录第 {i} 行 row_hash 复算不一致")
        if o.get("prev_hash") != prev or (last is not None and not str(o.get("date")) > last):
            raise Refuse(f"W′ 主记录第 {i} 行链接（prev_hash）或日期顺序不符：链断")
        prev, last = o["row_hash"], o["date"]
        out.append(o)
    return out


def _salts(F) -> dict:
    b = F.get("#salts") or b""
    if b and not b.endswith(b"\n"):
        raise Abandon("W′ 盐文件末行不完整，放弃当次")
    out = {}
    for l in _wp_lines(b):
        try:
            o = json.loads(l.decode("utf-8"))
            out[o["date"]] = o
        except (UnicodeDecodeError, ValueError, KeyError, TypeError):
            raise Refuse("W′ 盐文件行无法解析")
    return out


def project_b0(backtest_rows, rows, hist_rows, split):
    """完整交易日历上连续推导；缺主行只影响内部状态。返回新增字段后的公开行副本。"""
    red, streak = False, 0
    decorated = {}

    def step(day, row):
        nonlocal red, streak
        if row is None or row["w_prime"] is None:
            shown, streak = None, 0
        elif row["w_prime"] == 1:
            red, shown, streak = True, 1, 0
        elif red:
            streak += 1
            red = streak < 3
            shown = int(red)
        else:
            shown, streak = 0, 0
        if row is not None:
            decorated[day] = dict(row, red_display=shown, red_off_streak=streak,
                                  tier_display=wpd_tier(shown, row["g2"]))
        if streak == 3:
            streak = 0

    for row in backtest_rows:
        step(row["date"], row)
    by_date = {row["date"]: row for row in rows}
    for record in hist_rows:
        day = record["date"]
        if day >= split and (day in by_date or day != hist_rows[-1]["date"]):
            step(day, by_date.get(day))
    return ([decorated[row["date"]] for row in backtest_rows],
            [decorated[row["date"]] for row in rows])


def project_display(src, hist_rows: list[dict], record_date: str | None) -> dict | None:
    """v6 §2、v9 §B：返回 dict(display（不含 version）, latest_wp)；未切换 → None。任一核对失败 → 停止发布。
    hist_rows：本次 history.json 的行（记录器载荷原样转述）；record_date：switch_record_date（v6 §4 取值顺序）。"""
    sw = bound_switch(src)
    if sw is None:
        return None
    D = sw["D_launch"]
    use = src.get("rebase_use")                          # 补充 B：已通过迁移门的重设件；None → /2
    split = use["forward_start"] if use else D
    F = src["wprime"]["files"]
    pub = bound_wprime(src)["files"]                     # 本次发布的 W′ 公开文件（含基线中已公开的全部摘要）
    main = _main_chain(F)
    salts = _salts(F)
    latest = hist_rows[-1] if hist_rows else None
    if latest is None:
        raise Refuse("两级预警展示：记录器尚无当日载荷")
    pay = {r["date"]: r["payload_hash"] for r in hist_rows}
    if main and main[-1]["date"] > latest["date"]:
        raise Refuse(f"W′ 主记录最大日期 {main[-1]['date']} 晚于记录器当日载荷日期 {latest['date']}：停止发布")
    effective_date = src.get("wprime_effective_date")
    rows = []
    for o in main:
        d = o["date"]
        if d < split:
            continue                                     # v9：rows 只含分界日起的主行；之前由回测（/3 含延伸行）提供
        st, ph = o.get("status"), o.get("phase")
        if st == "computed" and ph in ("live", "prelaunch_backfill"):
            reason = text = None
            if pay.get(d) != o.get("source_payload_hash"):
                raise Refuse(f"{d} W′ 主行绑定的源载荷哈希与本次网站采用的记录器载荷不符：停止发布")
            w, g, a, n = o.get("W_prime"), o.get("G2"), o.get("A_prime"), o.get("n_prime")
            if not (_flag01(w) and _flag01(g) and _int_or_null(a) and a is not None and _int_or_null(n)):
                raise Refuse(f"{d} W′ 主行取值不合规")
            tier = wpd_tier(w, g)
        elif (st, ph) in WPD_REASONS:
            reason, text = WPD_REASONS[(st, ph)]
            w = g = a = n = None                         # 自检失败日即使主行保留了 G2，公开投影一律置空
            tier = "missing"
        else:
            raise Refuse(f"{d} W′ 主行 (status, phase) = ({st}, {ph}) 不在公开投影表内：停止发布")
        s = salts.get(d)
        try:
            commit = _sha_b(bytes.fromhex(s["salt_hex"]) + bytes.fromhex(o["row_hash"]))
            if len(bytes.fromhex(s["salt_hex"])) != 32 or s.get("row_hash") != o["row_hash"]:
                raise ValueError
        except (TypeError, ValueError, KeyError):
            raise Refuse(f"{d} W′ 盐缺失或无效：承诺无法复算")
        sb = pub.get(f"{WPRIME_PREFIX}/attest/{d}.json")
        if sb is None:
            raise Refuse(f"{d} W′ 存证摘要不在已发布基线或本次发布清单中：停止发布")
        summ = json.loads(sb.decode("utf-8"))
        if summ.get("commit") != commit or summ.get("date") != d \
                or summ.get("source_payload_hash") != o.get("source_payload_hash"):
            raise Refuse(f"{d} W′ 存证摘要的承诺与由盐复算的承诺不符：停止发布")
        if effective_date is not None and d not in pay:
            raise Refuse(f"{d} W′ 主行不在记录器交易日历中")
        rows.append(dict(date=d, status=st, phase=ph, reason=reason, reason_text=text, w_prime=w, g2=g, a_prime=a,
                         n_prime=n, tier=tier, commit=commit))
    if not rows:
        raise Refuse("两级预警展示：rows 为空（分界日当日主行缺失）：停止发布")
    if rows[0]["date"] != split:
        raise Refuse("两级预警展示：rows 首行不是分界日当日主行：停止发布")
    latest_keys, not_computed = WPD_LATEST_KEYS, WPD_NOT_COMPUTED
    if use:
        ext = use["extension_rows"]
        backtest = sw["rows"] + ext
        disp = dict(schema=WPD_SCHEMA_3, switch_record_date=record_date, launch_date=D, backtest_start=sw["start"],
                    backtest_end=ext[-1]["date"], backtest_rows=backtest, rows=rows, forward_start=split,
                    display_rebase_sha256=use["sha256"])
        if effective_date is not None:
            if not _date_ok(effective_date):
                raise Refuse("wprime_effective_date 须为有效的 YYYY-MM-DD 日期")
            backtest, rows = project_b0(backtest, rows, hist_rows, split)
            disp.update(schema=WPD_SCHEMA_4, effective_date=effective_date, backtest_rows=backtest, rows=rows)
            latest_keys, not_computed = WPD_LATEST_KEYS_4, WPD_NOT_COMPUTED_4
    else:
        disp = dict(schema=WPD_SCHEMA, switch_record_date=record_date, launch_date=D, backtest_start=sw["start"],
                    backtest_end=sw["end"], backtest_rows=sw["rows"], rows=rows)
    by = {r["date"]: r for r in rows}
    if latest["date"] in by:
        lw = {k: by[latest["date"]][k] for k in latest_keys}
    else:
        lw = dict(not_computed, date=latest["date"])   # 无主行：not_computed 固定对象，禁止取前一日
    return dict(display=disp, latest_wp=lw)


def check_rebase_triple(disp: dict, build: dict, rebase_sha: str | None):
    """补充 B §8：/3 时显示文件、build.json 与绑定的重设件三处 display_rebase_sha256 相等；/2 时两处都不得出现。"""
    a, b = disp.get("display_rebase_sha256"), build.get("display_rebase_sha256")
    if disp.get("schema") in WPD_REBASED_SCHEMAS:
        if not (isinstance(a, str) and HEX64.match(a) and a == b == rebase_sha):
            raise Refuse("回读：display_rebase_sha256 三处不相等")
    elif a is not None or b is not None or "display_rebase_sha256" in disp or "display_rebase_sha256" in build:
        raise Refuse("回读：/2 不得出现 display_rebase_sha256")


def readback_display(out_dir: str, src, hist: list[dict], wpl, info: dict) -> dict:
    """回读（v6 §3.1 两个分支、v9 §B）：显示文件 = 由绑定字节与回读的 history 重新投影的字节；build.json 绑定其
    SHA-256；latest.json.wprime 有主行 → 与显示文件同日期行同名字段逐一相等；无主行 → 等于 not_computed 固定对象且
    显示文件无该日期。返回回读的显示文件内容。"""
    with open(os.path.join(out_dir, *WPD_REL.split("/")), "rb") as f:
        got = f.read()
    again = project_display(src, hist, info.get("switch_record_date"))
    if again is None or got != display_bytes(again["display"], info["version"]) \
            or _sha_b(got) != info.get("wprime_display_sha256"):
        raise Refuse(f"回读：{WPD_REL} 与按绑定字节重新投影的结果不符")
    disp = json.loads(got.decode("utf-8"))
    use = src.get("rebase_use")
    if use and src.get("wprime_effective_date") is not None:
        want_schema, want_keys = WPD_SCHEMA_4, WPD_TOP_KEYS_4
        latest_keys, not_computed = WPD_LATEST_KEYS_4, WPD_NOT_COMPUTED_4
    else:
        want_schema, want_keys = (WPD_SCHEMA_3, WPD_TOP_KEYS_3) if use else (WPD_SCHEMA, WPD_TOP_KEYS)
        latest_keys, not_computed = WPD_LATEST_KEYS, WPD_NOT_COMPUTED
    if sorted(disp) != want_keys or disp["version"] != info["version"] or disp["schema"] != want_schema:
        raise Refuse(f"回读：{WPD_REL} 顶层字段或版本不符")
    bound = disp["forward_start"] if use else disp["launch_date"]    # 按 schema 分支：/2 以 launch_date、/3 以 forward_start 为界
    if not isinstance(wpl, dict) or sorted(wpl) != latest_keys or not hist or wpl["date"] != hist[-1]["date"]:
        raise Refuse("回读：latest.json 的 wprime 对象字段或日期不符")
    same = [r for r in disp["rows"] if r["date"] == wpl["date"]]
    if wpl["status"] != "not_computed":
        if len(same) != 1 or any(wpl[k] != same[0][k] for k in latest_keys):
            raise Refuse("回读：latest.json.wprime 与显示文件同日期行不一致")
    elif same or wpl != dict(not_computed, date=wpl["date"]):
        raise Refuse("回读：latest.json.wprime 为 not_computed，但不是固定对象或显示文件含该日期")
    if not (disp["backtest_end"] < bound and disp["backtest_rows"]
            and disp["backtest_rows"][-1]["date"] == disp["backtest_end"]
            and disp["rows"] and disp["rows"][0]["date"] >= bound):
        raise Refuse("回读：回测与逐日记录的分界不符")
    if use and disp["rows"][0]["date"] != bound:
        raise Refuse("回读：/3 的 rows 首行不是 forward_start")
    return disp


def display_bytes(disp: dict, version: str) -> bytes:
    return (json.dumps(dict(disp, version=version), ensure_ascii=False, indent=1, sort_keys=True) + "\n").encode("utf-8")


def display_content_sha(disp: dict) -> str:
    """不含 version 的显示内容哈希（纳入发布版本，避免版本与内容互相依赖）。"""
    return _sha_b(_wp_canon(disp))


def switch_record_date(st: dict | None, hist_rows) -> str | None:
    """v6 §4 取值顺序：switch_done.record_date → pending_switch.record_date → 本次构建绑定的记录器当日载荷日期。"""
    st = st or {}
    for k in ("switch_done", "pending_switch"):
        if (st.get(k) or {}).get("record_date"):
            return st[k]["record_date"]
    return hist_rows[-1]["date"] if hist_rows else None


CALENDAR_GATE_TIMEOUT_S = 600


def calendar_gate(cfg, src):
    """合并审查 R1 M03：切换后每次发布前的必经门。把本次绑定的冻结回测字节写入工作目录下的临时 wprime 目录，以子进程
    调用独立核对脚本 `tools/wprime_display_check.py --calendar-gate`（记录器 Calendar 与有效非计划休市登记，核定回测日期
    全集 = [backtest_start, prev_session(D_launch)] 的全部交易日、末行 = prev_session(D_launch)）。非零退出、超时或
    无法运行 → 停止发布（2），日志写明原因。生成器本身仍只用标准库。"""
    root = os.path.dirname(HERE)
    py = cfg.wprime_python or next((p for p in (os.path.join(root, ".venv", "Scripts", "python.exe"),
                                                os.path.join(root, ".venv", "bin", "python")) if os.path.isfile(p)), None)
    tool = os.path.join(root, "tools", "wprime_display_check.py")
    if not py or not os.path.isfile(py) or not os.path.isfile(tool):
        _gate_diag(cfg, dict(category="env_missing"))
        raise Refuse("日历门无法运行（类别 env_missing：缺少解释器或核对脚本）：停止发布；诊断已写入生成器状态目录")
    gdir = tempfile.mkdtemp(dir=cfg.work_dir, prefix="calgate-")
    try:
        wd = os.path.join(gdir, WPRIME_SUBDIR)
        os.makedirs(wd)
        with open(os.path.join(wd, WPD_BACKTEST_FILE), "wb") as f:
            f.write(src["wprime"]["files"]["#backtest"])
        try:
            r = subprocess.run([py, tool, "--calendar-gate", wd], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=CALENDAR_GATE_TIMEOUT_S, cwd=root)
        except subprocess.TimeoutExpired:
            _gate_diag(cfg, dict(category="timeout"))
            raise Refuse("日历门无法运行（类别 timeout）：停止发布；诊断已写入生成器状态目录") from None
        except OSError:
            _gate_diag(cfg, dict(category="os_error"))
            raise Refuse("日历门无法运行（类别 os_error）：停止发布；诊断已写入生成器状态目录") from None
        if r.returncode != 0:
            cat, dates = "gate_error", []
            try:
                probs = json.loads(r.stdout.strip().splitlines()[-1])["problems"]
                if isinstance(probs, list) and probs:
                    cat, dates = "calendar_mismatch", _gate_dates(probs)
            except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                pass
            _gate_diag(cfg, dict(category=cat, returncode=int(r.returncode), dates=dates))
            raise Refuse(f"日历门未通过（类别 {cat}，退出码 {int(r.returncode)}）：日期差异 {dates}；"
                         "分类诊断已写入生成器状态目录（私有，不发布）")
    finally:
        shutil.rmtree(gdir, ignore_errors=True)


def _gate_dates(probs) -> list[str]:
    """合并审查 R2 M04：日历门问题文本只取经白名单校验的日期（YYYY-MM-DD 且为合法日期），去重排序，最多 20 个。"""
    out = set()
    for p in probs:
        for d in re.findall(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)", str(p)):
            try:
                dt.date.fromisoformat(d)
                out.add(d)
            except ValueError:
                pass
    return sorted(out)[:20]


def _gate_diag(cfg, rec: dict):
    """日历门分类、退出码和许可日期写入生成器状态目录下的私有文件（work_dir/diagnostics/；不进入发布物、不进入主日志）。"""
    try:
        d = os.path.join(cfg.work_dir, "diagnostics")
        os.makedirs(d, exist_ok=True)
        t = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        with open(os.path.join(d, f"calendar_gate_{t}.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=1)
    except OSError:
        pass                                             # 诊断写失败不影响停发


def baseline_has_display(cfg, st: dict) -> bool:
    """已发布基线（published）或本地最新提交（待推）中是否已有 data/wprime_display.json。"""
    for c in {st.get("published"), st.get("last_commit")} - {None}:
        if _tracked(cfg, c, WPD_REL):
            return True
    return False


def check_switch_continuity(cfg, st: dict, src):
    """合并审查 R1 B01：已有切换状态（候选的 switch、pending_switch、switch_done 任一）或基线已含显示文件，
    而启用标志缺失 → 停止发布（2），不生成提交（撤销展示须另出设计，v6 §4）。标志存在但无效由 bound_switch 停发。
    从未切换且无标志 → 不受影响（与切换前逐字节相同）。本核对不依赖当前是否有投影。"""
    if bound_switch(src) is not None:
        return
    why = [k for k in ("pending_switch", "switch_done") if st.get(k)]
    if (st.get("candidate") or {}).get("switch"):
        why.append("candidate.switch")
    if baseline_has_display(cfg, st):
        why.append(f"基线已含 {WPD_REL}")
    if why:
        raise Refuse(f"两级预警展示已切换（{'、'.join(why)}），但启用标志 display_switch.json 缺失：停止发布，"
                     "不回退旧展示（撤销展示须另出设计）")


WPD_KNOWN_SCHEMAS = (WPD_SCHEMA, WPD_SCHEMA_3, WPD_SCHEMA_4)
# 审计第一批 M04：/4→/4 只允许 rows 末尾追加；以下顶层字段与 backtest_rows 按规范 JSON 字节不变（顶层 version 不比较）
WPD_V4_PROTECTED = ("schema", "launch_date", "backtest_start", "backtest_end", "switch_record_date", "forward_start",
                    "display_rebase_sha256", "effective_date")
_ABSENT = object()


def baseline_display(cfg, commit: str) -> tuple[str, object, bytes | None]:
    """审计第一批 M04：读取基线提交中的显示文件，不抛出。返回 (kind, 内容, 原字节)：kind 为 ok（已解析，类型未核对）、
    absent（提交存在、路径不存在）、no_commit（提交不存在）、unreadable（对象读取失败）、unparseable。
    不改变 baseline_schema 对其他调用方的语义。"""
    if git(cfg, "cat-file", "-e", f"{commit}^{{commit}}").returncode != 0:
        # 单独核实对象是否缺失，仓库访问错误不能解释为提交不存在。
        probe = _run_git(cfg, ("cat-file", "--batch-check"), data=(commit + "\n").encode())
        if probe.returncode == 0 and probe.stdout == (commit + " missing\n").encode():
            return "no_commit", None, None
        return "unreadable", None, None
    if git(cfg, "cat-file", "-e", f"{commit}:{WPD_REL}").returncode != 0:
        # cat-file 失败本身不能证明路径不存在，只有成功列树且无匹配才算缺失。
        tree = git(cfg, "ls-tree", "-z", "--full-tree", commit, "--", WPD_REL)
        if tree.returncode == 0 and not tree.stdout:
            return "absent", None, None
        return "unreadable", None, None
    r = _run_git(cfg, ("show", f"{commit}:{WPD_REL}"))
    if r.returncode != 0:
        return "unreadable", None, None
    try:
        obj = json.loads(r.stdout.decode("utf-8"))
        _wp_canon(obj)  # 拒绝非有限数值（包括指数溢出）及不可规范编码的字符串
        return "ok", obj, r.stdout
    except (ValueError, RecursionError):
        return "unparseable", None, r.stdout


def display_structure_problem(o) -> str | None:
    """显示文件结构：对象、schema 已知、rows/backtest_rows 为数组且每行为对象。合法 → None。"""
    if not isinstance(o, dict):
        return "不是对象"
    if o.get("schema") not in WPD_KNOWN_SCHEMAS:
        return "schema 未知"
    for k in ("rows", "backtest_rows"):
        if not isinstance(o.get(k), list):
            return f"{k} 不是数组"
        if not all(isinstance(x, dict) for x in o[k]):
            return f"{k} 含非对象的行"
    return None


BASELINE_READ_TEXT = {"no_commit": "提交不存在", "absent": "缺显示文件", "unreadable": "对象读取失败",
                      "unparseable": "无法解析"}


def _is_rebased(read) -> bool:
    kind, o, _ = read
    return kind == "ok" and isinstance(o, dict) and o.get("schema") in WPD_REBASED_SCHEMAS


def read_baselines(cfg, commits) -> dict:
    """读取各基线。读取错误不得当作首次切换，已激活的基线也不允许缺文件。"""
    reads = {}
    for c in commits:
        if c and c not in reads:
            reads[c] = baseline_display(cfg, c)
    activated = any(_is_rebased(r) for r in reads.values())
    for c, (kind, o, _) in reads.items():
        if kind == "absent" and not activated:
            continue
        why = BASELINE_READ_TEXT.get(kind) or display_structure_problem(o)
        if why:
            raise Refuse(f"两级预警展示：基线 {c[:12]} 的 {WPD_REL} {why}（基线不可读）：停止发布")
    return reads


def has_activation_evidence(cfg) -> bool:
    return cfg.wprime_effective_date is not None or os.path.exists(_record_path(cfg))


def publication_baselines(cfg, published, current):
    """首发记录或 /4 配置独立于显示文件。不能因文件缺失或回到 /2 就当作尚未激活。"""
    reads = read_baselines(cfg, (published, current))
    if has_activation_evidence(cfg) and (not published or not _is_rebased(reads[published])):
        raise Refuse("两级预警展示：无法确认已激活的 /3 或 /4 基线：停止发布")
    return reads


def publication_schema(cfg, st):
    """待推已由对账核验。无待推时在选择旧格式兼容分支之前核实两份基线。"""
    last = st.get("last_commit")
    if st.get("pending") or not has_activation_evidence(cfg):
        return baseline_schema(cfg, last)
    reads = publication_baselines(cfg, st.get("published"), last)
    if not last or not _is_rebased(reads[last]):
        raise Refuse("两级预警展示：无法确认已激活的 /3 或 /4 基线：停止发布")
    return reads[last][1]["schema"]


def v4_baseline_problem(old: dict, new: dict) -> str | None:
    """审计第一批 M04 第 1–2 条：基线 /4 → 新 /4。受保护顶层字段（含是否存在）与 backtest_rows 逐行、已发布 rows 前缀
    逐行按规范 JSON 字节（_wp_canon）不变，rows 只允许末尾追加。合法 → None；否则返回停发原因（一句）。"""
    if new.get("schema") != WPD_SCHEMA_4:
        return f"已发布为 /4，新显示文件为 {new.get('schema')}（不得退回旧格式，须另行审批）"
    canon = lambda x: b"<absent>" if x is _ABSENT else _wp_canon(x)
    for k in WPD_V4_PROTECTED:
        if canon(old.get(k, _ABSENT)) != canon(new.get(k, _ABSENT)):
            if k == "effective_date":
                return "/4 生效日 effective_date 与已发布版本不同（须另行审批）"
            return f"{k} 与已发布版本不同"
    o_bt, n_bt = old["backtest_rows"], new.get("backtest_rows")
    if not isinstance(n_bt, list) or len(o_bt) != len(n_bt) or any(canon(a) != canon(b) for a, b in zip(o_bt, n_bt)):
        return "已发布的回测行被改变"
    o_rows, n_rows = old["rows"], new.get("rows")
    if not isinstance(n_rows, list) or len(n_rows) < len(o_rows) \
            or any(canon(a) != canon(b) for a, b in zip(o_rows, n_rows[:len(o_rows)])):
        return "已发布的逐日记录行被删除、改写或不在末尾追加"
    return v4_display_problem(new)


def v4_display_problem(display: dict) -> str | None:
    """首次迁移与日常追加共用 /4 公开契约。核对展示值，不重新计算灯值。"""
    if sorted(display) != WPD_TOP_KEYS_4:
        missing = [key for key in WPD_TOP_KEYS_4 if key not in display]
        return "/4 顶层字段缺失：" + "、".join(missing) if missing else "/4 顶层字段含未知字段"
    if not _date_ok(display["effective_date"]):
        return "/4 生效日 effective_date 缺失或非法"
    rebase_sha = display["display_rebase_sha256"]
    if not isinstance(rebase_sha, str) or not HEX64.fullmatch(rebase_sha):
        return "/4 display_rebase_sha256 格式非法"
    for key, label in (("rows", "逐日记录"), ("backtest_rows", "回测记录")):
        rows = display.get(key)
        if not isinstance(rows, list) or not rows:
            return f"/4 {label}须为非空数组"
        fields = WPD_SITE_EXCEPTIONS_4[(WPD_REL, f"$.{key}[*]")]
        previous = ""
        for row in rows:
            if not isinstance(row, dict) or sorted(row) != fields:
                return f"/4 {label}字段不完整或含未知字段"
            day = row["date"]
            if not _date_ok(day) or day <= previous:
                return f"/4 {label}日期非法、重复或倒序"
            previous = day
            red, streak, g2 = row["red_display"], row["red_off_streak"], row["g2"]
            # Python 的 True == 1、1.0 == 1，须先检查类型，再按展示层级真值表核对。
            if not (_int_or_null(red, hi=1) and _int_or_null(g2, hi=1)
                    and type(streak) is int and 0 <= streak <= 3
                    and (red is not None or streak == 0)
                    and row["tier_display"] == wpd_tier(red, g2)):
                return f"/4 {label} {day} 的 B0 字段类型、取值或层级不符"
    # 两组行已非空且日期合法，先核对首末行，再比较日期分界。
    if display["forward_start"] != display["rows"][0]["date"]:
        return "/4 forward_start 与逐日首行日期不符"
    if display["backtest_end"] != display["backtest_rows"][-1]["date"]:
        return "/4 backtest_end 与回测末行日期不符"
    if display["backtest_end"] >= display["forward_start"]:
        return "/4 backtest_end 须早于 forward_start"
    return None


def display_transition_problem(old: dict, new: dict) -> str | None:
    """审计第一批 M04 第 1 条放行范围（无例外）：只处理涉及 /4 的转换；返回 None 表示放行，"legacy" 表示交给原逻辑
    （/3→/3、/2→/3、/2→/2 等），其余字符串为停发原因。"""
    o_s, n_s = old.get("schema"), new.get("schema")
    if o_s == WPD_SCHEMA_4:
        return v4_baseline_problem(old, new)
    if n_s == WPD_SCHEMA_4:
        if o_s == WPD_SCHEMA_3:
            return v4_display_problem(new)               # 首次迁移不比较 /3 历史，仍须符合 /4 契约
        if o_s == WPD_SCHEMA:
            return None                                  # /2→/4 维持原逻辑（不比较）
        return f"基线显示文件 schema 未知（{o_s}）"
    return "legacy"


def check_display_baseline(cfg, st: dict, disp: dict, *, unchanged=False):
    """v6 §2 第 4 条、v9 §B.2：与已发布基线（state.json 的 published）及待推版本（last_commit）比较——已发布日期集合
    只增不减、已发布行逐字节不变、只在末尾追加；回测行、上线日、回测起止与切换记录日不变。不符 → 停止发布。
    审计第一批 M04：/4→/4 只允许 rows 末尾追加（规范 JSON 字节比较）；/3→/4 放行；/4→/3、/2 停发；任一基线已含
    /3 或 /4 时另一基线读取失败即停发。调用方用本次重新生成的显示数据，在版本判断之前调用（"无变化"出口同样经过）。"""
    reads = read_baselines(cfg, (st.get("published"), st.get("last_commit")))
    for c, (kind, old, _) in reads.items():
        if kind == "absent":
            continue                                     # 成功列树且确认尚无显示文件
        if isinstance(old, dict) and isinstance(disp, dict):
            why = display_transition_problem(old, disp)
            if why is None:
                # 无变化时不会写出新行，当前版本必须已经包含整个历史。
                if unchanged and c == st.get("last_commit") and old["schema"] == WPD_SCHEMA_4 \
                        and len(old["rows"]) != len(disp["rows"]):
                    raise Refuse("两级预警展示：已发布的逐日记录行被删除、改写或不在末尾追加：停止发布")
                continue
            if why != "legacy":
                raise Refuse(f"两级预警展示：{why}：停止发布")
        if old.get("schema") == WPD_SCHEMA and disp.get("schema") == WPD_SCHEMA_3:
            check_migration(old, disp)                   # 补充 B §7.2：首个 /3 相对已发布 /2 的迁移门
            continue
        for k in ("schema", "launch_date", "backtest_start", "backtest_end", "switch_record_date", "forward_start",
                  "display_rebase_sha256"):
            if old.get(k) != disp.get(k):
                raise Refuse(f"两级预警展示：{k} 与已发布版本不同：停止发布")
        if old.get("backtest_rows") != disp["backtest_rows"]:
            raise Refuse("两级预警展示：已发布的回测行被改变：停止发布")
        o_rows, n_rows = old.get("rows") or [], disp["rows"]
        if len(n_rows) < len(o_rows) or n_rows[:len(o_rows)] != o_rows:
            raise Refuse("两级预警展示：已发布的逐日记录行被删除、改写或不在末尾追加：停止发布")


def check_migration(old: dict, new: dict):
    """补充 B §7.2：冻结回测行规范字节与三个日期保留；只移出 rows 中 [D_launch, L″) 的行，每日在延伸行恰好一行；
    ≥ L″ 的旧行逐字节保留、只追加；backtest_end < forward_start = rows[0].date。不符 → 停止发布。"""
    L2 = new["forward_start"]
    for k in ("launch_date", "backtest_start", "switch_record_date"):
        if old.get(k) != new.get(k):
            raise Refuse(f"迁移门：{k} 未保留：停止发布")
    o_bt, n_bt = old.get("backtest_rows") or [], new["backtest_rows"]
    if [_wp_canon(x) for x in n_bt[:len(o_bt)]] != [_wp_canon(x) for x in o_bt]:
        raise Refuse("迁移门：冻结回测行被改变：停止发布")
    ext = n_bt[len(o_bt):]
    dates = [x["date"] for x in ext]
    if not ext or len(set(dates)) != len(dates) or dates != sorted(dates) or dates[0] != old["launch_date"] \
            or dates[-1] != new["backtest_end"] or not new["backtest_end"] < L2:
        raise Refuse("迁移门：延伸行的日期范围不符：停止发布")
    o_rows = old.get("rows") or []
    moved, kept = [r for r in o_rows if r["date"] < L2], [r for r in o_rows if r["date"] >= L2]
    if not {r["date"] for r in moved} <= set(dates):
        raise Refuse("迁移门：移出的旧行在延伸行中没有对应日期：停止发布")
    n_rows = new["rows"]
    if not n_rows or n_rows[0]["date"] != L2 or [_wp_canon(x) for x in n_rows[:len(kept)]] != [_wp_canon(x) for x in kept]:
        raise Refuse("迁移门：≥ L″ 的已发布行被删除、改写或不在开头保留：停止发布")


def _positions(o, pos="$"):
    if isinstance(o, dict):
        for k, v in o.items():
            yield pos, k
            yield from _positions(v, f"{pos}.{k}")
    elif isinstance(o, list):
        for v in o:
            yield from _positions(v, f"{pos}[*]")


def site_key_problems(rel: str, o, schema: str = WPD_SCHEMA) -> list[str]:
    """v9 §B.3 按"文件路径＋JSON 位置＋允许键"扫描一个公开 JSON（与 wprime/publish.py 的 site_key_problems 同一规则）。
    补充 B §8：schema 选择 /2 或 /3 的精确键表。
    长期趋势 R（试运行）：data/trend_r.json 使用独立白名单，不改动 WPD_SITE_EXCEPTIONS*。"""
    if rel == TREND_R_REL:
        tr_allow = {"$": TREND_R_TOP_KEYS, "$.rows[*]": TREND_R_ROW_KEYS}
        probs = []
        for pos, k in _positions(o):
            allowed = tr_allow.get(pos)
            if k in WPD_SITE_GLOBAL_BANNED:
                probs.append(f"{rel} {pos}：含全局禁止的键 {k}")
            elif allowed is None or k not in allowed:
                probs.append(f"{rel} {pos}：键 {k} 不在 trend_r 白名单内")
        return probs
    table = {WPD_SCHEMA_3: WPD_SITE_EXCEPTIONS_3, WPD_SCHEMA_4: WPD_SITE_EXCEPTIONS_4}.get(schema, WPD_SITE_EXCEPTIONS)
    probs = []
    for pos, k in _positions(o):
        allowed = table.get((rel, pos))
        if k in WPD_SITE_GLOBAL_BANNED:
            probs.append(f"{rel} {pos}：含全局禁止的键 {k}")
        elif (rel, pos) in WPD_SITE_EXHAUSTIVE or (rel == WPD_REL):
            if allowed is None or k not in allowed:
                probs.append(f"{rel} {pos}：键 {k} 不在扫描例外表内")
        elif (k in WPD_SITE_POLICED or k in WPD_V4_ONLY_KEYS) and (allowed is None or k not in allowed):
            probs.append(f"{rel} {pos}：W′ 键 {k} 出现在扫描例外表外的位置")
    return probs


def scan_wprime_site(out_dir: str, files: list[str], src):
    """公开出口的 W′ 扫描（v6 §2、v9 §B.3）：attest/wprime/ 之外的全部发布文件——JSON 按位置与键扫描；
    任何文件不得含主行 row_hash、盐（十六进制）或主行明文。attest/wprime/ 由 project_wprime 扫描。"""
    F = (src.get("wprime") or {}).get("files") or {}
    secrets, plain = set(), []
    for l in _wp_lines(F.get("#main")):
        try:
            secrets.add(str(json.loads(l)["row_hash"]).lower()); plain.append(l)
        except (ValueError, KeyError, TypeError):
            pass
    for l in _wp_lines(F.get("#salts")):
        try:
            secrets.add(str(json.loads(l)["salt_hex"]).lower())
        except (ValueError, KeyError, TypeError):
            pass
    secrets = {h for h in secrets if re.fullmatch(r"[0-9a-f]{64}", h)}
    schema = WPD_SCHEMA
    if WPD_REL in files:
        with open(os.path.join(out_dir, *WPD_REL.split("/")), "rb") as f:
            schema = json.loads(f.read().decode("utf-8")).get("schema")
    for rel in files:
        if rel.startswith(f"{WPRIME_PREFIX}/"):
            continue
        with open(os.path.join(out_dir, *rel.split("/")), "rb") as f:
            b = f.read()
        low = b.lower()
        if any(h.encode() in low for h in secrets):
            raise Refuse(f"W′ 扫描：{rel} 含未加盐的 row_hash 或盐")
        if any(l and l in b for l in plain):
            raise Refuse(f"W′ 扫描：{rel} 含主行明文")
        if rel.endswith(".json"):
            probs = site_key_problems(rel, json.loads(b.decode("utf-8")), schema)
            if probs:
                raise Refuse(f"W′ 扫描：{probs[0]}")


# ---------------------------------------------------------------- 补充 B：激活门、发布状态与首发前恢复点（合并版 §3、§6.1、§7）
def _code_blob(cfg, rel: str) -> bytes | None:
    """只有成功列树且路径未命中才表示缺失。命中后读对象失败一律停发。"""
    tree = _code_git(cfg, "ls-tree", "-z", "--full-tree", "--name-only", "HEAD", "--", rel)
    if tree.returncode:
        raise Refuse("代码仓库目录读取失败：保留现场，停止发布")
    if tree.stdout == b"":
        return None
    if tree.stdout != rel.encode() + b"\0":
        raise Refuse("代码仓库目录项异常：保留现场，停止发布")
    blob = _code_git(cfg, "cat-file", "blob", f"HEAD:{rel}")
    if blob.returncode:
        raise Refuse("代码仓库对象读取失败：保留现场，停止发布")
    return blob.stdout


def _code_git(cfg, *args):
    """读代码仓库的 Git 对象。读错误或超时 → 视为取不到（调用方按"证据缺失"走 /2 门或停发），不抛出。"""
    return _run_git(cfg, args, repo=cfg.code_repo_dir, timeout=CODE_GIT_TIMEOUT_S)


def _code_rev_blob(cfg, rev: str, rel: str) -> bytes | None:
    r = _code_git(cfg, "cat-file", "blob", f"{rev}:{rel}")
    return r.stdout if r.returncode == 0 else None


def _rebase_line(s: str):
    """勘误 A（发布激活门独立实现）：合法 → (seq, 日期)；任何变体 → None。"""
    m = REBASE_LINE.fullmatch(s)
    if not m:
        return None
    try:
        dt.date.fromisoformat(m.group(2))
    except ValueError:
        return None
    return int(m.group(1)), m.group(2)


def _rebase_lines(b: bytes | None, is_csv: bool) -> tuple[list, list[str]]:
    rows, probs = [], []
    try:
        text = (b or b"").decode("utf-8-sig" if is_csv else "utf-8")
    except UnicodeDecodeError as e:
        return [], [f"登记文件不是合法 UTF-8（字节位置 {e.start}）"]
    for raw in text.split("\n"):
        line = raw.rstrip("\r")
        if is_csv:
            cols = line.split(",", 1)
            if len(cols) < 2 or not cols[1].startswith(REBASE_LINE_HEAD):
                continue
            body = cols[1].rsplit(",", 1)[0] if "," in cols[1] else None
            got = _rebase_line(body) if body is not None and body.count("L″=") == 1 else None
        else:
            if not line.startswith(REBASE_LINE_HEAD):
                continue
            got = _rebase_line(line)
        if got is None:
            probs.append("登记行格式不符（勘误 A）")
        else:
            rows.append((got[0], got[1], line))
    seqs = sorted(r[0] for r in rows)
    if not seqs:
        probs.append("没有登记行")
    elif len(set(seqs)) != len(seqs):
        probs.append("登记行 seq 重复")
    elif seqs != list(range(1, len(seqs) + 1)):
        probs.append("登记行 seq 缺号")
    return rows, probs


def rebase_registration_problems(cfg) -> tuple[dict | None, list[str]]:
    """§3.1 与勘误 A：发布激活门自己读取 HEAD 与证据提交 E 的 Git 对象并核对。"""
    r = _code_git(cfg, "rev-parse", "--verify", "HEAD^{commit}")
    h = r.stdout.decode().strip() if r.returncode == 0 else ""
    rb = _code_rev_blob(cfg, h, REBASE_REG_REL) if h else None
    if rb is None:
        return None, ["机器登记不存在"]
    try:
        reg = json.loads(rb.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return None, ["机器登记无法解析"]
    if not isinstance(reg, dict) or sorted(reg) != REBASE_REG_KEYS or type(reg["seq"]) is not int or reg["seq"] < 1 \
            or not all(isinstance(reg[k], str) for k in REBASE_REG_KEYS if k != "seq"):
        return None, ["机器登记的键或类型不符"]
    e, probs = reg["registered_commit"], []
    if reg["prereg_path"] != REBASE_PREREG_REL:
        probs.append("机器登记的 prereg_path 不符")
    if not re.fullmatch(r"[0-9a-f]{40}", e) or e == h or _code_git(cfg, "merge-base", "--is-ancestor", e, h).returncode != 0:
        return None, probs + ["registered_commit 不是 HEAD 的真祖先"]
    history = _code_git(cfg, "log", "--format=%H", "HEAD", "--", REBASE_REG_REL)
    if history.returncode or not history.stdout.strip():
        return None, probs + ["无法核实机器登记历史"]
    if e in history.stdout.decode().split():
        probs.append("registered_commit 是修改机器登记的提交")
    blob = _code_git(cfg, "rev-parse", "--verify", "-q", f"{e}:{REBASE_PREREG_REL}").stdout.decode().strip()
    if blob != reg["prereg_blob"]:
        probs.append("预登记 blob 与证据提交不符")
    if _sha_b(reg["csv_row"].encode("utf-8")) != reg["csv_row_sha256"]:
        probs.append("csv_row 的 SHA-256 不符")
    want = (reg["seq"], reg["forward_start"])
    for rev, what in ((h, "HEAD"), (e, "证据提交 E")):
        rows, bad = _rebase_lines(_code_rev_blob(cfg, rev, REBASE_CSV_REL), True)
        probs += [f"{what} CSV：{x}" for x in bad]
        if rows and max(rows)[:3] != (*want, reg["csv_row"]):
            probs.append(f"{what} CSV 中 seq 最大的授权行与机器登记不符")
        rows, bad = _rebase_lines(_code_rev_blob(cfg, rev, REBASE_PREREG_REL), False)
        probs += [f"{what} 预登记：{x}" for x in bad]
        if rows and max(rows)[:2] != want:
            probs.append(f"{what} 预登记最高 seq 的登记与机器登记不符")
    return dict(seq=reg["seq"], forward_start=reg["forward_start"], registration_sha256=_sha_b(rb)), probs


def rebase_release_problems(cfg, want_sha, historical_generator=False) -> list[str]:
    """M05：清单字节 = 批准引用；deploy_commit 是 HEAD 或其祖先；三文件在该提交、HEAD 与实际运行的磁盘文件上都等于清单。"""
    b = _code_blob(cfg, REBASE_RELEASE_REL)
    if b is None:
        return ["迁移发布清单不存在"]
    if _sha_b(b) != want_sha:
        return ["迁移发布清单字节与批准文件的引用不符"]
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return ["迁移发布清单无法解析"]
    if not isinstance(o, dict) or sorted(o) != sorted(["deploy_commit", "schema", *REBASE_RELEASE_FILES]) \
            or o["schema"] != REBASE_RELEASE_SCHEMA:
        return ["迁移发布清单字段或 schema 不符"]
    c = o["deploy_commit"]
    if not (isinstance(c, str) and re.fullmatch(r"[0-9a-f]{40}", c)) \
            or _code_git(cfg, "merge-base", "--is-ancestor", c, "HEAD").returncode != 0:
        return ["迁移发布清单的 deploy_commit 不是 HEAD 或其祖先"]
    norm = lambda x: _sha_b(x.replace(b"\r\n", b"\n"))
    for k, rel in REBASE_RELEASE_FILES.items():
        revisions = (c,) if historical_generator and k == "generator_sha256" else (c, "HEAD")
        for rev in revisions:
            x = _code_rev_blob(cfg, rev, rel)
            if x is None or norm(x) != o[k]:
                return [f"迁移发布清单：{rel} 在 {rev[:12]} 的哈希不符"]
        if len(revisions) == 1:
            # /4 已签新生成器；旧清单仍绑定首次 /3 当时的代码。审计第一批 M04 当前层：实际运行的生成器 = HEAD 同名文件
            # （CRLF 归一后），只拦截未提交的现场修改；已提交但未经审批的代码无法识别（发起人已接受的剩余风险）
            hb, disk = _code_rev_blob(cfg, "HEAD", rel), running_file_bytes(rel)
            if hb is None or disk is None or norm(hb) != norm(disk):
                return [f"生成器核对：实际运行的 {rel} 与代码仓库 HEAD 不一致或不可读（CRLF 归一后），"
                        "服务器上可能有未提交的修改"]
            continue
        disk = running_file_bytes(rel)
        if disk is None:
            return [f"迁移发布清单：实际运行的 {rel} 不可读"]
        if norm(disk) != o[k]:
            return [f"迁移发布清单：实际运行的 {rel} 不符"]
    return []


def running_file_bytes(rel: str) -> bytes | None:
    """实际运行的代码文件（本文件所在仓库的工作区）字节；不可读 → None。"""
    try:
        with open(os.path.join(os.path.dirname(HERE), *rel.split("/")), "rb") as f:
            return f.read()
    except OSError:
        return None


def parse_rebase(b: bytes) -> dict:
    """重设件结构、规范字节、逐行哈希与延伸行取值。不符 → Refuse。"""
    o = _canon_json(b, "重设件")
    if not isinstance(o, dict) or sorted(o) != WPD_REBASE_KEYS or o["schema"] != WPD_REBASE_SCHEMA:
        raise Refuse("重设件结构不符")
    rows = o["extension_rows"]
    if not isinstance(rows, list) or not rows or o["row_count"] != len(rows) \
            or o["row_sha256s"] != [_sha_b(_wp_canon(r)) for r in rows]:
        raise Refuse("重设件逐行哈希或行数不符")
    prev = ""
    for r in rows:
        if not isinstance(r, dict) or sorted(r) != WPD_BT_KEYS or r["source"] != "backtest":
            raise Refuse("重设件延伸行字段不符")
        if not (isinstance(r["date"], str) and DATE_RX.match(r["date"]) and r["date"] > prev and _flag01(r["w_prime"])
                and _flag01(r["g2"]) and _int_or_null(r["a_prime"]) and r["a_prime"] is not None
                and _int_or_null(r["n_prime"]) and r["tier"] == wpd_tier(r["w_prime"], r["g2"])
                and (r["spx_close"] is None or (isinstance(r["spx_close"], (int, float))
                                                and not isinstance(r["spx_close"], bool)
                                                and math.isfinite(r["spx_close"]) and r["spx_close"] > 0))):
            raise Refuse(f"重设件延伸行取值不合规：{r.get('date')}")
        prev = r["date"]
    if not (isinstance(o["forward_start"], str) and DATE_RX.match(o["forward_start"]) and prev < o["forward_start"]):
        raise Refuse("重设件的 forward_start 不合规")
    return o


def rebase_activation_gate(cfg, src) -> tuple[list[str], dict | None]:
    """以子进程调用独立核对脚本的激活门（日期登记、L″ 交易日、延伸段日历）。生成器本身仍只用标准库。"""
    root = os.path.dirname(HERE)
    py = cfg.wprime_python or next((p for p in (os.path.join(root, ".venv", "Scripts", "python.exe"),
                                                os.path.join(root, ".venv", "bin", "python")) if os.path.isfile(p)), None)
    tool = os.path.join(root, "tools", "verify_display_rebase.py")
    if not py or not os.path.isfile(py) or not os.path.isfile(tool):
        return ["激活门无法运行：缺少解释器或核对脚本"], None
    gdir = tempfile.mkdtemp(dir=cfg.work_dir, prefix="calgate-")
    try:
        wd = os.path.join(gdir, WPRIME_SUBDIR)
        os.makedirs(wd)
        for name, fn in (("#rebase", WPD_REBASE_FILE), ("#launch", WPRIME_LAUNCH_FILE)):
            with open(os.path.join(wd, fn), "wb") as f:
                f.write(src["wprime"]["files"][name])
        try:
            r = subprocess.run([py, tool, "--activation-gate", wd, "--repo", cfg.code_repo_dir], capture_output=True,
                               text=True, encoding="utf-8", errors="replace", timeout=CALENDAR_GATE_TIMEOUT_S, cwd=root)
        except (subprocess.TimeoutExpired, OSError) as e:
            return [f"激活门无法运行：{type(e).__name__}"], None
        try:
            out = json.loads(r.stdout.strip().splitlines()[-1])
            return ([] if r.returncode == 0 and out.get("ok") else list(out.get("problems") or ["激活门未通过"])), \
                out.get("registration")
        except (ValueError, IndexError, AttributeError):
            return [f"激活门输出无法解析（退出码 {int(r.returncode)}）"], None
    finally:
        shutil.rmtree(gdir, ignore_errors=True)


def rebase_problems(cfg, src) -> tuple[dict | None, list[str]]:
    """§3、§4.3、§7.1 全部核对（只读绑定字节与代码仓库 HEAD 的 Git 对象）。通过 → (use, [])；否则 (None, 原因)。"""
    F = (src.get("wprime") or {}).get("files") or {}
    if "#rebase" not in F:
        return None, ["激活路径没有重设件"]
    b = F["#rebase"]
    try:
        doc = parse_rebase(b)
        rb_sha = _sha_b(b)
        ab = _code_blob(cfg, REBASE_APPROVED_REL)
        if ab is None:
            return None, ["重设件没有批准文件"]
        try:
            ap = json.loads(ab.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            return None, ["批准文件无法解析"]
        if not isinstance(ap, dict) or sorted(ap) != REBASE_APPROVED_KEYS:
            return None, ["批准文件字段不符"]
        if ap["display_rebase_sha256"] != rb_sha or ap["seq"] != doc["seq"] or ap["forward_start"] != doc["forward_start"]:
            return None, ["重设件与批准值不符"]
        if not (isinstance(ap["verify_output_sha256"], str) and HEX64.fullmatch(ap["verify_output_sha256"])):
            return None, ["批准文件的独立核对摘要不是完整的 64 位十六进制 SHA-256"]
        rg = _code_blob(cfg, REBASE_REG_REL)
        if rg is None or _sha_b(rg) != ap["registration_sha256"]:
            return None, ["批准文件绑定的机器登记哈希与当前不符"]
        info, probs = rebase_registration_problems(cfg)          # 勘误 A 第 5 条：发布激活门自己解析
        if probs or info is None:
            return None, probs or ["机器登记核对未通过"]
        if (info["seq"], info["forward_start"]) != (doc["seq"], doc["forward_start"]):
            return None, ["重设件的 seq 或日期与当前登记不符"]
        probs = rebase_release_problems(cfg, ap["release_manifest_sha256"],
                                         historical_generator=src.get("wprime_effective_date") is not None)
        if probs:
            return None, probs
        probs = [f"旧原件 {n} 的 SHA-256 与重设件不符" for n, k in (("#launch", "launch_sha256"),
                                                                   ("#backtest", "display_backtest_sha256"),
                                                                   ("#switch", "display_switch_sha256"))
                 if n not in F or _sha_b(F[n]) != doc[k]]
        if probs:
            return None, probs
        L2 = doc["forward_start"]
        row = next((o for o in _main_chain(F) if o["date"] == L2), None)
        if row is None or row.get("status") not in REBASE_FIRST_STATUS:
            return None, [f"L″（{L2}）当日主行不存在或状态不符"]
        s = _salts(F).get(L2)
        sb = bound_wprime(src)["files"].get(f"{WPRIME_PREFIX}/attest/{L2}.json")
        if s is None or sb is None or s.get("row_hash") != row["row_hash"] or json.loads(sb.decode("utf-8")).get("commit") \
                != _sha_b(bytes.fromhex(s["salt_hex"]) + bytes.fromhex(row["row_hash"])):
            return None, [f"L″（{L2}）当日盐、摘要或承诺核对未通过"]
    except Refuse as e:
        return None, [str(e)]
    except (KeyError, TypeError, ValueError) as e:
        return None, [f"重设件核对失败：{type(e).__name__}"]
    probs, reg = rebase_activation_gate(cfg, src)
    if probs:
        return None, probs
    if not reg or reg.get("seq") != ap["seq"] or reg.get("forward_start") != ap["forward_start"] \
            or reg.get("registration_sha256") != ap["registration_sha256"]:
        return None, ["批准文件与当前日期登记不符：批准已失效"]
    return dict(forward_start=doc["forward_start"], extension_rows=doc["extension_rows"], sha256=rb_sha, seq=doc["seq"],
                launch_sha256=doc["launch_sha256"], display_backtest_sha256=doc["display_backtest_sha256"],
                display_switch_sha256=doc["display_switch_sha256"], approved_sha256=_sha_b(ab),
                release_manifest_sha256=ap["release_manifest_sha256"]), []


def rebase_binding(use: dict) -> dict:
    return dict(display_rebase_sha256=use["sha256"], launch_sha256=use["launch_sha256"],
                display_backtest_sha256=use["display_backtest_sha256"], display_switch_sha256=use["display_switch_sha256"],
                approved_sha256=use["approved_sha256"], release_manifest_sha256=use["release_manifest_sha256"])


def rebase_published_problem(cfg, st: dict) -> str | None:
    """审查 R1 B03：制备入口在同组锁内、任何写入前调用。已发布 /3 或无法排除 → 返回原因；可以制备 → None。"""
    if os.path.exists(_record_path(cfg)) or st.get("pending_rebase") or st.get("first_unrecorded") \
            or (st.get("candidate") or {}).get("rebase"):
        return "已有首发记录或 /3 待推、候选、待写首发记录"
    for c in {st.get("published"), st.get("last_commit"), head(cfg)} - {None}:
        if baseline_schema(cfg, c) in WPD_REBASED_SCHEMAS:
            return "基线已是 /3 或 /4"
    tip = remote_main_timeout(cfg)
    if tip is None:
        return "取不到实时远端 main，无法排除已发布 /3"
    if tip != (st.get("published") or head(cfg)):
        return "实时远端 main 与本地已确认基线不一致，无法排除已发布 /3"
    return None


def baseline_schema(cfg, commit: str | None) -> str | None:
    if not commit:
        return None
    r = _run_git(cfg, ("show", f"{commit}:{WPD_REL}"))
    if r.returncode != 0:
        if _git_has_file(cfg, commit, WPD_REL) == (True, False):
            return None
        raise Refuse("基线显示文件无法读取")
    try:
        obj = json.loads(r.stdout.decode("utf-8"))
    except (ValueError, RecursionError):
        raise Refuse(f"基线 {commit[:12]} 的 {WPD_REL} 无法解析")
    if not isinstance(obj, dict):
        raise Refuse(f"基线 {commit[:12]} 的 {WPD_REL} 不是对象")
    return obj.get("schema")


def remote_main_timeout(cfg, timeout: int = 60) -> str | None:
    """§6.1：实时远端 main，超时或失败 → None。"""
    r = _run_git(cfg, ("ls-remote", "origin", "refs/heads/main"), timeout=timeout)
    return _parse_tip(r.returncode, r.stdout.decode("ascii", "replace")) or None


def rebase_seal_problem(cfg, st: dict) -> str | None:
    """§6.1 封存条件（调用方持锁且已对账）：满足 → None；否则返回原因。拒绝封存不影响网站发布。"""
    if st.get("pending") or (st.get("candidate") or {}):
        return "发布状态有待推提交或未决候选"
    if os.path.exists(_record_path(cfg)) or st.get("pending_rebase"):
        return "已有首发记录或 /3 待推记录"
    h = head(cfg)
    if not h or h != st.get("published"):
        return "本地 Pages HEAD 不等于已确认基线"
    tip = remote_main_timeout(cfg)
    if tip is None:
        return "取不到实时远端 main"
    if tip != h:
        return "实时远端 main 不等于本地已确认基线"
    if not repo_clean(cfg):
        return "Pages 工作目录不干净"
    kind = baseline_schema(cfg, h)
    if kind != WPD_SCHEMA:
        return f"基线不是 /2（{kind}）：/3 已生效或尚未切换"
    p = os.path.join(cfg.repo_dir, *WPD_REL.split("/"))
    try:
        with open(p, "rb") as f:
            if json.loads(f.read().decode("utf-8")).get("schema") != WPD_SCHEMA:
                return "工作目录有 /3 痕迹"
    except (OSError, UnicodeDecodeError, ValueError):
        return "工作目录的显示文件不可读"
    return None


def _record_path(cfg) -> str:
    return os.path.join(cfg.work_dir, REBASE_RECORD_FILE)


def read_rebase_record(cfg) -> tuple[bytes | None, dict | None, str | None]:
    """读首发记录。返回 (原字节, 内容, 问题)。文件读错误按 OSError 上抛（生成器统一停发）。"""
    p = _record_path(cfg)
    if not os.path.exists(p):
        return None, None, "首发记录缺失"
    with open(p, "rb") as f:
        b = f.read()
    try:
        o = json.loads(b.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return b, None, "首发记录无法解析"
    if not isinstance(o, dict) or sorted(o) != REBASE_RECORD_KEYS or o["schema"] != REBASE_RECORD_SCHEMA \
            or _wp_canon(o) + b"\n" != b:
        return b, None, "首发记录字段、schema 或规范字节不符"
    if not all(isinstance(o[k], str) and re.fullmatch(r"[0-9a-f]{40}", o[k]) for k in ("base_commit", "first_commit")) \
            or not all(isinstance(o[k], str) and HEX64.fullmatch(o[k]) for k in ("approved_sha256", "release_manifest_sha256")):
        return b, None, "首发记录的提交号或哈希格式不符"
    return b, o, None


def rebase_record_problems(cfg, use: dict, tip: str | None) -> list[str]:
    """勘误 C 第 4 条与发起人补充：首发记录、代码仓库留档副本与 Git 历史三方一致，且当前批准与清单未变。只读。"""
    b, o, why = read_rebase_record(cfg)
    if why:
        return [why]
    copy = _code_blob(cfg, REBASE_RECORD_REL)
    if copy is None:
        return ["代码仓库中没有首发记录留档副本"]
    if copy.replace(b"\r\n", b"\n") != b:
        return ["首发记录与代码仓库留档副本不一致"]
    first, base = o["first_commit"], o["base_commit"]
    if git(cfg, "rev-list", "--parents", "-n", "1", first).stdout.split()[1:] != [base]:
        return ["首发提交的父提交不是记录的 /2 基线"]
    if baseline_schema(cfg, base) != WPD_SCHEMA or baseline_schema(cfg, first) != WPD_SCHEMA_3:
        return ["首发记录的基线不是 /2 或首发提交不是 /3"]
    if not tip or git(cfg, "merge-base", "--is-ancestor", first, tip).returncode != 0:
        return ["首发提交不在当前发布历史中"]
    r = _run_git(cfg, ("show", f"{first}:{WPD_REL}"))
    try:
        disp = json.loads(r.stdout.decode("utf-8")) if r.returncode == 0 else {}
    except (UnicodeDecodeError, ValueError):
        disp = {}
    probs = []
    if disp.get("display_rebase_sha256") != use["sha256"]:
        probs.append("首发提交的重设件哈希与当前激活件不符")
    if use["approved_sha256"] != o["approved_sha256"]:
        probs.append("批准文件原字节已变化")
    if use["release_manifest_sha256"] != o["release_manifest_sha256"]:
        probs.append("迁移发布清单已变化")
    return probs


def _record_bytes(first: str, base: str, bind: dict) -> bytes:
    """首发记录的规范字节（首次写入与补写核对用同一来源）。"""
    return _wp_canon(dict(schema=REBASE_RECORD_SCHEMA, first_commit=first, base_commit=base,
                          approved_sha256=bind["approved_sha256"],
                          release_manifest_sha256=bind["release_manifest_sha256"])) + b"\n"


def write_rebase_record(cfg, first: str, base: str, use: dict) -> bytes:
    """远端确认后排他写入首发记录（只此一次）；已存在 → FileExistsError，不覆盖。"""
    b = _record_bytes(first, base, use)
    os.makedirs(cfg.work_dir, exist_ok=True)
    fd = os.open(_record_path(cfg), os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o444)
    try:
        os.write(fd, b)
        os.fsync(fd)
    finally:
        os.close(fd)
    return b


def _unrecorded_binding(st: dict) -> tuple[dict, str, str]:
    fu = st.get("first_unrecorded") or {}
    first, base = fu.get("commit"), fu.get("first_base")
    if not first or not base or any(fu.get(k) is None for k in REBASE_BIND_KEYS):
        raise Refuse("待写首发记录的绑定不完整：停止，须人工处理")
    return fu, first, base


def resume_first_record(cfg, st: dict, log):
    """PM 处置 R5 阻塞 1：首发记录已写成而 state.json 仍有 first_unrecorded（写记录之后保存状态失败）时的人工重跑。
    已有记录须逐字节等于按待写绑定重新生成的内容，且远端 main 仍包含首发提交；两项都相符才只清除 first_unrecorded，
    不重写记录、不生成、不推送。任一不符 → 拒绝，状态不变。日常运行不走这条路径。"""
    fu, first, base = _unrecorded_binding(st)
    b = _read_bytes(_record_path(cfg))
    if b != _record_bytes(first, base, fu):
        raise Refuse("已存在的首发记录与待写绑定重新生成的内容逐字节不符：不改记录与状态，须人工处理")
    tip = remote_main(cfg)
    if (not tip or git(cfg, "fetch", "--no-tags", "-q", "origin", "refs/heads/main").returncode != 0
            or git(cfg, "rev-parse", "--verify", "FETCH_HEAD^{commit}", check=True).stdout.strip() != tip):
        raise Refuse("取不到远端 main：无法核对首发提交仍在远端，未改状态")
    if git(cfg, "merge-base", "--is-ancestor", first, "FETCH_HEAD").returncode != 0:
        raise Refuse(f"远端 main {tip[:12]} 不含首发提交 {first[:12]}：未改状态，须人工处理")
    st["first_unrecorded"] = None
    _save_at(cfg, st, "resume_first_record")
    log("首发记录已写成，核对一致，未重写（抄入上线单回执，并把同一文件提交到代码仓库 " + REBASE_RECORD_REL + "）："
        + b.decode("utf-8").strip())


def finalize_first_record(cfg, st: dict, log) -> bytes:
    """勘误 C 补正：远端已确认收到首发提交后，由人工首发命令排他写入首发记录（只此一次）。
    只用提交时保存的绑定，并核对当前批准与清单未变、首发提交的父提交是 /2 基线；不从当前文件重建。"""
    fu, first, base = _unrecorded_binding(st)
    if st.get("published") != first or remote_main(cfg) != first:
        raise Refuse("首发提交尚未经远端确认：不写首发记录")
    if git(cfg, "rev-list", "--parents", "-n", "1", first).stdout.split()[1:] != [base] \
            or baseline_schema(cfg, base) != WPD_SCHEMA or baseline_schema(cfg, first) != WPD_SCHEMA_3:
        raise Refuse("首发提交与记录的 /2 基线不符：不写首发记录")
    use, probs = rebase_problems(cfg, dict(wprime=wprime_snapshot(cfg, st["last_commit"])))
    if probs or any(rebase_binding(use)[k] != fu[k] for k in REBASE_BIND_KEYS):
        raise Refuse(f"批准、清单或重设件已与首发时不同：不写首发记录（{'；'.join(probs) or '绑定变化'}）")
    try:
        b = write_rebase_record(cfg, first, base, use)
    except OSError as e:
        raise Refuse(f"首发记录写入失败（{type(e).__name__}）：首发已在远端，须人工处理")
    st["first_unrecorded"] = None
    _save_at(cfg, st, "finalize_first_record")
    log("首发记录已写成（抄入上线单回执，并把同一文件提交到代码仓库 " + REBASE_RECORD_REL + "）：" + b.decode("utf-8").strip())
    return b


def _require_no_first_record(cfg):
    if os.path.exists(_record_path(cfg)) or _code_blob(cfg, REBASE_RECORD_REL) is not None:
        raise Refuse("首发记录或其留档副本已存在：不得再次首发")


def check_pending_v3(cfg, st: dict, first_rebase: bool = False):
    """§7.4：待推 /3 只有绑定与首发记录都仍相符才重推；否则不重推、停发告警。
    勘误 C 补正：首个 /3 尚未推出时首发记录还没写；只有人工首发重跑可以在核对绑定后推送。"""
    src = dict(wprime=wprime_snapshot(cfg, st["last_commit"]), wprime_effective_date=cfg.wprime_effective_date)
    use, probs = rebase_problems(cfg, src)
    bind = st.get("pending_rebase")
    if probs or not bind or any(bind.get(k) != rebase_binding(use)[k] for k in REBASE_BIND_KEYS):
        raise Refuse(f"待推 /3 的绑定已不相符，不重推：{'；'.join(probs) or '待推记录与当前文件不符'}；等待人工处理")
    if first_rebase and bind.get("first_base"):
        _require_no_first_record(cfg)
        return
    probs = rebase_record_problems(cfg, use, st.get("pending"))
    if probs:
        raise Refuse(f"待推 /3 的首发记录核对未通过，不重推：{'；'.join(probs)}；等待人工处理")


def select_rebase(cfg, st: dict, src: dict, kind: str | None, was_pending: bool, log, first_rebase: bool = False) -> dict | None:
    """勘误 C：日常运行从不自动迁移；/3 基线须首发记录、留档副本、Git 历史与批准、清单全部一致，否则停发告警。
    first_rebase（人工首发命令）：只在已确认 /2、无待推、无首发记录且全部核对通过时返回本次使用的重设件。"""
    if kind in WPD_REBASED_SCHEMAS:
        use, probs = rebase_problems(cfg, src)
        if probs:
            raise Refuse(f"已发布 /3 的绑定核对未通过：{'；'.join(probs)}：停止发布")
        probs = rebase_record_problems(cfg, use, st.get("last_commit"))
        if probs:
            raise Refuse(f"/3 首发记录核对未通过：{'；'.join(probs)}：停止发布并告警，不自动重建")
        return use
    if not first_rebase:
        if (src.get("wprime") or {}).get("files", {}).get("#rebase") is not None:
            log("激活件已就位：首次 /3 须人工以 --first-rebase 执行；本次继续发布 /2")
        return None
    if kind != WPD_SCHEMA or was_pending or st.get("pending"):
        raise Refuse("首发前提不满足：须已确认 /2 且没有待推提交")
    _require_no_first_record(cfg)
    conf = st.get("published")
    if not conf or head(cfg) != conf or remote_main_timeout(cfg) != conf:
        raise Refuse("首发前提不满足：已确认 /2、本地 Pages HEAD 与实时远端 main 须为同一提交")
    use, probs = rebase_problems(cfg, src)
    if probs:
        raise Refuse(f"首发核对未通过：{'；'.join(probs)}")
    use["first_base"] = conf
    return use


def _forecast_log_meta(cfg) -> tuple[int | None, str | None, str | None]:
    """v6 §4：N₀ = 本次快照绑定的 forecast_log.csv 数据行数（读两次核对一致）。返回 (N₀, SHA-256, 说明)。"""
    d = getattr(cfg, "wx_data_dir", None)
    p = os.path.join(d, "forecast_log.csv") if d else None
    if not p or not os.path.isfile(p):
        return None, None, "未配置 wx 目录或 forecast_log.csv 不存在：切换元数据的 N₀ 记为 null"
    with open(p, "rb") as f:
        b = f.read()
    if _fp(p) != [len(b), _sha_b(b)]:
        raise Abandon("forecast_log.csv 在读取期间发生变化，放弃当次")
    n = sum(1 for l in b.split(b"\n")[1:] if l.strip())
    return n, _sha_b(b), None


def switch_log_path(cfg) -> str:
    """切换日志在生成器自己的状态目录（与 state.json 同目录；PM 裁定，合并审查 R1 第 6 项）：生成器对记录器数据目录
    data/forward/wprime/ 保持只读（v6 §2 优先于 §4 所写的 wprime/ 路径）；上线卡的第 12 条登记从这里读取。"""
    return os.path.join(cfg.work_dir, WPD_SWITCH_LOG)


def ensure_switch_log(cfg, st: dict, log=None):
    """v6 §4：state.json 有 switch_done 而切换日志无该提交 SHA → 补写一行；已有 → 不再写（按提交 SHA 去重）。"""
    done = st.get("switch_done")
    if not done:
        return
    p = switch_log_path(cfg)
    have = set()
    if os.path.exists(p):
        with open(p, "rb") as f:
            for l in f.read().split(b"\n"):
                try:
                    have.add(json.loads(l.decode("utf-8")).get("commit"))
                except (UnicodeDecodeError, ValueError, AttributeError):
                    pass
    if done["commit"] in have:
        return
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "ab") as f:
        f.write(_wp_canon(done) + b"\n")
        f.flush(); os.fsync(f.fileno())
    if log:
        log(f"切换日志已记录：首次切换发布提交 {done['commit'][:12]}，公开日 {done['public_date']}")


def _pending_diag(cfg, rec: dict):
    """待推保护停发诊断：写入生成器状态目录下的私有文件（work_dir/diagnostics/），写失败不影响停发。"""
    try:
        d = os.path.join(cfg.work_dir, "diagnostics")
        os.makedirs(d, exist_ok=True)
        t = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
        with open(os.path.join(d, f"pending_display_guard_{t}.json"), "w", encoding="utf-8") as f:
            json.dump(rec, f, ensure_ascii=False, indent=1)
    except OSError:
        pass


def pending_display_problem(cfg, published: str | None, pending: str) -> str | None:
    """审计第一批 M04 第 4 条待推允许矩阵（不以 base_kind 为前提）：已发布无显示文件或 /2 → 现逻辑不变；/3→/3 沿用
    原逻辑；/3→/4 放行；/4→/4 按第 1–3 条核验；/4→/3、/2 与 /3→/2 停发；已发布 /3、/4 而待推缺失、不可读、无法解析、
    未知 schema、结构非法 → 停发。基线读取按第 3 条。合法 → None；否则返回原因。"""
    try:
        reads = publication_baselines(cfg, published, pending)
    except Refuse as e:
        return str(e)
    if not published or published == pending:
        return None
    kind, old, _ = reads[published]
    if kind != "ok" or not isinstance(old, dict) or old.get("schema") not in WPD_REBASED_SCHEMAS:
        return None                                      # 已发布无显示文件或 /2：现逻辑不变
    _, new, _ = reads[pending]                           # 已发布 /3、/4：read_baselines 已保证待推可读、结构合法
    if old["schema"] == WPD_SCHEMA_3 and new["schema"] == WPD_SCHEMA:
        return "已发布为 /3，待推显示文件为 /2（降级）"
    why = display_transition_problem(old, new)
    if why is None and old["schema"] == WPD_SCHEMA_3 and new["schema"] == WPD_SCHEMA_4:
        # 首次升级待推不经过本次生成器回读，按前端契约核对同一提交的重设件哈希。
        try:
            result = git(cfg, "show", f"{pending}:data/build.json")
            build = json.loads(result.stdout) if result.returncode == 0 else None
        except (ValueError, RecursionError):
            build = None
        if not isinstance(build, dict) or build.get("display_rebase_sha256") != new["display_rebase_sha256"]:
            return "/4 待推 build.json 不可读或 display_rebase_sha256 与显示文件不符"
    return None if why == "legacy" else why


def check_pending_display(cfg, st: dict, remote_tip: str | None = None):
    """审计第一批 M04 第 4 条：待推提交（st["pending"]）相对旧已发布基线的显示文件核验，在 _mark_published 与
    base_kind 判断之前执行。不符 → 不保存状态、不推送、不确认，停发（2）。remote_tip 不为 None 表示远端已收到该待推：
    另把旧已发布、待推、远端 tip 的提交号与显示文件 SHA-256 写入停发诊断。"""
    pend, pub = st.get("pending"), st.get("published")
    why = pending_display_problem(cfg, pub, pend)
    if why is None:
        return
    if remote_tip is None:
        raise Refuse(f"两级预警展示：待推提交 {pend[:12]} 的显示文件未通过基线核验（{why}），不重推、未推送；"
                     "等待人工处理：停止发布")
    shas = {}
    for name, c in (("published", pub), ("pending", pend), ("remote_tip", remote_tip)):
        kind, _, b = baseline_display(cfg, c) if c else ("none", None, None)
        shas[name] = dict(commit=c, display_sha256=hashlib.sha256(b).hexdigest() if b is not None else None, read=kind)
    _pending_diag(cfg, dict(what="remote_received_pending_display_mismatch", reason=why, **shas))
    desc = "；".join(f"{k} {v['commit'][:12] if v['commit'] else None} 显示文件 SHA-256 {v['display_sha256']}"
                    for k, v in shas.items())
    raise Refuse(f"两级预警展示：远端已收到的待推提交 {pend[:12]} 未通过显示基线核验（{why}）；远端可能已受影响，"
                 f"须人工核对；未确认为已发布、未保存新状态（{desc}）：停止发布")


def _mark_published(cfg, st: dict, sha: str):
    """记为已发布；若首次切换提交随之到达远端 → 同一次状态保存写入 switch_done（v6 §4）。"""
    st.update(published=sha, version_published=st.get("version_committed"), pending=None)
    pr = st.get("pending_rebase")
    if pr:
        if pr.get("first_base") and pr.get("commit") == sha:
            st["first_unrecorded"] = pr                  # 勘误 C 补正：远端确认后由人工首发命令写首发记录
        st["pending_rebase"] = None
    ps = st.get("pending_switch")
    if ps and not st.get("switch_done") and (ps.get("commit") == sha or
                                              git(cfg, "merge-base", "--is-ancestor", ps["commit"], sha).returncode == 0):
        st["switch_done"] = dict(commit=ps["commit"], record_date=ps["record_date"],
                                 public_date=to_et(cfg.now()).date().isoformat(), N0=ps.get("N0"),
                                 forecast_log_sha256=ps.get("forecast_log_sha256"),
                                 design_sha256=ps.get("design_sha256"))
        st["pending_switch"] = None
    _save_at(cfg, st, "_mark_published")


def md_esc(s: str) -> str:
    """Markdown 中的动态字符串（状态、事件、收据字段等）：反斜杠转义语法字符，< 写成实体（R-W1-I05）。"""
    return MD_SPECIAL.sub(r"\\\1", str(s)).replace("<", "&lt;")


def _v(x):
    return "缺失" if x is None else str(x)


def _lamp(x):
    return {1: "亮", 0: "未亮"}.get(x, "缺失")


PENDING_TEXT = "台账待更新（台账尚未形成连到该日的连续完整前缀：可能是当日缺行或前序缺口）"


def _sm_text(row, e):
    if row["ledger_pending"]:
        return PENDING_TEXT
    parts = []
    for s in SM_NAMES:
        st = {1: "警报中（尚未解除）", 0: "无警报"}.get(row[f"{s}_state"], _v(row[f"{s}_state"]))   # 与前端 smStateLong 一致
        ev = {"open": "，当日开启", "close": "，当日解除", "": ""}.get(row[f"{s}_event"], f"，事件 {e(row[f'{s}_event'])}")
        parts.append(f"{s[:2]}-{s[2:]} {st}，计数 {row[f'{s}_counter']}{ev}")
    return "；".join(parts)


def _receipt_text(row, e):
    if not row["receipts"]:
        return "未见收据（网站不知道是否尝试或为何没有）"
    return "；".join(f"{e(r['tsa'])} 签发 {e(r['gen_time'])}，evidence={e(r['evidence'])}" for r in row["receipts"])


def _otl(x):
    return {True: "按时", False: "不按时", None: "无（台账待更新或为空）"}[x]


def wp_tier_text(w: dict) -> str:
    """当日层级一句话（今日页、summary、llms 同一规则；与 web/src/util.js 的 wpTierText 一致，测试核对）。"""
    t = w["tier"]
    if w["status"] != "computed":
        return f"缺失（{w['reason_text']}）"
    if t == "missing":
        return "缺失（黄灯不可判）" if w["w_prime"] == 0 else "缺失（红灯不可判）" if w["g2"] == 0 else "缺失（红灯、黄灯均不可判）"
    return {"red": "红灯", "yellow": "黄灯", "yellow_red_unknown": "黄灯（红灯不可判）", "none": "无（红灯、黄灯均未亮）"}[t]


def wp_lines(w: dict, e=str) -> list[str]:
    """纯文本沿用显示投影及记录器的公开值。"""
    if "red_display" in w:
        flags = {1: "亮", 0: "未亮", None: "不可判"}
        raw = "尚未计算" if w["status"] == "not_computed" else flags[w["w_prime"]]
        lines = [
            f"展示红灯：{flags[w['red_display']]}；原始预警 W′ 当日：{raw}；黄灯 G2：{flags[w['g2']]}。",
            f"组成灯亮 {_v(w['n_prime'])} 盏，可用 {_v(w['a_prime'])} 盏。",
        ]
        if w["red_display"] == 1 and w["red_off_streak"]:
            lines.append(f"原始 W′ 已连续 {w['red_off_streak']} 个交易日未亮（防闪烁维持中，连续 3 日未亮时红灯熄灭）。")
        return [*lines, *B0_TEXT_ZH, WPRIME_DECLARATION]
    if w["status"] == "computed":
        cnt = (f"亮 {_v(w['n_prime'])} 盏 / 可用 {_v(w['a_prime'])} 盏" if w["w_prime"] is not None
               else f"可用 {_v(w['a_prime'])} 盏，不足 4 盏")
        red = (f"红灯 主预警 W′：{_lamp(w['w_prime'])}。{cnt}"
               f"（组成灯 L1、L2、L3、G2（信用，替代 L4）、L5；L5 目前缺失，按可用灯计算）。")
        g = _lamp(w["g2"]) + ("（红灯已亮）" if w["g2"] == 1 and w["w_prime"] == 1 else "")
    else:
        red = f"红灯 主预警 W′：缺失（{e(w['reason_text'])}）。"
        g = "缺失"
    return [red, f"黄灯 信用先行（G2）：{g}。当日层级：{e(wp_tier_text(w))}。", WPRIME_DECLARATION]


def summary_lines(row, T0, gen_et: str, phase: str, e=str, extra=(), wp=None) -> tuple[str, list[str]]:
    """固定句式。e 用于自由文本型动态值（Markdown 时为 md_esc）；日期、数字、哈希已由类型校验约束。
    extra：T04 行业两段（4.5 固定模板），放在全站声明之前。
    wp：两级预警展示切换后 latest.json 的 wprime 对象（v9 §C.1：撤旧 W、W3/S1、market-risk／PU、解除状态机各行）。"""
    if row is None:
        head = "前瞻记录尚未开始" if phase == "before_T0" else "T0 已到，尚无记录"
        return f"市场天气前瞻记录：{head}（T0 = {T0}）", [f"网页生成时间（美东）：{gen_et}", *extra, NOT_METRICS]
    if wp is not None:
        return f"市场天气前瞻记录：最新记录日 {row['date']}（美东）", [
            f"网页生成时间（美东）：{gen_et}。网站不判断这是否已是最近的交易日。",
            *wp_lines(wp, e),
            f"观测日：SPX {_v(row['obs_spx'])}；VIX {_v(row['obs_vix'])}；OAS {_v(row['obs_oas'])}（OAS 按设计用前一交易日的值）。",
            f"证据与按时：收据 {_receipt_text(row, e)}；校时 start {e(_v(row['clock_start']))}、freeze {e(_v(row['clock_freeze']))}；"
            f"本地预判 {_otl(row['on_time_local'])}（台账写入时的预判，网站未核验，最终以正式评价为准）。",
            f"出处：载荷文件第 {row['chain_line']} 行，原行 SHA-256 {row['payload_hash']}；{row['links']['payload']}（main 分支，可变引用；以原行哈希为准）。",
            *extra,
            NOT_METRICS,
        ]
    lamps = "、".join(f"L{i} {_v(row[f'L{i}'])}" for i in range(1, 6))
    return f"市场天气前瞻记录：最新记录日 {row['date']}（美东）", [
        f"网页生成时间（美东）：{gen_et}。网站不判断这是否已是最近的交易日。",
        f"主预警 W（{ROLES['W']}）：{_lamp(row['W'])}。亮 {_v(row['n_lit'])} 盏 / 可用 {_v(row['n_available'])} 盏（{lamps}；L5 前瞻期按设计为缺失）。",
        f"二级 W3（描述）：{_lamp(row['W3'])}。只看 200 日线 S1（对照）：{_lamp(row['S1'])}。",
        f"market-risk v2.0 A（对照）：等级 {_v(row['mr_A'])}；B（对照）：等级 {_v(row['mr_B'])}；PU（描述）：{_v(row['PU'])}；PU-B（描述）：{_v(row['PU_B'])}。（等级不是证据强度）",
        f"解除状态机（只报告；本地台账派生值，不在存证范围内）：{_sm_text(row, e)}。",
        f"观测日：SPX {_v(row['obs_spx'])}；VIX {_v(row['obs_vix'])}；OAS {_v(row['obs_oas'])}（OAS 按设计用前一交易日的值）。",
        f"证据与按时：收据 {_receipt_text(row, e)}；校时 start {e(_v(row['clock_start']))}、freeze {e(_v(row['clock_freeze']))}；"
        f"本地预判 {_otl(row['on_time_local'])}（台账写入时的预判，网站未核验，最终以正式评价为准）。",
        f"出处：载荷文件第 {row['chain_line']} 行，原行 SHA-256 {row['payload_hash']}；{row['links']['payload']}（main 分支，可变引用；以原行哈希为准）。",
        *extra,
        NOT_METRICS,
    ]


def render_md(title, lines):
    return f"# {title}\n\n" + "".join(f"- {l}\n" for l in lines)


def render_static_block(title, lines, base, switched=False, bilingual=False):
    entries = ("llms.txt", "summary.md", "data/latest.json", "data/history.json", "data/schema.json") + \
        ((WPD_REL,) if switched else ()) + tuple(V2_TEXT_FILES if bilingual else [])
    links = "".join(f'<li><a href="{base}{p}">{base}{p}</a></li>' for p in entries)
    items = "".join(f"<li>{html.escape(l)}</li>" for l in lines)
    return (f'<section id="static-summary"><h1>{html.escape(title)}</h1><ul>{items}</ul>'
            f"<p>数据与说明（纯文本，无需 JavaScript）：</p><ul>{links}</ul></section>")


DEFAULT_TEMPLATE = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>市场天气前瞻记录</title></head>
<body><!--STATIC_SUMMARY--><div id="app"></div></body></html>
"""


def llms_txt_switched(base, latest_date, T0, site_url, launch_date, forward_start=None):
    """两级预警展示切换后的 llms.txt（v9 §C.1：项目简介、角色、SM 说明同步改为 W′／G2；撤旧体系各行）。
    forward_start：/3 时为 L″（补充 B §8 逐字）；/2 保持原文。"""
    if forward_start:
        when = (f"W′ 逐日记录自 {launch_date} 起生成；网页历史在 {forward_start} 之前展示按 W′ 规则的事后计算结果；"
                f"W′ 的前瞻评价自 {forward_start} 起。")
        split = forward_start
    else:
        when = f"W′ 逐日记录自 {launch_date} 起（此前为按 W′ 规则的事后回测）；W′ 的前瞻评价期自 2026-11-12 起。"
        split = launch_date
    return f"""# 市场天气前瞻记录（market-weather-web）

> 个人研究项目：每个美股交易日转述前瞻记录器已记录的数据，并显示两级预警——红灯 主预警 W′（组成灯 L1、L2、L3、G2，G2 以"信用利差反弹"代替原 L4；L5 目前缺失，按可用灯计算）与黄灯 信用先行（G2 原始值）。
> {WPRIME_DECLARATION}
> {NOT_METRICS}

最新记录日：{latest_date or "无"}；T0 = {T0}；{when}

## 入口
- 文字摘要：{base}summary.md
- 最新一日（结构化；wprime 对象为当日红灯、黄灯与层级）：{base}data/latest.json
- 两级预警逐日（回测与逐日记录）：{base}{WPD_REL}
- 记录器全部记录日：{base}data/history.json
- 字段说明（来源、类型、可空）：{base}data/schema.json
- 生成信息：{base}data/build.json
- 个股现状（结构化，观察，非预测）：{base}data/stocks.json

## 怎么读
- 角色：红灯 W′ = {ROLES_WPRIME['w_prime_red']}黄灯 G2 = {ROLES_WPRIME['g2_yellow']}二者都描述当前风险状态。
- tier（层级）：red = 红灯；yellow = 黄灯；yellow_red_unknown = 黄灯亮而红灯不可判；none = 两灯均未亮；missing = 缺失。黄灯原始值在红灯亮时照常给出。
- wprime_display.json 的 backtest_rows（source = backtest）为 {split} 之前按 W′ 规则（四灯口径）以现有数据事后回算的结果，参数来自已观察历史，不代表当时的实际提示；rows 为 {split} 起的逐日记录，commit 为当日已公开的存证承诺。
- status 不是 computed 时（未计算、截止前未计算而封存、自检未通过），红灯与黄灯的值为 null，reason_text 写明原因；缺失不用前一日或回测值填补。
- 值为 null 表示缺失，不是 0。W′ 暂不设解除规则。
- "载荷记录值"来自记录器当日写入的载荷，可在公开仓库 {site_url} 按原行哈希核对；载荷存在不等于已取得存证或已公开。
- on_time_local 是本机台账写入时的本地预判，不在存证范围内，最终以正式评价为准。
- 网站不判断最新记录日是否已是最近的交易日（节假日与非计划休市无法由网站确定）。
"""


def llms_txt(base, latest_date, T0, site_url):
    return f"""# 市场天气前瞻记录（market-weather-web）

> 个人研究项目：每个美股交易日转述前瞻记录器已记录的多盏预警灯、主预警 W、market-risk A/B 等级与解除状态机状态。
> {NOT_METRICS}

最新记录日：{latest_date or "无"}；T0 = {T0}；记录期终点 T_R = T0 起第 504 个交易日；成熟日 T_M = T_R 后第 60 个交易日（网站不计算具体日期）。

## 入口
- 文字摘要：{base}summary.md
- 最新一日（结构化）：{base}data/latest.json
- 全部记录日：{base}data/history.json
- 字段说明（来源、类型、可空）：{base}data/schema.json
- 生成信息：{base}data/build.json
- 个股现状（结构化，观察，非预测）：{base}data/stocks.json

## 怎么读
- 角色：W = {ROLES['W']}；W3、PU、PU-B = 描述；S1、A、B = 对照；SM-1–4 = 只报告。mr_A / mr_B 的 0/1/2 是 market-risk 等级，不是证据强度。
- 值为 null 表示缺失，不是 0。L5 前瞻期按设计恒为缺失。
- "载荷记录值"来自记录器当日写入的载荷，可在公开仓库 {site_url} 按原行哈希核对；载荷存在不等于已取得存证或已公开。
- SM1_state–SM4_state：1 = 警报中（尚未解除），0 = 无警报；SMx_event = close 表示当日解除。
- 解除状态机与 on_time_local 是本机台账派生值，不在存证范围内；on_time_local 是台账写入时的本地预判，最终以正式评价为准。
- ledger_pending = true：该日载荷已记录，但台账尚未形成连到该日的连续完整前缀（可能是当日缺行或前序缺口），台账字段为 null。
- 网站不判断最新记录日是否已是最近的交易日（节假日与非计划休市无法由网站确定）。
"""


def schema_json():
    f = {}
    for k, path in PAYLOAD_PATHS.items():
        f[k] = dict(source="payload", path=".".join(path), nullable=k not in ("date",))
    for k in LEDGER_FIELDS:
        f[k] = dict(source="ledger", column=k, nullable=True,
                    note="前缀外（ledger_pending=true）为 null；event 空字符串 = 当日无转换")
    f["SM4_angles"]["note"] = "数组，顺序 A1–A5，元素 '1' 好转 / '0' 未好转 / '-' 缺失；台账为空时 null"
    f["on_time_local"]["note"] = "台账 'True'/'False'/'' → true/false/null；本地预判，网站未核验"
    f["receipts"] = dict(source="receipts", columns=RECEIPT_COLS, note="各列原样字符串；无行为空数组；不表示按时")
    for k, note in (("chain_line", "载荷文件原行号"), ("payload_hash", "载荷原行字节（不含换行）的 SHA-256"),
                    ("ledger_pending", "关联状态：完整前缀内 false，截断点及之后 true"),
                    ("links", "公开仓库 main 分支链接（可变引用）")):
        f[k] = dict(source="technical", note=note)
    for k in f:
        f[k]["type"] = TYPES[k][0]
    return dict(contract=CONTRACT_VERSION, roles=ROLES, null_means="缺失", fields=f,
                not_included="本网站不含表现指标、交易日年龄与 T_R/T_M 具体日期")


# ---------------------------------------------------------------- 生成
def gen_sha():
    with open(os.path.abspath(__file__), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


LEDGER_NOTE = "本机台账白名单投影；不在存证范围内"


B0_TEXT_ZH = (
    "原始预警 W′ 亮起即显示红灯。其后连续 3 个交易日确认 W′ 未亮，第 3 日熄灭。缺失日显示不可判，连续计数重新开始。",
    "防闪烁维持规则用于减少短暂闪烁，不表示买回时机；延续期间当日原始 W′ 可能已未亮。",
)
B0_TEXT_EN = (
    "Raw warning W′ turns the displayed red light on. The light turns off on the third consecutive trading day with W′ confirmed off. "
    "If W′ is missing, the display is unknown that day and the count resets.",
    "The anti-flicker rule reduces brief changes and does not indicate when to buy back. "
    "Raw W′ can already be off while the displayed red light stays on.",
)
DISCLAIMER_EN = (
    "This site contains no performance metrics such as hit rates or post-alert returns or drawdowns and does not provide investment advice. "
    "The forward record page reports recorded values. The sectors page includes a qualified candidate forecast of SPY volatility "
    "over the next 20 trading days, without predicting price direction."
)
STUDY_EN = (
    "The two-tier combination of red and yellow lights did not pass its preregistered statistical test. "
    "W′ has no forward validation conclusion yet. A light describes current risk and does not predict an imminent decline."
)


def v2_text_exports(cfg, latest, wp, sectors, stocks, effective, split):
    """由同一批公开投影生成 v2 的中英纯文本入口，不重新推导信号。"""
    base = cfg.pages_base
    day = latest["date"]
    source_notes = (
        f"自 {effective} 起采用本显示规则；此前红灯底色按同一规则推导。{split} 之前基于事后回测，自 {split} 起基于已封存逐日记录。"
        "原始 W′、逐日记录与存证均未修改。",
        f"This display rule applies from {effective}. Earlier shading uses the same rule, based on retrospective backtests before {split} "
        f"and sealed daily records from {split} onward. Raw W′, the daily records and attestations remain unchanged.",
    )
    flags = {1: "on", 0: "off", None: "unknown"}
    raw = "pending calculation" if wp["status"] == "not_computed" else flags[wp["w_prime"]]
    def count(value):
        return "missing" if value is None else str(value)
    detail = [
        f"Displayed red light: {flags[wp['red_display']]}. Raw warning W′ today: {raw}. Yellow light G2: {flags[wp['g2']]}.",
        f"Component lights on: {count(wp['n_prime'])}. Available: {count(wp['a_prime'])}.",
    ]
    if wp["red_display"] == 1 and wp["red_off_streak"]:
        detail.append(f"Raw W′ has been off for {wp['red_off_streak']} consecutive trading day(s). The display stays red until the third confirmed off day.")
    detail.append(f"Original payload line {latest['chain_line']} SHA-256: {latest['payload_hash']}.")
    if sectors and sectors["available"]:
        market, forecast = sectors["market"], sectors["forecast"]
        detail.append(f"Sectors above their 50-day average: {market['sectors_above_ma50']} of {market['sectors_total']}. "
                      f"Above their 200-day average: {market['sectors_above_ma200']} of {market['sectors_total']}.")
        if forecast["status"] == "candidate":
            detail.append(f"SPY candidate forecast of annualized volatility for the next 20 trading days: {_pct1(forecast['vol20_forecast'])}% "
                          f"for the record dated {forecast['date']}. The test used an observed holdout period.")
        else:
            detail.append("The SPY candidate volatility forecast is unavailable for this record.")
    if stocks and stocks["available"]:
        counts = stocks["summary"]
        detail.append(f"Stocks with records: {counts['n_ok']} of {counts['n_total']}. Above the 50-day average: {counts['n_above_ma50']}. "
                      f"Above the 200-day average: {counts['n_above_ma200']}.")
    links = ["data/latest.json", WPD_REL, "data/history.json", "data/schema.json", "data/build.json",
             "data/sectors.json", "data/stocks.json"]
    zh = render_md("市场天气前瞻记录", [f"最新记录日 {day}。", *B0_TEXT_ZH, source_notes[0], WPRIME_DECLARATION, NOT_METRICS,
                                   f"中文摘要：{base}summary.md", f"English：{base}llms-en.txt",
                                   *(base + rel for rel in links)])
    en = render_md("Market Weather", [f"Latest record date: {day}.", *B0_TEXT_EN, source_notes[1], STUDY_EN, DISCLAIMER_EN,
                                    f"English summary: {base}summary-en.md", f"中文：{base}llms.txt",
                                    *(base + rel for rel in links)])
    summary = render_md(f"Market Weather · {day}", [*detail, *B0_TEXT_EN, source_notes[1], STUDY_EN, DISCLAIMER_EN])
    return zh, en, summary, source_notes[0]


def render_texts(latest, T0, gen_et, phase, cfg, fe, sectors=None, wx_configured=False, stocks=None,
                 wp=None, launch_date=None, forward_start=None, effective_date=None) -> dict:
    """summary.md、llms.txt、index.html 的完整文本（生成与回读共用；只依赖回读得到的数据、绑定的行业对象与前端快照）。
    wp：两级预警展示切换后 latest.json 的 wprime 对象；None（未切换）时与切换前逐字节相同。"""
    if T0 is not None and not DATE_RX.match(str(T0)):
        raise Refuse(f"参数中的 T0 格式不合规：{T0!r}")
    latest = latest or None
    wp = (wp or None) if latest is not None else None
    extra = sector_lines(sectors, wx_configured) if sectors is not None else []
    extra = extra + (stock_lines(stocks) if stocks is not None else [])      # T05 5.3：个股一段（含不可用）
    title, md_lines = summary_lines(latest, T0, gen_et, phase, md_esc, extra, wp)
    _, plain = summary_lines(latest, T0, gen_et, phase, str, extra, wp)
    tpl = fe["index.html"].decode("utf-8") if fe else DEFAULT_TEMPLATE
    if tpl.count("<!--STATIC_SUMMARY-->") != 1:
        raise Refuse("index 模板必须恰有一个 <!--STATIC_SUMMARY--> 标记")
    llms = (llms_txt_switched(cfg.pages_base, latest and latest["date"], T0, cfg.site_repo_url, launch_date, forward_start)
            if wp is not None else llms_txt(cfg.pages_base, latest and latest["date"], T0, cfg.site_repo_url))
    exports = {}
    if effective_date is not None and wp is not None:
        llms, en_index, en_summary, source_note = v2_text_exports(cfg, latest, wp, sectors, stocks, effective_date, forward_start)
        md_lines.append(source_note)
        plain.append(source_note)
        exports.update({"llms-en.txt": en_index, "summary-en.md": en_summary})
    return {
        **exports,
        "summary.md": render_md(title, md_lines),
        "llms.txt": llms,
        "index.html": tpl.replace("<!--STATIC_SUMMARY-->", render_static_block(title, plain, cfg.pages_base,
                                                                               wp is not None, bool(exports))),
    }


def generate(cfg: Cfg, src: dict, fp: dict, fe: dict | None, out_dir: str) -> dict:
    params = json.loads(src["params"]) if src["params"] else {}
    T0 = params.get("T0")
    et = to_et(cfg.now())
    phase = "before_T0" if (T0 is None or et.date().isoformat() < T0) else "not_before_T0"
    sectors, wx_conf = bound_sectors(src)                # T04：只用绑定字节（3.4）
    sb = sectors_bytes(sectors)
    sectors_sha = hashlib.sha256(sb).hexdigest()
    stocks = bound_stocks(src)                           # T05：只用绑定字节（第 6 节）
    kb = stocks_bytes(stocks)
    stocks_sha = hashlib.sha256(kb).hexdigest()
    hist60 = bound_sectors_history(src)                  # 附注 D：只用绑定字节（§4）
    hb = sectors_history_bytes(hist60)
    hist60_sha = hashlib.sha256(hb).hexdigest()
    wp = bound_wprime(src)                               # W′ v7 §5.5：只用绑定字节
    wp_sha = wprime_sha(wp)
    pays = parse_payloads(src["payloads"])
    try:                                                               # CSV 结构损坏 → 停止发布（Gemini T03 R1-S02）
        rows, prefix_end, notes = build_rows(pays, parse_ledger(src["ledger"]), parse_receipts(src["receipts"]),
                                             cfg.site_repo_url)
    except (UnicodeDecodeError, KeyError, ValueError, TypeError) as e:
        raise Refuse(f"台账或收据无法解析（{type(e).__name__}：{e}）")
    rec_date = switch_record_date(src.get("switch_state"), rows)   # v6 §4：取自运行开始时的发布器状态
    pd_ = project_display(src, rows, rec_date)           # 两级预警展示：未切换 → None（不投影、不加任何字段）
    tr_doc, tr_notes = bound_trend_r(cfg, src, rows)     # 长期趋势 R 试运行展示（关闭 → None；异常只降级 R）
    ab = ai_bytes(bound_ai(cfg, src, rows))              # S19：任何问题只影响 AI 页
    ai_sha = hashlib.sha256(ab).hexdigest()
    vparts = dict(fp=fp, gen=gen_sha(), contract=CONTRACT_VERSION, phase=phase, frontend=frontend_sha(fe),
                  sectors=sectors_sha, stocks=stocks_sha, sectors_history=hist60_sha, wprime=wp_sha, ai=ai_sha)
    if pd_ is not None:
        vparts["wprime_display"] = display_content_sha(pd_["display"])
    # B02：长期趋势 R 不进入全站共享 version，避免影响 /4 wprime_display.json 等主站文件字节
    tr_sig = (bool(cfg.trend_display_enabled), trend_r_content_sha(tr_doc) if tr_doc is not None else None)
    version = hashlib.sha256(json.dumps(vparts, sort_keys=True).encode()).hexdigest()
    notes = notes + wp["notes"] + tr_notes
    latest = rows[-1] if rows else None
    gen_et = et.isoformat(timespec="seconds")
    os.makedirs(os.path.join(out_dir, "data"), exist_ok=True)

    def dump(name, obj):
        with open(os.path.join(out_dir, name), "w", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps(obj, ensure_ascii=False, indent=1, sort_keys=True) + "\n")
    dump("data/history.json", dict(contract=CONTRACT_VERSION, version=version, rows=rows))
    lat = dict(contract=CONTRACT_VERSION, version=version, row=latest, roles=ROLES)
    wpd_sha = None
    if pd_ is not None:                                  # v6 §3.1：latest.json 新增 wprime 对象、roles 新增两条
        lat.update(wprime=pd_["latest_wp"], roles=dict(ROLES, **ROLES_WPRIME))
        db = display_bytes(pd_["display"], version)
        wpd_sha = _sha_b(db)
        with open(os.path.join(out_dir, *WPD_REL.split("/")), "wb") as f:
            f.write(db)
    dump("data/latest.json", lat)
    led = [r for r in rows if not r["ledger_pending"]]
    dump("data/ledger.json", dict(contract=CONTRACT_VERSION, version=version, note=LEDGER_NOTE,
                                  rows=[{k: r[k] for k in ["date", "payload_hash"] + LEDGER_FIELDS} for r in led]))
    dump("data/schema.json", dict(schema_json(), version=version))
    tr_sha = None
    if tr_doc is not None:
        trb = trend_r_bytes(tr_doc, version)
        tr_sha = _sha_b(trb)
        with open(os.path.join(out_dir, *TREND_R_REL.split("/")), "wb") as f:
            f.write(trb)
    dump("data/build.json", dict(contract=CONTRACT_VERSION, generator_sha256=gen_sha(), version=version,
                                 frontend_sha256=frontend_sha(fe), input_fingerprint=fp, phase=phase, T0=T0,
                                 latest_record_date=latest and latest["date"], prefix_end_date=prefix_end,
                                 payload_lines=len(rows), ledger_rows_published=len(led),
                                 last_payload_hash=latest and latest["payload_hash"], generated_at_et=gen_et,
                                 trend_display=bool(cfg.trend_display_enabled),
                                 **wprime_build_fields(wp["launch_date"]),
                                 **({"wprime_display_sha256": wpd_sha} if wpd_sha else {}),
                                 **({"display_rebase_sha256": src["rebase_use"]["sha256"]}
                                    if pd_ is not None and src.get("rebase_use") else {})))
    with open(os.path.join(out_dir, "data", "sectors.json"), "wb") as f:
        f.write(sb)
    with open(os.path.join(out_dir, "data", "stocks.json"), "wb") as f:
        f.write(kb)
    with open(os.path.join(out_dir, "data", "sectors_history.json"), "wb") as f:
        f.write(hb)
    with open(os.path.join(out_dir, *AI_REL.split("/")), "wb") as f:
        f.write(ab)
    for rel, text in render_texts(latest, T0, gen_et, phase, cfg, fe, sectors, wx_conf, stocks,
                                  pd_ and pd_["latest_wp"], pd_ and pd_["display"]["launch_date"],
                                  pd_ and pd_["display"].get("forward_start"),
                                  pd_ and pd_["display"].get("effective_date")).items():
        with open(os.path.join(out_dir, rel), "w", encoding="utf-8", newline="") as f:
            f.write(text)
    for rel in published(fe)[len(PUBLISHED):]:
        dst = os.path.join(out_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(fe[rel])
    for rel, b in wp["files"].items():                   # W′ 存证材料：与页面同一提交（§5.5）
        dst = os.path.join(out_dir, *rel.split("/"))
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "wb") as f:
            f.write(b)
    return dict(version=version, notes=notes, latest=latest and latest["date"], prefix_end=prefix_end,
                fp=fp, phase=phase, T0=T0, gen_et=gen_et, sectors_sha256=sectors_sha, stocks_sha256=stocks_sha,
                sectors_history_sha256=hist60_sha, wprime_sha256=wp_sha, wprime_launch_date=wp["launch_date"],
                switch_record_date=rec_date if pd_ is not None else None, wprime_display_sha256=wpd_sha,
                trend_r_sha256=tr_sha, trend_r_sig=tr_sig, ai_sha256=ai_sha, display=pd_ and pd_["display"])


# ---------------------------------------------------------------- 公开内容扫描（第 6 节；补充手段）
SCAN = [re.compile(p) for p in (r"(?<![A-Za-z])[A-Za-z]:[\\/]", r"[\\/]Users[\\/]", r"/home/", r"\.env\b",
                                r"-----BEGIN [A-Z ]*PRIVATE KEY-----", r"Authorization", r"ghp_[A-Za-z0-9]",
                                r"github_pat_", r"sk-ant-", r"AIza")]
FORBIDDEN_FIELDS = {"hit_rate", "return", "returns", "drawdown", "max_drawdown", "pnl", "performance",
                    "event_marker", "post_warning", "forward_return", "win_rate"}


def _local_paths(cfg) -> list[str]:
    """配置中的本机路径（原样与绝对路径），各取正斜杠与反斜杠形式，小写；过短的不用（Gemini T03 R1-I04）。"""
    if cfg is None:
        return []
    out = set()
    paths = [cfg.data_dir, cfg.params_file, cfg.repo_dir, cfg.work_dir, cfg.frontend_dist,
             getattr(cfg, "wx_data_dir", None), getattr(cfg, "ai_data_dir", None), *cfg.forbidden]
    # N02：R 专用路径只有通过正式目录校验后才进入全站泄露扫描清单；非法配置仅降级 R，不阻断主站
    if getattr(cfg, "trend_display_enabled", False):
        shadow_root = getattr(cfg, "trend_r_shadow_root", None)
        for label, raw_p in (
            ("trend_r_backfill_path", getattr(cfg, "trend_r_backfill_path", None)),
            ("shadow_research_inputs_path", getattr(cfg, "shadow_research_inputs_path", None)),
        ):
            real_p, err = _validate_trend_r_path(raw_p, label, shadow_root, cfg=cfg)
            if err is None and real_p:
                paths.extend([raw_p, real_p])
    for p in paths:
        if not isinstance(p, str) or not p:
            continue
        for q in (p, os.path.abspath(p)):
            q = q.rstrip("\\/")
            out.update({q.replace("\\", "/").lower(), q.replace("/", "\\").lower()})
    return sorted(x for x in out if len(x) >= 4)


# M20 §13.1：Inter 5.3.2、JetBrains Mono 5.3.1，仅批准下列源文件。
FONT_SHA = {
    "inter-latin-ext-400-normal": "6744a7f509ebc6ab220a6cd4ea77e898adf014f03d88dcda5d45d8a9feefb4e9",
    "inter-latin-400-normal": "8909904ab6c872eb994093482a88a28eca2cd95912d7b6fecd72103b0dc07edc",
    "inter-latin-ext-600-normal": "e4bdf67b0cd15ca9e184509275be95db942195d3cc2b17f6a0452f2adf75d0bf",
    "inter-latin-600-normal": "f9a06e79cd3a2a20951c0f0e28f66dd0e6d3fda73911d640a2125c8fcb78f21a",
    "inter-latin-ext-700-normal": "143f9504f1377012aa3e39c90c4354ef429cb0494b9ac0e1437f1a81e5412236",
    "inter-latin-700-normal": "6f56409fd3d64bb85f7d070bce20749db2d66b6d63cec586cc22d1c761be2491",
    "jetbrains-mono-latin-ext-400-normal": "505dfba8ecbe77e82765f36d317ed7ef4ac42719dc5f4ae68d1c483fd22d0d14",
    "jetbrains-mono-latin-400-normal": "14425ba9c695763c1547f48a206b7aa60350a33ae23de09f0407877f3fcd89eb",
    "jetbrains-mono-latin-ext-700-normal": "45a606d88f72bc0afae4d1a6988e3dba3a5e77ee51aa3b550e37c31c728f4d2d",
    "jetbrains-mono-latin-700-normal": "d0d4e818808f2a0ba39b2b09d1989366f63494e295f003c7ef436697378507e8",
}


def _check_font(rel, raw, paths, seen):
    match = re.fullmatch(r"assets/([a-z0-9-]+-normal)-[A-Za-z0-9_-]+[.]woff2", rel)
    if not ASSET_RX.fullmatch(rel) or not match:
        raise Refuse(f"字体路径不合规：{rel}")
    source = match[1]
    if not (48 <= len(raw) <= 262144 and raw[:4] == b"wOF2" and int.from_bytes(raw[8:12], "big") == len(raw)):
        raise Refuse(f"字体头或大小异常：{rel}")
    low = raw.lower()
    if any(marker in low for marker in (b"-----begin ", b"ghp_", b"github_pat_")) or any(
            path.encode() in low for path in paths):
        raise Refuse(f"字体中含敏感标记：{rel}")
    if source in seen or hashlib.sha256(raw).hexdigest() != FONT_SHA.get(source):
        raise Refuse(f"字体重复或摘要未批准：{rel}")
    seen.add(source)


def scan(out_dir: str, files=PUBLISHED, cfg=None):
    lits = _local_paths(cfg)
    fonts, referenced, seen = set(), set(), set()
    for rel in files:
        if rel.lower().endswith(".woff2"):
            path = os.path.join(out_dir, rel)
            if not ASSET_RX.fullmatch(rel) or os.path.islink(path) or not _inside(path, out_dir):
                raise Refuse(f"字体路径异常：{rel}")
            with open(path, "rb") as f:
                _check_font(rel, f.read(262145), lits, seen)
            fonts.add(rel)
            continue
        if rel.startswith(f"{WPRIME_PREFIX}/") and rel.endswith(WPRIME_BINARY):
            continue                                       # W′ 令牌等 DER 字节：已由 project_wprime 做白名单与泄露扫描
        with open(os.path.join(out_dir, rel), encoding="utf-8", errors="replace") as f:
            t = f.read()
        if rel.endswith(".css"):
            referenced.update(re.findall(r"assets/[\w.-]+[.]woff2", t))
        for rx in SCAN:
            if rx.search(t):
                raise Refuse(f"公开内容扫描：{rel} 命中 {rx.pattern}")
        low = t.lower()
        if any(x in low for x in lits):
            raise Refuse(f"公开内容扫描：{rel} 含配置中的本机路径")
        if rel.endswith((".json", ".js")):                 # T04 6.6③：被禁业务标识（构建步骤）
            hit = [x for x in BANNED_IDS if x in t]
            if hit:
                raise Refuse(f"公开内容扫描：{rel} 含被禁业务标识 {hit}")
        if rel.endswith(".json"):
            def keys(o):
                if isinstance(o, dict):
                    for k, v in o.items():
                        yield k; yield from keys(v)
                elif isinstance(o, list):
                    for v in o:
                        yield from keys(v)
            bad = FORBIDDEN_FIELDS & set(keys(json.loads(t)))
            if bad:
                raise Refuse(f"{rel} 含禁止的字段 {bad}")
    if (fonts or referenced) and (fonts != referenced or seen != FONT_SHA.keys()):
        raise Refuse("字体清单与十份批准来源或 CSS 引用不一致")


# ---------------------------------------------------------------- 版本状态与发布（第 5 节第 6–7 条）
def _state_path(cfg):
    return os.path.join(cfg.work_dir, "state.json")


def load_state(cfg):
    p = _state_path(cfg)
    if not os.path.exists(p):
        return {}
    try:                                                 # 补充 B R2 矩阵：状态不可读或被替换 → 停发，不当作空状态
        with open(p, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError) as e:
        raise Refuse(f"发布状态 state.json 不可读或已损坏（{type(e).__name__}）：保留现场")
    if not isinstance(st, dict):
        raise Refuse("发布状态 state.json 不是对象：保留现场")
    return st


def save_state(cfg, st):
    payload = json.dumps(st, ensure_ascii=False, indent=1).encode("utf-8")
    _atomic_replace(_state_path(cfg), payload,
                    allow_dir_sync_degrade=getattr(cfg, "allow_state_dir_sync_degrade", True))


def _save_at(cfg, st, stage):
    """阶段只用于诊断，不改变状态文件格式。"""
    try:
        save_state(cfg, st)
    except DirSyncFailed as exc:
        exc.stage = stage
        raise


def head(cfg):
    r = git(cfg, "rev-parse", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def _parse_tip(rc, text):
    if rc:
        return None
    if text == "":
        return ""
    m = re.fullmatch(r"([0-9a-f]{40})\trefs/heads/main\n?", text)
    if not m:
        raise Refuse("远端 main 查询结果不唯一或格式无效")
    return m[1]


def remote_main(cfg):
    r = git(cfg, "ls-remote", "origin", "refs/heads/main")
    return _parse_tip(r.returncode, r.stdout)


def manifest_of(out_dir: str, files: list[str]) -> dict:
    out = {}
    for rel in files:
        with open(os.path.join(out_dir, *rel.split("/")), "rb") as f:
            out[rel] = hashlib.sha256(f.read()).hexdigest()
    return out


def commit_matches(cfg, sha: str, parent: str, manifest: dict) -> bool:
    """提交 sha 的父提交为 parent，改动的路径都在清单内，且清单内每个文件的 blob 字节等于清单哈希（R-W1-B02）。
    清单值为 None 的路径是本次删除的旧资产：在 sha 中必须不存在（Gemini T03 R1-I03）。"""
    if (not isinstance(manifest, dict) or not all(isinstance(c, str) and re.fullmatch("[0-9a-f]{40}", c)
                                                 for c in (sha, parent))):
        return False
    r = git(cfg, "rev-list", "--parents", "-n", "1", sha)            # 父提交必须恰为登记基线这一个（R-W2-B01）
    if r.returncode != 0 or r.stdout.split()[1:] != [parent]:
        return False
    r = git(cfg, "diff-tree", "--no-commit-id", "--name-only", "-r", "-z", parent, sha)
    if r.returncode != 0 or not set(x for x in r.stdout.split("\0") if x) <= set(manifest):
        return False
    if not manifest or any(not isinstance(k, str) or "\n" in k or "\0" in k for k in manifest):
        return False
    # 一次批读所有 blob，逐条核对长度、类型与原字节哈希；删除项另用列树证明。
    paths = [path for path, digest in manifest.items() if digest is not None]
    queries = "".join(f"{sha}:{path}\n" for path in paths).encode()
    batch = _run_git(cfg, ("cat-file", "--batch"), data=queries)
    if batch.returncode:
        return False
    stream = io.BytesIO(batch.stdout)
    for rel, h in manifest.items():
        if h is None:
            if _git_has_file(cfg, sha, rel) != (True, False):
                return False
            continue
        header = stream.readline().split()
        if len(header) != 3 or header[1] != b"blob" or not header[2].isdigit():
            return False
        size = int(header[2])
        if size > len(batch.stdout):
            return False
        blob = stream.read(size)
        if len(blob) != size or stream.read(1) != b"\n" or hashlib.sha256(blob).hexdigest() != h:
            return False
    return not stream.read(1)


def _check_locks(cfg):
    for name in ("index.lock", "HEAD.lock", "refs/heads/main.lock"):
        if os.path.lexists(os.path.join(cfg.repo_dir, ".git", name)):
            raise Refuse("网站克隆仍有 Git 锁，保留现场，须人工核对")


def _pending_age(cfg, sha, log):
    """按提交时间提示，不改变发布判定。日历不确定时不估算收盘。"""
    try:
        root = os.path.join(os.path.dirname(HERE), "fwd")
        with open(os.path.join(root, "nyse_sessions.json"), encoding="utf-8") as f:
            cal = json.load(f)
        with open(os.path.join(root, "closures.json"), encoding="utf-8") as f:
            closures = json.load(f)
        today = to_et(cfg.now()).date().isoformat()
        if not cal["first"] <= today <= cal["last"]:
            raise ValueError
        days = [x for x in cal["sessions"] if x < today]
        day = days[-1]
        if any(row["date"] == day for row in closures):
            raise ValueError
        close = dt.datetime.fromisoformat(day + "T" + cal["early_closes"].get(day, "16:00:00"))
        stamp = git(cfg, "log", "-1", "--format=%ct", sha)
        when = to_et(dt.datetime.fromtimestamp(int(stamp.stdout), dt.timezone.utc))
        if when.replace(tzinfo=None) < close:
            log(f"运维告警：待推提交 {sha[:12]} 早于上一交易日收盘（{close} ET）")
    except (OSError, ValueError, KeyError, IndexError, OverflowError, TypeError, Refuse):
        log("运维告警：待推提交年龄 unknown")


def _guard_pending(cfg, st, tip, first_rebase):
    sha = st["pending"]
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        raise Refuse("待推提交号无效")
    check_pending_display(cfg, st, remote_tip=tip if tip == sha else None)
    _check_locks(cfg)
    if (sha != st.get("last_commit") or head(cfg) != sha or not repo_clean(cfg)
            or not commit_matches(cfg, sha, st.get("pending_parent"), st.get("pending_manifest") or {})):
        raise Refuse(f"待推提交 {sha[:12]} 的内容与记录的清单不符：须人工核对，未推送")
    try:
        meta = json.loads(git(cfg, "show", f"{sha}:data/build.json", check=True).stdout)
        if not isinstance(meta, dict) or not meta.get("version") or meta["version"] != st.get("version_committed"):
            raise Refuse("待推版本与提交不符")
    except ValueError:
        raise Refuse("待推版本不可读") from None
    switch = st.get("pending_switch")
    if switch and (not switch.get("commit") or
                   git(cfg, "merge-base", "--is-ancestor", switch["commit"], sha).returncode):
        raise Refuse("待推切换绑定不符")
    if baseline_schema(cfg, sha) in WPD_REBASED_SCHEMAS:
        if baseline_schema(cfg, st.get("published")) not in WPD_REBASED_SCHEMAS and not first_rebase:
            raise Refuse("首个 /3 尚未推出：须人工以 --first-rebase 重跑；日常运行不自动重推首发")
        bind = st.get("pending_rebase") or {}
        if bind.get("commit") != sha or (bind.get("first_base") and bind["first_base"] != st.get("published")):
            raise Refuse("待推 /3 的绑定已不相符，停止发布")
        check_pending_v3(cfg, st, first_rebase)


def _unreachable(st):
    if st.get("pending"):
        raise Unconfirmed("取不到远端，保留待推；远端与清单核实后，下次运行先重推待推项")
    raise Abandon("取不到远端 main")


def reconcile(cfg, st, first_rebase=False, log=print):
    """启动对账：处理上次中断。认领前核对候选提交的全部内容；不重置 HEAD、不丢弃任何提交。"""
    _check_locks(cfg)
    h = head(cfg)
    if not h or not repo_clean(cfg):
        raise Refuse("网站克隆的工作区或索引不干净：须人工处理后再运行")
    if st.get("last_commit") and h != st["last_commit"]:
        cand = st.get("candidate") or {}
        if cand and cand.get("base") == st["last_commit"] and cand.get("manifest") and commit_matches(cfg, h, cand["base"], cand["manifest"]):
            st.update(last_commit=h, pending=h, pending_parent=cand["base"], pending_manifest=cand["manifest"],
                      version_committed=cand.get("version"), candidate=None)
            if cand.get("switch") and not st.get("pending_switch") and not st.get("switch_done"):
                st["pending_switch"] = dict(cand["switch"], commit=h)       # v6 §4：从候选恢复切换元数据
            if cand.get("rebase"):
                st["pending_rebase"] = dict(cand["rebase"], commit=h)       # 补充 B §7.1：候选绑定转入待推记录
            _save_at(cfg, st, "claim")
        else:
            raise Refuse(f"网站克隆 HEAD {h} 与记录的提交 {st['last_commit']} 不符，且不能证明是上次的候选提交：须人工核对")
    if not st.get("last_commit"):
        st["last_commit"] = h
        _save_at(cfg, st, "initialize")
    if st.get("pending"):
        if not isinstance(st["pending"], str) or not re.fullmatch("[0-9a-f]{40}", st["pending"]):
            raise Refuse("待推提交号无效")
        _pending_age(cfg, st["pending"], log)
        tip = remote_main(cfg)
        _guard_pending(cfg, st, tip, first_rebase)
        if tip is None:
            _unreachable(st)
        if tip == st["pending"]:
            _mark_published(cfg, st, tip)
    return st


def _rejection_path(cfg, sha, tip):
    # 非快进诊断只区分退出 2/3，绝不能据此授权推送或确认。
    return os.path.join(cfg.work_dir, "diagnostics", f"rejected_{sha}_{tip}")


def confirm_remote(cfg, st):
    """推前只接受核准基线或已到达的待推；最终确认须精确相等。"""
    tip = remote_main(cfg)
    if tip is None:
        _unreachable(st)
    h = head(cfg)
    if not h or h != st.get("last_commit"):
        raise Refuse("本地 HEAD 与状态不符")
    pending, published = st.get("pending"), st.get("published")
    if tip == "":
        if pending and not published:
            return tip
        raise Refuse("远端没有 main（已发布内容被删除或远端被替换）：须人工对账；未重置、未强推")
    if git(cfg, "fetch", "--no-tags", "-q", "origin", "refs/heads/main").returncode:
        _unreachable(st)
    fetched = git(cfg, "rev-parse", "--verify", "-q", "FETCH_HEAD^{commit}", check=True).stdout.strip()
    if tip != fetched:
        raise Refuse("远端 main 与本轮取回的提交不同，须人工对账")
    if pending:
        if tip == pending:
            return tip
        parent = st.get("pending_parent")
        if tip == (published or parent):
            if tip != parent:
                _verify_chain(cfg, tip, parent)
            return tip
        if os.path.isfile(_rejection_path(cfg, pending, tip)):
            raise Unconfirmed("远端分叉，需人工对账；同一非快进拒推不再推送")
    elif tip == h and (not published or published == h):
        return tip
    d = git(cfg, "diff", "--no-renames", "--name-status", h, tip)
    # 仅保留公开清单内的固定名称及已知存证格式，远端自定义文件名不直接写日志。
    changes = []
    for line in d.stdout.splitlines() if d.returncode == 0 else ():
        flag, _, path = line.partition("\t")
        if flag in {"A", "D", "M"} and (path in PUBLISHED or path == "NOTE.txt" or
                                        re.fullmatch(r"attest/wprime/attest/[0-9]{4}-[0-9]{2}-[0-9]{2}\.json", path)):
            changes.append(f"{flag} {path}")
        else:
            changes.append("其他路径变更")
    what = "；".join(changes[:8]) + ("……" if len(changes) > 8 else "") if changes else "提交历史不同"
    raise Refuse(f"远端 main {tip[:12]} 与本地{'待推' if st.get('pending') else '已发布'}前缀 {h[:12] if h else None} "
                 f"不一致（远端分叉或已发布文件被删改：{what}）：须人工对账；未重置、未强推")


def _verify_chain(cfg, base, parent):
    """关闭 R 或连续禁推时逐段核对本地待推链，禁止跨分支或合并。"""
    chain = git(cfg, "rev-list", "--reverse", "--parents", f"{base}..{parent}", check=True)
    prev = base
    for line in chain.stdout.splitlines():
        fields = line.split()
        if fields[1:] != [prev]:
            raise Refuse("待推链父提交不符")
        sha = fields[0]
        check_pending_display(cfg, dict(published=prev, pending=sha))
        meta = git(cfg, "show", f"{sha}:data/build.json", check=True)
        try:
            version = json.loads(meta.stdout)["version"]
        except (ValueError, TypeError, KeyError):
            raise Refuse("待推链版本不明") from None
        if not isinstance(version, str) or not HEX64.fullmatch(version):
            raise Refuse("待推链版本无效")
        if git(cfg, "log", "-1", "--format=%s", sha, check=True).stdout.strip() != "data " + version[:12]:
            raise Refuse("待推链版本不符")
        prev = sha
    if prev != parent:
        raise Refuse("无法核实待推链")


PUSH_REJECTED = re.compile(r"non-fast-forward|\[rejected\]|fetch first|\(stale info\)")


def push_pending(cfg, st, do_push: bool, log=None) -> bool:
    """推送前核对待推提交的内容；用明确的 refspec 推到远端 main，并以 ls-remote 确认到达后才记为已发布。
    推送因非快进被拒 → 日志写明"远端分叉，需人工对账"（R1 PM 裁定第 3 项；退出码仍为 3，不强推）。"""
    sha = st.get("pending")
    if not sha:
        return True
    if not do_push:
        return False
    # 首发的人工权限已在入口或 select_rebase 核实，此处再次核对其绑定。
    first = bool((st.get("pending_rebase") or {}).get("first_base"))
    tip = confirm_remote(cfg, st)
    _guard_pending(cfg, st, tip, first)
    if tip != sha:
        r = git(cfg, "push", "origin", f"{sha}:refs/heads/main")
        if r.returncode:
            if PUSH_REJECTED.search(r.stderr or ""):
                if log:
                    log(f"推送被拒（非快进）：远端分叉，需人工对账；未强推、未重置（待推 {sha[:12]}）")
                conflict = remote_main(cfg)
                if conflict and conflict not in (tip, sha):
                    path = _rejection_path(cfg, sha, conflict)
                    os.makedirs(os.path.dirname(path), exist_ok=True)
                    with open(path, "a", encoding="ascii") as f:
                        f.write("non-fast-forward\n")
            return False
        tip = remote_main(cfg)
        if tip is None:
            return False
        if tip != sha:
            raise Refuse("推送后远端 main 与待推不同，须人工对账")
        _guard_pending(cfg, st, tip, first)
    _mark_published(cfg, st, sha)
    return True


def commit_outputs(cfg, st, out_dir: str, version: str, files: list[str], switch: dict | None = None,
                   rebase: dict | None = None):
    base = head(cfg)
    if not repo_clean(cfg) or base != st.get("last_commit"):
        raise Refuse("提交前检查：工作区不干净或 HEAD 与记录不符")
    # 基线中已跟踪、但不在本次发布清单中的 assets/ 文件（前端重建后的旧哈希文件名）一并删除（Gemini T03 R1-I03）
    r = git(cfg, "ls-tree", "-r", "-z", "--name-only", base, "--", "assets/", COMPANION, check=True)
    stale = sorted(set(x for x in r.stdout.split("\0") if x) - set(files))
    # V2.2 §4、§6、B01：关闭 R 显示开关时，用带退出码检查的 ls-tree 确认旧 data/trend_r.json 存在后再移除
    if TREND_R_REL not in files:
        r_tr = git(cfg, "ls-tree", "--name-only", base, "--", TREND_R_REL, check=True)
        if any(line.strip() == TREND_R_REL for line in r_tr.stdout.splitlines()):
            stale = sorted(set(stale) | {TREND_R_REL})
    manifest = dict(manifest_of(out_dir, files), **{rel: None for rel in stale})
    st["candidate"] = dict(base=base, version=version, manifest=manifest)
    if switch:                                          # v6 §4：首次切换的元数据随候选清单一起保存
        st["candidate"]["switch"] = switch
    if rebase:                                          # 补充 B §7.1：候选记录绑定三份旧原件与重设件哈希
        st["candidate"]["rebase"] = rebase
    _save_at(cfg, st, "candidate")
    listing = git(cfg, "ls-tree", "-r", "-z", "--name-only", base, check=True)
    tracked = set(listing.stdout.split("\0"))
    existed = {rel: rel in tracked for rel in files}
    existed.update({rel: True for rel in stale})                       # 异常时由 _restore 从基线恢复
    try:
        for rel in files:
            dst = os.path.join(cfg.repo_dir, *rel.split("/"))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.copyfile(os.path.join(out_dir, *rel.split("/")), dst)
        git(cfg, "add", "--", *files, check=True)
        if stale:
            git(cfg, "rm", "-q", "--", *stale, check=True)
        diff = git(cfg, "diff", "--cached", "--quiet")
        if diff.returncode not in (0, 1):
            raise Refuse("无法核实暂存差异")
        if diff.returncode:
            git(cfg, "-c", "user.name=market-weather-web",
                "commit", "-q", "-m", f"data {version[:12]}", check=True)
    except GitUncertain:
        raise
    except (Refuse, OSError) as e:
        _check_locks(cfg)
        if head(cfg) != base:
            raise Refuse("提交结果不明，保留候选与现场") from None
        _restore(cfg, base, existed)
        st["candidate"] = None
        _save_at(cfg, st, "restore")
        raise Refuse(f"提交失败，已恢复到基线 {base[:12]}：{e}")
    except Exception:
        raise Refuse("提交结果不明，保留候选与现场") from None
    if not diff.returncode:
        st["candidate"] = None
        if not st.get("pending"):
            st["version_published"] = version
        _save_at(cfg, st, "unchanged")
        return False
    h = head(cfg)
    if not h or not commit_matches(cfg, h, base, manifest):
        raise Refuse("新提交的内容与生成清单不符：须人工核对")
    st.update(last_commit=h, pending=h, pending_parent=base, pending_manifest=manifest,
              version_committed=version, candidate=None)
    if switch and not st.get("pending_switch") and not st.get("switch_done"):
        st["pending_switch"] = dict(switch, commit=h)
    if rebase:
        st["pending_rebase"] = dict({k: rebase[k] for k in REBASE_BIND_KEYS}, commit=h,
                                    **({"first_base": rebase["first_base"]} if rebase.get("first_base") else {}))
    _save_at(cfg, st, "pending")
    return True


def _restore(cfg, base, existed: dict):
    tracked = [r for r in existed if existed[r]]
    if tracked:
        git(cfg, "restore", f"--source={base}", "--staged", "--worktree", "--", *tracked, check=True)
    for r in existed:
        if not existed[r]:
            git(cfg, "rm", "-q", "--cached", "--ignore-unmatch", "--", r, check=True)
            p = os.path.join(cfg.repo_dir, *r.split("/"))
            if os.path.exists(p):
                os.remove(p)
    if head(cfg) != base or not repo_clean(cfg):
        raise Refuse("恢复后 HEAD、索引或工作区与基线不一致：须人工处理")


# ---------------------------------------------------------------- 受控回退（PM 处置 R4 阻塞 3：命令清单 B 节 R5）
# 回退时只允许改这些发布状态字段；其余字段（切换元数据等）逐字节保留。命令清单列出同一白名单。
ROLLBACK_FIELDS = ("published", "last_commit", "pending", "pending_parent", "pending_manifest", "pending_rebase",
                   "first_unrecorded", "candidate", "version_published", "version_committed")


class DirSyncFailed(Exception):
    """目标文件已由 rename 替换，但其目录同步失败（PM 处置 R5 阻塞 2）。不是 OSError：不得当作"状态未改"处理。"""


def _read_bytes(p: str) -> bytes:
    with open(p, "rb") as f:
        return f.read()


def _fsync_dir(d: str, *, allow_dir_sync_degrade=False):
    if os.name == "nt":
        return
    fd = os.open(d, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_CLOEXEC", 0))
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            unsupported = {errno.EINVAL, errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}
            if not allow_dir_sync_degrade or exc.errno not in unsupported:
                raise
            opened = os.fstat(fd)
            if not stat.S_ISDIR(opened.st_mode) or not os.path.samestat(opened, os.stat(d)):
                raise
    finally:
        os.close(fd)


def _write_all(fd: int, b: bytes):
    if os.write(fd, b) != len(b):
        raise OSError(errno.EIO, "状态文件短写")


def _write_backup(p: str, b: bytes):
    """排他写入完整备份（已存在 → FileExistsError，不覆盖）→ fsync → 回读一致。"""
    os.makedirs(os.path.dirname(p), exist_ok=True)
    fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0), 0o400)
    try:
        _write_all(fd, b)
        os.fsync(fd)
    finally:
        os.close(fd)
    _fsync_dir(os.path.dirname(p))
    with open(p, "rb") as f:
        if f.read() != b:
            raise Refuse(f"备份 {p} 回读不一致：未改发布状态")


def _atomic_replace(p: str, b: bytes, *, allow_dir_sync_degrade=False):
    """替换前失败仅清理本次临时文件。替换后目录未同步须保全新态，禁止回写。"""
    d = os.path.dirname(p)
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=d, prefix="." + os.path.basename(p) + ".", suffix=".tmp")
    replaced, identity = False, None
    try:
        try:
            identity = os.fstat(fd)
            _write_all(fd, b)
            os.fsync(fd)
        finally:
            os.close(fd)
        if not os.path.samestat(identity, os.lstat(tmp)):
            raise OSError(errno.EIO, "临时文件身份改变")
        os.replace(tmp, p)
        replaced = True
        try:
            if allow_dir_sync_degrade:
                _fsync_dir(d, allow_dir_sync_degrade=True)
            else:
                _fsync_dir(d)
        except OSError as exc:
            raise DirSyncFailed("状态文件已替换，目录同步未确认") from exc
    finally:
        if not replaced and identity is not None:
            try:
                if os.path.samestat(identity, os.lstat(tmp)):
                    os.unlink(tmp)
            except FileNotFoundError:
                pass
            except OSError as cleanup:
                try:
                    print(f"状态临时文件清理失败（{type(cleanup).__name__}）", file=sys.stderr)
                except OSError:
                    pass


def _rollback_checks(cfg, commit: str, old: dict):
    """写入前核对（只读）：激活件与首发记录已移走；网站克隆干净；HEAD、实时远端 main、回退提交号三者相同；
    回退提交的显示文件是 /2；原记录的提交都是回退提交的祖先（回退是快进的新提交，历史未改写）。"""
    if not re.fullmatch(r"[0-9a-f]{40}", commit or ""):
        raise Refuse("回退提交号须为完整 40 位小写十六进制")
    if os.path.exists(_record_path(cfg)):
        raise Refuse(f"首发记录 {REBASE_RECORD_FILE} 仍在原处：先按命令清单把它移入 _old")
    if os.path.exists(os.path.join(_wp_dir(cfg), WPD_REBASE_FILE)):
        raise Refuse(f"激活件 {WPD_REBASE_FILE} 仍在原处：先按命令清单恢复展示材料")
    if not repo_clean(cfg):
        raise Refuse("网站克隆的工作区或索引不干净")
    h, tip = head(cfg), remote_main_timeout(cfg)
    if tip is None:
        raise Refuse("取不到实时远端 main：无法核对三方提交号")
    if not (h == tip == commit):
        raise Refuse(f"三方提交号不一致：网站克隆 HEAD {h}，远端 main {tip}，回退提交 {commit}")
    if baseline_schema(cfg, commit) != WPD_SCHEMA:
        raise Refuse(f"回退提交的 {WPD_REL} 不是 {WPD_SCHEMA}：先按命令清单用新提交恢复 /2 内容")
    for k in ("published", "last_commit"):
        c = old.get(k)
        if c and git(cfg, "merge-base", "--is-ancestor", c, commit).returncode != 0:
            raise Refuse(f"发布状态的 {k}（{c[:12]}）不是回退提交的祖先：回退须是新提交，不改写历史")


ROLLBACK_DIR_SYNC_RC = 3                               # rollback_state 专用：状态文件已替换，目录同步失败


def _same_json(a, b) -> bool:
    """按规范 JSON 文本比较（区分 1、true、1.0，不看键序）。"""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _rollback_target(old: dict, commit: str) -> dict:
    new = dict(old, **{k: None for k in ROLLBACK_FIELDS})
    new.update(published=commit, last_commit=commit)
    return new


def _rollback_already_done(cfg, commit: str, cur: dict) -> bool:
    """PM 处置 R5 阻塞 2：同一回退提交号重跑。白名单字段不等于目标值 → False（走完整流程）；
    都等于目标值，且其余字段等于最新一份回退备份 → True；没有可用备份或其余字段不符 → 拒绝。只读。"""
    if any(k not in cur for k in ROLLBACK_FIELDS) or not _same_json(_rollback_target(cur, commit), cur):
        return False
    d = os.path.join(cfg.work_dir, "_old")
    baks = sorted(n for n in (os.listdir(d) if os.path.isdir(d) else [])
                  if re.fullmatch(r"state\.json\.rollback-[0-9]{8}T[0-9]{6}Z\.bak", n))
    if not baks:
        raise Refuse("发布状态的白名单字段已等于目标值，但没有回退备份可核对其余字段：未改动，须人工处理")
    try:
        old = json.loads(_read_bytes(os.path.join(d, baks[-1])).decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        old = None
    if not isinstance(old, dict) or not _same_json(_rollback_target(old, commit), cur):
        raise Refuse(f"发布状态的白名单字段已等于目标值，但其余字段与最新备份 {baks[-1]} 不符：未改动，须人工处理")
    return True


def rollback_state(cfg: Cfg, commit: str, log=print) -> int:
    """命令清单 B 节 R5：把发布状态指向已推送并经远端确认的回退提交。可安全重跑（PM 处置 R5 阻塞 2）。
    退出码：0 完成或此前已完成；1 未取得锁；2 拒绝或失败（状态不变）；3 状态文件已替换、目录同步失败（重跑同一命令确认）。"""
    bak = None
    try:
        check_repo(cfg)
        with BuildLock(cfg):
            p = _state_path(cfg)
            old_b = _read_bytes(p)
            try:
                old = json.loads(old_b.decode("utf-8"))
            except (UnicodeDecodeError, ValueError) as e:
                raise Refuse(f"发布状态 state.json 无法解析（{type(e).__name__}）：未改动")
            if not isinstance(old, dict):
                raise Refuse("发布状态 state.json 不是对象：未改动")
            _rollback_checks(cfg, commit, old)
            if _rollback_already_done(cfg, commit, old):
                try:
                    _fsync_dir(os.path.dirname(p))         # 不写内容；补做上次可能失败的目录同步，成功才算确认
                except OSError as e:
                    raise DirSyncFailed(f"{type(e).__name__}: {e}") from e
                log("已完成：发布状态已等于目标值，其余字段与备份一致；未再写入")
                log(f"published=last_commit={commit}")
                return 0
            new = _rollback_target(old, commit)
            miss = object()
            if {k for k in set(old) | set(new) if old.get(k, miss) != new.get(k, miss)} - set(ROLLBACK_FIELDS):
                raise Refuse("内部错误：改动超出白名单")
            new_b = json.dumps(new, ensure_ascii=False, indent=1).encode("utf-8")
            stamp = cfg.now().astimezone(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
            bak = os.path.join(cfg.work_dir, "_old", f"state.json.rollback-{stamp}.bak")
            try:
                _write_backup(bak, old_b)
            except FileExistsError:
                raise Refuse(f"备份文件 {bak} 已存在：不覆盖，未改发布状态")
            _atomic_replace(p, new_b)
            try:
                got = _read_bytes(p)
                ok = got == new_b and json.loads(got.decode("utf-8")) == new
            except (OSError, UnicodeDecodeError, ValueError):
                ok = False
            if not ok:
                synced = ""
                try:
                    _atomic_replace(p, old_b)
                except DirSyncFailed as e:
                    synced = f"；写回后目录同步失败（{e}）"
                if _read_bytes(p) != old_b:
                    raise Refuse(f"写后校验未通过，且用备份恢复后仍不一致：须人工用备份 {bak} 恢复")
                raise Refuse(f"写后校验未通过：已用备份恢复原状态（备份 {bak}）{synced}")
            log(f"备份：{bak}")
            log(f"published=last_commit={commit}")
            return 0
    except Abandon as e:
        log(f"放弃：{e}"); return 1
    except Refuse as e:
        log(f"拒绝回退：{e}"); return 2
    except DirSyncFailed as e:
        log(f"状态文件已替换，目录同步失败，请重跑同一命令确认（{e}）")
        if bak:
            log(f"备份：{bak}")
        return ROLLBACK_DIR_SYNC_RC
    except OSError as e:
        log(f"拒绝回退：文件系统错误（{type(e).__name__}: {e}）；发布状态保持原样"); return 2


# ---------------------------------------------------------------- 主流程
def run(cfg: Cfg, do_push=True, log=print, first_rebase=False) -> int:
    """退出码：0 = 远端已是最新（已发布或无变化）；1 = 放弃当次；2 = 停止发布；3 = 本地已有待推提交但未推送成功。"""
    # 同一保存点可用于两种模式。只在本轮配置副本上传递权限，避免重用配置时串入下一轮。
    cfg = copy.copy(cfg)
    cfg.allow_state_dir_sync_degrade = not first_rebase
    try:
        check_repo(cfg)                                    # 纯只读路径与仓库检查，先于取锁（Gemini T03 R1-B02）
        with BuildLock(cfg):
            deadline = cfg.monotonic() + cfg.wait_budget_s
            _fsync_dir(cfg.work_dir)  # 在锁内严格复核上一次可能已替换的状态目录
            st = reconcile(cfg, load_state(cfg), first_rebase, log)
            ensure_switch_log(cfg, st, log)                # v6 §4：已确认的首次切换而日志缺该提交 → 补写一行
            base_kind = publication_schema(cfg, st)
            was_pending = bool(st.get("pending"))
            effective_date = cfg.wprime_effective_date
            if effective_date is not None:
                if not _date_ok(effective_date):
                    raise Refuse("wprime_effective_date 须为有效的 YYYY-MM-DD 日期")
                if first_rebase or baseline_schema(cfg, st.get("published")) not in WPD_REBASED_SCHEMAS:
                    raise Refuse("/4 仅能从已激活的 /3 或 /4 日常重建")
            elif base_kind == WPD_SCHEMA_4:
                raise Refuse("/4 重建缺少 wprime_effective_date")
            if first_rebase and not do_push:
                raise Refuse("人工首发必须推送并确认远端，不能与 --no-push 同用")
            if first_rebase and os.path.exists(_record_path(cfg)):
                if st.get("first_unrecorded"):
                    resume_first_record(cfg, st, log)      # PM 处置 R5 阻塞 1：记录已写成、状态未清：核对后只清除待写字段
                    log("首发完成：先把首发记录作为留档副本提交到代码仓库，再恢复日常运行")
                    return 0
                raise Refuse("首发记录已存在：--first-rebase 只能执行一次")
            if first_rebase and baseline_schema(cfg, st.get("published")) in WPD_REBASED_SCHEMAS and not st.get("first_unrecorded"):
                raise Refuse("首次 /3 已发布且没有待写的首发绑定：--first-rebase 只能执行一次")
            if first_rebase and st.get("first_unrecorded"):
                finalize_first_record(cfg, st, log)        # 上次已推出但记录未写成：人工重跑时补写
                confirm_remote(cfg, st)
                log("首发完成：先把首发记录作为留档副本提交到代码仓库，再恢复日常运行")
                return 0
            if not first_rebase and st.get("first_unrecorded"):
                raise Refuse("首个 /3 已推出但首发记录未写成：须人工以 --first-rebase 重跑补写；日常运行不自动补写")
            # 先核实远端和待推，确认后再判断是否需要新版本（设计第 5 节第 6 条；Gemini T03 R1-B01）。
            # B04：若当前配置要求关闭 R，而待推提交仍为 R 开启状态，先核对待推清单并确认远端，
            # 跳过先推旧开启提交，直接在待推提交之上生成关闭提交后再统一推送最终关闭提交。
            if st.get("pending"):
                if not cfg.trend_display_enabled and _pending_has_trend_r_enabled(cfg, st["pending"]):
                    if not commit_matches(cfg, st["pending"], st.get("pending_parent"), st.get("pending_manifest") or {}):
                        raise Refuse(f"待推提交 {st['pending'][:12]} 的内容与记录的清单不符：须人工核对，未推送")
                    confirm_remote(cfg, st)
                    log("待推提交仍为 R 开启状态而当前已关闭：先生成关闭提交后再统一推送")
                elif not push_pending(cfg, st, do_push, log):
                    if do_push:
                        log("待推提交重推失败，未生成新版本；远端与清单核实后，下次运行先重推待推项"); return 3
            if first_rebase and st.get("first_unrecorded"):
                finalize_first_record(cfg, st, log)        # 重跑时把待推首发推出后立即写记录
                confirm_remote(cfg, st)
                log("首发完成：先把首发记录作为留档副本提交到代码仓库，再恢复日常运行")
                return 0                                   # 首发命令到此结束，不再生成新版本
            ensure_switch_log(cfg, st, log)
            src, fp = snapshot(cfg, deadline)
            src["wx"] = wx_snapshot(cfg)                    # T04 3.4：核心快照完成后，可选输入独立快照、一次绑定
            src["stocks"] = stocks_snapshot(cfg)            # T05 第 6 节：第二个可选输入，独立预算、一次绑定
            src["history60"] = history60_snapshot(cfg)      # 附注 D §4：第三个可选输入，独立预算、一次绑定
            src["ai"] = ai_snapshot(cfg)                    # S19：第四个可选输入，一次绑定
            src["wprime"] = wprime_snapshot(cfg, st["last_commit"])   # W′ v7 §5.5：存证材料与已公开路径，一次绑定
            src["trend_r"] = trend_r_snapshot(cfg, st.get("published"))  # R 试运行展示（V2.2 §3、§4、B01）：以已发布提交为历史基线起点
            src["switch_state"] = {k: st.get(k) for k in ("switch_done", "pending_switch")}   # 切换元数据，一次绑定
            check_switch_continuity(cfg, st, src)          # 合并审查 R1 B01：已切换后标志缺失 → 停发
            src["wprime_effective_date"] = effective_date
            src["rebase_use"] = select_rebase(cfg, st, src, base_kind, was_pending, log, first_rebase) \
                if bound_switch(src) is not None else None # 勘误 C：日常只按基线，首发须人工
            fe = load_frontend(cfg)
            files = all_published(fe, src)
            tmp = tempfile.mkdtemp(dir=cfg.work_dir, prefix="out-")
            confirmed = False
            try:
                info = generate(cfg, src, fp, fe, tmp)
                for n in info["notes"]:
                    log(n)
                # 先确定本次是否写新版本，两个出口共用同一处显示历史核验。
                current = st.get("version_committed") if st.get("pending") else st.get("version_published")
                unchanged = info["version"] == current and info["trend_r_sig"] == base_trend_r_sig(cfg, st.get("last_commit"))
                if info["display"] is not None:
                    # 与 display_bytes 一致，投影对象在写出时才加入 version。待推文件直接核对原有字段。
                    display = dict(info["display"], version=info["version"])
                    check_display_baseline(cfg, st, display, unchanged=unchanged)
                if unchanged:
                    confirm_remote(cfg, st)                    # R1 M03：远端确认先于"无变化"
                    confirmed = not st.get("pending")
                    log("无变化")
                else:
                    readback(tmp, src, fe, cfg, info)
                    scan(tmp, files, cfg)
                    scan_wprime_site(tmp, files, src)          # 两级预警展示 v9 §B.3：按路径＋位置＋键
                    check_wprime_public_prefix(cfg, st["last_commit"], bound_wprime(src)["files"])
                    sw_meta = None
                    if info["display"] is not None:
                        calendar_gate(cfg, src)                # 合并审查 R1 M03：记录器主日历核定，必经
                        if not st.get("switch_done") and not st.get("pending_switch"):
                            n0, flsha, note = _forecast_log_meta(cfg)
                            if note:
                                log(note)
                            sw_meta = dict(record_date=info["switch_record_date"], N0=n0, forecast_log_sha256=flsha,
                                           design_sha256=list(WPD_DESIGN_SHA256S))
                    made = commit_outputs(cfg, st, tmp, info["version"], files, sw_meta,
                                          dict(rebase_binding(src["rebase_use"]),
                                               first_base=src["rebase_use"].get("first_base"))
                                          if src.get("rebase_use") else None)
                    log(f"{'已提交' if made else '内容未变'}：最新记录日 {info['latest']}，完整前缀截至 {info['prefix_end']}")
            finally:
                shutil.rmtree(tmp, ignore_errors=True)
            if st.get("pending"):
                if push_pending(cfg, st, do_push, log):
                    log("已推送")
                    ensure_switch_log(cfg, st, log)
                    confirmed = False
                    if first_rebase and st.get("first_unrecorded"):
                        finalize_first_record(cfg, st, log)  # 勘误 C 补正：远端确认之后写首发记录
                else:
                    log("本地已提交，尚未推送成功；远端与清单核实后，下次运行先重推待推项"); return 3
            if not confirmed:
                confirm_remote(cfg, st)                        # R1 M03：远端确认先于成功出口
            return 0
    except DirSyncFailed as exc:
        stage = getattr(exc, "stage", "unknown")
        reason = "远端已发布但本地状态目录同步未确认" if stage == "_mark_published" else "状态文件已替换，目录同步未确认"
        log(f"停止发布：{reason}（state_replaced=True, dir_sync_failed=True, stage={stage}）")
        return 2
    except Unconfirmed as e:
        log(str(e)); return 3
    except Abandon as e:
        log(f"放弃当次：{e}"); return 1
    except Refuse as e:
        log(f"停止发布：{e}"); return 2
    except OSError as e:                                   # 补充 B R2 矩阵：文件系统错误一律停发，不以未处理异常退出
        log(f"停止发布：文件系统错误（{type(e).__name__}: {e}）"); return 2


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default=os.path.join(HERE, "web_local.json"))
    ap.add_argument("--no-push", action="store_true")
    ap.add_argument("--first-rebase", action="store_true", help="勘误 C：人工在场执行首次 /3 发布（只此一次）")
    ap.add_argument("--rollback-state", metavar="COMMIT",
                    help="PM 处置 R4：人工回退时把发布状态指向已推送的回退提交（只改白名单字段，不生成、不推送）")
    a = ap.parse_args(argv)
    if a.rollback_state is not None:
        if a.first_rebase or a.no_push:
            ap.error("--rollback-state 不能与 --first-rebase 或 --no-push 同用")
        sys.exit(rollback_state(load_cfg(a.config), a.rollback_state))
    sys.exit(run(load_cfg(a.config), do_push=not a.no_push, first_rebase=a.first_rebase))


if __name__ == "__main__":
    main()
