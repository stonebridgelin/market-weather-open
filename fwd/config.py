"""R-fwd 记录器：路径、冻结参数与冻结检查（设计 docs/design/R-fwd_设计_v5.md）。

冻结参数在 fwd_params.json（签发时登记其 SHA-256）。本机环境（数据目录、公开仓库本地克隆路径）
放在 fwd/local.json，不属于冻结内容。
"""
from __future__ import annotations
import hashlib, json, os, sys
from dataclasses import dataclass, field

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))
FORMAL = os.path.join(ROOT, "research", "rwarn", "formal")
PARAMS_FILE = os.path.join(HERE, "fwd_params.json")
LOCAL_FILE = os.path.join(HERE, "local.json")

# 记录器代码文件（签发时逐个登记 SHA-256；运行时核对）
CODE_FILES = ["__init__.py", "__main__.py", "canon.py", "config.py", "timeutil.py", "cal.py", "sources.py",
              "fsio.py", "store.py", "mr.py", "compute.py", "payload.py", "attest.py", "tsa.py", "receipts.py",
              "publish.py", "daily.py", "sm.py", "ontime.py", "evaluate.py", "closures.py", "clockcheck.py", "splice.py", "nyse_sessions.json",
              "fwd_params.json", "run_daily.bat"]


class FrozenMismatch(RuntimeError):
    """冻结文件与登记哈希不符：按设计第 6 节停止。"""


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


def check_symbols(P: dict) -> None:
    """参数 sources.*.symbol 须与解析器实际核对的常量 sources.YAHOO_SYMBOL 一致（8.8.1，R1-S02）：
    Yahoo 来源缺 symbol、或 symbol 与常量不同 → 拒绝运行。解析器只用常量，改参数不能改变解析期望。"""
    from .sources import YAHOO_SYMBOL
    for n, s in (P.get("sources") or {}).items():
        if s.get("kind") != "yahoo_chart":
            continue
        if n not in YAHOO_SYMBOL or s.get("symbol") != YAHOO_SYMBOL[n]:
            raise FrozenMismatch(f"参数 sources.{n}.symbol = {s.get('symbol')!r} 与解析器核对的代码 "
                                 f"{YAHOO_SYMBOL.get(n)!r} 不一致：拒绝运行")


def load_params(path: str = PARAMS_FILE) -> dict:
    with open(path, encoding="utf-8") as f:
        P = json.load(f)
    check_symbols(P)
    return P


@dataclass
class Env:
    """运行环境。测试时可整体替换（数据目录、时钟、网络）。"""
    params: dict
    data_dir: str                      # data/forward
    site_dir: str | None = None        # 公开仓库本地克隆
    mr_file: str | None = None
    seed: dict = field(default_factory=dict)   # 种子文件路径
    backup: dict = field(default_factory=dict)  # 额外备份到公开仓库的文件 {仓库内相对路径: 本地路径}
    mr_tool: str | None = None                  # market-risk 工具 forward_track.py 的本机路径（每日核对其哈希）

    @property
    def tz(self):
        from zoneinfo import ZoneInfo
        return ZoneInfo(self.params["tz"])


def default_env() -> Env:
    P = load_params()
    local = {}
    if os.path.exists(LOCAL_FILE):
        with open(LOCAL_FILE, encoding="utf-8") as f:
            local = json.load(f)
    data_dir = local.get("data_dir") or os.path.join(ROOT, "data", "forward")
    mr_file = local.get("mr_file") or os.path.join(ROOT, P["mr"]["file"])
    backup = {"market_risk/" + os.path.basename(mr_file): mr_file,
              "market_risk/" + os.path.basename(mr_file).replace(".csv", ".meta.json"): mr_file.replace(".csv", ".meta.json")}
    if local.get("mr_prices_file"):      # market-risk 的价格日志 前瞻数据\prices_forward.csv（评价复核用）
        backup["market_risk/prices_forward.csv"] = local["mr_prices_file"]
    return Env(params=P, data_dir=data_dir, site_dir=local.get("site_dir"), mr_file=mr_file, backup=backup,
               mr_tool=local.get("mr_tool_file"))


def code_hashes() -> dict:
    return {f: sha256_file(os.path.join(HERE, f)) for f in CODE_FILES if os.path.exists(os.path.join(HERE, f))}


def import_engine(P: dict):
    """导入冻结的 engine.py 与 run.PARAMS；核对 SHA-256，不符即停。"""
    eng = os.path.join(ROOT, P["engine_file"])
    got = sha256_file(eng)
    if got != P["engine_sha256"]:
        raise FrozenMismatch(f"engine.py SHA-256 {got} ≠ 登记 {P['engine_sha256']}")
    rp = os.path.join(ROOT, P["rwarn_run_file"])
    if sha256_file(rp) != P["rwarn_run_sha256"]:          # run.py 在运行时被导入：逐文件冻结（I2-I02）
        raise FrozenMismatch(f"run.py SHA-256 {sha256_file(rp)} ≠ 登记 {P['rwarn_run_sha256']}")
    if FORMAL not in sys.path:
        sys.path.insert(0, FORMAL)
    import engine  # noqa: E402
    import run     # noqa: E402  只取 PARAMS 与种子读取函数
    if run.PARAMS_SHA != P["rwarn_params_sha256"]:
        raise FrozenMismatch(f"R-warn 参数 SHA-256 {run.PARAMS_SHA} ≠ 登记 {P['rwarn_params_sha256']}")
    return engine, run


REGISTERED_FILE = os.path.join(HERE, "registered_hashes.json")
DEPS = ("pandas", "numpy", "asn1crypto", "cryptography", "tzdata")


def runtime_versions() -> dict:
    import importlib.metadata as md, platform
    v = {}
    for p in DEPS:
        try:
            v[p] = md.version(p)
        except Exception:
            v[p] = None
    return dict(python=platform.python_version(), deps=v)


def load_registered() -> dict | None:
    if not os.path.exists(REGISTERED_FILE):
        return None
    with open(REGISTERED_FILE, encoding="utf-8") as f:
        return json.load(f)


def check_frozen(env: Env, registered: dict | None = None, require: bool = False) -> dict:
    """启动核对：设计文件、engine、R-warn 参数；签发登记的记录器文件哈希、Python 与依赖版本。
    require=True（正式运行与正式评价）：没有签发登记、登记不完整或任何一项不符都停止（I1-B07）。"""
    P = env.params
    check_symbols(P)                                       # 8.8.1（R1-S02）：运行、预检与评价都经此核对
    if require and P != load_params():                    # 实际计算用的参数必须就是磁盘上登记的参数文件（I2-I02）
        raise FrozenMismatch("运行参数与登记的 fwd_params.json 不一致：正式运行与正式评价不得使用改动过的参数")
    d = sha256_file(os.path.join(ROOT, P["design_file"]))
    if d != P["design_sha256"]:
        raise FrozenMismatch(f"设计文件 SHA-256 {d} ≠ 登记 {P['design_sha256']}")
    import_engine(P)
    ch = code_hashes()
    if require and not registered:
        raise FrozenMismatch("没有签发登记（fwd/registered_hashes.json）：正式运行前须执行 register --write 并写入签发记录")
    if registered:
        files = registered.get("files", registered if "files" not in registered else {})
        if require:
            miss = [f for f in CODE_FILES if f not in files]
            if miss:
                raise FrozenMismatch(f"签发登记缺少记录器文件 {miss}")
        for k, v in files.items():
            if ch.get(k) != v:
                raise FrozenMismatch(f"记录器文件 {k} 的 SHA-256 与签发登记不符")
        if require or "python" in registered:
            rv = runtime_versions()
            if registered.get("python") != rv["python"]:
                raise FrozenMismatch(f"Python 版本 {rv['python']} ≠ 登记 {registered.get('python')}")
            for k, v in (registered.get("deps") or {}).items():
                if rv["deps"].get(k) != v:
                    raise FrozenMismatch(f"依赖 {k} 版本 {rv['deps'].get(k)} ≠ 登记 {v}")
            if require and set((registered.get("deps") or {})) != set(DEPS):
                raise FrozenMismatch("签发登记的依赖版本不完整")
    return ch
