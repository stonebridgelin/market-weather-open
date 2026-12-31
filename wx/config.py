"""Configuration. Override with environment variables; never put API keys in this file."""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"   # project-local data (git-ignored); see tools/migrate_data.py

def _pick(env, local):
    """优先使用环境变量，其次使用项目内路径。"""
    if os.environ.get(env): return Path(os.environ[env])
    return local

STORE = _pick("WX_STORE", DATA / "store")
SEED_MERGED = _pick("WX_SEED_MERGED", DATA / "seed" / "merged")
SEED_TV = _pick("WX_SEED_TV", DATA / "seed" / "tradingview")
SITE = Path(os.environ.get("WX_SITE", str(ROOT / "site")))
POLYGON_BASE = os.environ.get("POLYGON_BASE", "https://api.polygon.io")
POLYGON_KEY = os.environ.get("POLYGON_API_KEY", "")
PARAMS = ROOT / "wx" / "model_params.json"

UNITS = ["SPY", "QQQ", "IWM", "SMH", "XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
SECTORS9 = ["XLK", "XLF", "XLE", "XLV", "XLI", "XLY", "XLP", "XLU", "XLB"]
NAMES = {"SPY": "标普500", "QQQ": "纳指100", "IWM": "罗素2000小盘", "SMH": "半导体",
         "XLK": "科技", "XLF": "金融", "XLE": "能源", "XLV": "医疗", "XLI": "工业",
         "XLY": "可选消费", "XLP": "必需消费", "XLU": "公用事业", "XLB": "原材料"}
# external series: name -> (download url, parser, tradingview seed file)
EXT = {
    # 附注C v10：VIX 改用 CBOE 官方日线（不再请求 Yahoo）；VIX3M 仍用 Yahoo。
    "VIX": ("https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv", "cboe", "CBOE_DLY_VIX"),
    "VIX3M": ("https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX3M", "yahoo", "CBOE_DLY_VIX3M"),
    "HY_OAS": ("https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2", "fred", "FRED_BAMLH0A0HYM2"),
    "IG_OAS": ("https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLC0A0CM", "fred", "FRED_BAMLC0A0CM"),
}
