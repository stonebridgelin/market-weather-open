"""以冻结基表和合成故障独立核对交易日历。"""
import datetime as dt
import json
import logging
from pathlib import Path

import pytest

from wx import nyse_calendar as cal
from wx.ext_sources import ET, expected_trading_day

BASE = Path(__file__).resolve().parents[1] / 'fwd' / 'nyse_sessions.json'


def test_calendar_matches_every_day_of_frozen_coverage(caplog):
    base = json.loads(BASE.read_text(encoding='utf-8'))
    sessions = set(base['sessions'])
    start = dt.date(2020, 1, 2)
    previous = None
    with caplog.at_level(logging.CRITICAL):
        for offset in range(4017):
            day = start + dt.timedelta(days=offset)
            label = day.isoformat()
            assert cal.is_trading_day(day) is (label in sessions)
            assert cal.is_early_close(day) is (label in base['early_closes'])
            if previous is not None:
                assert cal.previous_trading_day(day) == previous
            if label in sessions:
                previous = day
    assert not cal.is_trading_day(dt.date(2025, 1, 9))
    assert cal.previous_trading_day(dt.date(2025, 1, 10)) == dt.date(2025, 1, 8)


@pytest.mark.parametrize('remaining', [181, 180, 30, 0])
def test_cboe_calendar_warns_once_at_coverage_threshold(caplog, remaining):
    today = dt.date(2030, 12, 31) - dt.timedelta(days=remaining)
    now = dt.datetime.combine(today, dt.time(12), ET)
    expected_trading_day(now)
    messages = [r.getMessage() for r in caplog.records if r.name == 'wx.nyse_calendar']
    assert messages == ([f'NYSE 交易日历覆盖至 2030-12-31，剩余 {remaining} 天'] if remaining <= 180 else [])
    assert cal.coverage_days_remaining(today) == remaining


@pytest.mark.parametrize('invalid', ['missing', 'malformed', 'duplicate_key', 'duplicate_date',
                                     'descending', 'first', 'last', 'early_date', 'early_time'])
def test_calendar_rejects_bad_frozen_file(tmp_path, invalid):
    path = tmp_path / 'nyse_sessions.json'
    if invalid == 'malformed':
        path.write_text('{')
    elif invalid == 'duplicate_key':
        path.write_text(BASE.read_text(encoding='utf-8').replace('"first":', '"first":null,"first":'))
    elif invalid != 'missing':
        base = json.loads(BASE.read_text(encoding='utf-8'))
        if invalid == 'duplicate_date':
            base['sessions'].insert(1, base['first'])
        elif invalid == 'descending':
            base['sessions'][1:3] = reversed(base['sessions'][1:3])
        elif invalid in {'first', 'last'}:
            base[invalid] = '2026-01-01'
        elif invalid == 'early_date':
            base['early_closes']['2026-11-26'] = '13:00:00'
        elif invalid == 'early_time':
            base['early_closes']['2026-11-27'] = '25:00:00'
        path.write_text(json.dumps(base))
    with pytest.raises(cal.CalendarUnavailable):
        cal.load_calendar_data(path)
