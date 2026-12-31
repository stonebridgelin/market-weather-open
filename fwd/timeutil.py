"""时间：一律带 UTC 偏移的 ISO 8601；ET = America/New_York。时钟可注入（测试与回放）。"""
from __future__ import annotations
import datetime as dt
from email.utils import parsedate_to_datetime
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
UTC = dt.timezone.utc


class ClockError(RuntimeError):
    """本地时钟与服务器时间偏差过大或时区错误：拒绝运行（验收 9）。"""


class Clock:
    """系统时钟。测试中用 FakeClock 替换。"""
    def now(self) -> dt.datetime:
        return dt.datetime.now(UTC)

    def sleep(self, s: float):
        import time
        time.sleep(s)

    def monotonic(self) -> float:
        """单调经过时间（秒），须**包含系统休眠**（C2 第 1.3 版）：Linux 用 CLOCK_BOOTTIME，
        其他平台用 time.monotonic（Windows 3.12 为 GetTickCount64，按微软文档包含睡眠与休眠）。"""
        import time
        if hasattr(time, "CLOCK_BOOTTIME"):
            return time.clock_gettime(time.CLOCK_BOOTTIME)
        return time.monotonic()

    def monotonic_impl(self) -> str:
        import time
        if hasattr(time, "CLOCK_BOOTTIME"):
            return "clock_gettime(CLOCK_BOOTTIME)"
        return time.get_clock_info("monotonic").implementation


class FakeClock(Clock):
    def __init__(self, start: dt.datetime):
        assert start.tzinfo is not None
        self.t = start
        self.m = 1000.0

    def now(self):
        return self.t

    def sleep(self, s):
        self.t = self.t + dt.timedelta(seconds=s)
        self.m += s

    def monotonic(self):
        return self.m

    impl = "fake(includes-suspend)"

    def monotonic_impl(self):
        return self.impl

    def advance(self, s):
        self.sleep(s)


def iso(t: dt.datetime) -> str:
    if t.tzinfo is None:
        raise ClockError("时间缺少时区")
    return t.astimezone(ET).isoformat(timespec="microseconds")


def parse_iso(s: str) -> dt.datetime:
    t = dt.datetime.fromisoformat(s)
    if t.tzinfo is None:
        raise ClockError(f"时间缺少 UTC 偏移：{s}")
    return t


def at_et(date: str | dt.date, hhmmss: str) -> dt.datetime:
    """某交易日的美东时刻（自动处理夏令时）。"""
    d = dt.date.fromisoformat(str(date)) if not isinstance(date, dt.date) else date
    h, m, s = (int(x) for x in hhmmss.split(":"))
    return dt.datetime(d.year, d.month, d.day, h, m, s, tzinfo=ET)


def et_date(t: dt.datetime) -> dt.date:
    return t.astimezone(ET).date()


def http_date(h: str | None) -> dt.datetime | None:
    if not h:
        return None
    try:
        t = parsedate_to_datetime(h)
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except Exception:
        return None


def check_skew(local: dt.datetime, server: dt.datetime | None, max_s: float):
    """服务器 HTTP Date 与本地时钟比对；无 Date 头不判。偏差超过上限 → ClockError。"""
    if server is None:
        return None
    d = (local - server).total_seconds()
    if abs(d) > max_s:
        raise ClockError(f"本地时钟与服务器相差 {d:.0f} 秒，超过 {max_s} 秒")
    return d


def check_skew_any(local: dt.datetime, servers: list, max_s: float):
    """多个服务器时间读法，任一与本地时钟相差不超过上限即通过；全部超过 → ClockError（报最小偏差）。"""
    cands = [x for x in servers if x is not None]
    if not cands:
        return None
    ds = [(local - x).total_seconds() for x in cands]
    best = min(ds, key=abs)
    if abs(best) > max_s:
        raise ClockError(f"本地时钟与服务器相差 {best:.0f} 秒，超过 {max_s} 秒")
    return best
