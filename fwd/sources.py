"""前瞻期取数（设计 4.4；8.8 按设计补充 C3）：Yahoo ^GSPC、Yahoo ^VIX 日收盘（Close，非调整）、
FRED BAMLH0A0HYM2；CBOE VIX_History.csv 只用于解析 8.8 之前的历史快照。
只做 HTTP GET 与解析；重试、截止与冻结由 daily.py 负责。
网络调用通过可注入的 http_get(url, timeout) -> (status, headers: dict, body: bytes)。

解析一律经 parse_body(kind, body, source)：来源必须显式传入（C3 第 5 节），Yahoo 按来源核对代码；
vix 在解析层逐条柱执行收盘门槛（C3 第 4 节），因此实时取数、bootstrap 与从磁盘重解析得到同一序列。"""
from __future__ import annotations
import csv, io, json, math, datetime as dt
import numpy as np
import pandas as pd
from .timeutil import ET

UA = "Mozilla/5.0 (market_weather R-fwd recorder)"
# 上线验收实测（2026-10-26，用户电脑）：FRED 对带 Mozilla/浏览器 User-Agent 的请求持续 60 秒无响应，
# 不设 User-Agent 头（urllib 默认）0.9 秒返回。对这些主机不发送自定义 User-Agent。
# 2026-12-24 线上实测：http.client 不会像 urllib 那样自动补默认标识，完全不带 User-Agent 时 FRED 同样不响应；
# 因此对这些主机明确发送 urllib 的默认标识（与 M13-F 之前实际发出的相同）。
NO_UA_HOSTS = {"fred.stlouisfed.org"}
DEFAULT_UA = "Python-urllib/3.12"


class SourceError(RuntimeError):
    """取到的内容日期、单位或字段不对：按设计停止该输入（不猜测）。"""


def urllib_get(url: str, timeout: float = 30, *, _allow=None, _ssl_context=None):
    """直接请求 HTTPS，不自动跳转。首址限登记主机，最多同主机同端口跳转一次。"""
    import http.client
    import time
    from urllib.parse import urljoin, urlsplit
    from .config import load_params

    allowed = (_allow if _allow is not None else
               {urlsplit(s["url"]).hostname for s in load_params()["sources"].values()})
    deadline = time.monotonic() + timeout
    limit = 16 * 1024 * 1024
    origin = None
    try:
        for hop in range(2):
            if not url or any(ord(c) <= 32 or ord(c) == 127 or c in "#\\" for c in url):
                raise SourceError("取数地址非法")
            if hop:
                url = urljoin(previous, url)
            target = urlsplit(url)
            if (target.scheme != "https" or not target.hostname or target.hostname not in allowed
                    or target.username is not None or target.port == 0 or target.netloc.endswith(":")):
                raise SourceError("取数地址未获准")
            endpoint = target.hostname, target.port or 443
            if origin is not None and origin != endpoint:
                raise SourceError("取数跳转目标未获准")
            origin = endpoint
            headers = {"Accept": "*/*", "User-Agent": DEFAULT_UA if target.hostname in NO_UA_HOSTS else UA}
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise SourceError("取数超时")
            conn = http.client.HTTPSConnection(*endpoint, timeout=remaining, context=_ssl_context)
            try:
                path = (target.path or "/") + ("?" + target.query if target.query else "")
                conn.request("GET", path, headers=headers)
                with conn.getresponse() as response:
                    if response.status in (301, 302, 303, 307, 308):
                        locations = response.headers.get_all("Location", [])
                        if hop or len(locations) != 1:
                            raise SourceError("取数跳转不合规")
                        previous, url = url, locations[0]
                        continue
                    if not 200 <= response.status < 300:
                        raise SourceError("取数响应状态异常")
                    body = response.read(limit + 1)
                    if len(body) > limit:
                        raise SourceError("取数响应超过上限")
                    if response.length:
                        raise SourceError("取数响应不完整")
                    return response.status, {k.lower(): v for k, v in response.headers.items()}, body
            finally:
                conn.close()
    except (OSError, ValueError, http.client.HTTPException):
        raise SourceError("取数连接或地址异常") from None


YAHOO_SYMBOL = {"spx": "^GSPC", "vix": "^VIX"}       # 与 fwd_params.json 的 sources.*.symbol 一致


def _num(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x)


def parse_yahoo(body: bytes, source: str) -> pd.Series:
    """Yahoo chart 日线。source 必须显式给出（spx / vix），据此核对代码；vix 另按 C3 第 4 节过滤。"""
    if source not in YAHOO_SYMBOL:
        raise ValueError(f"Yahoo 解析须显式给出来源（spx 或 vix），得到 {source!r}")
    if not body:
        raise SourceError("Yahoo 无原文")
    try:
        data = json.loads(body.decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        raise SourceError("Yahoo JSON 无法解析") from exc
    chart = data.get("chart") if isinstance(data, dict) else None
    results = chart.get("result") if isinstance(chart, dict) else None
    if not isinstance(results, list) or not results or not isinstance(results[0], dict):
        raise SourceError("Yahoo 结果结构不符")
    r = results[0]
    meta = r.get("meta")
    if not isinstance(meta, dict) or meta.get("symbol") != YAHOO_SYMBOL[source]:
        raise SourceError(f"Yahoo 代码不符：期望 {YAHOO_SYMBOL[source]}（{source}）")
    if meta.get("currency") not in (None, "USD"):
        raise SourceError("Yahoo 币种不符")
    ts = r.get("timestamp")
    indicators = r.get("indicators")
    quotes = indicators.get("quote") if isinstance(indicators, dict) else None
    if not isinstance(quotes, list) or not quotes or not isinstance(quotes[0], dict):
        raise SourceError("Yahoo quote 结构不符")
    close = quotes[0].get("close")
    if not isinstance(ts, list) or not isinstance(close, list) or len(close) != len(ts):
        raise SourceError("Yahoo 时间与收盘须为等长数组")
    try:
        if source == "vix":
            return _vix_bars(ts, close, meta)
        seen = {}
        out = {}
        for t, c in zip(ts, close):
            if not _num(t) or (c is not None and not _num(c)):
                raise SourceError("Yahoo SPX 时间戳或收盘不合法")
            day = _et_of(int(t)).date()
            if t in seen and seen[t] != c:
                raise SourceError("Yahoo SPX 同一时间戳收盘冲突")
            seen[t] = c
            # 同值重复仍占原序位置，不能按时间排序或先去重。
            if c is not None:
                out[pd.Timestamp(day)] = float(c)
        return pd.Series(out, dtype=float).sort_index()
    except (OverflowError, ValueError) as exc:
        raise SourceError("Yahoo 时间或数值无法转换") from exc


def _et_of(t) -> dt.datetime:
    try:
        return dt.datetime.fromtimestamp(t, tz=dt.timezone.utc).astimezone(ET)
    except (OverflowError, OSError, ValueError) as e:
        raise SourceError(f"Yahoo 时间值超出可转换范围：{t}（{e}）")


def _vix_bars(ts: list, close: list, meta: dict) -> pd.Series:
    """C3 第 4 节第 2、3 条：rmt 合法性、条柱显式升序、同时间戳冲突、同日取最晚、最晚为空剔除、收盘门槛。"""
    from .cal import vix_gate_et, check_covered, CalendarError
    rmt = meta.get("regularMarketTime")
    if not _num(rmt):
        raise SourceError(f"Yahoo ^VIX 的 regularMarketTime 缺失或不是有限数值：{rmt!r}")
    rmt_et = _et_of(rmt)
    try:                                           # 8.8.1（R1-I02，发起人确认）：rmt 所在日超出冻结日历覆盖 → 整份不合格，
        check_covered(rmt_et.date())               # 先于逐条柱处理（即使响应只含覆盖范围内的历史条柱）
    except CalendarError as e:
        raise SourceError(f"Yahoo ^VIX 的 regularMarketTime 所在日无法用冻结日历判断：{e}")
    seen: dict = {}
    for t, c in zip(ts, close):
        if not _num(t):
            raise SourceError(f"Yahoo ^VIX 时间戳不合法：{t!r}")
        if c is not None and not _num(c):
            raise SourceError(f"Yahoo ^VIX 收盘不是有限数值：{c!r}")
        if t in seen and seen[t] != c:
            raise SourceError(f"Yahoo ^VIX 同一时间戳 {t} 有不同收盘（{seen[t]!r} / {c!r}），整份不采用")
        seen[t] = c
    by_day: dict = {}
    for t in sorted(seen):                         # 显式按时间戳数值升序，不依赖数组顺序
        by_day[_et_of(t).date()] = seen[t]         # 同一美东日期取时间最晚的一条
    rday = rmt_et.date()
    out = {}
    for day, c in by_day.items():
        if c is None:                              # 最晚一条为空 → 该日剔除，不回退到较早的值
            continue
        if day < rday:
            out[pd.Timestamp(day)] = float(c)
        elif day == rday:
            try:
                gate = vix_gate_et(day)
            except CalendarError as e:
                raise SourceError(f"Yahoo ^VIX {day} 无法确定收盘门槛：{e}")
            if rmt_et >= gate:
                out[pd.Timestamp(day)] = float(c)
        # day > rday：尚未取得，剔除
    return pd.Series(out, dtype=float).sort_index()


def parse_cboe(body: bytes) -> pd.Series:
    try:
        rows = csv.reader(io.StringIO(body.decode("utf-8-sig"), newline=""), strict=True)
        head = [h.strip().upper() for h in next(rows, [])]
        if head.count("DATE") != 1 or head.count("CLOSE") != 1:
            raise SourceError("CBOE 字段不符")
        di, ci = head.index("DATE"), head.index("CLOSE")
        out = {}
        for row in rows:
            if len(row) != len(head) or any("\n" in x or "\r" in x for x in row):
                raise SourceError("CBOE 行结构不符")
            day = pd.Timestamp(dt.datetime.strptime(row[di].strip(), "%m/%d/%Y").date())
            raw = row[ci].strip()
            value = float(raw) if raw else None
            if value is not None and not math.isfinite(value):
                raise SourceError("CBOE 收盘非有限")
            if day in out and out[day] != value:
                raise SourceError("CBOE 同日收盘冲突")
            out[day] = value
        return pd.Series({k: v for k, v in out.items() if v is not None}, dtype=float).sort_index()
    except (csv.Error, ValueError, OverflowError) as exc:
        raise SourceError("CBOE 编码、CSV、日期或数值不合法") from exc


def parse_fred(body: bytes, series_id: str = "BAMLH0A0HYM2") -> pd.Series:
    import re
    if not body:
        raise SourceError("FRED 无原文")
    try:
        lines = io.StringIO(body.decode("utf-8-sig"), newline="").readlines()
        while lines and not lines[-1].strip():
            lines.pop()
        rows = csv.reader(lines, strict=True)
        header = next(rows, [])
        if len(header) != 2 or any("\n" in h or "\r" in h for h in header):
            raise SourceError("FRED 表头缺失或列数不符")
        head = [h.strip() for h in header]
        if len(set(head)) != 2 or series_id not in head:
            raise SourceError("FRED 表头重名或缺目标序列")
        vi = head.index(series_id)
        di = 1 - vi
        if head[di].lower() not in ("observation_date", "date"):
            raise SourceError("FRED 日期列不符")
        seen = {}
        for row in rows:
            if len(row) != 2 or any("\n" in x or "\r" in x for x in row):
                raise SourceError("FRED 行结构不符")
            date = row[di].strip()
            if not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", date):
                raise SourceError("FRED 日期格式不符")
            day = pd.Timestamp(dt.date.fromisoformat(date))
            raw = row[vi].strip()
            value = None if raw in ("", ".") else float(raw)
            if value is not None and not math.isfinite(value):
                raise SourceError("FRED 非有限数值")
            if day in seen and seen[day] != value:
                raise SourceError(f"FRED {date} 观测冲突")
            seen[day] = value
        out = {k: v for k, v in seen.items() if v is not None}
        if not out:
            raise SourceError("FRED 没有有效观测")
        return pd.Series(out, dtype=float).sort_index()
    except (csv.Error, ValueError, OverflowError) as exc:
        raise SourceError("FRED 编码、CSV、日期或数值不合法") from exc


PARSERS = {"yahoo_chart": parse_yahoo, "cboe_csv": parse_cboe, "fred_csv": parse_fred}


def parse_body(kind: str, body: bytes, source: str) -> pd.Series:
    """唯一解析入口：按快照登记的 kind 选解析器，来源必须显式给出（未给 → ValueError）。"""
    if not source:
        raise ValueError("解析须显式给出来源（spx / vix / oas）")
    if kind == "yahoo_chart":
        return parse_yahoo(body, source)
    if kind not in PARSERS:
        raise SourceError(f"未知的快照格式 {kind}")
    return PARSERS[kind](body)
EXT = {"yahoo_chart": "json", "cboe_csv": "csv", "fred_csv": "csv"}


def sanity(name: str, s: pd.Series, since=None):
    """单位粗查：防止字段或单位错位（例如把成交量或百分数读成收盘）。
    检查种子截止日（since）之后的**全部**观测，而不只最后一行（Gemini-I3）：这些日期的首次取值一经采用即不再更改，
    任一个非有限或超出范围，整份响应不合格（按取数失败处理，继续重试）。未给 since 时检查全部观测。"""
    if s.empty:
        raise SourceError(f"{name} 没有有效观测")
    lim = {"spx": (500, 50000), "vix": (5, 150), "oas": (0.5, 30)}[name]
    sub = s if since is None else s[s.index > pd.Timestamp(since)]
    if sub.empty:
        raise SourceError(f"{name} 种子截止日后没有有效观测")
    v = pd.to_numeric(sub, errors="coerce")
    bad = v[~(np.isfinite(v) & (v >= lim[0]) & (v <= lim[1]))]
    if len(bad):
        raise SourceError(f"{name} 有 {len(bad)} 个观测超出合理范围 {lim}（首个 {bad.index[0].date()} = {sub.loc[bad.index[0]]}），"
                          f"疑似单位或字段错误")
