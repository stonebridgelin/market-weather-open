"""NYSE 交易日历（签发时冻结的 nyse_sessions.json）。种子期主日历 = TradingView SPX 交易日。

8.8（设计补充 C3 第 4 节第 1 条）：文件含 early_closes（日期 → 美东收盘时刻），加载时强校验；
vix_gate_et(day) 返回该日 VIX 收盘门槛（NYSE 收盘 + 15 分钟），供 Yahoo ^VIX 解析直接调用。
文件由 tools/export_nyse_sessions.py 用 exchange_calendars 4.13.2 XNYS 导出。"""
from __future__ import annotations
import datetime as dt, json, os, re
import pandas as pd

_F = os.path.join(os.path.dirname(os.path.abspath(__file__)), "nyse_sessions.json")
_X = os.path.join(os.path.dirname(os.path.abspath(__file__)), "closures.json")
CAL_SOURCE = "exchange_calendars 4.13.2 XNYS"        # 登记的日历库与版本；不符即拒绝运行
_TIME = re.compile(r"^([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9]$")
VIX_AFTER_CLOSE = dt.timedelta(minutes=15)            # VIX 收盘 = NYSE 收盘 + 15 分钟


class CalendarError(RuntimeError):
    """冻结日历文件不合格，或所问日期不在日历覆盖的交易日内：拒绝运行（不静默退化为 16:00）。"""


def read_calendar_file(path: str = _F) -> dict:
    """读取并强校验日历文件（Gemini R2-S01）：early_closes 须存在、为非空映射、日期都在 sessions 内、
    时刻格式合法；source 须为登记的库与版本。"""
    try:
        with open(path, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError) as e:
        raise CalendarError(f"日历文件无法读取：{e}")
    for k in ("source", "first", "last", "sessions", "early_closes"):
        if k not in d:
            raise CalendarError(f"日历文件缺少字段 {k}")
    if d["source"] != CAL_SOURCE:
        raise CalendarError(f"日历来源 {d['source']!r} 与登记的 {CAL_SOURCE!r} 不一致")
    ss = d["sessions"]
    if not isinstance(ss, list) or not ss or not all(isinstance(x, str) for x in ss):
        raise CalendarError("sessions 须为非空日期列表")
    try:
        days = [dt.date.fromisoformat(x) for x in ss]
    except ValueError as e:
        raise CalendarError(f"sessions 含非法日期：{e}")
    if days != sorted(set(days)):
        raise CalendarError("sessions 须严格升序且无重复")
    ec = d["early_closes"]
    if not isinstance(ec, dict) or not ec:
        raise CalendarError("early_closes 须为非空映射（日期 → 收盘时刻）")
    sset = set(ss)
    for k, v in ec.items():
        if k not in sset:
            raise CalendarError(f"early_closes 的日期 {k} 不在 sessions 内")
        if not isinstance(v, str) or not _TIME.match(v):
            raise CalendarError(f"early_closes[{k}] 的时刻 {v!r} 格式不合法（须为 HH:MM:SS）")
    return d


_DATA: dict[str, dict] = {}


def _data(path: str = _F) -> dict:
    if path not in _DATA:
        d = read_calendar_file(path)
        _DATA[path] = dict(first=dt.date.fromisoformat(d["first"]), last=dt.date.fromisoformat(d["last"]),
                           sessions=set(d["sessions"]), early=dict(d["early_closes"]))
    return _DATA[path]


def check_covered(day, path: str = _F) -> None:
    """day 须在冻结日历覆盖范围 [first, last] 内（不要求是交易日）；否则 CalendarError（8.8.1，R1-I02）。"""
    d = pd.Timestamp(day).date()
    c = _data(path)
    if not (c["first"] <= d <= c["last"]):
        raise CalendarError(f"{d} 超出冻结日历覆盖范围 {c['first']}–{c['last']}")


def close_time_et(day, path: str = _F) -> str:
    """该交易日 NYSE 收盘时刻（美东 HH:MM:SS）；非交易日或超出日历覆盖 → CalendarError。"""
    d = pd.Timestamp(day).date()
    c = _data(path)
    if not (c["first"] <= d <= c["last"]):
        raise CalendarError(f"{d} 超出冻结日历覆盖范围 {c['first']}–{c['last']}")
    k = str(d)
    if k not in c["sessions"]:
        raise CalendarError(f"{d} 不是 NYSE 交易日")
    return c["early"].get(k, "16:00:00")


def vix_gate_et(day, path: str = _F) -> dt.datetime:
    """第 t 日 VIX 收盘门槛 G_t = t 日 NYSE 收盘 + 15 分钟（美东，带时区）。"""
    from .timeutil import at_et
    d = pd.Timestamp(day).date()
    return at_et(d, close_time_et(d, path)) + VIX_AFTER_CLOSE


def load_closures(path: str | None = None) -> list[dict]:
    """非计划休市登记文件（设计补充 C1；有效性判断见 fwd/closures.py）。"""
    path = path or _X
    if not os.path.exists(path):
        return []
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Calendar:
    def __init__(self, sessions: list[str], source: str = ""):
        self.idx = pd.DatetimeIndex(pd.to_datetime(sessions)).sort_values()
        self.source = source

    @classmethod
    def load(cls, path: str = _F, shut: set | None = None):
        """冻结日历；shut 为经过 C1 有效性检查的休市日期集合（由调用方给出：本地或公开评价基准）。"""
        d = read_calendar_file(path)                 # 强校验（C3）
        shut = shut or set()
        return cls([s for s in d["sessions"] if s not in shut], d.get("source", ""))

    def is_session(self, d) -> bool:
        return pd.Timestamp(d) in self.idx

    def sessions(self, start, end) -> pd.DatetimeIndex:
        return self.idx[(self.idx >= pd.Timestamp(start)) & (self.idx <= pd.Timestamp(end))]

    def prev(self, d, k: int = 1) -> pd.Timestamp:
        i = self.idx.get_loc(pd.Timestamp(d))
        return self.idx[i - k]

    def next_after(self, d) -> pd.Timestamp:
        return self.idx[self.idx > pd.Timestamp(d)][0]

    def offset(self, d, k: int) -> pd.Timestamp:
        """d 起第 k 个交易日（含 d 为第 1 个）。"""
        i = self.idx.get_loc(pd.Timestamp(d))
        return self.idx[i + k - 1]


def master_calendar(seed_spx_index: pd.DatetimeIndex, cal: Calendar, seed_end, end) -> pd.DatetimeIndex:
    """主日历：种子期用 TradingView SPX 日期（≤ seed_end），之后用 NYSE 交易日至 end（含）。"""
    a = seed_spx_index[seed_spx_index <= pd.Timestamp(seed_end)]
    b = cal.sessions(pd.Timestamp(seed_end) + pd.Timedelta(days=1), end)
    return a.append(b)
