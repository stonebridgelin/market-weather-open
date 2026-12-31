"""附注C：外部日线原始响应及来源拼接；纯校验，不访问网络或STORE。"""
import csv
import datetime as dt
from decimal import Decimal
import hashlib
import importlib
import io
import json
import math
import numbers
import re
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo('America/New_York')
PROTECTED_END = '2026-09-25'
SEED_SHA256 = {
    'VIX': 'b95d459ecf044ed3581b52806318f3e0b65e60a8bc3d533a883dff0b7bcb2ac7',
    'VIX3M': '653aa863e9b488512cceab13848356fd4c54c37b1975082433ab93b6794bb071',
    'HY_OAS': '9d90004e4a76bf18eced2e670ec86181dbf149b49ecd2605a983828e7bb988a7',
    'IG_OAS': '62f5d46b0cd2277709dd27fb1e09ccca9719547bd3baccde1b466eef207b1106',
}
SEED_LAST_DATE = {'VIX': '2026-09-25', 'VIX3M': '2026-09-25',
                  'HY_OAS': '2026-09-24', 'IG_OAS': '2026-09-24'}
FRED_CUTOFF = '2026-09-24'
# 解析规则版本（v8）：预演报告登记，用于区分 v6 与 v8 口径。
FRED_PARSER_RULES_VERSION = 'fred-date-string-empty-or-dot-v2'
YAHOO_PARSER_RULES_VERSION = 'yahoo-raw-daily-v2'
PARSER_RULES_VERSION = FRED_PARSER_RULES_VERSION
# v8 修订 1：^VIX 的交易所为 CXI（芝加哥时区）；日期归属仍逐根换算到美东。
YAHOO_TIMEZONES = ('America/New_York', 'US/Eastern', 'America/Chicago')


class SourceError(ValueError):
    """仅使用固定文本/日期/数值，不携带请求凭据。"""


def number(x):
    try:
        return isinstance(x, numbers.Real) and not isinstance(x, bool) and math.isfinite(x)
    except (OverflowError, TypeError, ValueError):
        return False


def _shown(value):
    """错误信息中的实际值：只取元数据字段，截断，不含请求内容。"""
    return repr(value)[:60]


# R9：证据字段（只报告，不参与判定）。
VIX_TOLERANCE = Decimal('0.01')
EVIDENCE_LIST_LIMIT = 50
YAHOO_META_FIELDS = ('symbol', 'exchangeName', 'exchangeTimezoneName', 'currency', 'dataGranularity')


def _observed(value):
    """meta_observed 的单值：字符串截断到 60 字符；None 保持 None；其他类型记 repr 截断到 60 字符。"""
    if value is None:
        return None
    return value[:60] if isinstance(value, str) else repr(value)[:60]


def _with_evidence(error, **evidence):
    for key, value in evidence.items():
        setattr(error, key, value)
    return error


def vix_gate_stats(old, new, common, diffs):
    """R9：VIX/VIX3M 合并闸门的重叠统计（只报告）。old/new/common 为已校验表，diffs 与 common 行一一对应。"""
    exceed = [(day, a, b, d) for day, a, b, d in zip(common.date, common.value_old, common.value_new, diffs)
              if d > VIX_TOLERANCE]
    start = common.date.iloc[0] if len(common) else None
    end = common.date.iloc[-1] if len(common) else None
    if diffs:
        max_index = max(range(len(diffs)), key=diffs.__getitem__)
        max_difference, max_date = float(diffs[max_index]), common.date.iloc[max_index]
    else:
        max_difference = max_date = None
    in_range = (lambda frame: frame.date[(frame.date >= start) & (frame.date <= end)].tolist()) if start else (lambda frame: [])
    common_dates = set(common.date)
    old_only = [d for d in in_range(old) if d not in common_dates]
    new_only = [d for d in in_range(new) if d not in common_dates]
    return dict(overlap_days=len(common), overlap_start=start, overlap_end=end,
                tolerance=float(VIX_TOLERANCE), exceed_count=len(exceed),
                max_difference=max_difference, max_difference_date=max_date,
                exceed_rows=[dict(date=day, baseline=float(a), downloaded=float(b), diff=float(d))
                             for day, a, b, d in exceed[:EVIDENCE_LIST_LIMIT]],
                exceed_rows_truncated=len(exceed) > EVIDENCE_LIST_LIMIT,
                baseline_only_count=len(old_only), baseline_only_dates=old_only[:EVIDENCE_LIST_LIMIT],
                downloaded_only_count=len(new_only), downloaded_only_dates=new_only[:EVIDENCE_LIST_LIMIT])


def parse_chart(raw, symbol, now):
    """先于yfinance清洗：核代码、原始顺序与同日重复，再筛选完整日线Close。

    日期归属：每根柱的UTC时间戳用ZoneInfo逐根换算到美东后取日期，不用gmtoffset；
    交易所时区只作校验（芝加哥23:30归美东次日）。完整收盘门沿用v6：美东16:15起才收当日柱。"""
    if symbol not in ('^VIX', '^VIX3M') or now.tzinfo is None:
        raise SourceError('外部序列代码或运行时区不符')
    try:
        obj = json.loads(raw)
        result = obj['chart']['result']
        if not isinstance(result, list) or len(result) != 1:
            raise SourceError('Yahoo结果不是唯一序列')
        r = result[0]
        meta, ts = r['meta'], r.get('timestamp', [])
        close = r['indicators']['quote'][0]['close']
        if not isinstance(meta, dict):
            raise SourceError('Yahoo元数据不是对象')
    except (KeyError, TypeError, IndexError, json.JSONDecodeError, UnicodeDecodeError) as ex:
        raise SourceError('Yahoo日线结构不合规') from ex
    # R9：元数据实际值随结果（attrs）或异常（wx_meta_observed）带出；判定不变。
    observed = {key: _observed(meta.get(key)) for key in YAHOO_META_FIELDS}
    try:
        out = _parse_chart_rows(meta, ts, close, symbol, now)
    except SourceError as ex:
        ex.wx_meta_observed = observed
        raise
    out.attrs['meta_observed'] = observed
    return out


def _parse_chart_rows(meta, ts, close, symbol, now):
    if meta.get('symbol') != symbol or meta.get('dataGranularity') != '1d':
        raise SourceError(f"Yahoo代码或日线粒度不符：symbol={_shown(meta.get('symbol'))}，"
                          f"dataGranularity={_shown(meta.get('dataGranularity'))}")
    if meta.get('exchangeTimezoneName') not in YAHOO_TIMEZONES or meta.get('currency') not in (None, 'USD'):
        raise SourceError(f"Yahoo日线时区或单位不符：exchangeTimezoneName={_shown(meta.get('exchangeTimezoneName'))}，"
                          f"currency={_shown(meta.get('currency'))}")
    if not isinstance(ts, list) or not isinstance(close, list) or len(ts) != len(close):
        raise SourceError('Yahoo日线时间与Close长度不符')
    now = now.astimezone(ET)
    today, gate = now.date().isoformat(), now.time().replace(tzinfo=None) >= dt.time(16, 15)
    rows, previous_day, previous_ts = [], '', None
    for stamp, value in zip(ts, close):
        if not number(stamp):
            raise SourceError('Yahoo时间戳不是有限数值')
        try:
            day = dt.datetime.fromtimestamp(float(stamp), dt.timezone.utc).astimezone(ET).date().isoformat()
        except (OverflowError, OSError, ValueError) as ex:
            raise SourceError('Yahoo时间戳超出范围') from ex
        if day <= previous_day or (previous_ts is not None and stamp <= previous_ts):
            raise SourceError('Yahoo原始日期重复或非升序')
        previous_day, previous_ts = day, stamp
        if value is not None and not isinstance(value, (int, float)):
            raise SourceError('Yahoo Close类型不合规')
        if isinstance(value, bool):
            raise SourceError('Yahoo Close不可为布尔值')
        if value is None or not number(value) or value <= 0:
            continue
        if day < today or (day == today and gate):
            rows.append({'date': day, 'value': float(value)})
    out = pd.DataFrame(rows, columns=['date', 'value'])
    out.attrs['raw_last_date'] = previous_day or None
    return out


def checked_table(frame):
    if not isinstance(frame, pd.DataFrame) or not {'date', 'value'} <= set(frame):
        raise SourceError('拼接输入缺date/value')
    out = frame[['date', 'value']].copy()
    previous = ''
    for day, value in out.itertuples(index=False, name=None):
        try:
            valid = isinstance(day, str) and len(day) == 10 and dt.date.fromisoformat(day).isoformat() == day
        except ValueError:
            valid = False
        if not valid or day <= previous:
            raise SourceError('拼接日期非法、重复或非升序')
        if not number(value) or value <= 0:
            raise SourceError('拼接Close不是正有限数')
        previous = day
    return out


def load_baseline(name, target, seed_path, cutoff=None):
    """Load and validate a baseline in memory; a seed is read exactly once."""
    if target.exists():
        try:
            frame = pd.read_csv(target, dtype={'date': str}, keep_default_na=False)
        except Exception as ex:
            raise SourceError('既有基准无法解析') from ex
        if list(frame.columns) != ['date', 'value']:
            raise SourceError('既有基准列不为date/value')
        out = checked_table(frame)
        if out.empty:
            raise SourceError('既有基准为空')
        source = '既有文件'
        if cutoff and out.date.iloc[-1] < cutoff:
            raise SourceError('既有基准末日早于截止日')
        return out, source, None
    try:
        raw = seed_path.read_bytes()
    except OSError as ex:
        raise SourceError('登记种子缺失或不可读') from ex
    digest = hashlib.sha256(raw).hexdigest()
    if digest != SEED_SHA256[name]:
        raise SourceError('登记种子SHA不符')
    try:
        seed = pd.read_csv(io.BytesIO(raw), dtype={'time': str}, keep_default_na=False)
        if not {'time', 'close'} <= set(seed.columns):
            raise SourceError('登记种子缺time/close')
        frame = seed[['time', 'close']].rename(columns={'time': 'date', 'close': 'value'})
        out = checked_table(frame)
    except SourceError:
        raise
    except Exception as ex:
        raise SourceError('登记种子无法解析') from ex
    if out.empty or out.date.iloc[-1] != SEED_LAST_DATE[name]:
        raise SourceError('登记种子为空或末日不符')
    if cutoff and out.date.iloc[-1] < cutoff:
        raise SourceError('登记种子末日早于截止日')
    return out, f'种子({digest[:8]})', digest


def merge_fred(old, new):
    old, new = checked_table(old), checked_table(new)
    if old.empty or new.empty:
        raise SourceError('FRED基准或下载为空')
    cutoff_pairs = old[old.date <= FRED_CUTOFF].merge(
        new[new.date <= FRED_CUTOFF], on='date', suffixes=('_old', '_new'))
    post_pairs = old[old.date > FRED_CUTOFF].merge(
        new[new.date > FRED_CUTOFF], on='date', suffixes=('_old', '_new'))

    def revision_stats(pairs):
        differences = [abs(Decimal(str(a)) - Decimal(str(b)))
                       for a, b in zip(pairs.value_old, pairs.value_new)]
        changed = [d != 0 for d in differences]
        if not differences:
            return dict(overlap_days=0, revision_count=0, max_difference=0.0, max_difference_date=None)
        max_index = max(range(len(differences)), key=differences.__getitem__)
        return dict(overlap_days=len(pairs), revision_count=sum(changed),
                    max_difference=float(differences[max_index]),
                    max_difference_date=pairs.date.iloc[max_index])

    cutoff_stats = revision_stats(cutoff_pairs)
    post_stats = revision_stats(post_pairs)
    report = {f'cutoff_{key}': value for key, value in cutoff_stats.items()}
    report.update({f'post_cutoff_{key}': value for key, value in post_stats.items()})
    # R9：统计先于闸门算出，失败时随异常带出（wx_gate_stats）；闸门条件与信息不变。
    if len(cutoff_pairs) < 250:
        raise _with_evidence(SourceError(f'截止日前共同日不足250：{len(cutoff_pairs)}'), wx_gate_stats=report)
    protected = old[old.date <= FRED_CUTOFF]
    later_old = old[old.date > FRED_CUTOFF]
    later_new = new[new.date > FRED_CUTOFF]
    later = pd.concat([later_old, later_new]).drop_duplicates('date', keep='last')
    result = pd.concat([protected, later]).sort_values('date').reset_index(drop=True)
    if len(result) < len(old):
        raise _with_evidence(SourceError('FRED合并后行数少于基准'), wx_gate_stats=report)
    return checked_table(result), report


def merge_vix(old, new):
    # 只有官方 VIX 窗口带此标记。Yahoo（含 VIX3M）仍核对整个重叠区。
    official = getattr(new, 'attrs', {}).get('source') == 'CBOE:VIX'

    old, new = checked_table(old), checked_table(new)
    common = old.merge(new, on='date', suffixes=('_old', '_new'))
    # 十进制比较使12.00→12.01恰为0.01；不对输入价格做舍入或改写。
    diffs = [abs(Decimal(str(a)) - Decimal(str(b))) for a, b in zip(common.value_old, common.value_new)]
    # R9：统计先于闸门算出（只报告），失败时随异常带出（wx_gate_stats）；闸门条件、容差与信息不变。
    stats = vix_gate_stats(old, new, common, diffs)
    if len(common) < 250:
        raise _with_evidence(SourceError(f'有效重叠日不足250：{len(common)}'), wx_gate_stats=stats)
    bad = sum(d > VIX_TOLERANCE for d in diffs)
    report = dict(overlap_days=len(common), overlap_start=common.date.iloc[0], overlap_end=common.date.iloc[-1],
                  over_tolerance_days=bad, max_difference=float(max(diffs)),
                  downloaded_last_date=new.date.iloc[-1] if len(new) else None)
    report.update(stats)
    if official:
        bad = sum(day <= PROTECTED_END and d > VIX_TOLERANCE for day, d in zip(common.date, diffs))
        report['revisions'] = [
            dict(date=day, change=float(Decimal(str(b)) - Decimal(str(a))))
            for day, a, b in zip(common.date, common.value_old, common.value_new)
            if day > PROTECTED_END and a != b]
    if bad:
        raise _with_evidence(SourceError(f'重叠超差{bad}/{len(common)}，最大差{report["max_difference"]}'),
                             wx_gate_stats=report)
    add = new[new.date > PROTECTED_END]
    result = pd.concat([old[~old.date.isin(add.date)], add], ignore_index=True).sort_values('date').reset_index(drop=True)
    if len(result) < len(old):
        raise SourceError('拼接后丢失旧日期')
    if official and report['revisions']:
        import logging
        logging.getLogger(__name__).warning("CBOE VIX 修订：%s", report['revisions'])
    return result, report


# ---------------- v10：VIX 改用 CBOE 官方 VIX_History.csv ----------------
# 预演、正式运行与测试都走下面同一组函数；时间一律由调用方注入的 now 决定。
CBOE_PARSER_RULES_VERSION = 'cboe-vix-history-v1'
CBOE_HEADER = ('DATE', 'OPEN', 'HIGH', 'LOW', 'CLOSE')
CBOE_WINDOW_START = '2025-06-02'      # V10-1：只把该日及以后的行交给合并门
SESSION_GATE = dt.time(16, 15)        # V10-3：美东 16:15:00 起（含）才把当日视为已收盘
CALENDAR_MODULE = 'wx.nyse_calendar'
_CBOE_DATE = re.compile(r'[0-9]{2}/[0-9]{2}/[0-9]{4}')
_CBOE_NUMBER = re.compile(r'[0-9]+(?:\.[0-9]+)?')


def parse_cboe_vix(text):
    """V9-2 / V10-5：全量结构与数值校验，任何一行不合规即整份失败；取 CLOSE，日期转为 YYYY-MM-DD 字符串。

    不排序、不去重；末尾空行忽略，中间空行判失败（字段数检查方式同 R7）。"""
    if not isinstance(text, str):
        raise SourceError('CBOE 正文不是文本')
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    if not lines:
        raise SourceError('CBOE 文件为空')
    header = next(csv.reader([lines[0]]), [])
    if [field.strip().upper() for field in header] != list(CBOE_HEADER):
        raise SourceError(f'CBOE 表头不符：{lines[0][:60]!r}')
    rows, previous = [], ''
    for number, line in enumerate(lines[1:], start=2):
        fields = next(csv.reader([line]), [])
        if len(fields) != len(CBOE_HEADER):
            raise SourceError(f'CBOE第{number}行字段数为{len(fields)}（应为5）：{line[:60]!r}')
        raw_date = fields[0].strip()
        try:
            if not _CBOE_DATE.fullmatch(raw_date):
                raise ValueError(raw_date)
            day = dt.datetime.strptime(raw_date, '%m/%d/%Y').date().isoformat()
        except ValueError:
            raise SourceError(f'CBOE第{number}行日期非法：{raw_date[:20]!r}') from None
        values = []
        for label, field in zip(CBOE_HEADER[1:], fields[1:]):
            field = field.strip()
            value = float(field) if _CBOE_NUMBER.fullmatch(field) else None
            if value is None or not math.isfinite(value) or value <= 0:
                raise SourceError(f'CBOE第{number}行{label}不是正有限数：{field[:20]!r}')
            values.append(value)
        if day <= previous:
            raise SourceError(f'CBOE第{number}行日期重复或非升序：{day}')
        previous = day
        rows.append((day, values[-1]))
    if not rows:
        raise SourceError('CBOE 文件无数据行')
    out = checked_table(pd.DataFrame(rows, columns=['date', 'value']))
    out.attrs.update(raw_first_date=rows[0][0], raw_last_date=rows[-1][0], raw_rows=len(rows))
    return out


def load_calendar():
    """V10-3：独立确定性日历；无法加载 → 判失败，不默认可算。"""
    try:
        return importlib.import_module(CALENDAR_MODULE)
    except Exception as ex:
        raise SourceError(f'交易日历不可用或超出范围：模块无法加载（{type(ex).__name__}）') from ex


def expected_trading_day(now, calendar=None):
    """V10-3：应有的最新交易日 E。美东当日为 NYSE 交易日且美东时间 ≥ 16:15:00 → E = 当日；否则上一个交易日。"""
    if not isinstance(now, dt.datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise SourceError('判定时刻须为带时区的时间')
    calendar = calendar if calendar is not None else load_calendar()
    local = now.astimezone(ET)
    today = local.date()
    after_gate = local.time().replace(tzinfo=None) >= SESSION_GATE
    try:
        trading = bool(calendar.is_trading_day(today))
        early = bool(calendar.is_early_close(today)) if trading else False
        expected = today if trading and after_gate else calendar.previous_trading_day(today)
    except Exception as ex:
        raise SourceError(f'交易日历不可用或超出范围：{ex}') from ex
    return dict(decision_now_utc=now.astimezone(dt.timezone.utc).isoformat(), now_et=local.isoformat(),
                today_et=today.isoformat(), today_is_trading_day=trading, today_is_early_close=early,
                after_gate=after_gate, gate_et=SESSION_GATE.isoformat(),
                expected_trading_day=expected.isoformat(),
                calendar_transcribed_on=getattr(calendar, 'TRANSCRIBED_ON', None))


def cboe_session_window(parsed, now, calendar=None):
    """V10-3 第 4 条的三项检查（对全量，在截取窗口之前）+ V10-1 截取窗口。

    返回 (剔除后全量, 窗口, 检查报告)。失败时检查报告以 wx_session_check 附在 SourceError 上。"""
    parsed = checked_table(parsed)
    check = expected_trading_day(now, calendar)
    today, expected = check['today_et'], check['expected_trading_day']
    raw_last = parsed.date.iloc[-1] if len(parsed) else None
    future = parsed.date[parsed.date > today].tolist()
    check.update(raw_first_date=parsed.date.iloc[0] if len(parsed) else None, raw_last_date=raw_last,
                 future_rows=future[:EVIDENCE_LIST_LIMIT], future_row_count=len(future),
                 dropped_unclosed_rows=[], has_expected_row=False)
    if future:
        raise _with_evidence(SourceError(f'CBOE 含未来日期（美东当日 {today}）：{"、".join(future[:5])}'),
                             wx_session_check=check)
    if not check['after_gate']:
        check['dropped_unclosed_rows'] = parsed.date[parsed.date == today].tolist()
    kept = parsed[~parsed.date.isin(check['dropped_unclosed_rows'])].reset_index(drop=True)
    check['kept_last_date'] = kept.date.iloc[-1] if len(kept) else None
    check['has_expected_row'] = expected in set(kept.date)
    if not check['has_expected_row']:
        tail = f'（剔除未收盘当日行后末日 {check["kept_last_date"]}）' if check['dropped_unclosed_rows'] else ''
        raise _with_evidence(SourceError(f'CBOE 未更新到 {expected}，文件末日 {raw_last}{tail}'),
                             wx_session_check=check)
    window = kept[kept.date >= CBOE_WINDOW_START].reset_index(drop=True)
    check.update(window_start=CBOE_WINDOW_START, window_rows=len(window),
                 window_date_range=[window.date.iloc[0], window.date.iloc[-1]] if len(window) else None)
    window.attrs['source'] = 'CBOE:VIX'
    return kept, window, check


def prepare_cboe_vix(text, now, calendar=None):
    """CBOE 正文 → (剔除后全量, 合并窗口, 检查报告)。正式运行与预演共用。"""
    return cboe_session_window(parse_cboe_vix(text), now, calendar)


def full_history_diff(old, new):
    """V10-1：全期差异，只写预演报告的信息字段，不作为放行条件；正式运行不计算。"""
    old, new = checked_table(old), checked_table(new)
    common = old.merge(new, on='date', suffixes=('_old', '_new'))
    exceed = [day for day, a, b in zip(common.date, common.value_old, common.value_new)
              if abs(Decimal(str(a)) - Decimal(str(b))) > VIX_TOLERANCE]
    start, end = (old.date.iloc[0], old.date.iloc[-1]) if len(old) else (None, None)
    common_dates = set(common.date)
    downloaded_only = [d for d in new.date if start and start <= d <= end and d not in common_dates]
    return dict(common_days=len(common), tolerance=float(VIX_TOLERANCE), exceed_count=len(exceed),
                exceed_dates=exceed, baseline_range=[start, end],
                baseline_only_count=sum(d not in common_dates for d in old.date),
                downloaded_only_in_baseline_range_count=len(downloaded_only),
                downloaded_only_in_baseline_range_dates=downloaded_only[:EVIDENCE_LIST_LIMIT],
                informational_only=True)
