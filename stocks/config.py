"""T05 个股现状面板：常量、登记哈希与目录（设计 docs/design/T05_个股现状面板_设计_v1.4.md 第 2、3.1 节）。

本包独立于 wx/：不读 wx 的 STORE、WX_CA 或其公司行动文件。只从 wx.source_yahoo 导入下载与拆股辅助函数。
本文件不读环境变量；运行时路径一律由调用方（tools/stocks_job.py 或测试）以显式参数传入。
"""
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# ---------------------------------------------------------------- 池文件与受控公司行动文件（第 2 节，签发登记）
UNIVERSE_VERSION = "v1"
UNIVERSE_REL = "stocks/universe_v1.csv"
UNIVERSE_SHA256 = "6e0178ed0373787a9af4212de4acbd5596c967cd97fb5c98c71cc23c14ec587f"   # reviews/T05/签发.md
UNIVERSE_COLUMNS = ["ticker", "name", "gics_sector", "sector_etf", "added_date", "status", "status_date", "approval_ref"]
UNIVERSE_STATUS = ("active", "delisted")
NULL_TEXT = "null"                       # 池文件中 sector_etf 无映射的写法

CA_REL = "stocks/corporate_actions.csv"
CA_HEADER = "ticker,date,type,ratio,note"
# 阶段 1 定表头的空表（只有表头 + LF）的 SHA-256；签发文件登记后生效
CA_SHA256 = "7483a4bb7bc1d61b332380dbc72ff5d33aa11f21a4aa2f59f60454b57c86f60a"

# ---------------------------------------------------------------- GICS 11 个一级行业（固定中文名、顺序与 ETF 映射）
SECTORS = [
    ("信息技术", "XLK"), ("金融", "XLF"), ("医疗保健", "XLV"), ("可选消费", "XLY"), ("工业", "XLI"),
    ("必需消费", "XLP"), ("能源", "XLE"), ("公用事业", "XLU"), ("原材料", "XLB"),
    ("通信服务", None), ("房地产", None),
]
SECTOR_ETF = dict(SECTORS)
SECTOR_ORDER = [s for s, _ in SECTORS]

# 10 个基准：SPY 与 9 个行业 ETF（本面板自有 STORE 中的组，第 3.1 节）
SPY = "SPY"
BENCHMARKS = ["SPY", "XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB"]

# 雅虎代码映射（实现约定，签发文件登记）：池代码 → 雅虎代码；文件名一律用池代码
YAHOO_SYMBOL = {"BRK.B": "BRK-B"}

# ---------------------------------------------------------------- 窗口常数（第 3.1 节）
MA_SHORT = 50
MA_LONG = 200
RET_WINDOW = 22
DD_WINDOW = 252
TEMP_WINDOW = 756
TEMP_MIN_PERIODS = 252
BETA_WINDOW = 252
BETA_MIN_PAIRS = 200
BETA_DENOM_MIN = 1e-18
BETA_DIGITS = 3
STALE_LAG = 5                            # 滞后 ≥ 5 个 SPY 交易日 → stale
INIT_YEARS = 5                           # --init 下载 5 年日线
OVERLAP_DAYS = 14                        # 日常增量：自最后一日前 14 天起取数并核对重叠日（口径同 wx/update.py）

# ---------------------------------------------------------------- STORE 文件格式（三文件一组）
KINDS = ("aggs", "splits", "dividends")
AGGS_HEADER = "date,open,high,low,close,volume,vwap,transactions"
SPLITS_HEADER = "execution_date,split_from,split_to"
DIVIDENDS_HEADER = "ex_dividend_date,cash_amount,currency,dividend_type,source"
HEADERS = {"aggs": AGGS_HEADER, "splits": SPLITS_HEADER, "dividends": DIVIDENDS_HEADER}

# ---------------------------------------------------------------- 目录（均在 <项目根>/data/ 下，git 忽略）
STORE_REL = "data/stocks_store"
SITE_REL = "data/stocks_site/data"
JOB_REL = "data/stocks_job"

# ---------------------------------------------------------------- 输出
LATEST_SCHEMA = "mw-stocks-latest/2"
LATEST_NAME = "stocks_latest.json"
LOG_NAME = "stocks_log.csv"
LOG_FIELDS = ["logged_at", "date", "ticker", "status", "temp", "above_ma50", "above_ma200", "pct_vs_ma200",
              "beta_spy", "beta_sector"]
STOCK_FIELDS = ["ticker", "name", "gics_sector", "sector_etf", "status", "status_date", "date", "close",
                "temp_score", "temp_window_n", "temp_change_5d", "above_ma50", "above_ma200", "pct_vs_ma50", "pct_vs_ma200",
                "ret_22d", "drawdown_252d", "beta_spy", "beta_sector"]
# status ≠ ok 时必须全为 null 的字段（第 4.2 节："从 close 到 sector_temp_date"；sector_temp* 不在本文件）
NULL_WHEN_NOT_OK = ["date", "close", "temp_score", "temp_window_n", "temp_change_5d", "above_ma50", "above_ma200", "pct_vs_ma50",
                    "pct_vs_ma200", "ret_22d", "drawdown_252d", "beta_spy", "beta_sector"]
COUNT_FIELDS = ["n_total", "n_ok", "n_above_ma50", "n_above_ma200"]
