"""附注C合成验收：禁止网络、真实STORE和.env；期望独立写出。"""
import contextlib
import gzip
import datetime as dt
import importlib
import hashlib
import io
import json
from pathlib import Path
import re
import types
import urllib.error
from zoneinfo import ZoneInfo

import pandas as pd
import pytest

from wx import config as C, source_yahoo as Y, update as U

ET = ZoneInfo('America/New_York')
NOW = dt.datetime(2026, 11, 3, 16, 20, tzinfo=ET)
FETCH = Y.fetch


def _fred_response(raw, *, gzip_encoded=False, status=200, fail_read=False, read_counter=None):
    class Response:
        headers = {'Content-Encoding': 'gzip'} if gzip_encoded else {}
        def __init__(self):
            self.status = status
        def __enter__(self):
            return self
        def __exit__(self, *args):
            return False
        def read(self, size=-1):
            if read_counter is not None:
                read_counter.append(size)
            if fail_read:
                raise OSError('synthetic body read failure')
            return raw if size < 0 else raw[:size]
    return Response()


@pytest.fixture(autouse=True)
def isolated(tmp_path, monkeypatch):
    monkeypatch.setattr(C, 'STORE', tmp_path / 'store')
    monkeypatch.setattr(C, 'SEED_TV', tmp_path / 'seed')
    def deny(*args, **kwargs):
        raise AssertionError('测试不可发起网络请求')
    monkeypatch.setattr(U.OPENER, 'open', deny)
    monkeypatch.setattr(Y, 'fetch', deny)


def module():
    return importlib.import_module('wx.ext_sources')


def chart(symbol='^VIX'):
    days = [dt.datetime(2026, 11, d, 9, 30, tzinfo=ET).timestamp() for d in (2, 3)]
    return {'chart': {'result': [{'meta': {'symbol': symbol, 'exchangeTimezoneName': 'America/New_York',
                                            'dataGranularity': '1d', 'currency': 'USD', 'regularMarketTime': NOW.timestamp()},
                                  'timestamp': days, 'indicators': {'quote': [{'close': [17.5, 18.0]}]}}], 'error': None}}


def parse(obj, symbol='^VIX', now=NOW):
    return module().parse_chart(json.dumps(obj).encode(), symbol, now)


# ---- 附注 C v10：VIX 来源改为 CBOE。旧测试中把 VIX 当作 Yahoo 打桩的部分改为 CBOE 打桩（V10-7 允许）；
# VIX3M 仍按 Yahoo 打桩，parse_chart 的 Yahoo 测试全部保留。
CBOE_DAYS = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()   # 末日 2026-10-02（周五）
CBOE_NOW = dt.datetime(2026, 10, 2, 17, 0, tzinfo=ET)                                  # 该日美东 17:00，E = 10-02


def cboe_text(frame, header='DATE,OPEN,HIGH,LOW,CLOSE'):
    """date,value 表 → CBOE VIX_History.csv 正文（MM/DD/YYYY，开高低收同值）。"""
    lines = [header]
    for day, value in zip(frame['date'], frame['value']):
        y, m, d = str(day).split('-')
        lines.append(f'{m}/{d}/{y},{value},{value},{value},{value}')
    return '\n'.join(lines) + '\n'


def cboe_evidence(text, url='https://cdn-api.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv'):
    raw = text.encode()
    return dict(start_url=url, attempts=1, request_at_utc='2026-10-02T21:00:00+00:00',
                received_at_utc='2026-10-02T21:00:01+00:00', final_url=url, redirect_chain=[], final_status=200,
                last_modified='Fri, 02 Oct 2026 23:10:51 GMT', download_raw_sha256=hashlib.sha256(raw).hexdigest(),
                download_bytes=len(raw), download_decoded_sha256=hashlib.sha256(raw).hexdigest())


def stub_cboe(monkeypatch, frame, calls=None):
    """把 wx.update.get_cboe 换成返回固定正文的桩（预演经 fetch_cboe 也走它）。"""
    text = frame if isinstance(frame, str) else cboe_text(frame)
    def get_cboe(url):
        if calls is not None:
            calls.append(('cboe', dt.datetime.now(dt.timezone.utc)))
        return text, cboe_evidence(text, url)
    monkeypatch.setattr(U, 'get_cboe', get_cboe)
    return text


def close_now(day):
    """给定日期美东 17:00（已过 16:15 门）。"""
    return dt.datetime.combine(dt.date.fromisoformat(day), dt.time(17, 0), ET)


def stub_source(monkeypatch, name, frame):
    """VIX → CBOE 打桩；VIX3M → Yahoo 打桩。返回让末行成为 E 的判定时刻。"""
    if name == 'VIX':
        stub_cboe(monkeypatch, frame)
    else:
        monkeypatch.setattr(Y, 'fetch', fake_fetch(frame))
    return close_now(frame['date'].iloc[-1]) if len(frame) else CBOE_NOW


@pytest.mark.parametrize('symbol', ['^VIX', '^VIX3M'])
def test_chart_identity_and_close_gate(symbol):
    got = parse(chart(symbol), symbol)
    assert got.to_dict('records') == [{'date': '2026-11-02', 'value': 17.5}, {'date': '2026-11-03', 'value': 18.0}]
    assert parse(chart(symbol), symbol, NOW.replace(hour=16, minute=14)).date.tolist() == ['2026-11-02']
    assert parse(chart(symbol), symbol, NOW.replace(hour=16, minute=15)).date.tolist() == ['2026-11-02', '2026-11-03']


@pytest.mark.parametrize('edit', ['symbol', 'duplicates', 'reverse', 'timestamp_bool', 'daily', 'length'])
def test_bad_raw_chart_rejected_before_library_cleanup(edit):
    obj = chart(); r = obj['chart']['result'][0]
    if edit == 'symbol': r['meta']['symbol'] = '^OTHER'
    if edit == 'duplicates': r['timestamp'][1] = r['timestamp'][0]
    if edit == 'reverse': r['timestamp'].reverse()
    if edit == 'timestamp_bool': r['timestamp'][0] = True
    if edit == 'daily': r['meta']['dataGranularity'] = '1m'
    if edit == 'length': r['indicators']['quote'][0]['close'].pop()
    with pytest.raises(ValueError): parse(obj)


@pytest.mark.parametrize('bad', [None, float('nan'), float('inf'), -1, 0])
def test_invalid_close_filtered_and_future_excluded(bad):
    obj = chart(); r = obj['chart']['result'][0]
    r['indicators']['quote'][0]['close'][0] = bad
    r['timestamp'].append(dt.datetime(2026, 11, 4, 9, 30, tzinfo=ET).timestamp())
    r['indicators']['quote'][0]['close'].append(19.0)
    assert parse(obj).to_dict('records') == [{'date': '2026-11-03', 'value': 18.0}]


def test_oversized_timestamp_is_rejected_and_oversized_close_filtered():
    obj = chart(); obj['chart']['result'][0]['timestamp'][0] = 10 ** 400
    with pytest.raises(module().SourceError): parse(obj)
    obj = chart(); obj['chart']['result'][0]['indicators']['quote'][0]['close'][0] = 10 ** 400
    assert parse(obj).to_dict('records') == [{'date': '2026-11-03', 'value': 18.0}]


@pytest.mark.parametrize('body', [b'\xff', b'[' * 2000 + b']' * 2000])
def test_invalid_json_encoding_is_a_sticky_transport_violation(monkeypatch, body):
    from curl_cffi import requests
    monkeypatch.setattr(requests.Session, 'request', lambda *a, **k: types.SimpleNamespace(status_code=200, content=body))
    session = Y._external_session('^VIX', NOW)
    try:
        with pytest.raises(module().SourceError): session.get('https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX')
        assert session.violations
    finally:
        session.close()


def test_vix_same_raw_fixture_matches_fwd():
    from fwd.sources import parse_yahoo
    obj = chart(); raw = json.dumps(obj).encode()
    expected = parse_yahoo(raw, 'vix')
    got = module().parse_chart(raw, '^VIX', NOW)
    assert got.date.tolist() == expected.index.strftime('%Y-%m-%d').tolist()
    assert got.value.tolist() == expected.tolist()


def frames(n=350):
    days = pd.bdate_range('2025-06-02', periods=n).strftime('%Y-%m-%d')
    old = pd.DataFrame({'date': days, 'value': [12.0] * n})
    new = pd.DataFrame({'date': days, 'value': [12.005] * n})
    return old, new


def test_splice_preserves_cboe_and_refreshes_only_after_cutoff():
    old, new = frames()
    only_old = old.iloc[[1]].copy(); new = new.drop(index=1)
    got, report = module().merge_vix(old, new)
    assert report['overlap_days'] == 349
    assert report['over_tolerance_days'] == 0
    assert report['max_difference'] == pytest.approx(.005)
    assert got[got.date <= '2026-09-25'].value.tolist() == [12.0] * len(got[got.date <= '2026-09-25'])
    assert got[got.date > '2026-09-25'].value.tolist() == [12.005] * len(got[got.date > '2026-09-25'])
    assert got[got.date == only_old.date.iloc[0]].value.iloc[0] == 12
    assert len(got) == len(old)


@pytest.mark.parametrize('n', [0, 249, 250])
def test_minimum_overlap(n):
    old, new = frames(); new = new.iloc[:n]
    if n < 250:
        with pytest.raises(ValueError): module().merge_vix(old, new)
    else:
        assert module().merge_vix(old, new)[1]['overlap_days'] == 250


def _seed_bytes(name, values=None):
    dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d').tolist()
    values = values or [12.] * len(dates)
    return pd.DataFrame({'time': dates, 'close': values}).to_csv(index=False).encode()


def test_baseline_loader_seed_reads_verified_bytes_and_existing_rules(tmp_path):
    ext = module(); seed = tmp_path / 'seed.csv'; target = tmp_path / 'missing.csv'
    raw = _seed_bytes('VIX'); digest = hashlib.sha256(raw).hexdigest()
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setitem(ext.SEED_SHA256, 'VIX', digest)
    seed.write_bytes(raw)
    frame, source, actual = ext.load_baseline('VIX', target, seed, '2026-09-25')
    assert source == f'种子({digest[:8]})' and actual == digest
    assert frame.date.iloc[-1] == '2026-09-25' and not target.exists()
    target.write_text('date,value\n2026-09-24,12\n')
    with pytest.raises(ValueError): ext.load_baseline('VIX', target, seed, '2026-09-25')
    target.write_text('date,value\n')
    with pytest.raises(ValueError): ext.load_baseline('VIX', target, seed)
    target.write_text('date,value,extra\n2026-09-25,12,x\n')
    with pytest.raises(ValueError): ext.load_baseline('VIX', target, seed)
    monkeypatch.undo()


@pytest.mark.parametrize('mutation', ['missing', 'sha', 'columns', 'last', 'empty', 'unsorted', 'duplicate', 'short', 'excess'])
def test_seed_failure_does_not_create_target(tmp_path, monkeypatch, mutation):
    name = 'VIX'
    ext = module(); seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'; dst = C.STORE / 'ext' / f'{name}.csv'
    good = _seed_bytes(name)
    raw = good
    if mutation == 'missing': raw = None
    elif mutation == 'sha': raw = b'time,close\n2020-01-02,10\n'
    elif mutation == 'columns': raw = b'bad,columns\n2020-01-02,10\n'
    elif mutation == 'last': raw = b'time,close\n2020-01-02,10\n'
    elif mutation == 'empty': raw = b'time,close\n'
    elif mutation == 'unsorted': raw = b'time,close\n2026-09-25,10\n2026-09-24,10\n'
    elif mutation == 'duplicate': raw = b'time,close\n2026-09-24,10\n2026-09-24,10\n2026-09-25,10\n'
    expected_raw = good if mutation == 'sha' else raw
    if mutation not in ('missing', 'sha'):
        monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(expected_raw).hexdigest())
    else:
        monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(good).hexdigest())
    if raw is not None:
        seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(raw)
    _, downloaded = frames()
    if mutation == 'short': downloaded = downloaded.iloc[:249]
    if mutation == 'excess': downloaded['value'] = 20
    now = stub_source(monkeypatch, name, downloaded)
    log = {}; U.update_ext(name, log, now=now)
    assert log[name].startswith('下载失败') and not dst.exists()


@pytest.mark.parametrize('name', ['VIX', 'VIX3M'])
def test_vix_seed_success_is_one_atomic_write(tmp_path, monkeypatch, name):
    ext = module(); dst = C.STORE / 'ext' / f'{name}.csv'; seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'
    raw = _seed_bytes(name); monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(raw)
    dates = pd.bdate_range(end='2026-10-30', periods=350).strftime('%Y-%m-%d')
    incoming = pd.DataFrame({'date': dates, 'value': [12.] * len(dates)})
    now = stub_source(monkeypatch, name, incoming)
    writes = []; original = U.atomic_write
    monkeypatch.setattr(U, 'atomic_write', lambda *args: (writes.append(args), original(*args))[1])
    log = {}; U.update_ext(name, log, now=now)
    assert len(writes) == 1 and not dst.with_suffix('.csv.tmp').exists()
    assert log[name].startswith('至 ') and f'基准=种子({hashlib.sha256(raw).hexdigest()[:8]})' in log[name]
    got = pd.read_csv(dst, dtype={'date': str})
    frozen = got[got.date <= '2026-09-25']
    assert frozen.value.eq(12).all()


@pytest.mark.parametrize('name', ['HY_OAS', 'IG_OAS'])
def test_fred_freezes_seed_cutoff_and_uses_newer_download_only(tmp_path, monkeypatch, name):
    ext = module(); seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'; dst = C.STORE / 'ext' / f'{name}.csv'
    dates = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d').tolist()
    seed_raw = pd.DataFrame({'time': dates, 'close': [1.5] * len(dates)}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(seed_raw)
    incoming = pd.DataFrame({'date': dates + ['2026-09-25'], 'value': [9.] * len(dates) + [2.5]})
    text = 'observation_date,value\n' + ''.join(f'{d},{v}\n' for d, v in incoming.itertuples(index=False, name=None))
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    got = pd.read_csv(dst, dtype={'date': str})
    assert got[got.date <= '2026-09-24'].value.eq(1.5).all()
    assert got[got.date == '2026-09-25'].value.iloc[0] == 2.5
    assert '截止日前共同日 300' in log[name]
    assert '截止日后共同日 0' in log[name]
    assert '最大绝对差 7.5（' in log[name]


@pytest.mark.parametrize('case', ['missing_middle', 'earlier_end', 'revision'])
def test_merge_fred_retains_post_cutoff_old_rows_and_download_revisions(case):
    baseline_dates = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d').tolist()
    post_dates = ['2026-09-25', '2026-09-28', '2026-09-29']
    old = pd.DataFrame({'date': baseline_dates + post_dates, 'value': [12.] * 300 + [2.5, 3.0, 4.0]})
    incoming = old.copy()
    incoming = incoming[incoming.date <= '2026-09-28'] if case == 'earlier_end' else incoming
    if case == 'missing_middle':
        incoming = incoming[incoming.date != '2026-09-28']
        incoming.loc[incoming.date == '2026-09-29', 'value'] = 4.5
    if case == 'revision':
        revised_day = '2026-09-25'
        incoming.loc[incoming.date == '2026-09-25', 'value'] = 2.75
    merged, stats = module().merge_fred(old, incoming)
    if case == 'missing_middle':
        assert merged.loc[merged.date == '2026-09-28', 'value'].iloc[0] == 3.0
        assert merged.loc[merged.date == '2026-09-29', 'value'].iloc[0] == 4.5
    if case == 'earlier_end':
        assert merged.loc[merged.date == '2026-09-29', 'value'].iloc[0] == 4.0
    if case == 'revision':
        assert merged.loc[merged.date == revised_day, 'value'].iloc[0] == 2.75
        assert stats['post_cutoff_revision_count'] == 1
    assert stats['cutoff_overlap_days'] == 300


@pytest.mark.parametrize('name,absent', [('HY_OAS', False), ('IG_OAS', True)])
def test_fred_atomic_replace_failure_preserves_target_and_cleans_tmp(tmp_path, monkeypatch, name, absent):
    ext = module(); seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'; dst = C.STORE / 'ext' / f'{name}.csv'
    dates = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d').tolist()
    seed_raw = pd.DataFrame({'time': dates, 'close': [1.5] * len(dates)}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(seed_raw)
    if not absent:
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text('date,value\n' + ''.join(f'{d},1.5\n' for d in dates), encoding='utf-8')
    before = dst.read_bytes() if dst.exists() else None
    text = 'observation_date,value\n' + ''.join(f'{d},1.5\n' for d in dates)
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    replace = U.os.replace
    replacements = []
    def fail(src, target):
        if Path(target) == dst:
            replacements.append((src, target))
            raise PermissionError('synthetic replace denial')
        return replace(src, target)
    monkeypatch.setattr(U.os, 'replace', fail)
    log = {}; U.update_ext(name, log)
    if not absent:
        assert replacements
    assert log[name].startswith('下载失败')
    assert (dst.read_bytes() if dst.exists() else None) == before
    assert not dst.with_suffix('.csv.tmp').exists()


def test_fred_parser_preserves_order_and_date_strings():
    text = 'observation_date,value\n2026-01-02,1.2\n2026-01-01,.\n'
    got = U.parse_ext(text, 'fred')
    assert got.date.tolist() == ['2026-01-02'] and isinstance(got.date.iloc[0], str)


def test_fred_download_failure_does_not_write_seed(tmp_path, monkeypatch):
    ext = module(); seed = C.SEED_TV / f"{C.EXT['HY_OAS'][2]}, 1D.csv"
    dates = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d')
    raw = pd.DataFrame({'time': dates, 'close': [1.5] * 300}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, 'HY_OAS', hashlib.sha256(raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(raw)
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (_ for _ in ()).throw(TimeoutError()))
    log = {}; U.update_ext('HY_OAS', log)
    assert not (C.STORE / 'ext' / 'HY_OAS.csv').exists()


def test_diagnostic_http_error_prefix_and_read_failure(monkeypatch):
    from tools import diagnose_wx_ext as D
    def error(read_impl):
        e = __import__('urllib.error').error.HTTPError('https://example.invalid', 307, 'redirect',
                                                       {'Location': 'https://other.invalid/x'}, None)
        e.read = read_impl
        return e
    monkeypatch.setattr(D.urllib.request, 'build_opener', lambda *_: types.SimpleNamespace(open=lambda *a, **k: (_ for _ in ()).throw(error(lambda n: b'body-prefix'))))
    got = D.probe('X', 'https://example.invalid', 'wx_default')
    assert got['prefix_bytes'] == 'body-prefix' and got['location_host'] == 'other.invalid'
    monkeypatch.setattr(D.urllib.request, 'build_opener', lambda *_: types.SimpleNamespace(open=lambda *a, **k: (_ for _ in ()).throw(error(lambda n: (_ for _ in ()).throw(OSError('read denied'))))))
    got = D.probe('X', 'https://example.invalid', 'wx_default')
    assert got['prefix_read_failure'] == 'OSError'


def test_preflight_report_fields_and_outside_store(tmp_path, monkeypatch):
    from tools import diagnose_wx_ext as D
    names = list(C.EXT)
    # Preflight itself is tested with synthetic per-series seed SHA registrations and no STORE access.
    from wx.ext_sources import SEED_SHA256
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir()
    for name in names:
        dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    fred_raw = ('observation_date,value\n' + ''.join(
        f'{d},12\n' for d in pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d'))).encode()
    monkeypatch.setattr(U.OPENER, 'open', lambda *a, **k: _fred_response(fred_raw))
    dates = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    monkeypatch.setattr(D, 'fetch_yahoo_bars', lambda name: (pd.DataFrame({'date': dates, 'value': [12.] * len(dates)}), None))
    cboe = stub_cboe(monkeypatch, pd.DataFrame({'date': CBOE_DAYS, 'value': [12.] * len(CBOE_DAYS)}))
    report_path = tmp_path / 'report.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW)
    report = json.loads(report_path.read_text())
    assert len(report['results']) == 4 and all('download_raw_sha256' in r for r in report['results'])
    assert all('download_decoded_sha256' in r for r in report['results'] if r['sequence'] in ('HY_OAS', 'IG_OAS', 'VIX'))
    assert all({'sequence', 'seed_sha256', 'download_raw_sha256', 'parser_rules_version',
                'baseline_date_range', 'download_date_range'} <= set(r) for r in report['results'])
    assert all('cutoff_overlap_days' in r for r in report['results'] if r['sequence'] in ('HY_OAS', 'IG_OAS'))
    assert all('overlap_days' in r for r in report['results'] if r['sequence'] in ('VIX', 'VIX3M'))
    assert all(r.get('raw_sha_unavailable_reason') for r in report['results'] if r['sequence'] == 'VIX3M')
    vix = next(r for r in report['results'] if r['sequence'] == 'VIX')
    assert 'raw_sha_unavailable_reason' not in vix and 'meta_observed' not in vix
    assert vix['download_raw_sha256'] == hashlib.sha256(cboe.encode()).hexdigest()
    assert vix['status'] == '可放行' and vix['parser_rules_version'] == 'cboe-vix-history-v1'
    assert not C.STORE.exists()


@pytest.mark.parametrize('mode', ['gzip', 'insufficient', 'out_of_tolerance', 'broken_gzip'])
def test_preflight_gzip_and_gate_failures_retain_download_evidence(tmp_path, monkeypatch, mode):
    from tools import diagnose_wx_ext as D
    from wx.ext_sources import SEED_SHA256
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir()
    for name in C.EXT:
        end = module().SEED_LAST_DATE[name]
        dates = pd.bdate_range(end=end, periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    fred_days = (pd.bdate_range('2027-01-01', periods=40).strftime('%Y-%m-%d').tolist()
                 if mode == 'insufficient' else days)
    value = 12.
    fred = ('observation_date,value\n' + ''.join(f'{d},{value}\n' for d in fred_days)).encode()
    body = gzip.compress(fred) if mode == 'gzip' else (b'not-a-valid-gzip' if mode == 'broken_gzip' else fred)
    monkeypatch.setattr(U.OPENER, 'open', lambda *a, **k: _fred_response(body, gzip_encoded=mode in ('gzip', 'broken_gzip')))
    yahoo = pd.DataFrame({'date': days, 'value': [12.1] * len(days) if mode == 'out_of_tolerance' else [12.] * len(days)})
    monkeypatch.setattr(D, 'fetch_yahoo_bars', lambda name: (yahoo, b'validated-chart-bytes'))
    cboe = stub_cboe(monkeypatch, yahoo)   # v10：VIX 同一组数值改由 CBOE 打桩
    target = tmp_path / f'{mode}.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), target, now=CBOE_NOW)
    fred_row = next(row for row in json.loads(target.read_text())['results'] if row['sequence'] == 'HY_OAS')
    if mode == 'broken_gzip':
        assert fred_row['download_raw_sha256'] == hashlib.sha256(body).hexdigest()
        assert fred_row['http_status'] == 200 and fred_row['stage'] == 'download'
        assert 'download_decoded_sha256' not in fred_row
        return
    assert fred_row['download_raw_sha256'] == hashlib.sha256(body).hexdigest()
    assert fred_row['http_status'] == 200
    if mode == 'gzip':
        assert fred_row['download_decoded_sha256'] == hashlib.sha256(fred).hexdigest()
        assert fred_row['status'] == '可放行'
    elif mode == 'broken_gzip':
        assert fred_row['status'] == '不可放行' and fred_row['stage'] == 'download'
        assert 'download_decoded_sha256' not in fred_row
    elif mode == 'insufficient':
        assert fred_row['status'] == '不可放行'
        assert fred_row['stage'] == 'merge_gate'
        assert 'baseline_date_range' in fred_row and 'download_date_range' in fred_row
    results = json.loads(target.read_text())['results']
    vix3m_row = next(row for row in results if row['sequence'] == 'VIX3M')
    vix_row = next(row for row in results if row['sequence'] == 'VIX')
    if mode == 'out_of_tolerance':
        assert vix3m_row['status'] == '不可放行' and vix3m_row['download_raw_sha256'] == hashlib.sha256(b'validated-chart-bytes').hexdigest()
        assert vix3m_row['download_date_range'] == [days[0], days[-1]]
        assert vix3m_row['stage'] == 'merge_gate'
        assert '超差' in vix3m_row['failure_reason']
        assert vix_row['status'] == '不可放行' and vix_row['download_raw_sha256'] == hashlib.sha256(cboe.encode()).hexdigest()
        assert vix_row['download_date_range'] == [days[0], days[-1]]
        assert vix_row['stage'] == 'merge_gate'
        assert '超差' in vix_row['failure_reason']


@pytest.fixture
def isolated_yfinance(tmp_path, monkeypatch):
    """完整硬门中的缓存隔离（补充 B 勘误 C 第 3 项）：yfinance 的磁盘缓存（时区、cookie）指向空的临时目录，
    清空进程内响应缓存 cache_get，并把单例的认证状态复位；结束后恢复。不预填任何缓存，让请求一定经过被测会话。"""
    from yfinance import cache
    from yfinance.data import YfData
    managers = [(cache._TzCacheManager, '_tz_cache', cache._TzDBManager, cache.tz_db_proxy),
                (cache._CookieCacheManager, '_Cookie_cache', cache._CookieDBManager, cache.Cookie_db_proxy)]
    proxies = [(proxy, proxy.obj) for _, _, _, proxy in managers]
    for manager, attribute, database, _ in managers:
        monkeypatch.setattr(manager, attribute, None)
        monkeypatch.setattr(database, '_db', None)
        monkeypatch.setattr(database, '_cache_dir', str(tmp_path / 'yfinance-cache-isolated'))
    shared = YfData()
    shared.cache_get.cache_clear()
    for attribute, value in [('_cookie', None), ('_crumb', None), ('_cookie_strategy', 'basic'), ('_logged_in', False)]:
        monkeypatch.setattr(shared, attribute, value)
    try:
        yield
    finally:
        shared.cache_get.cache_clear()
        for _, _, database, _ in managers:
            database.close_db()
        for proxy, previous in proxies:
            proxy.initialize(previous)


def _stub_transport(monkeypatch, response):
    """只替换 curl 底层；返回调用记录，用来证明请求确实经过了被测会话（哨兵）。"""
    from curl_cffi import requests
    calls = []

    def fake(self, *args, **kwargs):
        calls.append(kwargs.get('url') or (args[1] if len(args) > 1 else None))
        return response
    monkeypatch.setattr(requests.Session, 'request', fake)
    return calls


@pytest.mark.parametrize('status', [307, 429])
def test_yahoo_transport_error_evidence_through_strict_fetch(monkeypatch, isolated_yfinance, status):
    from tools import diagnose_wx_ext as D

    class Response:
        status_code = status
        content = b'y' * 250

    calls = _stub_transport(monkeypatch, Response())
    monkeypatch.setattr(Y, 'fetch', FETCH)
    with pytest.raises(Exception) as caught:
        D.fetch_yahoo_bars('VIX')
    assert calls, '请求未经过打桩的传输（缓存或会话被旁路）'
    assert caught.value.wx_status == status
    assert caught.value.wx_prefix == 'y' * 200


def test_yahoo_transport_body_read_failure_through_strict_fetch(monkeypatch, isolated_yfinance):
    from tools import diagnose_wx_ext as D

    class Response:
        status_code = 429
        @property
        def content(self):
            raise OSError('synthetic unreadable response')

    calls = _stub_transport(monkeypatch, Response())
    monkeypatch.setattr(Y, 'fetch', FETCH)
    with pytest.raises(Exception) as caught:
        D.fetch_yahoo_bars('VIX')
    assert calls, '请求未经过打桩的传输（缓存或会话被旁路）'
    assert caught.value.wx_status == 429
    assert caught.value.wx_read_failure.startswith('OSError:')


@pytest.mark.parametrize('status', [401, 429])
def test_yahoo_crumb_error_then_valid_chart_is_not_sticky(monkeypatch, status):
    payload = json.dumps(chart()).encode()
    calls = []
    class Response:
        def __init__(self, status_code, body):
            self.status_code = status_code
            self.content = body
    def transport(self, *args, **kwargs):
        url = kwargs.get('url') or (args[1] if len(args) > 1 else '')
        calls.append(url)
        if 'getcrumb' in url:
            if sum('getcrumb' in call for call in calls) == 1:
                return Response(status, b'transient crumb failure')
            return Response(200, b'crumb-token')
        if '/v8/finance/chart/' in url:
            return Response(200, payload)
        return Response(200, b'{}')
    from curl_cffi import requests
    monkeypatch.setattr(requests.Session, 'request', transport)
    monkeypatch.setattr(Y, 'fetch', FETCH)
    import yfinance as yf
    class Ticker:
        def __init__(self, symbol, session):
            self.session = session
        def history(self, **kwargs):
            self.session.get('https://query1.finance.yahoo.com/v1/test/getcrumb')
            self.session.get('https://query1.finance.yahoo.com/v8/finance/chart/^VIX')
            return pd.DataFrame({'Close': [17.5, 18.0]})
    monkeypatch.setattr(yf, 'Ticker', Ticker)
    session = Y._external_session('^VIX', NOW)
    original_factory = Y._external_session
    monkeypatch.setattr(Y, '_external_session', lambda *a: session)
    try:
        bars, _, _ = Y.fetch('^VIX', '2025-06-01', strict_external=True, now=NOW)
    finally:
        Y._external_session = original_factory
        session.close()
    assert len(calls) == 2
    assert not session.violations
    assert len(session.charts) == 1
    assert list(bars.close) == [17.5, 18.0]


@pytest.fixture
def real_yfinance_cache(tmp_path, monkeypatch):
    """仅隔离真实缓存的存放位置，不替换认证、Ticker 或重试逻辑。"""
    from yfinance import cache
    managers = [(cache._TzCacheManager, '_tz_cache', cache._TzDBManager, cache.tz_db_proxy),
                (cache._CookieCacheManager, '_Cookie_cache', cache._CookieDBManager, cache.Cookie_db_proxy)]
    proxies = [(proxy, proxy.obj) for _, _, _, proxy in managers]
    for manager, attribute, database, _ in managers:
        monkeypatch.setattr(manager, attribute, None)
        monkeypatch.setattr(database, '_db', None)
        monkeypatch.setattr(database, '_cache_dir', str(tmp_path / 'yfinance-cache'))
    try:
        # 固定合成序列时区，避免另一个 chart 查询混淆本测试的请求序列。
        cache.get_tz_cache().store('^VIX', 'America/New_York')
        yield
    finally:
        from yfinance.data import YfData
        YfData().cache_get.cache_clear()
        for _, _, database, _ in managers:
            database.close_db()
        for proxy, previous in proxies:
            proxy.initialize(previous)


@pytest.mark.parametrize('status', [401, 429])
@pytest.mark.parametrize('chart_rejects_first', [False, True], ids=['chart_accepts', 'chart_requires_recovery'])
def test_real_yfinance_170_crumb_error_recovery_path(monkeypatch, real_yfinance_cache, status, chart_rejects_first):
    """yfinance 1.7.0：真实 Ticker/YfData；只替换 curl 底层，区分 crumb 失败透传与 chart 401 后恢复。"""
    import yfinance as yf
    from yfinance.data import YfData
    from yfinance.config import YfConfig
    from curl_cffi import requests
    assert yf.__version__ == '1.7.0', '私有恢复路径升级后须重新审查此测试'
    monkeypatch.setattr(YfConfig.debug, 'hide_exceptions', False)
    shared = YfData()
    shared.cache_get.cache_clear()
    for attribute, value in [('_cookie', None), ('_crumb', None), ('_cookie_strategy', 'basic'), ('_logged_in', False)]:
        monkeypatch.setattr(shared, attribute, value)
    payload = chart()
    result = payload['chart']['result'][0]
    result['meta'].update(instrumentType='INDEX', priceHint=2, validRanges=['1d', '1mo', 'max'],
                          regularMarketPrice=18.0, timezone='EST', gmtoffset=-18000)
    result['indicators']['quote'][0].update(open=[17.0, 17.8], high=[18.0, 18.5],
                                           low=[16.5, 17.0], volume=[1000, 1200])
    raw_chart = json.dumps(payload).encode()
    calls = []

    class Response:
        def __init__(self, url, code, body):
            self.url, self.status_code, self.content = url, code, body
            self.text = body.decode()
        def json(self):
            return json.loads(self.content)

    def transport(session, method, url, **kwargs):
        assert kwargs.get('allow_redirects') is False
        if url == 'https://fc.yahoo.com':
            calls.append('cookie')
            session.cookies.set('A3', 'synthetic-cookie', domain='.yahoo.com')
            for cookie in session.cookies.jar:
                cookie.expires = int(dt.datetime.now(dt.timezone.utc).timestamp()) + 86400
            return Response(url, 200, b'cookie')
        if 'getcrumb' in url:
            calls.append('crumb_basic' if 'query1.' in url else 'crumb_csrf')
            code = status if sum(call.startswith('crumb_') for call in calls) == 1 else 200
            return Response(url, code, b'Unauthorized' if code == 401 else
                            b'Too Many Requests' if code == 429 else b'recovered-crumb')
        if '/v8/finance/chart/' in url:
            calls.append('chart')
            if chart_rejects_first and calls.count('chart') == 1:
                return Response(url, 401, b'{"chart":{"result":null,"error":{"code":"Unauthorized"}}}')
            return Response(url, 200, raw_chart)
        raise AssertionError(f'未登记的合成请求：{method} {url}')

    monkeypatch.setattr(requests.Session, 'request', transport)
    monkeypatch.setattr(Y, 'fetch', FETCH)
    session = Y._external_session('^VIX', NOW)
    monkeypatch.setattr(Y, '_external_session', lambda *args: session)
    bars, _, _ = Y.fetch('^VIX', '2026-11-01', strict_external=True, now=NOW)
    expected = ['cookie', 'crumb_basic', 'chart']
    if chart_rejects_first:
        expected += ['crumb_csrf', 'chart']
    assert calls == expected
    assert not session.violations
    assert len(session.charts) == len(session.chart_raw) == 1
    assert session.chart_raw[0] == raw_chart
    assert session.charts[0].value.tolist() == bars.close.tolist() == [17.5, 18.0]


@pytest.mark.parametrize('statuses', [(429, 401), (401, 429)])
def test_yahoo_error_evidence_replaces_previous_response(monkeypatch, statuses):
    """非200读取失败后，下一次非200读取成功不能残留旧的读取失败证据。"""
    from curl_cffi import requests
    replies = iter(statuses)
    class Response:
        def __init__(self, code):
            self.status_code = code
        @property
        def content(self):
            if self.status_code == statuses[0]:
                raise OSError('first response unreadable')
            return b'second response readable'
    monkeypatch.setattr(requests.Session, 'request', lambda *args, **kwargs: Response(next(replies)))
    session = Y._external_session('^VIX', NOW)
    try:
        session.get('https://query1.finance.yahoo.com/v1/test/getcrumb')
        assert session.wx_status == statuses[0] and session.wx_read_failure
        assert not hasattr(session, 'wx_prefix')
        session.get('https://query1.finance.yahoo.com/v1/test/getcrumb')
        assert session.wx_status == statuses[1]
        assert session.wx_prefix == 'second response readable'
        assert not hasattr(session, 'wx_read_failure')
        assert not session.violations
    finally:
        session.close()


def test_preflight_yahoo_unavailable_raw_hash_fallback(tmp_path, monkeypatch):
    from tools import diagnose_wx_ext as D
    from wx.ext_sources import SEED_SHA256
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir()
    for name in C.EXT:
        dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    fred = b'observation_date,value\n' + b''.join(
        f'{d},12\n'.encode() for d in pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d'))
    monkeypatch.setattr(U.OPENER, 'open', lambda *a, **k: _fred_response(fred))
    dates = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d')
    def no_raw(name):
        return pd.DataFrame({'date': dates, 'value': [12.] * len(dates)}), None
    monkeypatch.setattr(D, 'fetch_yahoo_bars', no_raw)
    stub_cboe(monkeypatch, pd.DataFrame({'date': CBOE_DAYS, 'value': [12.] * len(CBOE_DAYS)}))
    target = tmp_path / 'report.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), target, now=CBOE_NOW)
    row = next(r for r in json.loads(target.read_text())['results'] if r['sequence'] == 'VIX3M')
    assert row['status'] == '可放行'
    assert row['raw_sha_unavailable_reason']


@pytest.mark.parametrize('failure', ['http', 'read'])
def test_fred_transport_error_evidence_through_get_fred(monkeypatch, failure):
    from tools import diagnose_wx_ext as D
    monkeypatch.setattr(U.time, 'sleep', lambda _: None)
    if failure == 'http':
        error = urllib.error.HTTPError('https://fred.stlouisfed.org/x', 403, 'denied', {}, io.BytesIO(b'z' * 250))
        monkeypatch.setattr(U.OPENER, 'open', lambda *args, **kwargs: (_ for _ in ()).throw(error))
        with pytest.raises(urllib.error.HTTPError) as caught:
            D.fetch_source_bytes('https://fred.stlouisfed.org/x')
        assert caught.value.wx_status == 403 and caught.value.wx_prefix == 'z' * 200
    else:
        monkeypatch.setattr(U.OPENER, 'open', lambda *args, **kwargs: _fred_response(b'', fail_read=True))
        with pytest.raises(OSError):
            D.fetch_source_bytes('https://fred.stlouisfed.org/x')


@pytest.mark.parametrize('case', ['yahoo_307', 'yahoo_429', 'yahoo_read', 'fred_http', 'fred_error_read', 'fred_200_read'])
def test_preflight_transport_evidence_report_and_single_read(tmp_path, monkeypatch, case):
    from tools import diagnose_wx_ext as D
    from wx.ext_sources import SEED_SHA256
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir()
    for name in C.EXT:
        dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d')
        seed_raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(seed_raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())

    yahoo_case = case.startswith('yahoo_')
    read_count = []
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    valid_fred = ('observation_date,value\n' + ''.join(f'{d},12\n' for d in days)).encode()
    if yahoo_case:
        status = 307 if case == 'yahoo_307' else 429
        class Response:
            status_code = status
            def __init__(self, symbol):
                self.symbol = symbol
            @property
            def content(self):
                read_count.append(self.symbol)
                if case == 'yahoo_read':
                    raise OSError('yahoo body unavailable')
                return b'y' * 250
        from curl_cffi import requests
        monkeypatch.setattr(requests.Session, 'request',
                            lambda self, *a, **k: Response(k['url'].rsplit('/', 1)[-1]))
        import yfinance as yf
        class Ticker:
            def __init__(self, symbol, session):
                self.session, self.symbol = session, symbol
            def history(self, **kwargs):
                self.session.get('https://query1.finance.yahoo.com/v8/finance/chart/' + self.symbol)
                return pd.DataFrame()
        monkeypatch.setattr(yf, 'Ticker', Ticker)
    else:
        attempts = {}
        if case == 'fred_http':
            error = urllib.error.HTTPError('https://fred.stlouisfed.org/x', 403, 'denied', {}, io.BytesIO(b'f' * 250))
            original_read = error.read
            def error_read(size=-1):
                read_count.append(size)
                if case == 'fred_error_read':
                    raise OSError('error body unavailable')
                return original_read(size)
            error.read = error_read
            def fred_open(request, **kwargs):
                if 'BAMLH0A0HYM2' in request.full_url:
                    raise error
                return _fred_response(valid_fred)
            monkeypatch.setattr(U.OPENER, 'open', fred_open)
        elif case == 'fred_error_read':
            error = urllib.error.HTTPError('https://fred.stlouisfed.org/x', 403, 'denied', {}, io.BytesIO(b'f' * 250))
            error.read = lambda size=-1: (read_count.append(size), (_ for _ in ()).throw(OSError('error body unavailable')))[1]
            def fred_open(request, **kwargs):
                if 'BAMLH0A0HYM2' in request.full_url:
                    raise error
                return _fred_response(valid_fred)
            monkeypatch.setattr(U.OPENER, 'open', fred_open)
        else:
            def fred_open(request, **kwargs):
                if 'BAMLH0A0HYM2' in request.full_url:
                    return _fred_response(b'', fail_read=True, read_counter=read_count)
                return _fred_response(valid_fred)
            monkeypatch.setattr(U.OPENER, 'open', fred_open)

    # Use actual production diagnostic helpers; replace only the other source to keep this case isolated.
    if yahoo_case:
        monkeypatch.setattr(Y, 'fetch', FETCH)
        monkeypatch.setattr(U.OPENER, 'open', lambda *a, **k: _fred_response(valid_fred))
    else:
        monkeypatch.setattr(D, 'fetch_yahoo_bars', lambda name: (pd.DataFrame({'date': days, 'value': [12.] * len(days)}), b'chart'))
    stub_cboe(monkeypatch, pd.DataFrame({'date': CBOE_DAYS, 'value': [12.] * len(CBOE_DAYS)}))   # v10：VIX 不走 Yahoo

    target = tmp_path / f'{case}.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), target, now=CBOE_NOW)
    rows = json.loads(target.read_text())['results']
    row = next(r for r in rows if r['sequence'] == ('VIX3M' if yahoo_case else 'HY_OAS'))
    assert row['status'] == '不可放行'
    assert row['stage'] == 'download'
    assert row.get('http_status') == (status if yahoo_case else 403 if case in ('fred_http', 'fred_error_read') else 200), json.dumps(row, ensure_ascii=False)
    if yahoo_case:
        assert sorted(read_count) == ['^VIX3M']
        for symbol in ('^VIX3M',):
            assert read_count.count(symbol) == 1
            source_row = next(r for r in rows if r['sequence'] == symbol[1:])
            assert source_row['status'] == '不可放行' and source_row['stage'] == 'download'
            assert source_row['http_status'] == status
            if case == 'yahoo_read':
                assert source_row['response_read_failure'].startswith('OSError:')
            else:
                assert source_row['error_body_prefix'] == 'y' * 200
    if case in ('yahoo_307', 'yahoo_429', 'fred_http'):
        assert len(read_count) == 1
        assert row['error_body_prefix'] == ('y' if yahoo_case else 'f') * 200
        if case == 'fred_http':
            assert row['download_raw_sha256'] == '不可得：HTTP 错误，仅读取错误体前缀'
            assert row['error_body_prefix_sha256'] == hashlib.sha256(b'f' * 200).hexdigest()
    else:
        assert row['response_read_failure']
        assert len(read_count) == (1 if case in ('yahoo_read', 'fred_error_read') else 2)
    assert next(r for r in rows if r['sequence'] == 'VIX')['status'] == '可放行'


def test_fred_existing_baseline_must_reach_cutoff_and_be_nonempty(tmp_path, monkeypatch):
    name = 'HY_OAS'; target = C.STORE / 'ext' / f'{name}.csv'; target.parent.mkdir(parents=True)
    target.write_text('date,value\n2026-09-23,1.2\n')
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('下载失败')
    target.write_text('date,value\n')
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('下载失败')


@pytest.mark.parametrize('delta,valid', [(.01, True), (.01001, False)])
def test_decimal_tolerance_boundary(delta, valid):
    old, new = frames(); new['value'] = 12 + delta
    if valid: assert module().merge_vix(old, new)[1]['over_tolerance_days'] == 0
    else:
        with pytest.raises(ValueError): module().merge_vix(old, new)


@pytest.mark.parametrize('bad', [float('nan'), float('inf'), True, '12', 0, -1])
def test_merge_rejects_invalid_old_values(bad):
    old, new = frames(); old['value'] = old['value'].astype(object); old.at[0, 'value'] = bad
    with pytest.raises(ValueError): module().merge_vix(old, new)


def fake_fetch(new):
    def fetch(symbol, start, end=None, **kwargs):
        assert symbol in ('^VIX', '^VIX3M')
        assert kwargs.get('strict_external') is True
        return new.rename(columns={'value': 'close'}).copy(), pd.DataFrame(), pd.DataFrame()
    return fetch


@pytest.mark.parametrize('name', ['VIX', 'VIX3M'])
@pytest.mark.parametrize('mode', ['success', 'absent', 'short', 'zero_overlap', 'bad_old', 'bad_new', 'excess', 'write_error'])
def test_update_vix_file_gate_and_failure_preserve_bytes(tmp_path, monkeypatch, name, mode):
    old, new = frames(); dst = C.STORE / 'ext' / f'{name}.csv'
    if mode == 'bad_old': old.loc[0, 'value'] = float('nan')
    if mode != 'absent':
        dst.parent.mkdir(parents=True, exist_ok=True); dst.write_text(old.to_csv(index=False))
    # 即便有可用种子，失败路径也不能创建目标。
    C.SEED_TV.mkdir(); (C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv').write_text('time,close\n2020-01-02,10\n')
    before = dst.read_bytes() if dst.exists() else None
    if mode == 'short': new = new.iloc[:249]
    if mode == 'zero_overlap': new = new.iloc[:0]
    if mode == 'bad_new': new.loc[0, 'value'] = float('inf')
    if mode == 'excess': new.loc[0, 'value'] = 20
    now = stub_source(monkeypatch, name, new)
    if mode == 'write_error':
        def fail(*args): raise OSError('synthetic')
        monkeypatch.setattr(U, 'atomic_write', fail)
    log = {}; U.update_ext(name, log, now=now)
    if mode == 'success':
        assert log[name].startswith('至 ')
        got = pd.read_csv(dst)
        assert got[got.date <= '2026-09-25'].value.eq(12).all()
        assert got[got.date > '2026-09-25'].value.eq(12.005).all()
    else:
        assert log[name].startswith('下载失败')
        assert (dst.read_bytes() if dst.exists() else None) == before
        assert not list(C.STORE.rglob('*.tmp')) if C.STORE.exists() else True


def test_fred_actual_headers_and_no_redirect(monkeypatch):
    seen = []
    @contextlib.contextmanager
    def open_(request, timeout):
        seen.append((request.full_url, {k.lower(): v for k, v in request.header_items()}, timeout))
        response = io.BytesIO(b'ok'); response.headers = {}
        yield response
    monkeypatch.setattr(U.OPENER, 'open', open_)
    assert U.get(C.EXT['HY_OAS'][0], timeout=30) == 'ok'
    assert U.get('https://query1.finance.yahoo.com/example') == 'ok'
    assert 'user-agent' not in seen[0][1]
    assert seen[1][1]['user-agent'] == U.UA
    assert seen[0][2] == 30
    assert any(isinstance(h, U.NoRedirect) for h in U.OPENER.handlers)


@pytest.mark.parametrize('name', ['VIX', 'VIX3M'])
def test_real_atomic_replace_failure_removes_partial_file(tmp_path, monkeypatch, name):
    old, new = frames()
    dst = C.STORE / 'ext' / f'{name}.csv'
    dst.parent.mkdir(parents=True)
    dst.write_text(old.to_csv(index=False))
    before = dst.read_bytes()
    now = stub_source(monkeypatch, name, new)
    def fail_replace(src, target):
        assert Path(src).exists() and Path(target) == dst
        raise PermissionError('synthetic replace denial')
    monkeypatch.setattr(U.os, 'replace', fail_replace)
    log = {}; U.update_ext(name, log, now=now)
    assert log[name].startswith('下载失败')
    assert dst.read_bytes() == before
    assert not dst.with_suffix('.csv.tmp').exists()


@pytest.mark.parametrize('failures', [1, 2])
def test_fred_retry_bound_and_other_group_continues(monkeypatch, failures):
    calls, sleeps = [], []
    dates = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d')
    text = 'observation_date,value\n' + ''.join(f'{d},1.2\n' for d in dates)
    for name in ('HY_OAS', 'IG_OAS'):
        target = C.STORE / 'ext' / f'{name}.csv'; target.parent.mkdir(parents=True, exist_ok=True)
        pd.DataFrame({'date': dates, 'value': [1.2] * 300}).to_csv(target, index=False)
    response = _fred_response(text.encode())
    def open_transport(request, timeout=60):
        url = request.full_url
        calls.append((url, timeout))
        attempts = sum(u == url for u, _ in calls)
        if url == C.EXT['HY_OAS'][0] and attempts <= failures:
            raise urllib.error.URLError('synthetic transport failure')
        return response
    monkeypatch.setattr(U.OPENER, 'open', open_transport)
    monkeypatch.setattr(U.time, 'sleep', sleeps.append)
    log = {}; U.update_ext('HY_OAS', log); U.update_ext('IG_OAS', log)
    assert [t for u, t in calls if u == C.EXT['HY_OAS'][0]] == [30, 30]
    assert sleeps == [10]
    assert log['HY_OAS'].startswith('至 ' if failures == 1 else '下载失败')
    assert log['IG_OAS'].startswith('至 ')


def test_strict_transport_never_follows_redirects_or_swallows_gate(monkeypatch):
    from curl_cffi import requests
    calls = []
    def response(self, *args, **kwargs):
        calls.append(kwargs)
        return types.SimpleNamespace(status_code=307)
    monkeypatch.setattr(requests.Session, 'request', response)
    session = Y._external_session('^VIX', NOW)
    with pytest.raises(ValueError): session.get('https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX', allow_redirects=True)
    assert calls[0]['allow_redirects'] is False
    assert session.violations
    session.close()


@pytest.mark.parametrize('fault', [None, 'duplicate', 'wrong_symbol'])
def test_fetch_guards_raw_data_and_restores_shared_session(monkeypatch, fault):
    import yfinance as yf
    import yfinance.data as data
    from curl_cffi import requests
    original_session = object()
    shared = types.SimpleNamespace(_session=original_session, _cookie='old-cookie', _crumb='old-crumb',
                                   _cookie_strategy='basic', _logged_in=False)
    monkeypatch.setattr(data, 'YfData', lambda: shared)
    bodies = [chart()]
    if fault:
        bad = chart()
        if fault == 'duplicate': bad['chart']['result'][0]['timestamp'][1] = bad['chart']['result'][0]['timestamp'][0]
        else: bad['chart']['result'][0]['meta']['symbol'] = '^OTHER'
        bodies.insert(0, bad)
    seen = []
    def response(self, *args, **kwargs):
        seen.append(kwargs['allow_redirects'])
        return types.SimpleNamespace(status_code=200, content=json.dumps(bodies.pop(0)).encode())
    monkeypatch.setattr(requests.Session, 'request', response)
    class Ticker:
        def __init__(self, symbol, session=None):
            assert symbol == '^VIX'; self.session = session
            shared._session = session; shared._crumb = 'temporary-crumb'
        def history(self, **kwargs):
            assert kwargs['auto_adjust'] is False and kwargs['interval'] == '1d' and kwargs['repair'] is False
            while bodies:
                try: self.session.get('https://query1.finance.yahoo.com/v8/finance/chart/%5EVIX')
                except ValueError: pass  # 模拟库吞掉坏响应后又返回非空数据；调用方仍须拒绝。
            return pd.DataFrame({'Close': [17.5]})
    monkeypatch.setattr(yf, 'Ticker', Ticker)
    if fault:
        with pytest.raises(ValueError): FETCH('^VIX', '2025-06-01', strict_external=True, now=NOW)
    else:
        bars, _, _ = FETCH('^VIX', '2025-06-01', strict_external=True, now=NOW)
        assert bars.to_dict('records') == [{'date': '2026-11-02', 'close': 17.5}, {'date': '2026-11-03', 'close': 18.0}]
    assert seen and not any(seen)
    assert shared._session is original_session and shared._crumb == 'old-crumb'


def test_default_etf_fetch_still_has_original_contract(monkeypatch):
    import yfinance as yf
    dates = pd.DatetimeIndex(['2026-11-02'], tz=ET)
    history = pd.DataFrame({'Open': [10.], 'High': [12.], 'Low': [9.], 'Close': [11.], 'Volume': [100]}, index=dates)
    class Ticker:
        def __init__(self, symbol): assert symbol == 'SPY'
        def history(self, **kwargs):
            assert kwargs['auto_adjust'] is False and kwargs['actions'] is True
            return history
    monkeypatch.setattr(yf, 'Ticker', Ticker)
    bars, splits, dividends = FETCH('SPY', '2026-11-01')
    assert bars.date.tolist() == ['2026-11-02'] and bars.close.tolist() == [11.]
    assert list(splits) == ['execution_date', 'ratio'] and list(dividends) == ['ex_dividend_date', 'cash_amount']


@pytest.mark.parametrize('missing_ig', [False, True])
def test_credit_mapping_is_lag_one_source_observation_not_spy_day(monkeypatch, missing_ig):
    from wx import features as F
    idx = pd.to_datetime(['2026-01-02', '2026-01-05', '2026-01-06', '2026-01-07', '2026-01-08', '2026-01-09'])
    hy = pd.Series([4., float('nan'), 6., 8.], index=idx[[0, 1, 2, 4]])
    ig = pd.Series([1., 2., float('nan'), 3.], index=idx[[0, 3, 4, 5]])
    def load(name):
        if name == 'IG_OAS' and missing_ig: raise FileNotFoundError('synthetic')
        return hy.copy() if name == 'HY_OAS' else ig.copy()
    monkeypatch.setattr(F, 'load_ext', load)
    got = F.credit_obs(idx)
    expected_hy = pd.Series([float('nan'), 4., 4., float('nan'), 6., float('nan')], index=idx)
    pd.testing.assert_series_equal(got.hy_oas, expected_hy, check_names=False)
    if missing_ig: assert got.ig_oas.isna().all()
    else:
        expected_ig = pd.Series([float('nan'), float('nan'), float('nan'), 1., 2., 2.], index=idx)
        pd.testing.assert_series_equal(got.ig_oas, expected_ig, check_names=False)


def test_vix_mapping_fill_limit_is_on_source_union(monkeypatch):
    from wx import features as F
    idx = pd.to_datetime(['2026-01-02', '2026-01-05', '2026-01-06', '2026-01-07', '2026-01-08', '2026-01-09'])
    vix = pd.Series([10., float('nan'), float('nan'), float('nan'), float('nan')], index=idx[:5])
    vix3m = pd.Series([12., 13.], index=idx[[0, 5]])
    monkeypatch.setattr(F, 'load_ext', lambda n: vix.copy() if n == 'VIX' else vix3m.copy())
    got = F.vix_features(idx, pd.Series(.1, index=idx))
    assert got.vix.tolist()[:4] == [10.] * 4
    assert got.vix.iloc[4:].isna().all()
    assert got.dropna(subset=['vix']).index[-1] == pd.Timestamp('2026-01-07')


# ---------------------------------------------------------------------------
# R6（附注C v8 修订 1–3 与 v8 追加要求）。期望值按设计文字独立写出，不调用被测函数求期望。
# ---------------------------------------------------------------------------
CT = ZoneInfo('America/Chicago')


def chicago_chart(stamps, closes, symbol='^VIX', **meta_edit):
    """与记录器 2026-11-02 快照同构的 ^VIX 元数据（CXI、芝加哥时区、USD、1d、固定 gmtoffset）。"""
    meta = {'currency': 'USD', 'symbol': symbol, 'exchangeName': 'CXI', 'fullExchangeName': 'Cboe Indices',
            'instrumentType': 'INDEX', 'regularMarketTime': NOW.timestamp(), 'hasPrePostMarketData': False,
            'gmtoffset': -21600, 'timezone': 'CST', 'exchangeTimezoneName': 'America/Chicago',
            'dataGranularity': '1d', 'range': '3mo'}
    meta.update(meta_edit)
    return {'chart': {'result': [{'meta': meta, 'timestamp': [t.timestamp() for t in stamps],
                                  'indicators': {'quote': [{'close': closes}]}}], 'error': None}}


def test_r6_vix_chicago_snapshot_meta_accepted_and_dated_in_eastern():
    # 快照形态：芝加哥 02:00 的日线柱，跨 2026-11-01 夏令时结束。
    stamps = [dt.datetime(2026, 10, 30, 2, 0, tzinfo=CT), dt.datetime(2026, 11, 2, 2, 0, tzinfo=CT),
              dt.datetime(2026, 11, 3, 2, 0, tzinfo=CT)]
    got = parse(chicago_chart(stamps, [19.4, 21.15, 20.0]))
    assert got.to_dict('records') == [{'date': '2026-10-30', 'value': 19.4}, {'date': '2026-11-02', 'value': 21.15},
                                      {'date': '2026-11-03', 'value': 20.0}]


def test_r6_chicago_cross_midnight_goes_to_next_eastern_day_without_gmtoffset():
    # 芝加哥 2026-11-02 23:30 CST = 美东 2026-11-03 00:30 EST → 归美东 11-03。
    stamps = [dt.datetime(2026, 11, 1, 23, 30, tzinfo=CT), dt.datetime(2026, 11, 2, 23, 30, tzinfo=CT)]
    for gmtoffset in (-21600, 0, 36000, -86400):
        obj = chicago_chart(stamps, [17.0, 18.0], gmtoffset=gmtoffset)
        assert parse(obj).to_dict('records') == [{'date': '2026-11-02', 'value': 17.0},
                                                 {'date': '2026-11-03', 'value': 18.0}]
    # 归到"今天"的柱仍受 v6 收盘门约束（美东 16:15 起）。
    assert parse(chicago_chart(stamps, [17.0, 18.0]), now=NOW.replace(hour=16, minute=14)).date.tolist() == ['2026-11-02']
    # 夏令时期间同样换算：芝加哥 2026-07-01 23:30 CDT = 美东 07-02 00:30 EDT。
    summer = [dt.datetime(2026, 7, 1, 23, 30, tzinfo=CT)]
    assert parse(chicago_chart(summer, [15.0])).date.tolist() == ['2026-07-02']


def test_r6_chicago_date_attribution_matches_fwd_recorder():
    from fwd.sources import parse_yahoo
    stamps = [dt.datetime(2026, 10, d, 2, 0, tzinfo=CT) for d in (27, 28, 29, 30)]
    raw = json.dumps(chicago_chart(stamps, [18.0, 18.5, 19.0, 19.4])).encode()
    expected = parse_yahoo(raw, 'vix')
    got = module().parse_chart(raw, '^VIX', NOW)
    assert got.date.tolist() == expected.index.strftime('%Y-%m-%d').tolist() == ['2026-10-27', '2026-10-28',
                                                                                    '2026-10-29', '2026-10-30']


@pytest.mark.parametrize('edit, shown', [
    ({'exchangeTimezoneName': 'Europe/London'}, "exchangeTimezoneName='Europe/London'"),
    ({'exchangeTimezoneName': None}, 'exchangeTimezoneName=None'),
    ({'currency': 'EUR'}, "currency='EUR'"),
    ({'symbol': '^OTHER'}, "symbol='^OTHER'"),
    ({'dataGranularity': '1m'}, "dataGranularity='1m'"),
])
def test_r6_other_timezone_currency_code_granularity_rejected_with_actual_values(edit, shown):
    stamps = [dt.datetime(2026, 11, 2, 2, 0, tzinfo=CT)]
    with pytest.raises(module().SourceError) as info:
        parse(chicago_chart(stamps, [21.15], **edit))
    assert shown in str(info.value)


def fred_text(rows, header='observation_date,value'):
    return header + '\n' + ''.join(f'{d},{v}\n' for d, v in rows)


def fred_frames():
    """基准：截止日前 300 个工作日；下载：同样日期加三个缺失标记行与截止日后两行。"""
    days = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d').tolist()
    old = pd.DataFrame({'date': days, 'value': [3.0] * len(days)})
    holiday, dot, blank = days[100], days[150], days[200]
    rows = [(d, '' if d == holiday else '.' if d == dot else ' ' if d == blank else '3.0') for d in days]
    rows += [('2026-09-25', '3.1'), ('2026-09-28', '')]
    return old, rows, [holiday, dot, blank, '2026-09-28']


def test_r6_fred_empty_dot_and_blank_fields_are_skipped_and_merge_succeeds():
    old, rows, skipped = fred_frames()
    got = U.parse_ext(fred_text(rows), 'fred')
    assert set(skipped).isdisjoint(got.date) and len(got) == len(rows) - 4
    assert got.value.notna().all()
    merged, stats = module().merge_fred(old, got)
    assert merged.date.iloc[-1] == '2026-09-25' and stats['cutoff_overlap_days'] == 297
    # 跳过的三个截止日前日期由合并规则保留基准值。
    assert merged.set_index('date').loc[skipped[:3], 'value'].eq(3.0).all()


def test_r6_fred_holiday_empty_field_example():
    got = U.parse_ext('observation_date,BAMLH0A0HYM2\n2024-12-24,3.01\n2024-12-25,\n2024-12-26,2.99\n', 'fred')
    assert got.to_dict('records') == [{'date': '2024-12-24', 'value': 3.01}, {'date': '2024-12-26', 'value': 2.99}]
    assert got.attrs['skipped_dates'] == ['2024-12-25']


@pytest.mark.parametrize('bad', ['abc', '-1', '0', 'inf', '-inf', 'nan', 'NaN', 'NA', '1,2'])
def test_r6_fred_other_non_numeric_or_non_positive_still_fail(bad):
    old, rows, _ = fred_frames()
    rows[10] = (rows[10][0], f'"{bad}"' if ',' in bad else bad)
    got = U.parse_ext(fred_text(rows), 'fred')
    with pytest.raises(module().SourceError):
        module().merge_fred(old, got)


def test_r6_fred_missing_rule_matches_fwd_parse_fred():
    from fwd.sources import parse_fred
    rows = [('2026-01-02', '3.1'), ('2026-01-05', ''), ('2026-01-06', '.'), ('2026-01-07', ' '),
            ('2026-01-08', '3.2'), ('2026-01-09', ' . '), ('2026-01-12', '3.3')]
    text = fred_text(rows, 'observation_date,BAMLH0A0HYM2')
    fwd_dates = set(parse_fred(text.encode(), 'BAMLH0A0HYM2').index.strftime('%Y-%m-%d'))
    wx_dates = set(U.parse_ext(text, 'fred').date)
    assert wx_dates == fwd_dates == {'2026-01-02', '2026-01-08', '2026-01-12'}


def test_r6_fred_skip_summary_reports_skipped_valid_end_and_retained_dates():
    old, rows, skipped = fred_frames()
    old = pd.concat([old, pd.DataFrame({'date': ['2026-09-28'], 'value': [3.05]})], ignore_index=True)
    got = U.fred_skip_summary(old, U.parse_ext(fred_text(rows), 'fred'))
    # R7：retained_existing_dates 改为三组 + 总数；本例 old 与下载首末日相同，全部落在首末日之间。
    assert got == dict(skipped_row_count=4, skipped_dates=skipped, download_valid_last_date='2026-09-25',
                       download_raw_first_date=old.date.iloc[0], download_raw_last_date='2026-09-28',
                       retained_existing_count=4,
                       retained_existing_dates=dict(before_raw_first=[], within_raw_range=skipped,
                                                    after_raw_last=[]))


@pytest.mark.parametrize('name', ['HY_OAS', 'IG_OAS'])
def test_r6_update_ext_log_lists_skipped_rows_and_retained_dates(tmp_path, monkeypatch, name):
    ext = module(); seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'
    old, rows, skipped = fred_frames()
    seed_raw = pd.DataFrame({'time': old.date, 'close': old.value}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(seed_raw)
    text = fred_text(rows)
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('至 2026-09-25')
    assert '下载有效末日 2026-09-25' in log[name]
    assert f"跳过缺失行 4 行（{'、'.join(skipped)}）" in log[name]
    assert (f"本次缺失但保留既有值 共 3 日：原始首日前 0 日（无），首末日之间 3 日（{'、'.join(skipped[:3])}），"
            f"原始末日后 0 日（无）") in log[name]


def test_r6_update_ext_failure_log_still_lists_skipped_rows(monkeypatch):
    ext = module(); name = 'HY_OAS'; seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'
    old, rows, skipped = fred_frames()
    seed_raw = pd.DataFrame({'time': old.date, 'close': old.value}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(seed_raw)
    rows[5] = (rows[5][0], 'abc')
    text = fred_text(rows)
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('下载失败（SourceError），使用旧数据')
    assert f"跳过缺失行 4 行（{'、'.join(skipped)}）" in log[name]
    assert not (C.STORE / 'ext' / f'{name}.csv').exists()


def test_r6_parser_rule_version_constants():
    ext = module()
    assert ext.FRED_PARSER_RULES_VERSION == 'fred-date-string-empty-or-dot-v2'
    assert ext.YAHOO_PARSER_RULES_VERSION == 'yahoo-raw-daily-v2'
    assert set(ext.YAHOO_TIMEZONES) == {'America/New_York', 'US/Eastern', 'America/Chicago'}


def _r6_preflight_inputs(tmp_path, monkeypatch, fred_raw, calls):
    from wx.ext_sources import SEED_SHA256
    from tools import diagnose_wx_ext as D
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir(exist_ok=True)
    for name in C.EXT:
        dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    def opener(*args, **kwargs):
        __import__('time').sleep(0.03)
        calls.append(('fred', dt.datetime.now(dt.timezone.utc)))
        return _fred_response(fred_raw)
    monkeypatch.setattr(U.OPENER, 'open', opener)
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    def yahoo(name):
        __import__('time').sleep(0.03)
        calls.append(('yahoo', dt.datetime.now(dt.timezone.utc)))
        return pd.DataFrame({'date': days, 'value': [12.] * len(days)}), None
    monkeypatch.setattr(D, 'fetch_yahoo_bars', yahoo)
    stub_cboe(monkeypatch, pd.DataFrame({'date': CBOE_DAYS, 'value': [12.] * len(CBOE_DAYS)}), calls)
    return D, seed_dir


def _assert_r6_report_order(started, began, calls, finished):
    """报告开始 ≤ 最早桩下载取时 ≤ 最晚桩下载取时 ≤ 报告结束。
    报告开始与最早下载允许同值：本机墙钟约 1 ms 一跳，全量负载下两次相邻取时可落在同一跳（W换灯 R2 修复卡第 2 项）。"""
    first, last = min(t for _, t in calls), max(t for _, t in calls)
    assert started <= began <= first <= last <= finished and began < finished


def test_r6_preflight_report_order_detects_download_before_start(tmp_path, monkeypatch):
    """负例：桩下载取时早于报告开始（真实错误顺序）→ 先后断言失败；同值放宽不掩盖真实倒序。"""
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    fred_raw = ('observation_date,value\n' + ''.join(f'{d},12\n' for d in days)).encode()
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, fred_raw, calls)

    def early_opener(*args, **kwargs):
        calls.append(('fred', dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=1)))
        return _fred_response(fred_raw)
    monkeypatch.setattr(U.OPENER, 'open', early_opener)
    started = dt.datetime.now(dt.timezone.utc)
    report_path = tmp_path / 'report.json'
    assert D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW) is True
    report = json.loads(report_path.read_text(encoding='utf-8'))
    began = dt.datetime.fromisoformat(report['started_at_utc'])
    finished = dt.datetime.fromisoformat(report['finished_at_utc'])
    assert any(t < began for _, t in calls)
    with pytest.raises(AssertionError):
        _assert_r6_report_order(started, began, calls, finished)
    # 对应正例：去掉提前的取时后同一份报告通过
    _assert_r6_report_order(started, began, [c for c in calls if c[1] >= began], finished)
    _assert_r6_report_order(started, began, [('fred', began)], finished)   # 与报告开始同一跳：允许


def test_r6_preflight_report_registers_versions_sources_store_and_skips(tmp_path, monkeypatch):
    import time
    import wx
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    blank, dot = days[20], days[40]
    fred_raw = ('observation_date,value\n' + ''.join(
        f"{d},{'' if d == blank else '.' if d == dot else '12'}\n" for d in days)).encode()
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, fred_raw, calls)
    started = dt.datetime.now(dt.timezone.utc)
    time.sleep(0.02)
    report_path = tmp_path / 'report.json'
    assert D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW) is True
    report = json.loads(report_path.read_text(encoding='utf-8'))
    began = dt.datetime.fromisoformat(report['started_at_utc'])
    finished = dt.datetime.fromisoformat(report['finished_at_utc'])
    _assert_r6_report_order(started, began, calls, finished)
    assert report['parser_rules_versions'] == {'fred': 'fred-date-string-empty-or-dot-v2', 'yahoo': 'yahoo-raw-daily-v2',
                                               'cboe': 'cboe-vix-history-v1'}
    for row in report['results']:
        expected = {'HY_OAS': 'fred-date-string-empty-or-dot-v2', 'IG_OAS': 'fred-date-string-empty-or-dot-v2',
                    'VIX': 'cboe-vix-history-v1', 'VIX3M': 'yahoo-raw-daily-v2'}[row['sequence']]
        assert row['parser_rules_version'] == expected
    assert report['seed_dir'] == str(seed_dir.resolve())
    assert report['wx_import_path'] == str(Path(wx.__file__).resolve().parent)
    store = C.STORE.resolve()
    assert report['store_path'] == str(store)
    targets = {str(store / 'ext' / f'{n}.csv') for n in C.EXT}
    assert {k: v for k, v in report['store_targets_before'].items() if k in targets} == dict.fromkeys(targets, '不存在')
    assert report['store_targets_after'] == report['store_targets_before']
    assert report['status'] == '已完成'
    fred_row = next(r for r in report['results'] if r['sequence'] == 'HY_OAS')
    assert fred_row['status'] == '可放行'
    assert fred_row['skipped_row_count'] == 2 and fred_row['skipped_dates'] == [blank, dot]
    assert fred_row['download_valid_last_date'] == days[-1]
    # 种子覆盖到 2026-09-24，blank/dot 两日在种子中有值 → 列为"本次缺失但保留既有值"（首末日之间）。
    # R7：种子早于下载首日的日期也全量列出（原始首日前）；种子末日早于下载末日，末日后为空。
    seed_dates = pd.bdate_range(end=module().SEED_LAST_DATE['HY_OAS'], periods=350).strftime('%Y-%m-%d').tolist()
    before = [d for d in seed_dates if d < days[0]]
    assert before and fred_row['retained_existing_dates'] == dict(
        before_raw_first=before, within_raw_range=[blank, dot], after_raw_last=[])
    assert fred_row['retained_existing_count'] == len(before) + 2
    assert report['init_premise_valid'] is True and 'init_premise_invalid_reason' not in report
    assert report['overall_conclusion'] == ('可放行' if all(r['status'] == '可放行' for r in report['results'])
                                            else '不可放行')
    assert not C.STORE.exists()


@pytest.mark.parametrize('case', ['exists', 'empty', 'corrupt', 'ext_is_file'])
def test_r6_preflight_refuses_when_store_target_present(tmp_path, monkeypatch, case):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, b'observation_date,value\n', calls)
    ext_dir = C.STORE / 'ext'
    if case == 'ext_is_file':
        C.STORE.mkdir(parents=True); ext_dir.write_bytes(b'')
        flagged = str(ext_dir.resolve())
    else:
        ext_dir.mkdir(parents=True)
        body = {'exists': b'date,value\n2026-09-24,3.0\n', 'empty': b'', 'corrupt': b'\xff\x00not,csv'}[case]
        (ext_dir / 'IG_OAS.csv').write_bytes(body)
        flagged = str((ext_dir / 'IG_OAS.csv').resolve())
    before = {p: p.read_bytes() for p in C.STORE.rglob('*') if p.is_file()}
    report_path = tmp_path / 'refused.json'
    assert D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW) is False
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert calls == [] and report['results'] == [] and report['status'] == '拒绝运行'
    assert report['refusal_reason'] and report['store_path'] == str(C.STORE.resolve())
    expected = {'exists': '存在（26 字节）', 'empty': '存在（空文件）', 'corrupt': '存在（9 字节）',
                'ext_is_file': '存在但不是目录'}[case]
    assert report['store_targets_before'][flagged] == expected
    assert {p: p.read_bytes() for p in C.STORE.rglob('*') if p.is_file()} == before


def test_r6_preflight_refuses_when_store_check_errors(tmp_path, monkeypatch):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, b'observation_date,value\n', calls)
    real = D.os.lstat
    def lstat(path, *args, **kwargs):
        if Path(path).name == 'VIX3M.csv':
            raise PermissionError('synthetic denied')
        return real(path, *args, **kwargs)
    monkeypatch.setattr(D.os, 'lstat', lstat)
    report_path = tmp_path / 'error.json'
    assert D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW) is False
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert calls == [] and report['status'] == '拒绝运行'
    assert report['store_targets_before'][str(C.STORE.resolve() / 'ext' / 'VIX3M.csv')] == '检查出错：PermissionError'


def test_r6_store_check_all_absent_allows_preflight(tmp_path):
    from tools import diagnose_wx_ext as D
    store = tmp_path / 'store'; (store / 'ext').mkdir(parents=True)
    (store / 'ext' / 'OTHER.csv').write_bytes(b'x')
    ok, statuses = D.check_store_targets(store, list(C.EXT))
    assert ok is True
    assert statuses == {str(store): '目录', str(store / 'ext'): '目录',
                        **{str(store / 'ext' / f'{n}.csv'): '不存在' for n in C.EXT}}


@pytest.mark.parametrize('form', ['script', 'module'])
def test_r6_cli_entry_runs_from_command_line_and_refuses_existing_target(tmp_path, form):
    """真正从命令行启动（子进程）；STORE 已有目标 → 在任何下载之前拒绝。代理指向关闭端口，确保不联网。"""
    import os
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[1]
    store = tmp_path / 'store'; (store / 'ext').mkdir(parents=True)
    (store / 'ext' / 'VIX.csv').write_bytes(b'date,value\n')
    seed = tmp_path / 'seed'; seed.mkdir()
    report = tmp_path / 'cli.json'
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith('_PROXY')}
    env.update(WX_STORE=str(store), WX_SEED_TV=str(seed), HTTP_PROXY='http://localhost:9',
               HTTPS_PROXY='http://localhost:9', NO_PROXY='', PYTHONIOENCODING='utf-8')
    env.pop('PYTHONPATH', None)
    if form == 'script':
        command, cwd = [sys.executable, str(repo / 'tools' / 'diagnose_wx_ext.py')], tmp_path
    else:
        command, cwd = [sys.executable, '-m', 'tools.diagnose_wx_ext'], repo
    done = subprocess.run(command + ['--preflight', '--out', str(report), '--seed-dir', str(seed)],
                          cwd=cwd, env=env, capture_output=True, timeout=120)
    assert done.returncode != 0
    assert '预演拒绝运行' in done.stderr.decode('utf-8', 'replace')
    got = json.loads(report.read_text(encoding='utf-8'))
    assert got['status'] == '拒绝运行' and got['results'] == []
    assert got['wx_import_path'] == str((repo / 'wx').resolve())
    assert got['store_path'] == str(store.resolve())
    assert got['store_targets_before'][str(store.resolve() / 'ext' / 'VIX.csv')] == '存在（11 字节）'
    assert got['parser_rules_versions'] == {'fred': 'fred-date-string-empty-or-dot-v2', 'yahoo': 'yahoo-raw-daily-v2',
                                            'cboe': 'cboe-vix-history-v1'}
    assert (store / 'ext' / 'VIX.csv').read_bytes() == b'date,value\n'


# ---------------- R7（附注 C v8 修补卡 R7） ----------------

def _r7_store_fred(name, old):
    """在夹具 STORE 写一份合法的既有 date,value 基准，返回 (路径, 原字节)。"""
    dst = C.STORE / 'ext' / f'{name}.csv'
    dst.parent.mkdir(parents=True, exist_ok=True)
    body = old.to_csv(index=False).encode()
    dst.write_bytes(body)
    return dst, body


@pytest.mark.parametrize('bad_line, fields', [('2024-12-25', 1), ('2024-12-25,3.1,x', 3)])
def test_r7_fred_row_field_count_not_two_fails(bad_line, fields):
    text = f'observation_date,BAMLH0A0HYM2\n2024-12-24,3.01\n{bad_line}\n2024-12-26,2.99\n'
    with pytest.raises(module().SourceError) as info:
        U.parse_ext(text, 'fred')
    assert str(info.value) == f'FRED第3行字段数为{fields}（应为2）：{bad_line!r}'


def test_r7_fred_field_count_error_truncates_raw_line_to_60():
    long = '2024-12-25,' + 'x' * 100 + ',y'
    with pytest.raises(module().SourceError) as info:
        U.parse_ext(f'observation_date,value\n2024-12-24,3.01\n{long}\n', 'fred')
    assert str(info.value) == f'FRED第3行字段数为3（应为2）：{long[:60]!r}'


def test_r7_fred_middle_blank_line_fails_but_trailing_blank_lines_ignored():
    with pytest.raises(module().SourceError, match='第3行字段数为0'):
        U.parse_ext('observation_date,value\n2024-12-24,3.01\n\n2024-12-26,2.99\n', 'fred')
    got = U.parse_ext('observation_date,value\n2024-12-24,3.01\n2024-12-25,\n2024-12-26,2.99\n\n\n', 'fred')
    assert got.date.tolist() == ['2024-12-24', '2024-12-26'] and got.attrs['skipped_dates'] == ['2024-12-25']


def test_r7_fred_holiday_empty_second_field_still_skipped():
    # 2 个字段、第二个为空 → 按 v8 跳过（不变）。
    got = U.parse_ext('observation_date,value\n2024-12-24,3.01\n2024-12-25,\n2024-12-26,2.99\n', 'fred')
    assert got.to_dict('records') == [{'date': '2024-12-24', 'value': 3.01}, {'date': '2024-12-26', 'value': 2.99}]
    assert got.attrs['skipped_dates'] == ['2024-12-25']


@pytest.mark.parametrize('name', ['HY_OAS', 'IG_OAS'])
@pytest.mark.parametrize('bad', ['short', 'extra'])
def test_r7_update_ext_field_count_failure_keeps_store_bytes_and_job_contract(monkeypatch, name, bad):
    from tools import wx_job
    old, rows, _ = fred_frames()
    dst, body = _r7_store_fred(name, old)
    before_mtime = dst.stat().st_mtime_ns
    text = fred_text(rows)
    line = f'{rows[50][0]}' if bad == 'short' else f'{rows[50][0]},3.0,x'
    lines = text.splitlines(); lines[51] = line; text = '\n'.join(lines) + '\n'
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('下载失败（SourceError），使用旧数据')
    assert f'FRED第52行字段数为{1 if bad == "short" else 3}（应为2）：{line!r}' in log[name]
    assert dst.read_bytes() == body and dst.stat().st_mtime_ns == before_mtime
    assert sorted(p.name for p in dst.parent.iterdir()) == [f'{name}.csv']
    # wx_job 判定外部组的契约不变：失败前缀 → 不成功；"至 " 前缀 → 成功。
    assert wx_job._ext_ok(log, name) is False
    clean = fred_text(rows)
    good = {}; monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (clean, clean.encode(), 200, {}))
    U.update_ext(name, good)
    assert good[name].startswith('至 ') and wx_job._ext_ok(good, name) is True


def test_r7_update_ext_field_count_failure_leaves_absent_target_absent(monkeypatch):
    ext = module(); name = 'HY_OAS'; seed = C.SEED_TV / f'{C.EXT[name][2]}, 1D.csv'
    old, rows, _ = fred_frames()
    seed_raw = pd.DataFrame({'time': old.date, 'close': old.value}).to_csv(index=False).encode()
    monkeypatch.setitem(ext.SEED_SHA256, name, hashlib.sha256(seed_raw).hexdigest())
    seed.parent.mkdir(parents=True, exist_ok=True); seed.write_bytes(seed_raw)
    text = fred_text(rows) + '2026-09-29\n'
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('下载失败（SourceError），使用旧数据') and '字段数为1' in log[name]
    assert not (C.STORE / 'ext').exists() or list((C.STORE / 'ext').iterdir()) == []


def _r7_retained_case(case):
    """基准：截止日前 300 个工作日 + 截止日后 3 天；下载按 case 截短或缺中间。"""
    days = pd.bdate_range(end='2026-09-24', periods=300).strftime('%Y-%m-%d').tolist()
    post = ['2026-09-25', '2026-09-28', '2026-09-29']
    old = pd.DataFrame({'date': days + post, 'value': [3.0] * 300 + [3.05] * 3})
    full = [(d, '3.0') for d in days] + [(d, '3.1') for d in post]
    rows, group, dates = {'tail': (full[:-3], 'after_raw_last', post),
                          'head': (full[20:], 'before_raw_first', days[:20]),
                          'middle': (full[:100] + full[103:], 'within_raw_range', days[100:103])}[case]
    return old, rows, group, dates


# 合并输出 SHA-256 由改动前提交 9d61f9e 的 parse_ext + merge_fred 对同一输入以固定 LF 换行算出（只报告，不改合并）。
R7_MERGE_SHA_BEFORE = {'tail': '4ae62336ab3395691c12077be4a1183253eb19069bdc8352fc7142896a74a55c',
                       'head': 'ea3e1d5c1300cc4d6aa2809e3129a58156c9f4c81d92cce61b9d5e0352639d9b',
                       'middle': 'ea3e1d5c1300cc4d6aa2809e3129a58156c9f4c81d92cce61b9d5e0352639d9b'}
R7_MERGE_SHA_BEFORE_CRLF = {'tail': '39a66dee416d94c80dd2b4c23fdeda1c350afae04e27367e58431528a5424cfc',
                            'head': '1f2d75f7f13a59841bc9b90e86aad9fce66ece2626fe580b76a25ecf812d56a1',
                            'middle': '1f2d75f7f13a59841bc9b90e86aad9fce66ece2626fe580b76a25ecf812d56a1'}


@pytest.mark.parametrize('case', ['tail', 'head', 'middle'])
def test_r7_merge_hash_difference_is_line_ending_only(case):
    old, rows, _, _ = _r7_retained_case(case)
    parsed = U.parse_ext(fred_text(rows), 'fred')
    merged, _ = module().merge_fred(old, parsed)
    crlf_sha = hashlib.sha256(merged.to_csv(index=False, lineterminator='\r\n').encode()).hexdigest()
    lf_sha = hashlib.sha256(merged.to_csv(index=False, lineterminator='\n').encode()).hexdigest()
    assert crlf_sha == R7_MERGE_SHA_BEFORE_CRLF[case]
    assert lf_sha == R7_MERGE_SHA_BEFORE[case]


@pytest.mark.parametrize('case', ['tail', 'head', 'middle'])
def test_r7_retained_existing_dates_grouped_and_merge_unchanged(case):
    old, rows, group, dates = _r7_retained_case(case)
    parsed = U.parse_ext(fred_text(rows), 'fred')
    got = U.fred_skip_summary(old, parsed)
    expected = dict(before_raw_first=[], within_raw_range=[], after_raw_last=[])
    expected[group] = dates
    assert got['retained_existing_dates'] == expected
    assert got['retained_existing_count'] == len(dates) == {'tail': 3, 'head': 20, 'middle': 3}[case]
    merged, _ = module().merge_fred(old, parsed)
    assert hashlib.sha256(merged.to_csv(index=False, lineterminator='\n').encode()).hexdigest() == R7_MERGE_SHA_BEFORE[case]
    # 被报告的日期在合并结果中确实保留基准值。
    kept = merged.set_index('date').loc[dates, 'value']
    assert kept.tolist() == old.set_index('date').loc[dates, 'value'].tolist()


def test_r7_retained_tail_exactly_three_days():
    old, rows, _, post = _r7_retained_case('tail')
    got = U.fred_skip_summary(old, U.parse_ext(fred_text(rows), 'fred'))
    assert got['retained_existing_dates']['after_raw_last'] == post == ['2026-09-25', '2026-09-28', '2026-09-29']
    assert got['retained_existing_count'] == 3


@pytest.mark.parametrize('name', ['HY_OAS', 'IG_OAS'])
def test_r7_update_ext_log_lists_all_retained_groups(monkeypatch, name):
    old, rows, _, post = _r7_retained_case('tail')
    dst, _ = _r7_store_fred(name, old)
    text = fred_text(rows)
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext(name, log)
    assert log[name].startswith('至 2026-09-29')
    assert ('本次缺失但保留既有值 共 3 日：原始首日前 0 日（无），首末日之间 0 日（无），'
            f"原始末日后 3 日（{'、'.join(post)}）") in log[name]
    # atomic_write 以文本模式写（Windows 上 to_csv 的 CRLF 会再被转成 \r\r\n）；单次正则归一到 LF 且拒绝残留 \r。
    on_disk = re.sub(rb'\r{1,2}\n', b'\n', dst.read_bytes())
    assert b'\r' not in on_disk
    assert hashlib.sha256(on_disk).hexdigest() == R7_MERGE_SHA_BEFORE['tail']


def test_r7_retained_empty_download_counts_all_as_after_raw_last():
    old, _, _, _ = _r7_retained_case('tail')
    got = U.fred_skip_summary(old, U.parse_ext('observation_date,value\n', 'fred'))
    assert got['retained_existing_dates']['after_raw_last'] == old.date.tolist()
    assert got['retained_existing_count'] == len(old)


def _r7_ok_fred_raw():
    days = pd.bdate_range('2025-06-02', periods=350).strftime('%Y-%m-%d').tolist()
    return ('observation_date,value\n' + ''.join(f'{d},12\n' for d in days)).encode()


def test_r7_preflight_store_target_created_midway_invalidates_premise(tmp_path, monkeypatch):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, _r7_ok_fred_raw(), calls)
    real_yahoo = D.fetch_yahoo_bars
    def yahoo(name):
        if name == 'VIX3M':   # 预演中途在夹具 STORE 生成一个目标文件
            (C.STORE / 'ext').mkdir(parents=True, exist_ok=True)
            (C.STORE / 'ext' / 'VIX.csv').write_bytes(b'date,value\n')
        return real_yahoo(name)
    monkeypatch.setattr(D, 'fetch_yahoo_bars', yahoo)
    report_path = tmp_path / 'midway.json'
    with pytest.raises(D.PremiseInvalid) as info:   # R8：继承 Exception，不再是 SystemExit
        D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW)
    assert not isinstance(info.value, SystemExit) and 'init_premise_valid=false' in str(info.value)
    report = json.loads(report_path.read_text(encoding='utf-8'))
    store = C.STORE.resolve()
    vix = str(store / 'ext' / 'VIX.csv')
    assert report['init_premise_valid'] is False
    assert report['overall_conclusion'] == '不可放行'
    assert report['store_targets_before'][vix] == '不存在' and report['store_targets_after'][vix] == '存在（11 字节）'
    assert f'{vix}：不存在 → 存在（11 字节）' in report['init_premise_invalid_reason']
    assert len(report['results']) == 4


def test_r7_preflight_recheck_permission_error_invalidates_premise(tmp_path, monkeypatch):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, _r7_ok_fred_raw(), calls)
    real = D.check_store_targets
    seen = []
    def check(store, names):
        seen.append(1)
        if len(seen) == 2:
            raise PermissionError('synthetic denied')
        return real(store, names)
    monkeypatch.setattr(D, 'check_store_targets', check)
    report_path = tmp_path / 'recheck.json'
    with pytest.raises(D.PremiseInvalid) as info:
        D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW)
    assert not isinstance(info.value, SystemExit)
    assert str(info.value).startswith('预演后 STORE 复查出错：PermissionError（init_premise_valid=false）')
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert len(seen) == 2 and report['init_premise_valid'] is False
    assert report['init_premise_invalid_reason'] == '预演后 STORE 复查出错：PermissionError'
    assert report['store_targets_after'] == '复查出错：PermissionError'
    assert report['overall_conclusion'] == '不可放行'


def test_r7_preflight_recheck_consistent_premise_valid(tmp_path, monkeypatch):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, _r7_ok_fred_raw(), calls)
    report_path = tmp_path / 'ok.json'
    assert D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW) is True
    report = json.loads(report_path.read_text(encoding='utf-8'))
    assert report['init_premise_valid'] is True and 'init_premise_invalid_reason' not in report
    assert report['store_targets_after'] == report['store_targets_before']
    assert all(r['status'] == '可放行' for r in report['results']) and report['overall_conclusion'] == '可放行'


def test_r7_cli_main_exits_nonzero_when_premise_invalid(tmp_path, monkeypatch, capsys):
    import sys
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, _r7_ok_fred_raw(), calls)
    real = D.check_store_targets
    seen = []
    def check(store, names):
        seen.append(1)
        if len(seen) == 2:
            raise PermissionError('synthetic denied')
        return real(store, names)
    monkeypatch.setattr(D, 'check_store_targets', check)
    report_path = tmp_path / 'cli-premise.json'
    monkeypatch.setattr(sys, 'argv', ['diagnose_wx_ext', '--preflight', '--out', str(report_path),
                                      '--seed-dir', str(seed_dir)])
    with pytest.raises(SystemExit) as info:   # R8：main() 捕获 PremiseInvalid，原因打到 stderr，退出码 1
        D.main()
    assert type(info.value) is SystemExit and info.value.code == 1
    err = capsys.readouterr().err
    assert '预演后 STORE 复查出错：PermissionError' in err and 'init_premise_valid=false' in err
    assert json.loads(report_path.read_text(encoding='utf-8'))['init_premise_valid'] is False

# ---------------- R8（PremiseInvalid 不再退出调用方） ----------------

def test_r8_premise_invalid_is_plain_exception():
    from tools import diagnose_wx_ext as D
    assert issubclass(D.PremiseInvalid, Exception)
    assert not issubclass(D.PremiseInvalid, SystemExit)


def test_r8_library_caller_catches_premise_invalid_and_continues(tmp_path, monkeypatch):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, _r7_ok_fred_raw(), calls)
    real_yahoo = D.fetch_yahoo_bars
    def yahoo(name):
        if name == 'VIX3M':   # 预演中途在夹具 STORE 生成一个目标文件
            (C.STORE / 'ext').mkdir(parents=True, exist_ok=True)
            (C.STORE / 'ext' / 'VIX.csv').write_bytes(b'date,value\n')
        return real_yahoo(name)
    monkeypatch.setattr(D, 'fetch_yahoo_bars', yahoo)
    report_path = tmp_path / 'library.json'
    caught, after = None, []
    try:
        D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path, now=CBOE_NOW)
    except Exception as ex:   # 库调用方的通用写法，必须能接住
        caught = ex
    after.append('继续执行')
    assert isinstance(caught, D.PremiseInvalid) and after == ['继续执行']
    report = json.loads(report_path.read_text(encoding='utf-8'))
    vix = str(C.STORE.resolve() / 'ext' / 'VIX.csv')
    assert report['init_premise_valid'] is False and report['overall_conclusion'] == '不可放行'
    assert report['store_targets_before'][vix] == '不存在' and report['store_targets_after'][vix] == '存在（11 字节）'
    assert f'{vix}：不存在 → 存在（11 字节）' in report['init_premise_invalid_reason']
    assert report['status'] == '已完成' and len(report['results']) == 4


R8_LSTAT_FAULT = '''
import os
_real = os.lstat
_seen = {}
_store = os.path.normcase(os.environ['R8_FAULT_STORE'])
_names = {'VIX.csv', 'VIX3M.csv', 'HY_OAS.csv', 'IG_OAS.csv'}
def _lstat(path, *args, **kwargs):
    p = os.fspath(path)
    if os.path.basename(p) in _names and os.path.normcase(os.path.dirname(os.path.dirname(p))) == _store:
        _seen[p] = _seen.get(p, 0) + 1
        if _seen[p] >= 2:   # 预演前检查正常，预演后复查出错
            raise PermissionError('synthetic denied')
    return _real(path, *args, **kwargs)
os.lstat = _lstat
'''


@pytest.mark.parametrize('form', ['script', 'module'])
def test_r8_cli_subprocess_premise_invalid_exits_1(tmp_path, form):
    """真正从命令行启动；sitecustomize 只让 STORE 目标的第二次 lstat 抛 PermissionError（复查出错 → 前后不一致）。
    种子目录为空，四条序列都在基准阶段失败，不发起下载；代理另指向关闭端口。"""
    import os
    import subprocess
    import sys
    repo = Path(__file__).resolve().parents[1]
    store = tmp_path / 'store'; (store / 'ext').mkdir(parents=True)
    seed = tmp_path / 'seed'; seed.mkdir()
    fault = tmp_path / 'fault'; fault.mkdir(); (fault / 'sitecustomize.py').write_text(R8_LSTAT_FAULT, encoding='utf-8')
    report = tmp_path / 'cli-r8.json'
    env = {k: v for k, v in os.environ.items() if not k.upper().endswith('_PROXY')}
    env.update(WX_STORE=str(store), WX_SEED_TV=str(seed), HTTP_PROXY='http://localhost:9',
               HTTPS_PROXY='http://localhost:9', NO_PROXY='', PYTHONIOENCODING='utf-8',
               PYTHONPATH=str(fault), R8_FAULT_STORE=str(store.resolve()))
    if form == 'script':
        command, cwd = [sys.executable, str(repo / 'tools' / 'diagnose_wx_ext.py')], tmp_path
    else:
        command, cwd = [sys.executable, '-m', 'tools.diagnose_wx_ext'], repo
    done = subprocess.run(command + ['--preflight', '--out', str(report), '--seed-dir', str(seed)],
                          cwd=cwd, env=env, capture_output=True, timeout=120)
    stderr = done.stderr.decode('utf-8', 'replace')
    assert done.returncode == 1, stderr
    assert '预演未放行' in stderr and 'init_premise_valid=false' in stderr and 'Traceback' not in stderr
    got = json.loads(report.read_text(encoding='utf-8'))
    target = str(store.resolve() / 'ext' / 'VIX.csv')
    assert got['init_premise_valid'] is False and got['overall_conclusion'] == '不可放行'
    assert got['store_targets_before'][target] == '不存在'
    assert got['store_targets_after'][target] == '检查出错：PermissionError'
    assert f'{target}：不存在 → 检查出错：PermissionError' in got['init_premise_invalid_reason']
    assert [r['stage'] for r in got['results']] == ['baseline'] * 4
    assert got['wx_import_path'] == str((repo / 'wx').resolve())
    assert list((store / 'ext').iterdir()) == []


# ---------------- R9（预演失败证据补全，不改闸门） ----------------

def _r9_vix_frames(exceed_idx=(), weekend_extra=True):
    """基准：截止日前 300 个工作日（12.0）。下载：同日期去掉第 10 天（基准独有），加一个周六（下载独有），
    exceed_idx 指定的日期改为 14.61（差 2.61），另加截止日后两天。"""
    days = pd.bdate_range(end='2026-09-25', periods=300).strftime('%Y-%m-%d').tolist()
    old = pd.DataFrame({'date': days, 'value': [12.0] * 300})
    values = {d: (14.61 if i in exceed_idx else 12.0) for i, d in enumerate(days) if i != 10}
    if weekend_extra:
        values['2026-01-03'] = 12.0   # 周六，只在下载中
    values.update({'2026-09-28': 12.3, '2026-09-29': 12.4})
    new = pd.DataFrame(sorted(values.items()), columns=['date', 'value'])
    return old, new, days


def test_r9_vix_gate_one_exceed_day_stats():
    old, new, days = _r9_vix_frames(exceed_idx=(150,))
    with pytest.raises(module().SourceError) as info:
        module().merge_vix(old, new)
    assert str(info.value) == '重叠超差1/299，最大差2.61'   # 信息与 1ca9f89 相同
    s = info.value.wx_gate_stats
    assert s['overlap_days'] == 299 and s['overlap_start'] == days[0] and s['overlap_end'] == days[-1]
    assert s['tolerance'] == 0.01 and s['exceed_count'] == 1 and s['over_tolerance_days'] == 1
    assert s['max_difference'] == 2.61 and s['max_difference_date'] == days[150]
    assert s['exceed_rows'] == [{'date': days[150], 'baseline': 12.0, 'downloaded': 14.61, 'diff': 2.61}]
    assert s['exceed_rows_truncated'] is False
    assert s['baseline_only_count'] == 1 and s['baseline_only_dates'] == [days[10]]
    assert s['downloaded_only_count'] == 1 and s['downloaded_only_dates'] == ['2026-01-03']


def test_r9_vix_gate_more_than_50_exceed_rows_truncated_with_total():
    old, new, days = _r9_vix_frames(exceed_idx=tuple(range(100, 160)))
    with pytest.raises(module().SourceError) as info:
        module().merge_vix(old, new)
    s = info.value.wx_gate_stats
    assert s['exceed_count'] == 60 and s['exceed_rows_truncated'] is True
    assert [r['date'] for r in s['exceed_rows']] == days[100:150]
    assert s['max_difference_date'] == days[100]


def test_r9_vix_gate_success_has_stats_and_empty_exceed_rows():
    old, new, days = _r9_vix_frames()
    merged, report = module().merge_vix(old, new)
    assert report['exceed_count'] == 0 and report['exceed_rows'] == [] and report['exceed_rows_truncated'] is False
    assert report['overlap_days'] == 299 and report['tolerance'] == 0.01
    assert report['max_difference'] == 0.0 and report['max_difference_date'] == days[0]
    assert report['baseline_only_dates'] == [days[10]] and report['downloaded_only_dates'] == ['2026-01-03']


def test_r9_vix_insufficient_overlap_also_carries_stats():
    old, new, _ = _r9_vix_frames()
    with pytest.raises(module().SourceError) as info:
        module().merge_vix(old, new.iloc[:100])
    assert str(info.value) == '有效重叠日不足250：100'
    assert info.value.wx_gate_stats['overlap_days'] == 100 and info.value.wx_gate_stats['exceed_rows'] == []


def test_r9_fred_insufficient_overlap_carries_stats():
    old, rows, _ = fred_frames()
    got = U.parse_ext(fred_text(rows[-100:]), 'fred')
    with pytest.raises(module().SourceError) as info:
        module().merge_fred(old, got)
    assert str(info.value) == '截止日前共同日不足250：98'
    s = info.value.wx_gate_stats
    assert s['cutoff_overlap_days'] == 98 and s['cutoff_revision_count'] == 0
    assert s['post_cutoff_overlap_days'] == 0


def _r9_preflight_with_yahoo(tmp_path, monkeypatch, yahoo_frames, fred_raw=None):
    calls = []
    D, seed_dir = _r6_preflight_inputs(tmp_path, monkeypatch, fred_raw or _r7_ok_fred_raw(), calls)
    monkeypatch.setattr(D, 'fetch_yahoo_bars', lambda name: (yahoo_frames[name], b'chart-bytes'))
    stub_cboe(monkeypatch, yahoo_frames['VIX'])   # v10：VIX 帧改由 CBOE 打桩
    report_path = tmp_path / 'r9.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), report_path,
                now=close_now(yahoo_frames['VIX'].date.iloc[-1]))
    return {r['sequence']: r for r in json.loads(report_path.read_text(encoding='utf-8'))['results']}


def test_r9_preflight_report_lists_exceed_row_and_stats(tmp_path, monkeypatch):
    seed_days = pd.bdate_range(end=module().SEED_LAST_DATE['VIX'], periods=350).strftime('%Y-%m-%d').tolist()
    bad_day = seed_days[200]
    vix = pd.DataFrame({'date': seed_days, 'value': [14.61 if d == bad_day else 12. for d in seed_days]})
    ok = pd.DataFrame({'date': seed_days, 'value': [12.] * 350})
    rows = _r9_preflight_with_yahoo(tmp_path, monkeypatch, {'VIX': vix, 'VIX3M': ok})
    v = rows['VIX']
    window = [d for d in seed_days if d >= '2025-06-02']   # v10 V10-1：VIX 只比较窗口内
    assert v['status'] == '不可放行' and v['stage'] == 'merge_gate'
    assert v['failure_reason'] == f'重叠超差1/{len(window)}，最大差2.61'
    assert v['exceed_rows'] == [{'date': bad_day, 'baseline': 12.0, 'downloaded': 14.61, 'diff': 2.61}]
    assert (v['overlap_days'], v['overlap_start'], v['overlap_end']) == (len(window), window[0], window[-1])
    assert (v['tolerance'], v['exceed_count'], v['max_difference'], v['max_difference_date']) == (0.01, 1, 2.61, bad_day)
    assert v['baseline_only_dates'] == [] and v['downloaded_only_dates'] == []
    w = rows['VIX3M']
    assert w['status'] == '可放行' and w['exceed_rows'] == [] and w['exceed_count'] == 0 and w['overlap_days'] == 350


def test_r9_preflight_fred_gate_failure_has_stats(tmp_path, monkeypatch):
    days = pd.bdate_range('2027-01-04', periods=40).strftime('%Y-%m-%d').tolist()
    fred_raw = ('observation_date,value\n' + ''.join(f'{d},12\n' for d in days)).encode()
    seed_days = pd.bdate_range(end=module().SEED_LAST_DATE['VIX'], periods=350).strftime('%Y-%m-%d').tolist()
    ok = pd.DataFrame({'date': seed_days, 'value': [12.] * 350})
    rows = _r9_preflight_with_yahoo(tmp_path, monkeypatch, {'VIX': ok, 'VIX3M': ok}, fred_raw)
    f = rows['HY_OAS']
    assert f['status'] == '不可放行' and f['stage'] == 'merge_gate' and f['failure_reason'] == '截止日前共同日不足250：0'
    assert f['cutoff_overlap_days'] == 0 and f['post_cutoff_overlap_days'] == 0


def _r9_chart(symbol, days, meta_patch):
    stamps = [dt.datetime.combine(dt.date.fromisoformat(d), dt.time(9, 30), ET).timestamp() for d in days]
    meta = {'symbol': symbol, 'exchangeName': 'CXI', 'exchangeTimezoneName': 'America/Chicago',
            'dataGranularity': '1d', 'currency': 'USD'}
    meta.update(meta_patch)
    return json.dumps({'chart': {'result': [{'meta': meta, 'timestamp': stamps,
                                             'indicators': {'quote': [{'close': [12.0] * len(days)}]}}],
                                 'error': None}}).encode()


@pytest.mark.parametrize('case', ['success', 'timezone', 'currency'])
def test_r9_preflight_meta_observed_written_for_success_and_rejections(tmp_path, monkeypatch, case):
    """经真实 fetch_yahoo_bars → Y.fetch(strict_external) → 严格会话 → parse_chart；只替换底层请求与 Ticker。
    Ticker 像 yfinance 一样吞掉异常（校验失败只剩字符串粘滞标记），meta_observed 仍须写出实际值。"""
    import urllib.parse
    from tools import diagnose_wx_ext as D
    from wx.ext_sources import SEED_SHA256
    seed_dir = tmp_path / 'seed'; seed_dir.mkdir()
    for name in C.EXT:
        dates = pd.bdate_range(end=module().SEED_LAST_DATE[name], periods=350).strftime('%Y-%m-%d')
        raw = pd.DataFrame({'time': dates, 'close': [12.] * len(dates)}).to_csv(index=False).encode()
        (seed_dir / f'{C.EXT[name][2]}, 1D.csv').write_bytes(raw)
        monkeypatch.setitem(SEED_SHA256, name, hashlib.sha256(raw).hexdigest())
    seed_days = pd.bdate_range(end='2026-09-25', periods=350).strftime('%Y-%m-%d').tolist()
    long_currency = 'EUR' + 'x' * 80
    patch = {'success': {}, 'timezone': {'exchangeTimezoneName': 'Europe/London'},
             'currency': {'currency': long_currency}}[case]

    class Response:
        status_code = 200
        def __init__(self, symbol):
            self.content = _r9_chart(symbol, seed_days, patch)
    from curl_cffi import requests
    monkeypatch.setattr(requests.Session, 'request',
                        lambda self, *a, **k: Response(urllib.parse.unquote(k['url'].rsplit('/', 1)[-1])))
    import yfinance as yf
    class Ticker:
        def __init__(self, symbol, session):
            self.session, self.symbol = session, symbol
        def history(self, **kwargs):
            try:
                self.session.get('https://query1.finance.yahoo.com/v8/finance/chart/' + self.symbol)
            except Exception:
                return pd.DataFrame()   # 像 yfinance 一样吞掉
            return pd.DataFrame({'Close': [12.0]})
    monkeypatch.setattr(yf, 'Ticker', Ticker)
    monkeypatch.setattr(Y, 'fetch', FETCH)
    valid_fred = _r7_ok_fred_raw()
    monkeypatch.setattr(U.OPENER, 'open', lambda *a, **k: _fred_response(valid_fred))
    stub_cboe(monkeypatch, pd.DataFrame({'date': CBOE_DAYS, 'value': [12.] * len(CBOE_DAYS)}))
    target = tmp_path / f'meta-{case}.json'
    D.preflight(types.SimpleNamespace(seed_dir=str(seed_dir)), target, now=CBOE_NOW)
    rows = {r['sequence']: r for r in json.loads(target.read_text(encoding='utf-8'))['results']}
    # v10 V10-5：只有 VIX3M 写 meta_observed；VIX 写 CBOE 证据。
    assert 'meta_observed' not in rows['VIX'] and rows['VIX']['cboe_evidence']['final_status'] == 200
    for name in ('VIX3M',):
        row = rows[name]
        expected = {'symbol': '^' + name, 'exchangeName': 'CXI', 'exchangeTimezoneName': 'America/Chicago',
                    'currency': 'USD', 'dataGranularity': '1d'}
        if case == 'timezone':
            expected['exchangeTimezoneName'] = 'Europe/London'
        if case == 'currency':
            expected['currency'] = long_currency[:60]
        assert row['meta_observed'] == expected, json.dumps(row, ensure_ascii=False)
        if case == 'success':
            assert row['status'] == '可放行' and row['exceed_rows'] == []
        else:
            assert row['status'] == '不可放行' and row['stage'] == 'download'
            assert '时区或单位不符' in row['failure_reason']
    assert 'meta_observed' not in rows['HY_OAS']








@pytest.mark.parametrize('name', ['VIX', 'VIX3M'])
def test_r9_update_vix_failure_log_keeps_prefix_and_lists_exceed_days(monkeypatch, name):
    from tools import wx_job
    old, new, days = _r9_vix_frames(exceed_idx=tuple(range(100, 107)))
    dst = C.STORE / 'ext' / f'{name}.csv'; dst.parent.mkdir(parents=True)
    dst.write_text(old.to_csv(index=False)); before = dst.read_bytes()
    now = stub_source(monkeypatch, name, new)
    log = {}; U.update_ext(name, log, now=now)
    text = log[name]
    assert text.startswith('下载失败（SourceError）：重叠超差7/299，最大差2.61；') and text.endswith('，使用旧数据')
    assert f'重叠 299 日（{days[0]}…{days[-1]}），容差 0.01，超差 7 日，最大差 2.61（{days[100]}）' in text
    shown = '、'.join(f'{d}（基准 12.0，下载 14.61，差 2.61）' for d in days[100:105])
    assert f'超差日 {shown}，共 7 日' in text and days[105] not in text
    assert wx_job._ext_ok(log, name) is False and dst.read_bytes() == before
    ok_old, ok_new, _ = _r9_vix_frames()
    now = stub_source(monkeypatch, name, ok_new)
    good = {}; U.update_ext(name, good, now=now)
    assert good[name].startswith('至 ') and wx_job._ext_ok(good, name) is True
    assert f'容差 0.01，超差0，最大差 0.0（{days[0]}）' in good[name]


def test_r9_update_ext_fred_gate_failure_log_has_stats(monkeypatch):
    from tools import wx_job
    old, rows, _ = fred_frames()
    dst, body = _r7_store_fred('HY_OAS', old)
    text = fred_text(rows[-100:])
    monkeypatch.setattr(U, 'get_fred', lambda *args, **kwargs: (text, text.encode(), 200, {}))
    log = {}; U.update_ext('HY_OAS', log)
    assert log['HY_OAS'].startswith('下载失败（SourceError），使用旧数据')
    assert '原因：截止日前共同日不足250：98；截止日前共同日 98，差异 0 条' in log['HY_OAS']
    assert wx_job._ext_ok(log, 'HY_OAS') is False and dst.read_bytes() == body
