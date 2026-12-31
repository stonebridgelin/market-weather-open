"""VIX 完整性门使用的只读 NYSE 交易日历。

提前收盘仍是交易日，当日完整性门仍按美东 16:15。
"""
import datetime as dt
import json
import logging
import re
from pathlib import Path

SOURCE_URL = 'https://www.nyse.com/markets/hours-calendars'
TRANSCRIBED_ON = '2026-11-05'  # 兼容现有日志字段，指旧表转录日期。
CALENDAR_SOURCE = 'exchange_calendars 4.13.2 XNYS'
COVERAGE_START = dt.date(2020, 1, 2)
COVERAGE_END = dt.date(2030, 12, 31)
_CALENDAR_PATH = Path(__file__).resolve().parents[1] / 'fwd' / 'nyse_sessions.json'
_LOG = logging.getLogger(__name__)


class CalendarUnavailable(Exception):
    """日期超出覆盖范围，或日历数据无法读取或校验。"""


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError('日历包含重复键')
        result[key] = value
    return result


def _date(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        raise ValueError('日历日期格式无效')
    return dt.date.fromisoformat(value)


def load_calendar_data(path):
    """从指定路径读取并校验单份冻结日历视图。"""
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8'), object_pairs_hook=_unique_keys)
        if not isinstance(data, dict) or data.keys() != {'source', 'first', 'last', 'sessions', 'early_closes'}:
            raise ValueError('日历文件结构无效')
        if data['source'] != CALENDAR_SOURCE:
            raise ValueError('日历来源不符')
        if not isinstance(data['sessions'], list) or not data['sessions']:
            raise ValueError('交易日表为空或类型不符')
        sessions = [_date(value) for value in data['sessions']]
        if any(a >= b for a, b in zip(sessions, sessions[1:])) or any(d.weekday() >= 5 for d in sessions):
            raise ValueError('交易日期须为严格递增的工作日')
        if (sessions[0], sessions[-1]) != (COVERAGE_START, COVERAGE_END) or (
            _date(data['first']), _date(data['last'])
        ) != (COVERAGE_START, COVERAGE_END):
            raise ValueError('日历覆盖端点不符')
        session_set = frozenset(sessions)
        raw_early = data['early_closes']
        if not isinstance(raw_early, dict) or not raw_early:
            raise ValueError('提前收盘表为空或类型不符')
        early_closes = {}
        for value, close in raw_early.items():
            day = _date(value)
            if day not in session_set or not re.fullmatch(r'[0-9]{2}:[0-9]{2}:[0-9]{2}', close):
                raise ValueError('提前收盘日期或时刻无效')
            dt.time.fromisoformat(close)
            early_closes[day] = close
        return session_set, early_closes
    except (OSError, ValueError, TypeError, RecursionError) as ex:
        raise CalendarUnavailable(f'冻结日历无法加载：{ex}') from ex


_SESSIONS, EARLY_CLOSES = load_calendar_data(_CALENDAR_PATH)
HOLIDAYS = {
    day: 'NYSE 休市'
    for offset in range((COVERAGE_END - COVERAGE_START).days + 1)
    if (day := COVERAGE_START + dt.timedelta(days=offset)).weekday() < 5 and day not in _SESSIONS
}


def _covered(day):
    if not isinstance(day, dt.date) or isinstance(day, dt.datetime):
        raise CalendarUnavailable('日期类型不符')
    if not COVERAGE_START <= day <= COVERAGE_END:
        raise CalendarUnavailable(f'{day.isoformat()} 超出日历覆盖范围 '
                                  f'{COVERAGE_START.isoformat()}…{COVERAGE_END.isoformat()}')
    return day


def coverage_days_remaining(today_et):
    return (COVERAGE_END - _covered(today_et)).days


def is_trading_day(day):
    # CBOE 完整性门把美东今日传给此入口，回溯查询直接使用交易日集合。
    remaining = coverage_days_remaining(day)
    if remaining <= 180:
        _LOG.warning('NYSE 交易日历覆盖至 %s，剩余 %d 天', COVERAGE_END, remaining)
    return day in _SESSIONS


def is_early_close(day):
    return _covered(day) in EARLY_CLOSES


def previous_trading_day(day):
    """返回 day 之前最近的交易日，越出覆盖范围时抛 CalendarUnavailable。"""
    day = _covered(day)
    while True:
        day = _covered(day - dt.timedelta(days=1))
        if day in _SESSIONS:
            return day
