"""登记常量：设计与预登记哈希、前瞻起点、文件名与公开白名单（设计 §0、§3、§5）。"""
from __future__ import annotations
import hashlib, os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, ".."))

SCHEMA = "mw-wprime/1"
DESIGN_SHA256 = "d0dab5f3a3af446ed4eeb981dcefaf67ab27808fb2f9c6c2261e2b2243b76a78"          # 设计 v7
PREREG_SHA256S = ["ba37dbc33493a96cd8c919295107e7c689be0c429679e1d43f086ba1313ea894",        # 预登记原件
                  "36b1e69c6497977d1a2d4931f17ac1dc990635601fc21b9ddbfc123487c2533f"]        # 预登记签收版
SUPPLEMENT_A_SHA256 = "41a44544431893d9e4b5f5cb4a82f0973a32842441d8f72dc22ca2548301549f"     # 补充登记 A v4 签发版
SUPPLEMENT_A_TOKEN_DIR = os.path.join(ROOT, "reviews", "W换灯_补充登记A_时间戳")

L_PRIME = "2026-11-12"              # 前瞻起点 L′（预登记 §3）
GENESIS = "0" * 64                  # W′ 主记录链起始 prev_hash
COMMIT_CUTOFF_ET = "09:30:00"       # C_d = d 之后下一交易日美东 09:30（§5.1）

# G2 冻结参数（预登记 §2）
G2_REB_WINDOW = 60
G2_REB_MIN = 0.15
G2_MOM_LAG = 20
G2_MOM_MIN = 0.075
G2_PULL_WINDOW = 10
G2_PULL_MAX = 0.15
ROUND_DIGITS = 9

# data/forward/wprime/ 下的文件（受控归档，不公开）
SUBDIR = "wprime"
MAIN_FILE = "wprime_forward.jsonl"
SALT_FILE = "wprime_salts.jsonl"
RECEIPT_FILE = "wprime_receipts.csv"
DIAG_FILE = "wprime_diagnostics.jsonl"
PRELIM_FILE = "wprime_src_prelim.jsonl"
INCIDENT_FILE = "wprime_incidents.jsonl"
REPAIR_FILE = "wprime_repairs.jsonl"   # 修复日志（R1 M01：摘要残缺由暂存替换），不公开
LAUNCH_FILE = "launch.json"
LAUNCH_LOG = "launch_log.jsonl"
WARMUP_FILE = "warmup.json"
WARMUP_EVID = "warmup_evidence"
STAGING = "staging"
ATTEST = "attest"
TSA_DIR = "tsa"
LOCK = ".lock"
LOG_DIR = "logs"

RECEIPT_COLS = ["date", "commit", "attest_hash", "tsa", "gen_time", "tsr_sha256"]
SUMMARY_KEYS = ["code_sha256", "commit", "date", "design_sha256", "prereg_sha256s", "source_payload_hash"]
PUBLIC_PREFIX = "attest/wprime"     # 公开仓库中的目录（第二阶段由 build.py 发布）
# 仓库身份（审查修复 R1 B01）：W′ 公开历史只认网站仓库；记录器源资格仍用记录器公开仓库（fwd_params site_repo）
WEB_REPO_URL = "https://github.com/stonebridgelin/market-weather-web"

# 两级预警展示（展示设计 v6 §4、v9 §A.4）：启用标志与单一冻结回测文件，均在 data/forward/wprime/ 下，不公开
DISPLAY_SWITCH_FILE = "display_switch.json"
DISPLAY_BACKTEST_FILE = "display_backtest.json"
DISPLAY_SWITCH_LOG = "display_switch_log.jsonl"   # 切换日志文件名（v6 §4）；由网站生成器写在其状态目录（与 state.json 同处），不在本目录
DISPLAY_DESIGN_SHA256S = ["0298fb6d6d9037b862237af8379099fe9c87d5486972f678c5b2da6be95c7d05",   # 展示设计 v6
                          "817d2cdb81b971fa6a5d1e21ea891648a6a50db28c2629ac9fd4b1f4414c3fa2"]   # 展示设计 v9

# 模块代码文件（版本绑定 wprime_code_sha256 = 文件字节清单的规范哈希）
CODE_FILES = ["__init__.py", "__main__.py", "constants.py", "calc.py", "chain.py", "records.py", "lock.py",
              "source.py", "attest.py", "launch.py", "daily.py", "ontime.py", "publish.py", "verify.py",
              "backtest.py"]


def sha256_file(p: str) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def code_manifest() -> dict:
    return {f: sha256_file(os.path.join(HERE, f)) for f in CODE_FILES if os.path.exists(os.path.join(HERE, f))}


def code_sha256() -> str:
    from fwd import canon
    return canon.hash_obj(code_manifest())
