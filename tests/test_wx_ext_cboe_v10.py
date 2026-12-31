"""附注 C v10（VIX 改用 CBOE）合成验收：禁止网络、真实 STORE 与 .env。

期望值按设计 v10 文字与 NYSE 官方日历页独立写出，不调用被测函数求期望（CLAUDE.md 第 7 条）。
测试名以 test_v10_ 开头；对应条款写在每个测试的说明里。
"""
import datetime as dt
import hashlib
import importlib
import io
import json
import subprocess
import sys
import types
import urllib.error
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from wx import config as C, source_yahoo as Y, update as U

ET = ZoneInfo('America/New_York')
UTC = dt.timezone.utc
REPO = Path(__file__).resolve().parents[1]
CBOE_URL = 'https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'
HEADER = 'DATE,OPEN,HIGH,LOW,CLOSE'


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'STORE', tmp_path / 'store')
    monkeypatch.setattr(C, 'SEED_TV', tmp_path / 'seed')
    def deny(*args, **kwargs):
        raise AssertionError('测试不可发起网络请求')
    monkeypatch.setattr(U.OPENER, 'open', deny)
    monkeypatch.setattr(Y, 'fetch', deny)
    monkeypatch.setattr(U.time, 'sleep', lambda seconds: None)


def X():
    return importlib.import_module('wx.ext_sources')


def et(y, m, d, hh=17, mm=0, ss=0):
    return dt.datetime(y, m, d, hh, mm, ss, tzinfo=ET)


def bdays(start, end):
    return pd.bdate_range(start, end).strftime('%Y-%m-%d').tolist()


def mdy(day):
    y, m, d = day.split('-')
    return f'{m}/{d}/{y}'


def cboe_body(rows, header=HEADER):
    """rows：[(YYYY-MM-DD, close)] 或 [(YYYY-MM-DD, open, high, low, close)]，原样按给定顺序写出。"""
    lines = [header]
    for row in rows:
        day, *values = row
        if len(values) == 1:
            values = values * 4
        lines.append(','.join([mdy(day)] + [str(v) for v in values]))
    return '\n'.join(lines) + '\n'


def frame(days, value=12.0, overrides=None):
    overrides = overrides or {}
    return pd.DataFrame({'date': days, 'value': [overrides.get(d, value) for d in days]})


def write_seed(monkeypatch, seed):
    """在夹具 SEED_TV 写入 VIX 种子并登记其 SHA（种子末日须为 2026-09-25）。"""
    path = C.SEED_TV / 'CBOE_DLY_VIX, 1D.csv'
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = pd.DataFrame({'time': seed.date, 'close': seed.value}).to_csv(index=False).encode()
    path.write_bytes(raw)
    monkeypatch.setitem(X().SEED_SHA256, 'VIX', hashlib.sha256(raw).hexdigest())
    return raw


def evidence_for(text, url=CBOE_URL):
    raw = text.encode()
    return dict(start_url=url, attempts=1, request_at_utc='2026-11-04T22:00:00+00:00',
                received_at_utc='2026-11-04T22:00:01+00:00', final_url=url, redirect_chain=[], final_status=200,
                last_modified='Thu, 05 Nov 2026 02:10:51 GMT', download_raw_sha256=hashlib.sha256(raw).hexdigest(),
                download_bytes=len(raw), download_decoded_sha256=hashlib.sha256(raw).hexdigest())


def stub_get_cboe(monkeypatch, text, calls=None):
    def get_cboe(url):
        if calls is not None:
            calls.append(url)
        return text, evidence_for(text, url)
    monkeypatch.setattr(U, 'get_cboe', get_cboe)


def run_vix(now):
    log = {}
    U.update_ext('VIX', log, now=now)
    return log['VIX']


def target():
    return C.STORE / 'ext' / 'VIX.csv'


def store_snapshot():
    if not C.STORE.exists():
        return {}
    return {p.relative_to(C.STORE).as_posix(): p.read_bytes() for p in C.STORE.rglob('*') if p.is_file()}


SEED_DAYS = bdays('2025-01-02', '2026-09-25')          # 种子：2025-01-02 … 2026-09-25（工作日，含节假日）


# ================================================================ V9-2 解析
def test_v10_parse_normal_file_header_case_and_whitespace():
    text = (' date , Open,HIGH, low ,CLOSE \n'
            '11/02/2026,21.100000,21.900000,20.200000,21.150000\n'
            '11/03/2026,21.660000,21.910000,20.290000,20.830000\n\n\n')
    got = X().parse_cboe_vix(text)
    assert got.to_dict('records') == [{'date': '2026-11-02', 'value': 21.15}, {'date': '2026-11-03', 'value': 20.83}]
    assert all(isinstance(d, str) for d in got.date)
    assert X().CBOE_PARSER_RULES_VERSION == 'cboe-vix-history-v1'
    pd.testing.assert_frame_equal(U.parse_ext(text, 'cboe'), got)


@pytest.mark.parametrize('label,text', [
    ('表头缺列', 'DATE,OPEN,HIGH,CLOSE\n11/02/2026,1,1,1\n'),
    ('表头多列', 'DATE,OPEN,HIGH,LOW,CLOSE,VOLUME\n11/02/2026,1,1,1,1,1\n'),
    ('表头顺序', 'DATE,OPEN,HIGH,CLOSE,LOW\n11/02/2026,1,1,1,1\n'),
    ('字段数4', HEADER + '\n11/02/2026,1,1,1\n'),
    ('字段数6', HEADER + '\n11/02/2026,1,1,1,1,1\n'),
    ('ISO日期', HEADER + '\n2026-11-02,1,1,1,1\n'),
    ('月份越界', HEADER + '\n13/02/2026,1,1,1,1\n'),
    ('日期不存在', HEADER + '\n02/30/2026,1,1,1,1\n'),
    ('不补零', HEADER + '\n1/2/2026,1,1,1,1\n'),
    ('CLOSE为0', HEADER + '\n11/02/2026,1,1,1,0\n'),
    ('CLOSE为负', HEADER + '\n11/02/2026,1,1,1,-1\n'),
    ('CLOSE为nan', HEADER + '\n11/02/2026,1,1,1,nan\n'),
    ('CLOSE为inf', HEADER + '\n11/02/2026,1,1,1,inf\n'),
    ('CLOSE为空', HEADER + '\n11/02/2026,1,1,1,\n'),
    ('CLOSE为点', HEADER + '\n11/02/2026,1,1,1,.\n'),
    ('OPEN为0', HEADER + '\n11/02/2026,0,1,1,1\n'),
    ('HIGH为空', HEADER + '\n11/02/2026,1,,1,1\n'),
    ('LOW为负', HEADER + '\n11/02/2026,1,1,-0.5,1\n'),
    ('乱序', HEADER + '\n11/03/2026,1,1,1,1\n11/02/2026,1,1,1,1\n'),
    ('重复', HEADER + '\n11/02/2026,1,1,1,1\n11/02/2026,1,1,1,1\n'),
    ('中间空行', HEADER + '\n11/02/2026,1,1,1,1\n\n11/03/2026,1,1,1,1\n'),
    ('只有表头', HEADER + '\n'),
    ('空文件', ''),
])
def test_v10_parse_rejects_whole_file(label, text):
    """V9-2 / V10-5：任何一行不合规 → 整份失败（SourceError）。"""
    with pytest.raises(X().SourceError):
        X().parse_cboe_vix(text)


# ================================================================ V10-5 请求、重定向、重试与证据
class Response:
    def __init__(self, body=b'', status=200, headers=None):
        self.status, self.body = status, body
        self.headers = headers if headers is not None else {}
    def __enter__(self):
        return self
    def __exit__(self, *args):
        return False
    def read(self, size=-1):
        return self.body if size < 0 else self.body[:size]


def http_error(url, code, headers=None, body=b''):
    return urllib.error.HTTPError(url, code, 'synthetic', headers or {}, io.BytesIO(body))


def scripted_opener(monkeypatch, script):
    """script：url → 依次返回的结果（Response 或异常）。记录每次请求（url, 头, 超时）。"""
    calls = []
    def open_(request, timeout=None):
        calls.append((request.full_url, {k.lower(): v for k, v in request.header_items()}, timeout))
        outcome = script[request.full_url].pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome
    monkeypatch.setattr(U.OPENER, 'open', open_)
    return calls


BODY = cboe_body([('2026-11-03', 20.83), ('2026-11-04', 16.61)]).encode()


def test_v10_cboe_direct_200_headers_timeout_and_evidence(monkeypatch):
    calls = scripted_opener(monkeypatch, {CBOE_URL: [Response(BODY, headers={'Last-Modified': 'Thu, 05 Nov 2026 02:10:51 GMT'})]})
    text, ev = U.get_cboe(CBOE_URL)
    assert text == BODY.decode()
    assert len(calls) == 1 and calls[0][2] == 30
    assert 'user-agent' not in calls[0][1]          # 不带 wx User-Agent（与 FRED 相同）
    assert ev['start_url'] == ev['final_url'] == CBOE_URL and ev['redirect_chain'] == [] and ev['final_status'] == 200
    assert ev['last_modified'] == 'Thu, 05 Nov 2026 02:10:51 GMT'
    assert ev['download_raw_sha256'] == hashlib.sha256(BODY).hexdigest() and ev['download_bytes'] == len(BODY)
    assert ev['request_at_utc'] <= ev['received_at_utc'] and ev['attempts'] == 1 and 'body_prefix' not in ev


def test_v10_cboe_last_modified_missing_or_truncated_and_gzip(monkeypatch):
    import gzip
    packed = gzip.compress(BODY)
    long_value = 'x' * 90
    scripted_opener(monkeypatch, {CBOE_URL: [Response(packed, headers={'Content-Encoding': 'gzip'}),
                                             Response(BODY, headers={'Last-Modified': long_value})]})
    text, ev = U.get_cboe(CBOE_URL)
    assert text == BODY.decode() and ev['last_modified'] == '缺省'
    assert ev['download_raw_sha256'] == hashlib.sha256(packed).hexdigest() and ev['download_bytes'] == len(packed)
    assert ev['download_decoded_sha256'] == hashlib.sha256(BODY).hexdigest()
    _, ev = U.get_cboe(CBOE_URL)
    assert ev['last_modified'] == 'x' * 60


@pytest.mark.parametrize('location,final', [
    ('https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
     'https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'),
    ('/api/global/us_indices/daily_prices/VIX_History.csv?v=2',          # 相对 Location：urljoin 到同主机
     'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv?v=2'),
])
def test_v10_cboe_one_redirect_to_allowed_host_is_followed(monkeypatch, location, final):
    start = 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'
    script = {start: [http_error(start, 307, {'Location': location})], final: [Response(BODY)]}
    calls = scripted_opener(monkeypatch, script)
    text, ev = U.get_cboe(start)
    assert text == BODY.decode()
    assert [u for u, _, _ in calls] == [start, final]
    assert ev['redirect_chain'] == [{'status': 307, 'location': location}] and ev['final_url'] == final


@pytest.mark.parametrize('case', ['other_host', 'http', 'second_redirect', 'no_location'])
def test_v10_cboe_rejected_redirect_target_receives_no_request(monkeypatch, case):
    start = CBOE_URL
    hop = 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'
    bad = {'other_host': 'https://evil.example.com/VIX_History.csv',
           'http': 'http://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
           'second_redirect': CBOE_URL + '?again=1', 'no_location': None}[case]
    if case == 'second_redirect':
        script = {start: [http_error(start, 302, {'Location': hop})], hop: [http_error(hop, 301, {'Location': bad})],
                  bad: [Response(BODY)]}
    else:
        script = {start: [http_error(start, 307, {'Location': bad} if bad else {})]}
        if bad:
            script[bad] = [Response(BODY)]
    calls = scripted_opener(monkeypatch, script)
    with pytest.raises(X().SourceError) as info:
        U.get_cboe(start)
    assert '重定向被拒绝' in str(info.value)
    requested = [u for u, _, _ in calls]
    assert bad not in requested                                     # 被拒目标没有收到任何请求
    assert requested == ([start, hop] if case == 'second_redirect' else [start])
    ev = info.value.wx_cboe_evidence
    assert ev['redirect_chain'][-1]['status'] in (301, 302, 307) and ev['attempts'] == 1


def test_v10_fred_still_never_follows_redirect(monkeypatch):
    url = C.EXT['HY_OAS'][0]
    calls = scripted_opener(monkeypatch, {url: [http_error(url, 307, {'Location': 'https://fred.stlouisfed.org/x'})]})
    with pytest.raises(urllib.error.HTTPError):
        U.get_fred(url, return_raw=True)
    assert [u for u, _, _ in calls] == [url]


@pytest.mark.parametrize('first,second,ok,attempts', [
    (urllib.error.URLError('down'), Response(BODY), True, 2),
    (TimeoutError('slow'), Response(BODY), True, 2),
    ('503', Response(BODY), True, 2),
    (urllib.error.URLError('down'), urllib.error.URLError('down'), False, 2),
    ('502', '500', False, 2),
    ('404', None, False, 1),
    ('403', None, False, 1),
    (Response(BODY, status=204), None, False, 1),
])
def test_v10_cboe_retry_only_transport_and_5xx_at_most_two_attempts(monkeypatch, first, second, ok, attempts):
    sleeps = []
    monkeypatch.setattr(U.time, 'sleep', sleeps.append)
    def make(x):
        return http_error(CBOE_URL, int(x), {}, b'e' * 300) if isinstance(x, str) else x
    script = {CBOE_URL: [make(first)] + ([make(second)] if second is not None else [])}
    calls = scripted_opener(monkeypatch, script)
    if ok:
        text, ev = U.get_cboe(CBOE_URL)
        assert text == BODY.decode() and ev['attempts'] == 2
    else:
        with pytest.raises(Exception) as info:
            U.get_cboe(CBOE_URL)
        ev = info.value.wx_cboe_evidence
        assert ev['attempts'] == attempts
        if isinstance(first, str) and first.startswith('4'):
            assert ev['final_status'] == int(first) and ev['body_prefix'] == 'e' * 200
    assert len(calls) == attempts
    assert sleeps == ([10] if attempts == 2 else [])


# ================================================================ V10-3 日历与应有的最新交易日 E
NYSE_PAGE_HOLIDAYS = {   # 逐条抄自 NYSE 官方页（2026-11-05 转录），独立于被测模块
    2025: ['01-01', '01-20', '02-17', '04-18', '05-26', '06-19', '07-04', '09-01', '11-27', '12-25'],
    2026: ['01-01', '01-19', '02-16', '04-03', '05-25', '06-19', '07-03', '09-07', '11-26', '12-25'],
    2027: ['01-01', '01-18', '02-15', '03-26', '05-31', '06-18', '07-05', '09-06', '11-25', '12-24'],
}
NYSE_PAGE_EARLY = ['2025-07-03', '2025-11-28', '2025-12-24', '2026-11-27', '2026-12-24', '2027-11-26']


def test_v10_calendar_matches_nyse_page_transcription_and_coverage():
    cal = importlib.import_module('wx.nyse_calendar')
    expected = {dt.date.fromisoformat(f'{y}-{md}') for y, mds in NYSE_PAGE_HOLIDAYS.items() for md in mds}
    assert {d for d in cal.HOLIDAYS if 2025 <= d.year <= 2027} == expected | {dt.date(2025, 1, 9)}
    assert {d.isoformat() for d in cal.EARLY_CLOSES if 2025 <= d.year <= 2027} == set(NYSE_PAGE_EARLY)
    first, last = dt.date(2020, 1, 2), dt.date(2030, 12, 31)
    assert (cal.COVERAGE_START, cal.COVERAGE_END) == (first, last)
    base = json.loads((REPO / 'fwd' / 'nyse_sessions.json').read_text(encoding='utf-8'))
    sessions = set(base['sessions'])
    days = (first + dt.timedelta(days=i) for i in range((last - first).days + 1))
    assert set(cal.HOLIDAYS) == {d for d in days if d.weekday() < 5 and d.isoformat() not in sessions}
    assert {d.isoformat(): time for d, time in cal.EARLY_CLOSES.items()} == base['early_closes']
    assert cal.CALENDAR_SOURCE == 'exchange_calendars 4.13.2 XNYS' and cal.TRANSCRIBED_ON
    assert cal.is_trading_day(dt.date(2026, 11, 27)) and cal.is_early_close(dt.date(2026, 11, 27))
    assert not cal.is_trading_day(dt.date(2026, 11, 26)) and not cal.is_trading_day(dt.date(2026, 11, 28))
    for outside in (dt.date(2020, 1, 1), dt.date(2031, 1, 2)):
        with pytest.raises(cal.CalendarUnavailable):
            cal.is_trading_day(outside)
    with pytest.raises(cal.CalendarUnavailable):
        cal.previous_trading_day(dt.date(2020, 1, 2))   # 首日向前回溯超出覆盖范围


@pytest.mark.parametrize('now,expected,after_gate', [
    # 16:14:59 / 16:15:00（含）
    (et(2026, 11, 4, 16, 14, 59), '2026-11-03', False),
    (et(2026, 11, 4, 16, 15, 0), '2026-11-04', True),
    # 夏令时开始（2026-03-08）两侧：注入 UTC，换算到美东后判定
    (dt.datetime(2026, 3, 6, 21, 15, tzinfo=UTC), '2026-03-06', True),      # EST 16:15
    (dt.datetime(2026, 3, 6, 21, 14, 59, tzinfo=UTC), '2026-03-05', False),  # EST 16:14:59
    (dt.datetime(2026, 3, 9, 20, 15, tzinfo=UTC), '2026-03-09', True),      # EDT 16:15
    (dt.datetime(2026, 3, 9, 20, 14, 59, tzinfo=UTC), '2026-03-06', False),  # EDT 16:14:59 → 上一交易日（周五）
    # 夏令时结束（2026-11-01）两侧
    (dt.datetime(2026, 10, 30, 20, 15, tzinfo=UTC), '2026-10-30', True),    # EDT 16:15
    (dt.datetime(2026, 11, 2, 20, 15, tzinfo=UTC), '2026-10-30', False),    # EST 15:15 → 上一交易日
    (dt.datetime(2026, 11, 2, 21, 15, tzinfo=UTC), '2026-11-02', True),     # EST 16:15
    # 美东跨午夜：UTC 已是次日，美东仍是当日
    (dt.datetime(2026, 11, 5, 3, 30, tzinfo=UTC), '2026-11-04', True),      # 美东 11-04 22:30
    (dt.datetime(2026, 11, 5, 4, 59, 59, tzinfo=UTC), '2026-11-04', True),  # 美东 11-04 23:59:59
    (dt.datetime(2026, 11, 5, 5, 0, 0, tzinfo=UTC), '2026-11-04', False),   # 美东 11-05 00:00 → 未到门 → 上一交易日
    # 周末与长周末（劳工节 2026-09-07）
    (et(2026, 11, 8, 12), '2026-11-06', False),
    (et(2026, 9, 5, 18), '2026-09-04', True),
    (et(2026, 9, 7, 18), '2026-09-04', True),
    (et(2026, 9, 8, 10), '2026-09-04', False),
    # NYSE 节假日（感恩节）与提前休市日（次日，13:00 收盘，仍按 16:15 门）
    (et(2026, 11, 26, 20), '2026-11-25', True),
    (et(2026, 11, 27, 14, 0), '2026-11-25', False),
    (et(2026, 11, 27, 16, 15), '2026-11-27', True),
])
def test_v10_expected_trading_day(now, expected, after_gate):
    got = X().expected_trading_day(now)
    assert got['expected_trading_day'] == expected and got['after_gate'] is after_gate


@pytest.mark.parametrize('now', [et(2031, 1, 2, 17), et(2020, 1, 1, 17), et(2020, 1, 2, 9),
                                 et(2031, 1, 1, 18)])
def test_v10_calendar_out_of_range_or_lookback_outside_fails(now):
    """R2 建议 2：当日超范围，或 E 需回溯到覆盖范围以外（2020-01-02 09:00），都判"日历不可用"。"""
    with pytest.raises(X().SourceError) as info:
        X().expected_trading_day(now)
    assert '交易日历不可用或超出范围' in str(info.value)


def test_v10_naive_now_rejected():
    with pytest.raises(X().SourceError):
        X().expected_trading_day(dt.datetime(2026, 11, 4, 17))


# ---------------- 三条检查经正式运行入口（不写盘）
def seeded(monkeypatch, existing=None):
    write_seed(monkeypatch, frame(SEED_DAYS))
    if existing is not None:
        target().parent.mkdir(parents=True, exist_ok=True)
        target().write_bytes(existing)


def test_v10_missing_expected_day_fails_without_write(monkeypatch):
    seeded(monkeypatch)
    stub_get_cboe(monkeypatch, cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-03')]))
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('下载失败（SourceError）：CBOE 未更新到 2026-11-04，文件末日 2026-11-03')
    assert log.endswith('，使用旧数据') and 'Last-Modified' in log
    assert not target().exists() and store_snapshot() == {}


def test_v10_missing_expected_day_with_later_holiday_row_still_fails(monkeypatch):
    """劳工节当晚：E = 09-04；文件有 09-03 与 09-07（节假日行）却缺 09-04 → 未更新（不能只比较最大日期）。"""
    seeded(monkeypatch)
    days = [d for d in bdays('2025-01-02', '2026-09-03')] + ['2026-09-07']
    stub_get_cboe(monkeypatch, cboe_body([(d, 12.0) for d in days]))
    log = run_vix(et(2026, 9, 7, 20))
    assert log.startswith('下载失败（SourceError）：CBOE 未更新到 2026-09-04，文件末日 2026-09-07')
    assert not target().exists()


def test_v10_future_row_fails_without_write(monkeypatch):
    seeded(monkeypatch)
    stub_get_cboe(monkeypatch, cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-05')]))
    log = run_vix(et(2026, 11, 4, 20))
    assert log.startswith('下载失败（SourceError）：CBOE 含未来日期（美东当日 2026-11-04）：2026-11-05')
    assert not target().exists()


def test_v10_unclosed_today_row_is_dropped_and_not_written(monkeypatch):
    seeded(monkeypatch)
    rows = [(d, 12.0) for d in bdays('2025-01-02', '2026-11-03')] + [('2026-11-04', 30.0)]
    stub_get_cboe(monkeypatch, cboe_body(rows))
    log = run_vix(et(2026, 11, 4, 15, 59))
    assert log.startswith('至 2026-11-03，') and '剔除未收盘当日行 2026-11-04' in log
    written = pd.read_csv(target(), dtype={'date': str})
    assert '2026-11-04' not in set(written.date) and written.date.iloc[-1] == '2026-11-03'


def test_v10_calendar_unavailable_module_fails_without_write(monkeypatch):
    seeded(monkeypatch)
    stub_get_cboe(monkeypatch, cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-04')]))
    monkeypatch.delitem(sys.modules, 'wx.nyse_calendar', raising=False)
    monkeypatch.setitem(sys.modules, 'wx.nyse_calendar', None)   # import 抛 ModuleNotFoundError（ImportError 子类）
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('下载失败（SourceError）：交易日历不可用或超出范围：模块无法加载（ModuleNotFoundError）')
    assert not target().exists()


def test_v10_calendar_out_of_range_through_update_fails_without_write(monkeypatch):
    seeded(monkeypatch)
    stub_get_cboe(monkeypatch, cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-04')]))
    log = run_vix(et(2031, 1, 2, 17))
    assert log.startswith('下载失败（SourceError）：交易日历不可用或超出范围')
    assert not target().exists()


def test_v10_http_200_but_not_updated_requests_only_once(monkeypatch):
    seeded(monkeypatch)
    body = cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-03')]).encode()
    calls = scripted_opener(monkeypatch, {CBOE_URL: [Response(body)]})
    log = run_vix(et(2026, 11, 4, 20, 15))
    assert log.startswith('下载失败') and len(calls) == 1 and not target().exists()


# ================================================================ V10-1 合并窗口与 R2 窗口边界
def test_v10_success_log_evidence_and_window(monkeypatch):
    seeded(monkeypatch)
    rows = [(d, 12.0) for d in bdays('2024-06-03', '2026-11-04')]
    body = cboe_body(rows)
    calls = scripted_opener(monkeypatch, {CBOE_URL: [Response(body.encode(), headers={'Last-Modified': 'Thu, 05 Nov 2026 02:10:51 GMT'})]})
    log = run_vix(et(2026, 11, 4, 20, 15))
    from tools import wx_job
    assert log.startswith('至 2026-11-04，基准=种子(') and '来源CBOE' in log and '来源Yahoo' not in log
    assert 'Last-Modified Thu, 05 Nov 2026 02:10:51 GMT' in log and '应有最新交易日 2026-11-04' in log
    window = [d for d, _ in rows if d >= '2025-06-02']
    assert f'合并窗口 ≥2025-06-02 共 {len(window)} 行' in log
    overlap = [d for d in window if d <= '2026-09-25']
    assert f'重叠 {len(overlap)} 日（2025-06-02…2026-09-25）' in log
    assert f'起始URL {CBOE_URL}，最终URL {CBOE_URL}，重定向 无，最终状态 200' in log
    assert f'原字节SHA {hashlib.sha256(body.encode()).hexdigest()}（{len(body.encode())} 字节）' in log
    assert wx_job._ext_ok({'VIX': log}, 'VIX') is True and [u for u, _, _ in calls] == [CBOE_URL]
    written = pd.read_csv(target(), dtype={'date': str})
    # 窗口外（早于 2025-06-02）的 CBOE 行不参与合并、不写盘：落盘只含种子日期 + 09-25 之后的 CBOE 日期
    expected_dates = sorted(set(SEED_DAYS) | {d for d, _ in rows if d > '2026-09-25'})
    assert written.date.tolist() == expected_dates


def test_v10_outside_window_exceed_only_in_full_history_diff(monkeypatch, tmp_path):
    """R2 建议 1：窗口外超差只进 full_history_diff（预演信息字段），不拒绝；正式运行照常成功、旧值保留。"""
    seed = frame(SEED_DAYS)
    rows = [(d, 15.0 if d == '2025-03-03' else 12.0) for d in bdays('2025-01-02', '2026-11-04')]
    write_seed(monkeypatch, seed)
    report = preflight_vix(monkeypatch, tmp_path, cboe_body(rows), et(2026, 11, 4, 17))   # 预演须在 ext/ 为空时
    assert report['status'] == '可放行'
    d = report['full_history_diff']
    assert d['exceed_count'] == 1 and d['exceed_dates'] == ['2025-03-03'] and d['informational_only'] is True
    assert d['common_days'] == len(SEED_DAYS)
    assert report['exceed_count'] == 0 and report['overlap_start'] == '2025-06-02'
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('至 2026-11-04，')
    written = pd.read_csv(target(), dtype={'date': str}).set_index('date').value
    assert written['2025-03-03'] == 12.0


@pytest.mark.parametrize('day,rejected', [('2025-06-02', True), ('2025-05-30', False)])
def test_v10_window_start_day_exceed_rejected(monkeypatch, day, rejected):
    """R2 建议 1：窗口起点当天（2025-06-02）超差仍拒绝；前一交易日超差不拒绝。"""
    seeded(monkeypatch)
    rows = [(d, 12.02 if d == day else 12.0) for d in bdays('2025-01-02', '2026-11-04')]
    stub_get_cboe(monkeypatch, cboe_body(rows))
    log = run_vix(et(2026, 11, 4, 17))
    if rejected:
        assert log.startswith('下载失败（SourceError）：重叠超差1/') and f'超差日 {day}（基准 12.0，下载 12.02，差 0.02）' in log
        assert not target().exists()
    else:
        assert log.startswith('至 2026-11-04，')


def test_v10_structural_error_outside_window_fails_whole_file(monkeypatch):
    """R2 建议 1：窗口外结构非法（1990 年的一行字段数不对）仍整份失败。"""
    seeded(monkeypatch)
    body = cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-04')])
    lines = body.splitlines()
    body = '\n'.join([lines[0], '01/02/1990,17.24,17.24,17.24'] + lines[1:]) + '\n'
    stub_get_cboe(monkeypatch, body)
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('下载失败（SourceError）：CBOE第2行字段数为4（应为5）')
    assert not target().exists()


def test_v10_existing_old_history_kept_value_for_value(monkeypatch):
    """R2 建议 1：既有文件的旧历史（窗口外，含与 CBOE 不同的值）逐值保留，09-25 之后取 CBOE。"""
    old_days = bdays('2002-04-08', '2002-05-31') + SEED_DAYS + ['2026-09-28']
    old = frame(old_days, 12.0, {'2002-04-08': 23.456789, '2002-05-01': 9.87, '2026-09-28': 12.004})
    existing = old.to_csv(index=False).encode()
    seeded(monkeypatch, existing)
    rows = [(d, 33.0 if d < '2025-06-02' else 12.0) for d in bdays('2002-04-08', '2026-11-04')]
    stub_get_cboe(monkeypatch, cboe_body(rows))
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('至 2026-11-04，基准=既有文件')
    written = pd.read_csv(target(), dtype={'date': str})
    kept = written[written.date <= '2026-09-25']
    pd.testing.assert_frame_equal(kept.reset_index(drop=True),
                                  old[old.date <= '2026-09-25'].reset_index(drop=True), check_dtype=False)
    assert written.set_index('date').value['2002-04-08'] == 23.456789 and written.set_index('date').value['2002-05-01'] == 9.87
    assert written.set_index('date').value['2026-09-28'] == 12.0   # 09-25 之后：CBOE 当次值


def test_v10_single_day_exceed_like_2026_02_06_rejected_with_detail(monkeypatch):
    """V9-8：2026-02-06 这类单日超差（种子 17.76，来源 20.37）→ 整条拒绝，日志列出该日。"""
    seed = frame(SEED_DAYS, 17.76)
    write_seed(monkeypatch, seed)
    rows = [(d, 20.37 if d == '2026-02-06' else 17.76) for d in bdays('2025-01-02', '2026-11-04')]
    stub_get_cboe(monkeypatch, cboe_body(rows))
    log = run_vix(et(2026, 11, 4, 17))
    assert log.startswith('下载失败（SourceError）：重叠超差1/')
    assert '超差日 2026-02-06（基准 17.76，下载 20.37，差 2.61）' in log and not target().exists()


# ================================================================ V10-2 历史修订政策
@pytest.mark.parametrize('side', ['before_cutoff', 'after_cutoff'])
@pytest.mark.parametrize('delta,ok', [('0.01', True), ('0.0100001', False)])
def test_v10_revision_tolerance_boundaries(monkeypatch, caplog, side, delta, ok):
    post = ['2026-09-28', '2026-09-29', '2026-09-30']
    old = frame(SEED_DAYS + post, 12.0)
    existing = old.to_csv(index=False).encode()
    seeded(monkeypatch, existing)
    day = '2026-03-02' if side == 'before_cutoff' else '2026-09-29'
    revised = f'{12 + float(delta):.7f}'.rstrip('0')
    rows = [(d, revised if d == day else 12.0) for d in bdays('2025-01-02', '2026-11-04')]
    stub_get_cboe(monkeypatch, cboe_body(rows))
    log = run_vix(et(2026, 11, 4, 17))
    if ok or side == 'after_cutoff':
        if side == 'after_cutoff':
            assert day in caplog.text and str(float(delta)) in caplog.text
        assert log.startswith('至 2026-11-04，')
        got = pd.read_csv(target(), dtype={'date': str}).set_index('date').value
        assert got[day] == (12.0 if side == 'before_cutoff' else float(revised))   # ≤09-25 保留种子；之后取 CBOE
    else:
        assert log.startswith('下载失败（SourceError）：重叠超差1/') and f'超差日 {day}' in log
        assert target().read_bytes() == existing


# ================================================================ 预演（同一组判定函数）
def preflight_vix(monkeypatch, tmp_path, body, now, other_ok=True):
    """只看 VIX 行：其余三条序列打桩为可放行。"""
    from tools import diagnose_wx_ext as D
    seed_dir = C.SEED_TV
    for name in ('VIX3M', 'HY_OAS', 'IG_OAS'):
        end = X().SEED_LAST_DATE[name]
        dates = pd.bdate_range(end=end, periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        seed_dir.mkdir(parents=True, exist_ok=True)
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(X().SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    fred = ('observation_date,value\n' + ''.join(f'{d},12\n' for d in days)).encode()
    monkeypatch.setattr(U, 'get_fred', lambda url, return_raw=False: (fred.decode(), fred, 200, {}))
    monkeypatch.setattr(D, 'fetch_yahoo_bars', lambda name: (pd.DataFrame({'date': days, 'value': [12.] * len(days)}), None))
    stub_get_cboe(monkeypatch, body)
    out = tmp_path / f'preflight-{len(list(tmp_path.glob("preflight-*")))}.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), out, now=now)
    report = json.loads(out.read_text(encoding='utf-8'))
    return next(r for r in report['results'] if r['sequence'] == 'VIX')


def test_v10_preflight_vix_report_fields(monkeypatch, tmp_path):
    write_seed(monkeypatch, frame(SEED_DAYS))
    rows = [(d, 12.0) for d in bdays('2025-01-02', '2026-11-04')]
    body = cboe_body(rows)
    row = preflight_vix(monkeypatch, tmp_path, body, et(2026, 11, 4, 20, 15))
    assert row['status'] == '可放行' and row['parser_rules_version'] == 'cboe-vix-history-v1'
    assert 'meta_observed' not in row
    ev = row['cboe_evidence']
    for key in ('request_at_utc', 'received_at_utc', 'start_url', 'final_url', 'redirect_chain', 'final_status',
                'last_modified', 'download_raw_sha256', 'download_bytes'):
        assert key in ev
    assert row['download_raw_sha256'] == hashlib.sha256(body.encode()).hexdigest()
    s = row['session_check']
    assert s['expected_trading_day'] == '2026-11-04' and s['has_expected_row'] is True
    assert s['future_rows'] == [] and s['dropped_unclosed_rows'] == [] and s['window_start'] == '2025-06-02'
    assert s['decision_now_utc'] == '2026-11-05T01:15:00+00:00'
    assert row['full_history_diff']['exceed_count'] == 0
    assert row['overlap_days'] == len([d for d, _ in rows if '2025-06-02' <= d <= '2026-09-25'])


def test_v10_preflight_not_updated_and_http_error_rows(monkeypatch, tmp_path):
    write_seed(monkeypatch, frame(SEED_DAYS))
    row = preflight_vix(monkeypatch, tmp_path, cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-03')]),
                        et(2026, 11, 4, 20, 15))
    assert row['status'] == '不可放行' and row['stage'] == 'session_check'
    assert row['failure_reason'] == 'CBOE 未更新到 2026-11-04，文件末日 2026-11-03'
    assert row['session_check']['has_expected_row'] is False and 'cboe_evidence' in row
    from tools import diagnose_wx_ext as D
    def fail(url):
        error = X().SourceError('CBOE 返回 HTTP 403')
        error.wx_cboe_evidence = dict(start_url=url, final_url=url, final_status=403, redirect_chain=[],
                                      body_prefix='denied', download_raw_sha256=None, attempts=1)
        raise error
    monkeypatch.setattr(D, 'fetch_cboe', fail)
    out = tmp_path / 'http.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(C.SEED_TV)), out, now=et(2026, 11, 4, 20, 15))
    row = next(r for r in json.loads(out.read_text(encoding='utf-8'))['results'] if r['sequence'] == 'VIX')
    assert row['stage'] == 'download' and row['http_status'] == 403 and row['error_body_prefix'] == 'denied'
    assert row['download_raw_sha256'] == '不可得：下载未成功'


# ================================================================ V9-3 / V10-4 节假日行与特征
IDX = pd.to_datetime(['2026-09-01', '2026-09-02', '2026-09-03', '2026-09-04', '2026-09-08', '2026-09-09',
                      '2026-09-10', '2026-09-11'])     # ETF 交易日；09-07 劳工节不在其中
HOLIDAY = pd.Timestamp('2026-09-07')
NAN = float('nan')


def vix_feat(monkeypatch, vix, vix3m, index=IDX):
    from wx import features as F
    monkeypatch.setattr(F, 'load_ext', lambda n: (vix if n == 'VIX' else vix3m).copy())
    return F.vix_features(index, pd.Series(.1, index=index))


def series(values, index=IDX):
    s = pd.Series(values, index=index, dtype=float)
    return s.dropna()


def with_holiday(s, value):
    return pd.concat([s, pd.Series([value], index=[HOLIDAY])]).sort_index()


def test_v10_holiday_rows_do_not_change_features_when_both_series_complete(monkeypatch):
    vix = series([20, 21, 22, 23, 24, 25, 26, 27]); vix3m = series([22, 22, 23, 23, 24, 24, 25, 25])
    base = vix_feat(monkeypatch, vix, vix3m)
    for v, w in ((with_holiday(vix, 99.0), vix3m), (vix, with_holiday(vix3m, 98.0)),
                 (with_holiday(vix, 99.0), with_holiday(vix3m, 98.0))):
        pd.testing.assert_frame_equal(vix_feat(monkeypatch, v, w), base)


def test_v10_holiday_row_and_vix_missing(monkeypatch):
    """VIX 缺 09-08 起；VIX3M 完整。无节假日行：09-08…09-10 用 09-04 值前填（3 个位置），09-11 空。
    有 09-07 节假日行（值 30）：09-08…09-10 改由节假日值前填，09-11 仍空。"""
    vix = series([20, 21, 22, 23, NAN, NAN, NAN, NAN]); vix3m = series([22] * 8)
    plain = vix_feat(monkeypatch, vix, vix3m).vix.tolist()
    holiday = vix_feat(monkeypatch, with_holiday(vix, 30.0), vix3m).vix.tolist()
    assert plain[:7] == [20, 21, 22, 23, 23, 23, 23] and pd.isna(plain[7])
    assert holiday[:7] == [20, 21, 22, 23, 30, 30, 30] and pd.isna(holiday[7])


def test_v10_holiday_row_consumes_other_series_fill_quota(monkeypatch):
    """VIX3M 缺 09-08 起；VIX 完整并含 09-07 节假日行。联合索引多出 09-07，占用 VIX3M 一个前填额度：
    无节假日行 → 09-08、09-09、09-10 有值；有节假日行 → 只有 09-08、09-09 有值，09-10 起为空。"""
    vix = series([20] * 8); vix3m = series([22, 22, 23, 24, NAN, NAN, NAN, NAN])
    plain = vix_feat(monkeypatch, vix, vix3m).vix3m.tolist()
    holiday = vix_feat(monkeypatch, with_holiday(vix, 20.0), vix3m).vix3m.tolist()
    assert plain[:7] == [22, 22, 23, 24, 24, 24, 24] and pd.isna(plain[7])
    assert holiday[:6] == [22, 22, 23, 24, 24, 24] and pd.isna(holiday[6]) and pd.isna(holiday[7])


def test_v10_holiday_row_both_missing(monkeypatch):
    """两者都缺 09-08 起：ETF 交易日补进日期索引，按交易日前填最多 3 行。
    无节假日行 → 09-08…09-10 用 09-04 值，09-11 皆空。VIX 有 09-07 节假日行 25 → VIX 09-08…09-10 为 25，
    09-11 空；VIX3M 在 09-07 占一个前填额度，只填到 09-09。"""
    vix = series([20, 20, 20, 21, NAN, NAN, NAN, NAN]); vix3m = series([22, 22, 22, 23, NAN, NAN, NAN, NAN])
    plain = vix_feat(monkeypatch, vix, vix3m)
    got = vix_feat(monkeypatch, with_holiday(vix, 25.0), vix3m)
    assert plain.vix.tolist()[:7] == [20, 20, 20, 21, 21, 21, 21] and pd.isna(plain.vix.iloc[7])
    assert plain.vix3m.tolist()[:7] == [22, 22, 22, 23, 23, 23, 23] and pd.isna(plain.vix3m.iloc[7])
    assert got.vix.tolist()[:7] == [20, 20, 20, 21, 25, 25, 25] and pd.isna(got.vix.iloc[7])
    assert got.vix3m.tolist()[:6] == [22, 22, 22, 23, 23, 23] and got.vix3m.iloc[6:].isna().all()


def test_v10_target_day_missing_in_both_series_is_filled(monkeypatch):
    """两条序列都没有 09-10、09-11 的行：这两个交易日沿用 09-09 的值。"""
    vix = series([20, 21, 22, 23, 24, 25, NAN, NAN]); vix3m = series([22, 22, 23, 23, 24, 24, NAN, NAN])
    got = vix_feat(monkeypatch, with_holiday(vix, 30.0), vix3m)
    assert got.vix.tolist() == [20, 21, 22, 23, 24, 25, 25, 25]
    assert got.vix3m.tolist() == [22, 22, 23, 23, 24, 24, 24, 24]


def test_v10_trailing_holiday_row_on_holiday_evening_keeps_latest_feature_and_page_date(monkeypatch):
    """节假日当晚运行：文件末尾比 ETF 交易日多一行 09-07。最新交易日（09-04）特征与页面映射取值日不变。"""
    idx = IDX[:4]
    vix = series([20, 21, 22, 23], idx); vix3m = series([22, 22, 23, 23], idx)
    base = vix_feat(monkeypatch, vix, vix3m, idx)
    got = vix_feat(monkeypatch, with_holiday(vix, 31.0), with_holiday(vix3m, 29.0), idx)
    pd.testing.assert_frame_equal(got, base)
    page_date = lambda f: str(f.dropna(subset=['vix']).index[-1].date())   # 同 wx/compute.py 的 vix_date 取法
    assert page_date(got) == page_date(base) == '2026-09-04'


# ================================================================ V10-7 接线
def test_v10_wiring_vix_only_cboe_and_vix3m_only_yahoo(monkeypatch):
    assert C.EXT['VIX'] == (CBOE_URL, 'cboe', 'CBOE_DLY_VIX')
    assert C.EXT['VIX3M'] == ('https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX3M', 'yahoo', 'CBOE_DLY_VIX3M')
    seeded(monkeypatch)
    vix3m_seed = pd.DataFrame({'time': SEED_DAYS, 'close': [12.0] * len(SEED_DAYS)}).to_csv(index=False).encode()
    (C.SEED_TV / 'CBOE_DLY_VIX3M, 1D.csv').write_bytes(vix3m_seed)
    monkeypatch.setitem(X().SEED_SHA256, 'VIX3M', hashlib.sha256(vix3m_seed).hexdigest())
    opened, fetched = [], []
    body = cboe_body([(d, 12.0) for d in bdays('2025-01-02', '2026-11-04')]).encode()
    def open_(request, timeout=None):
        opened.append(request.full_url)
        return Response(body)
    monkeypatch.setattr(U.OPENER, 'open', open_)
    def fetch(symbol, start, end=None, **kwargs):
        fetched.append(symbol)
        raise urllib.error.URLError('synthetic yahoo down')
    monkeypatch.setattr(Y, 'fetch', fetch)
    log = {}
    U.update_ext('VIX', log, now=et(2026, 11, 4, 17))
    assert opened == [CBOE_URL] and fetched == [] and log['VIX'].startswith('至 ')
    U.update_ext('VIX3M', log, now=et(2026, 11, 4, 17))
    assert opened == [CBOE_URL] and fetched == ['^VIX3M'] and log['VIX3M'].startswith('下载失败')


def test_v10_vix_default_entry_never_calls_yahoo(monkeypatch):
    """只用 a789944 已有的入口 update_ext(name, log)（不注入 now、不替换 get_cboe）：VIX 只请求 CBOE 地址，
    从不调用 Yahoo；无论当日是否已更新，都不写盘以外的任何来源。"""
    seeded(monkeypatch)
    opened, fetched = [], []
    def open_(request, timeout=None):
        opened.append(request.full_url)
        raise urllib.error.URLError('synthetic offline')
    monkeypatch.setattr(U.OPENER, 'open', open_)
    monkeypatch.setattr(Y, 'fetch', lambda symbol, *a, **k: fetched.append(symbol))
    log = {}
    U.update_ext('VIX', log)
    assert fetched == [] and opened == [CBOE_URL, CBOE_URL]          # 传输失败重试一次，仍只访问 CBOE
    assert log['VIX'].startswith('下载失败') and not target().exists()


# ================================================================ 新旧对照：VIX3M 与 HY/IG 与 a789944 完全相同
