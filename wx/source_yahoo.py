"""Free price source: Yahoo Finance via yfinance (no key). Used for the DAILY update of the 13 ETFs
after the Massive relay plan ends (decision 2026-10-25, option 3).

Caveats handled here:
- yfinance `Close` with auto_adjust=False is NOT adjusted for dividends but IS adjusted for later splits,
  and Yahoo volume/dividends are split-adjusted too. So we only ever APPEND recent days, and we verify
  every overlapping day against the stored raw closes; a split inside the window is undone before comparing.
- Dates are taken from the exchange-local index (America/New_York)."""
import datetime as dt
import math
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo("America/New_York")
SESSION_GATE = dt.time(16, 15)
PRICES = ("open", "high", "low", "close")
OPEN_TOL = 0.01


def et_now(now=None):
    if now is None:
        return dt.datetime.now(ET)
    if not isinstance(now, dt.datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("运行时间须带时区")
    return now.astimezone(ET)


def et_today(now=None):
    return et_now(now).date()


def _date(value):
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if not isinstance(value, str):
        raise ValueError("交易日期格式无效")
    parsed = dt.date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("交易日期格式无效")
    return parsed


def _check_values(frame, columns, *, allow_zero=False):
    for col in columns:
        values = frame[col]
        if not all(pd.api.types.is_number(v) and not pd.api.types.is_bool(v)
                   and math.isfinite(v) and (v >= 0 if allow_zero else v > 0) for v in values):
            raise ValueError(f"{col} 数值无效")


def _check_bars(bars):
    _check_values(bars, PRICES)
    _check_values(bars, ["volume"], allow_zero=True)
    if not (bars.high >= bars.low).all():
        raise ValueError("最高价低于最低价")
    if not bars.close.between(bars.low, bars.high).all():
        raise ValueError("收盘价超出高低价范围")
    lower = bars.low * (1 - OPEN_TOL)
    upper = bars.high * (1 + OPEN_TOL)
    # 仅开盘价边界补偿拆股还原等运算中的浮点舍入。
    lower = lower - 1e-9 * lower.abs().clip(lower=1)
    upper = upper + 1e-9 * upper.abs().clip(lower=1)
    if not bars.open.between(lower, upper).all():
        raise ValueError("开盘价超出高低价容差")


def _exchange_dates(index):
    if not isinstance(index, pd.DatetimeIndex):
        return [_date(value).isoformat() for value in index]
    if index.hasnans:
        raise ValueError("行情日期缺失")
    if index.tz is not None:
        index = index.tz_convert(ET)
    elif not index.equals(index.normalize()):
        raise ValueError("盘中时刻缺少时区")
    return index.strftime("%Y-%m-%d")


def _validate_dates(table, key, today):
    if any(_date(day) > today for day in table[key]):
        raise ValueError(f"{key} 含未来日期")
    if table[key].duplicated().any():
        raise ValueError(f"{key} 交易日期重复")


def fetch(t, start, end=None, *, strict_external=False, now=None, drop_unclosed_today=True):
    """日线和行动使用美东日期，起点包含、终点排除。更新方取完整响应后再截取。"""
    import yfinance as yf
    if strict_external:
        return _fetch_external(t, start, end, now)
    local = et_now(now)
    today = local.date()
    start = _date(start)
    end = _date(end) if end is not None else today + dt.timedelta(days=1)
    if start >= end:
        raise ValueError("行情请求日期区间为空")
    h = yf.Ticker(t).history(start=str(start), end=str(end), interval="1d", auto_adjust=False,
                             actions=True, keepna=True, repair=False)
    if h is None or h.empty:
        return pd.DataFrame(), pd.DataFrame(), pd.DataFrame()
    if not h.columns.is_unique:
        raise ValueError("雅虎行情列名重复")
    dates = _exchange_dates(h.index)
    if any(day < str(start) or day >= str(end) or day > str(today) for day in dates):
        raise ValueError("行情超出请求区间或含未来日期")
    rows = h.reset_index(drop=True).rename(columns={key.title(): key for key in (*PRICES, "volume")})
    rows["date"] = dates
    _check_bars(rows)
    action_cols = [key for key in ("Stock Splits", "Dividends") if key in rows]
    _check_values(rows, action_cols, allow_zero=True)
    rows = rows.drop_duplicates()
    if rows.date.duplicated().any():
        raise ValueError("同一交易日返回不同记录")
    if not drop_unclosed_today and len(action_cols) != 2:
        raise ValueError("缺少行动列，无法确认雅虎缩放口径")
    if drop_unclosed_today and local.time() < SESSION_GATE:
        current = rows.date == str(today)
        if "Stock Splits" in rows and rows.loc[current, "Stock Splits"].ne(0).any():
            raise ValueError("当日拆股尚未收盘，请在美东 16:15 后重取")
        rows = rows[~current]
    bars = rows[["date", *PRICES, "volume"]].reset_index(drop=True)
    bars["vwap"] = bars["transactions"] = float("nan")

    def actions(column, key, value):
        if column not in rows:
            return pd.DataFrame(columns=[key, value])
        events = rows.loc[rows[column] != 0, ["date", column]]
        return events.rename(columns={"date": key, column: value}).reset_index(drop=True)

    return bars, actions("Stock Splits", "execution_date", "ratio"), actions("Dividends", "ex_dividend_date", "cash_amount")


# 生产下载绑定同一判定时刻，注入的旧式下载器仍按 (symbol, start) 调用。
_yahoo_fetch = fetch


def _external_session(symbol, now):
    """专用传输：库清洗前校验chart；即使库吞异常，violations仍使调用失败。"""
    from curl_cffi import requests
    from .ext_sources import SourceError, parse_chart

    class GuardedSession(requests.Session):
        def __init__(self):
            super().__init__(impersonate='chrome', allow_redirects=False)
            self.violations, self.charts, self.chart_raw = [], [], []

        def request(self, *args, **kwargs):
            kwargs['allow_redirects'] = False
            try:
                response = super().request(*args, **kwargs)
                status = getattr(response, 'status_code', None)
                if status is not None:
                    self.wx_status = status
                    for attribute in ('wx_prefix', 'wx_read_failure'):
                        if hasattr(self, attribute):
                            delattr(self, attribute)
                if status is not None and status != 200:
                    try:
                        self.wx_prefix = bytes(response.content[:200]).decode('utf-8', 'replace')
                    except Exception as read_error:
                        self.wx_read_failure = f'{type(read_error).__name__}: {read_error}'
                if 300 <= response.status_code < 400:
                    error = SourceError('Yahoo重定向已拒绝')
                    self.violations.append(str(error))
                    error.wx_status = getattr(self, 'wx_status', response.status_code)
                    if hasattr(self, 'wx_prefix'):
                        error.wx_prefix = self.wx_prefix
                    if hasattr(self, 'wx_read_failure'):
                        error.wx_read_failure = self.wx_read_failure
                    raise error
                url = kwargs.get('url') or (args[1] if len(args) > 1 else '')
                if '/v8/finance/chart/' in str(url) and response.status_code == 200:
                    try:
                        raw = bytes(response.content)
                        parsed = parse_chart(raw, symbol, now)
                    except SourceError:
                        raise
                    except Exception as ex:
                        # 校验器的未预期解析异常也必须留下失败标记，不能被库吞掉后转成功。
                        raise SourceError('Yahoo原始日线校验失败') from ex
                    self.charts.append(parsed)
                    self.chart_raw.append(raw)
                return response
            except SourceError as ex:
                if str(ex) not in self.violations:
                    self.violations.append(ex if hasattr(ex, 'wx_status') else str(ex))
                raise
            except Exception as ex:
                if hasattr(self, 'wx_status'):
                    ex.wx_status = self.wx_status
                if hasattr(self, 'wx_prefix'):
                    ex.wx_prefix = self.wx_prefix
                if hasattr(self, 'wx_read_failure'):
                    ex.wx_read_failure = self.wx_read_failure
                if hasattr(ex, 'wx_status'):
                    self.violations.append(ex)
                raise

    return GuardedSession()


def _fetch_external(t, start, end, now):
    import datetime
    from zoneinfo import ZoneInfo
    import yfinance as yf
    from yfinance.data import YfData
    from .ext_sources import SourceError, checked_table

    if t not in ('^VIX', '^VIX3M'):
        raise SourceError('严格外部序列只支持VIX/VIX3M')
    now = now or datetime.datetime.now(ZoneInfo('America/New_York'))
    if now.tzinfo is None:
        raise SourceError('运行时间缺时区')
    end = end or (now.astimezone(ZoneInfo('America/New_York')).date() + datetime.timedelta(days=1))
    shared = YfData()
    # yfinance共享单例：临时会话及cookie/crumb状态均恢复，不影响后续ETF调用。
    saved = {key: getattr(shared, key) for key in ('_session', '_cookie', '_crumb', '_cookie_strategy', '_logged_in') if hasattr(shared, key)}
    session = _external_session(t, now)
    try:
        ticker = yf.Ticker(t, session=session)
        try:
            history = ticker.history(start=str(start), end=str(end), interval='1d', auto_adjust=False,
                                     actions=False, keepna=True, repair=False)
        except Exception as ex:
            for attribute in ('wx_status', 'wx_prefix', 'wx_read_failure'):
                if hasattr(session, attribute):
                    setattr(ex, attribute, getattr(session, attribute))
            if isinstance(ex, SourceError):
                raise
            error = SourceError('未取得已校验的Yahoo原始日线响应')
            for attribute in ('wx_status', 'wx_prefix', 'wx_read_failure'):
                if hasattr(session, attribute):
                    setattr(error, attribute, getattr(session, attribute))
            raise error from ex
        if session.violations:
            violation = session.violations[0]
            if isinstance(violation, Exception):
                raise violation
            error = SourceError(violation)
            for attribute in ('wx_status', 'wx_prefix', 'wx_read_failure'):
                if hasattr(session, attribute):
                    setattr(error, attribute, getattr(session, attribute))
            raise error
        if not session.charts:
            error = SourceError('未取得已校验的Yahoo原始日线响应')
            for attribute in ('wx_status', 'wx_prefix', 'wx_read_failure'):
                if hasattr(session, attribute):
                    setattr(error, attribute, getattr(session, attribute))
            raise error
        # 使用经原始响应门校验的完整日线；不采用库可能排序/去重/修复后的值。
        # history调用仍由原fetch入口/yfinance完成，原始Close在会话边界保存。
        source = session.charts[-1]
        checked_table(source)
        if history is None or history.empty:
            raise SourceError('Yahoo未返回有效历史日线')
        bars = source.rename(columns={'value': 'close'}).copy()
        bars.attrs.update(source.attrs)
        return bars, pd.DataFrame(), pd.DataFrame()
    finally:
        for key, value in saved.items():
            setattr(shared, key, value)
        session.close()


def _check_splits(splits, today):
    if len(splits):
        _validate_dates(splits, "execution_date", today)
        _check_values(splits, ["ratio"])


def unsplit(bars, splits, *, now=None):
    """按完整拆股集合还原价格和成交量，执行日自身不乘比例。"""
    _check_splits(splits, et_today(now))
    b = bars.copy()
    if len(splits):
        for col in (*PRICES, "volume"):
            b[col] = b[col].astype("float64")
        for event in splits.itertuples():
            earlier = b.date < event.execution_date
            for col in PRICES:
                b.loc[earlier, col] *= event.ratio
            b.loc[earlier, "volume"] /= event.ratio
    _check_bars(b)
    return b


def restore_dividend_units(divs, splits, *, now=None):
    """仅还原本次响应中除息日严格早于拆股日的现金金额。"""
    today = et_today(now)
    _check_splits(splits, today)
    dv = divs.copy()
    if dv.empty:
        return dv
    _validate_dates(dv, "ex_dividend_date", today)
    _check_values(dv, ["cash_amount"])
    dv["cash_amount"] = dv.cash_amount.astype("float64")
    for event in splits.itertuples():
        dv.loc[dv.ex_dividend_date < event.execution_date, "cash_amount"] *= event.ratio
    _check_values(dv, ["cash_amount"])
    return dv


def _restored_download(download, symbol, start, local):
    if download is _yahoo_fetch:
        bars, splits, divs = download(symbol, start, now=local, drop_unclosed_today=False)
    else:
        bars, splits, divs = download(symbol, start)
    if bars is None or bars.empty:
        return None
    today = local.date()
    _validate_dates(bars, "date", today)
    _check_bars(bars)
    if any(day < str(start) for day in bars.date):
        raise ValueError("雅虎日期早于请求起点")
    if splits.empty:
        splits = pd.DataFrame(columns=["execution_date", "ratio"])
    if divs.empty:
        divs = pd.DataFrame(columns=["ex_dividend_date", "cash_amount"])
    if not splits.execution_date.isin(bars.date).all() or not divs.ex_dividend_date.isin(bars.date).all():
        raise ValueError("公司行动缺少对应日线，无法确认缩放口径")
    # 即使在盘中，历史行也可能已按今天的拆股缩放。还原完才能丢弃今天的三类记录。
    raw = unsplit(bars, splits, now=local)
    cash = restore_dividend_units(divs, splits, now=local)
    if local.time() < SESSION_GATE:
        raw = raw[raw.date < str(today)]
        splits = splits[splits.execution_date < str(today)]
        cash = cash[cash.ex_dividend_date < str(today)]
    if raw.empty:
        return None
    sp = pd.DataFrame([split_row(r.execution_date, r.ratio) for r in splits.itertuples()],
                      columns=["execution_date", "split_from", "split_to"])
    dv = cash.assign(currency="USD", dividend_type="CD", source="yahoo")
    return {"aggs": raw, "splits": sp, "dividends": dv}


def split_row(execution_date, ratio):
    """Yahoo ratio new/old (2.0 = 2-for-1; 0.1 = 1-for-10) -> split_from/split_to."""
    if ratio >= 1: return {"execution_date": execution_date, "split_from": 1, "split_to": round(ratio, 6)}
    return {"execution_date": execution_date, "split_from": round(1 / ratio, 6), "split_to": 1}

def close_tol(price):
    return max(0.011, 2e-4 * abs(float(price)))


class GroupWriteError(OSError):
    """三件已经开始写入，须交给作业包装器恢复。"""


def _read_table(path, key, today):
    # 元数据及既有数字保留原始文本，比较时只转换核心数值。
    frame = pd.read_csv(path, dtype=str, keep_default_na=False)
    _validate_dates(frame, key, today)
    if not frame[key].is_monotonic_increasing:
        raise ValueError(f"{key} 未按日期递增")
    return frame


def _merge_actions(old, new, key, core):
    for frame in (old, new):
        _check_values(frame[list(core)].astype(float), core)
    overlap = old.merge(new, on=key, suffixes=("_old", "_new"))
    for col in core:
        for a, b in zip(overlap[col + "_old"], overlap[col + "_new"]):
            if not math.isclose(float(a), float(b), rel_tol=1e-6):
                raise ValueError(f"已有公司行动 {col} 与雅虎不一致")
    added = new[~new[key].isin(old[key])].sort_values(key)
    if not old.empty and not added.empty and added[key].iloc[0] <= old[key].iloc[-1]:
        raise ValueError(f"{key} 只追加新日期，不向历史插入公司行动")
    return pd.concat([old, added], ignore_index=True), added[key].tolist()


def update_group(store, ticker, symbol, log, write, *, download, now, seed=None, init_start=None,
                 overlap_days=14, headers=None):
    """逐文件选择历史来源。三表校验及序列化完成后，最后写入行情。"""
    local = et_now(now)
    targets = {kind: store / kind / f"{ticker}.csv" for kind in ("splits", "dividends", "aggs")}
    sources = targets.copy()
    if seed is not None:
        for kind, path in targets.items():
            if not path.exists():
                sources[kind] = seed / kind / path.name
    old = None
    if sources["aggs"].exists():
        old = _read_table(sources["aggs"], "date", local.date())
        if old.empty:
            raise ValueError("已有行情为空")
        _check_bars(old[[*PRICES, "volume"]].astype(float))
    if init_start is not None:
        start = init_start
    elif old is not None:
        start = _date(old.date.iloc[-1]) - dt.timedelta(days=overlap_days)
    else:
        raise ValueError("缺少可核对的历史行情")
    tables = _restored_download(download, symbol, start, local)
    if tables is None:
        log[ticker] = "雅虎无数据"
        return
    raw = tables["aggs"].sort_values("date")
    if old is None:
        tables["aggs"] = raw
        detail = f"初始化 {len(raw)} 行"
    else:
        overlap = old.merge(raw, on="date", suffixes=("_old", "_new"))
        if overlap.empty:
            log[ticker] = "中止：与已有数据没有重叠日，无法核对，未写入"
            return
        for row in overlap.itertuples():
            if abs(float(row.close_old) - row.close_new) > close_tol(row.close_old):
                log[ticker] = f"中止：重叠日 {row.date} 收盘不一致，未写入"
                return
        new = raw[raw.date > old.date.iloc[-1]]
        tables["aggs"] = pd.concat([old, new], ignore_index=True)
        detail = f"新增 {len(new)} 行，核对重叠 {len(overlap)} 天一致"
    messages = {}
    for kind, key, core in (("splits", "execution_date", ("split_from", "split_to")),
                            ("dividends", "ex_dividend_date", ("cash_amount",))):
        incoming = tables[kind]
        previous = incoming.iloc[:0]
        if sources[kind].exists():
            previous = _read_table(sources[kind], key, local.date())
        tables[kind], dates = _merge_actions(previous, incoming, key, core)
        if dates:
            messages[f"{ticker}_{kind}"] = f"新增 {len(dates)} 条（雅虎）：" + ", ".join(dates)
    contents = {}
    for kind, table in tables.items():
        if headers is not None:
            table = table.reindex(columns=headers[kind].split(","))
        contents[kind] = table.to_csv(index=False, lineterminator="\n")
    for kind, path in targets.items():
        try:
            write(path, contents[kind])
        except Exception as ex:
            raise GroupWriteError(f"{ticker} 写入 {kind} 失败（{type(ex).__name__}），停止更新") from ex
    log.update(messages)
    log[ticker] = f"至 {tables['aggs'].date.iloc[-1]}，{detail}（雅虎）"
