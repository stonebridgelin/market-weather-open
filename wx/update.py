"""Daily data update. Run after US close: python -m wx.update
- ETF：雅虎日线、拆股与分红，按未复权单位追加，Massive 暂停。
- VIX: CBOE 官方 VIX_History.csv（附注C v10）；VIX3M: Yahoo日线（附注C严格校验）；HY/IG OAS: FRED public CSV (no key)
Raw store is append/refresh only; the original merged folder is never modified.
Secrets are read from stock_helper/.env (MASSIVE_ADVANCED_API_KEY, MASSIVE_ADVANCED_BASE_URL) or env vars,
sent only as a request header to the configured https host, and never logged."""
import csv, datetime as dt, hashlib, http.client, io, json, os, sys, time, urllib.parse, urllib.request, urllib.error
import pandas as pd
from . import config as C

ENV_FILE = os.environ.get("WX_ENV_FILE", "")
ALLOWED_HOSTS = set(os.environ.get("WX_ALLOWED_HOSTS", "api.polygon.io,api.massive.com").split(","))
UA = os.environ.get("WX_USER_AGENT", "stock-risk/1.0")

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k): return None
OPENER = urllib.request.build_opener(NoRedirect)

def env():
    e = dict(os.environ)
    if ENV_FILE and ENV_FILE not in ("/dev/null", os.devnull) and os.path.isfile(ENV_FILE):
        try:
            with open(ENV_FILE, encoding="utf-8") as stream:
                for line in stream:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        k, v = line.split("=", 1)
                        e.setdefault(k.strip(), v.strip().strip('"').strip("'"))
        except (OSError, UnicodeError):
            raise RuntimeError("行情配置文件读取失败") from None
    return e

def get(url, headers=None, timeout=60):
    h = {"Accept-Encoding": "gzip"}
    if urllib.parse.urlsplit(url).hostname != 'fred.stlouisfed.org':
        h['User-Agent'] = UA
    h.update(headers or {})
    with OPENER.open(urllib.request.Request(url, headers=h), timeout=timeout) as r:
        b = r.read()
        if (r.headers.get("Content-Encoding") or "").lower() == "gzip" or b[:2] == b"\x1f\x8b":
            import gzip as _gz; b = _gz.decompress(b)
        return b.decode("utf-8", "replace")

def atomic_write(path, text):
    from .fs_primitives import atomic_write_text
    atomic_write_text(path, text)

class Massive:
    def __init__(self, e):
        self.key = e.get("MASSIVE_ADVANCED_API_KEY") or e.get("POLYGON_API_KEY") or e.get("MASSIVE_API_KEY")
        self.base = (e.get("MASSIVE_ADVANCED_BASE_URL") or e.get("POLYGON_BASE") or "https://api.polygon.io").rstrip("/")
        u = urllib.parse.urlparse(self.base)
        if u.scheme != "https" or u.hostname not in ALLOWED_HOSTS:
            sys.exit(f"中止：行情主机 {u.hostname} 不在允许清单 {sorted(ALLOWED_HOSTS)}")
        if not self.key: sys.exit("中止：未找到 MASSIVE_ADVANCED_API_KEY / POLYGON_API_KEY")
        hdr = e.get("MASSIVE_AUTH_HEADER", "Authorization")
        self.h = {hdr: (f"Bearer {self.key}" if hdr == "Authorization" else self.key), "Accept": "application/json"}
        print(f"行情主机：{u.hostname}（密钥只放请求头，不跟随重定向）")
    def js(self, path):
        url = path if path.startswith("http") else self.base + path
        url = self._same_host(url)
        for attempt in range(5):
            try:
                return json.loads(get(url, self.h))
            except urllib.error.HTTPError as ex:
                if ex.code in (429, 500, 502, 503, 504) and attempt < 4: time.sleep(5 * (attempt + 1)); continue
                raise
            except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException, ValueError) as ex:
                # network hiccup / read timeout: retry instead of hanging or aborting the whole run
                if attempt < 4: time.sleep(5 * (attempt + 1)); continue
                raise
    # 中转站返回的 next_url 主机不是它自己（见过 api.polygon.io）。
    # 处理：只取链接里的路径与分页游标，去掉 apiKey 参数，一律发往本实例配置的主机；
    # 绝不向链接里写的那个主机发请求，所以密钥只发往配置的主机。路径必须是行情接口路径。
    def _same_host(self, url):
        u = urllib.parse.urlsplit(url); b = urllib.parse.urlsplit(self.base)
        if u.scheme != "https": raise RuntimeError("拒绝非 https 链接")
        if not (u.path.startswith("/v1/") or u.path.startswith("/v2/") or u.path.startswith("/v3/") or u.path.startswith("/vX/")):
            raise RuntimeError(f"拒绝非行情接口路径：{u.path[:40]}")
        if u.hostname != b.hostname:
            seen = getattr(self, "_rewrite_hosts", set())
            if u.hostname not in seen:
                print(f"分页链接写的主机是 {u.hostname}，只取其中的分页游标，仍发往 {b.hostname}", flush=True)
                seen.add(u.hostname); self._rewrite_hosts = seen
        q = urllib.parse.urlencode([(k, v) for k, v in urllib.parse.parse_qsl(u.query, keep_blank_values=True) if k.lower() != "apikey"])
        return urllib.parse.urlunsplit(("https", b.netloc, u.path, q, ""))
    def paged(self, path, max_pages=5000):
        out, nxt, seen, pages = [], path, set(), 0
        while nxt:
            key = self._same_host(nxt if nxt.startswith("http") else self.base + nxt)
            if key in seen: raise RuntimeError("分页游标重复（中转站可能不支持翻页），停止")
            seen.add(key); pages += 1
            if pages > max_pages: raise RuntimeError(f"超过 {max_pages} 页，停止")
            j = self.js(nxt); res = j.get("results") or []; out += res; nxt = j.get("next_url")
            if pages % 20 == 0: print(f"  已取 {pages} 页，{len(out)} 条", flush=True)
            if nxt and not res: raise RuntimeError("中间页为空但仍有下一页，停止")
            time.sleep(0.3)
        return out

def update_etf_yahoo(t, log, now=None):
    """逐文件回退只读种子，全部核对后才写入 STORE。"""
    from . import source_yahoo as Y
    Y.update_group(C.STORE, t, t, log, atomic_write, download=Y.fetch, now=now, seed=C.SEED_MERGED)


def update_etf_massive(m, t, log):
    raise RuntimeError("Massive 未纳入 M17 校验，暂停使用")


def parse_ext(text, kind):
    if kind == "cboe":
        # v10 V9-2：CBOE VIX_History.csv 严格解析（规则版本 cboe-vix-history-v1），与预演共用。
        from .ext_sources import parse_cboe_vix
        return parse_cboe_vix(text)
    # R7：在 pandas 读入之前，用 csv 模块逐行数原始文本的字段数（pandas 会把短行补成空字段，不能依赖它）。
    # 跳过表头；全空的末尾空行允许忽略；其余任何数据行字段数 ≠ 2（短行、多出字段、中间空行）→ 整份下载判失败。
    from .ext_sources import SourceError
    lines = text.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    for number, line in enumerate(lines[1:], start=2):
        fields = next(csv.reader([line]), [])
        if len(fields) != 2:
            raise SourceError(f'FRED第{number}行字段数为{len(fields)}（应为2）：{line[:60]!r}')
    df = pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)
    # v8 修订 2：FRED 的缺失标记为 "." 或空字段（去首尾空白后为空），跳过该行；
    # 其余不能解析为正有限数的值转为 NaN，由合并门 checked_table 判失败。日期保持字符串，不排序、不去重。
    dcol = df.columns[0]; vcol = df.columns[1]
    dates = df[dcol].str.strip()
    missing = df[vcol].str.strip().isin(["", "."])
    out = pd.DataFrame({"date": dates[~missing],
                        "value": pd.to_numeric(df.loc[~missing, vcol], errors="coerce")}).reset_index(drop=True)
    raw_dates = dates.tolist()
    out.attrs.update(skipped_dates=dates[missing].tolist(),
                     raw_first_date=raw_dates[0] if raw_dates else None,
                     raw_last_date=raw_dates[-1] if raw_dates else None,
                     valid_last_date=out.date.iloc[-1] if len(out) else None)
    return out


def fred_skip_summary(old, parsed):
    """v8：跳过的行、有效末日，以及"本次下载缺失但合并保留既有值"的日期。

    R7：后者 = 基准中所有"本次有效行没有"的日期（合并规则保留全部基准日期），按相对本次原始下载
    首末日的位置分三组：before_raw_first / within_raw_range / after_raw_last，另给总数。
    下载没有任何数据行时首末日不存在，视为末尾截短到零行，全部记入 after_raw_last。只报告，不改合并规则。"""
    attrs = parsed.attrs
    first, last = attrs.get("raw_first_date"), attrs.get("raw_last_date")
    valid = set(parsed.date)
    groups = dict(before_raw_first=[], within_raw_range=[], after_raw_last=[])
    for d in old.date:
        if d in valid:
            continue
        if first is None or d > last:
            groups["after_raw_last"].append(d)
        elif d < first:
            groups["before_raw_first"].append(d)
        else:
            groups["within_raw_range"].append(d)
    skipped = list(attrs.get("skipped_dates", []))
    return dict(skipped_row_count=len(skipped), skipped_dates=skipped,
                download_valid_last_date=attrs.get("valid_last_date"),
                download_raw_first_date=first, download_raw_last_date=last,
                retained_existing_count=sum(len(v) for v in groups.values()),
                retained_existing_dates=groups)

def update_ext(name, log, now=None):
    """now：判定时刻（带时区）。只用于 CBOE VIX 的当日完整性判定；缺省取调用时刻（UTC）。"""
    url, kind, tvname = C.EXT[name]
    dst = C.STORE / "ext" / f"{name}.csv"
    if kind == 'cboe':
        return update_cboe_vix(name, dst, log, now)
    if name in ('VIX', 'VIX3M'):
        return update_vix(name, dst, log)
    skip = None
    try:
        from .ext_sources import load_baseline, merge_fred
        seed_path = C.SEED_TV / f"{tvname}, 1D.csv"
        old, baseline, _ = load_baseline(name, dst, seed_path, '2026-09-24')
        fred_text, _, _, _ = get_fred(url, return_raw=True)
        df = parse_ext(fred_text, kind)
        skip = fred_skip_summary(old, df)
        allr, stats = merge_fred(old, df)
        atomic_write(dst, allr.to_csv(index=False))
        g = skip['retained_existing_dates']
        kept = '，'.join(f"{label} {len(g[key])} 日（{'、'.join(g[key]) or '无'}）" for label, key in
                        (('原始首日前', 'before_raw_first'), ('首末日之间', 'within_raw_range'),
                         ('原始末日后', 'after_raw_last')))
        log[name] = (f"至 {allr.date.iloc[-1]}，基准={baseline}，本次下载 {len(df)} 行，"
                     f"截止日前共同日 {stats['cutoff_overlap_days']}，差异 {stats['cutoff_revision_count']} 条，"
                     f"最大绝对差 {stats['cutoff_max_difference']}（{stats['cutoff_max_difference_date']}）；"
                     f"截止日后共同日 {stats['post_cutoff_overlap_days']}，修订 {stats['post_cutoff_revision_count']} 条，"
                     f"最大绝对差 {stats['post_cutoff_max_difference']}（{stats['post_cutoff_max_difference_date']}），合计 {len(allr)} 行；"
                     f"下载有效末日 {skip['download_valid_last_date']}，跳过缺失行 {skip['skipped_row_count']} 行"
                     f"（{'、'.join(skip['skipped_dates']) or '无'}），本次缺失但保留既有值 "
                     f"共 {skip['retained_existing_count']} 日：{kept}")
    except Exception as ex:
        try:   # 失败路径不得因再次导入而抛错（ext_sources 本身导入失败时，照常记失败日志）
            from .ext_sources import SourceError
        except Exception:
            SourceError = ()
        detail = ""
        if skip is not None:
            detail = (f"；下载有效末日 {skip['download_valid_last_date']}，跳过缺失行 {skip['skipped_row_count']} 行"
                      f"（{'、'.join(skip['skipped_dates']) or '无'}）")
        if isinstance(ex, SourceError):
            detail += f"；原因：{ex}"
            stats = getattr(ex, 'wx_gate_stats', None)
            if stats:   # R9：合并闸门失败时写出截止日前/后重叠统计（只报告）
                detail += (f"；截止日前共同日 {stats['cutoff_overlap_days']}，差异 {stats['cutoff_revision_count']} 条，"
                           f"最大绝对差 {stats['cutoff_max_difference']}（{stats['cutoff_max_difference_date']}）；"
                           f"截止日后共同日 {stats['post_cutoff_overlap_days']}，修订 {stats['post_cutoff_revision_count']} 条")
        log[name] = f"下载失败（{type(ex).__name__}），使用旧数据{detail}"


def get_fred(url, *, return_raw=False):
    for attempt in range(2):
        try:
            if not return_raw:
                return get(url, {'Accept': '*/*'}, timeout=30)
            request = urllib.request.Request(url, headers={'Accept': '*/*', 'Accept-Encoding': 'gzip'})
            with OPENER.open(request, timeout=30) as response:
                status = response.status
                try:
                    raw = response.read()
                except Exception as ex:
                    ex.wx_status = status
                    ex.wx_read_failure = f'{type(ex).__name__}: {ex}'
                    raise
                headers = response.headers
                raw_sha256 = hashlib.sha256(raw).hexdigest()
                decoded = raw
                if (headers.get('Content-Encoding') or '').lower() == 'gzip' or raw[:2] == b'\x1f\x8b':
                    import gzip
                    try:
                        decoded = gzip.decompress(raw)
                    except Exception as ex:
                        ex.wx_status = status
                        ex.wx_raw_sha256 = raw_sha256
                        raise
                text = decoded.decode('utf-8', 'replace')
                return text, raw, status, headers
        except urllib.error.HTTPError as ex:
            ex.wx_status = ex.code
            ex.wx_download_raw_unavailable = '不可得：HTTP 错误，仅读取错误体前缀'
            try:
                prefix = ex.read(200)
                ex.wx_prefix = prefix.decode('utf-8', 'replace')
                ex.wx_prefix_sha256 = hashlib.sha256(prefix).hexdigest()
            except Exception as read_error:
                ex.wx_read_failure = f'{type(read_error).__name__}: {read_error}'
            if ex.code in (429, 500, 502, 503, 504) and attempt == 0:
                time.sleep(10)
                continue
            raise
        except (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException):
            if attempt == 1:
                raise
            time.sleep(10)


def update_vix(name, dst, log):
    from . import source_yahoo as Y
    from .ext_sources import SourceError, load_baseline, merge_vix
    try:
        seed_path = C.SEED_TV / f"{C.EXT[name][2]}, 1D.csv"
        old, baseline, _ = load_baseline(name, dst, seed_path, '2026-09-25')
        bars, _, _ = Y.fetch('^' + name, '2025-06-01', strict_external=True)
        new = bars[['date', 'close']].rename(columns={'close': 'value'})
        merged, report = merge_vix(old, new)
        text = merged.to_csv(index=False)
        atomic_write(dst, text)
        log[name] = (f'至 {merged.date.iloc[-1]}，基准={baseline}，来源Yahoo，下载末日 {bars.attrs.get("raw_last_date", new.date.iloc[-1])}，'
                     f'重叠 {report["overlap_days"]} 日（{report["overlap_start"]}…{report["overlap_end"]}），'
                     f'容差 {report["tolerance"]}，超差0，最大差 {report["max_difference"]}（{report["max_difference_date"]}），'
                     f'09-25及以前旧值保留')
    except Exception as ex:
        detail = f'：{ex}' if isinstance(ex, SourceError) else ''
        stats = getattr(ex, 'wx_gate_stats', None) if isinstance(ex, SourceError) else None
        if stats:
            # R9：在原因后写出重叠统计与超差日（最多 5 条）；失败前缀不变（wx_job._ext_ok 契约）。
            rows = stats['exceed_rows'][:5]
            shown = '、'.join(f"{r['date']}（基准 {r['baseline']}，下载 {r['downloaded']}，差 {r['diff']}）" for r in rows)
            more = f"，共 {stats['exceed_count']} 日" if stats['exceed_count'] > len(rows) else ''
            detail += (f"；重叠 {stats['overlap_days']} 日（{stats['overlap_start']}…{stats['overlap_end']}），"
                       f"容差 {stats['tolerance']}，超差 {stats['exceed_count']} 日，"
                       f"最大差 {stats['max_difference']}（{stats['max_difference_date']}）；"
                       f"超差日 {shown or '无'}{more}")
        log[name] = f'下载失败（{type(ex).__name__}）{detail}，使用旧数据'


# ---------------- 附注 C v10：VIX 来源为 CBOE ----------------
CBOE_REDIRECT_HOSTS = ('cdn-api.cboe.com', 'cdn.cboe.com')
REDIRECT_CODES = (301, 302, 303, 307, 308)
CBOE_TRANSPORT_ERRORS = (urllib.error.URLError, TimeoutError, ConnectionError, OSError, http.client.HTTPException)


class _CboeRetry(Exception):
    """可重试的失败（传输层或 5xx）；error 为最终要抛出的原异常。"""
    def __init__(self, error):
        super().__init__(type(error).__name__)
        self.error = error


def _utc_now():
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _cboe_attempt(url, evidence):
    """一次尝试：最多跟随 1 次重定向，下一跳发出前先校验 https 与主机；不带 wx User-Agent，30 秒超时。"""
    from .ext_sources import SourceError
    current, chain = url, evidence['redirect_chain']
    while True:
        request = urllib.request.Request(current, headers={'Accept': '*/*', 'Accept-Encoding': 'gzip'})
        if evidence['request_at_utc'] is None:
            evidence['request_at_utc'] = _utc_now()
        try:
            response = OPENER.open(request, timeout=30)
        except urllib.error.HTTPError as ex:
            evidence['received_at_utc'] = _utc_now()
            status = ex.code
            if status in REDIRECT_CODES:
                location = ex.headers.get('Location') if ex.headers is not None else None
                chain.append({'status': status, 'location': location[:200] if location else '缺省'})
                target = urllib.parse.urljoin(current, location) if location else ''
                parts = urllib.parse.urlsplit(target)
                if not location or len(chain) > 1 or parts.scheme != 'https' or parts.hostname not in CBOE_REDIRECT_HOSTS:
                    evidence.update(final_url=current, final_status=status)
                    raise SourceError(f'CBOE 重定向被拒绝：第 {len(chain)} 跳，目标 {target[:120] or "缺省"}')
                current = target
                continue
            evidence.update(final_url=current, final_status=status)
            try:
                evidence['body_prefix'] = ex.read(200).decode('utf-8', 'replace')
            except Exception as read_error:
                evidence['response_read_failure'] = f'{type(read_error).__name__}'
            error = SourceError(f'CBOE 返回 HTTP {status}')
            if 500 <= status < 600:
                raise _CboeRetry(error)
            raise error
        except CBOE_TRANSPORT_ERRORS as ex:
            evidence['transport_error'] = type(ex).__name__
            raise _CboeRetry(ex)
        with response:
            status = response.status
            last_modified = response.headers.get('Last-Modified') if response.headers is not None else None
            evidence.update(final_url=current, final_status=status,
                            last_modified=last_modified[:60] if last_modified else '缺省')
            if status != 200:
                evidence['received_at_utc'] = _utc_now()
                raise SourceError(f'CBOE 返回 HTTP {status}')
            try:
                raw = response.read()
            except CBOE_TRANSPORT_ERRORS as ex:
                evidence['transport_error'] = type(ex).__name__
                raise _CboeRetry(ex)
            evidence['received_at_utc'] = _utc_now()
            encoding = (response.headers.get('Content-Encoding') if response.headers is not None else None) or ''
        evidence.update(download_raw_sha256=hashlib.sha256(raw).hexdigest(), download_bytes=len(raw))
        decoded = raw
        if encoding.lower() == 'gzip' or raw[:2] == b'\x1f\x8b':
            import gzip
            try:
                decoded = gzip.decompress(raw)
            except Exception:
                evidence['body_prefix'] = raw[:200].decode('utf-8', 'replace')
                raise SourceError('CBOE 正文 gzip 解压失败') from None
        evidence['download_decoded_sha256'] = hashlib.sha256(decoded).hexdigest()
        try:
            return decoded.decode('utf-8'), evidence
        except UnicodeDecodeError:
            evidence['body_prefix'] = decoded[:200].decode('utf-8', 'replace')
            raise SourceError('CBOE 正文不是 UTF-8') from None


def get_cboe(url):
    """V9-1 / V10-5：返回 (正文, 证据)。传输层失败与 5xx 才重试，总共最多 2 次尝试、间隔 10 秒；
    4xx、其他非 200、重定向被拒一律直接失败。失败时证据以 wx_cboe_evidence 附在异常上。"""
    evidence = dict(start_url=url)
    for attempt in (1, 2):
        evidence.update(attempts=attempt, request_at_utc=None, received_at_utc=None, final_url=None,
                        redirect_chain=[], final_status=None, last_modified='缺省',
                        download_raw_sha256=None, download_bytes=None)
        for key in ('body_prefix', 'response_read_failure', 'transport_error', 'download_decoded_sha256'):
            evidence.pop(key, None)
        try:
            return _cboe_attempt(url, evidence)
        except _CboeRetry as retry:
            if attempt == 2:
                retry.error.wx_cboe_evidence = dict(evidence)
                raise retry.error from None
            time.sleep(10)
        except Exception as ex:
            ex.wx_cboe_evidence = dict(evidence)
            raise


def cboe_evidence_text(evidence):
    """日志中的证据字段（V10-5）。"""
    if not evidence:
        return '证据：不可得（未发出请求）'
    chain = '、'.join(f"{h['status']}→{h['location']}" for h in evidence.get('redirect_chain') or []) or '无'
    size = evidence.get('download_bytes')
    text = (f"证据：请求 {evidence.get('request_at_utc') or '无'}，接收 {evidence.get('received_at_utc') or '无'}，"
            f"起始URL {evidence.get('start_url')}，最终URL {evidence.get('final_url') or '无'}，重定向 {chain}，"
            f"最终状态 {evidence.get('final_status') or '无'}，Last-Modified {evidence.get('last_modified') or '缺省'}，"
            f"原字节SHA {evidence.get('download_raw_sha256') or '无'}（{size if size is not None else '无'} 字节），"
            f"尝试 {evidence.get('attempts', 0)} 次")
    if evidence.get('transport_error'):
        text += f"，传输错误 {evidence['transport_error']}"
    if 'body_prefix' in evidence:
        text += f"，正文前200字节 {evidence['body_prefix'][:200]!r}"
    return text


def update_cboe_vix(name, dst, log, now=None):
    """附注 C v10：VIX 只访问 CBOE。全量校验 → 当日完整性三项检查 → 截取 ≥ 2025-06-02 的窗口 → 合并门 → 一次原子写入。

    任何失败不写盘，日志以"下载失败"开头（wx_job._ext_ok 契约不变）；HTTP 200 但未更新不再请求。"""
    from .ext_sources import SourceError, load_baseline, merge_vix, prepare_cboe_vix
    now = now or dt.datetime.now(dt.timezone.utc)
    evidence = text = check = None
    try:
        seed_path = C.SEED_TV / f"{C.EXT[name][2]}, 1D.csv"
        old, baseline, _ = load_baseline(name, dst, seed_path, '2026-09-25')
        text, evidence = get_cboe(C.EXT[name][0])
        _, window, check = prepare_cboe_vix(text, now)
        merged, report = merge_vix(old, window)
        content = merged.to_csv(index=False)
        atomic_write(dst, content)
        dropped = check['dropped_unclosed_rows']
        log[name] = (f'至 {merged.date.iloc[-1]}，基准={baseline}，来源CBOE，Last-Modified {evidence["last_modified"]}，'
                     f'下载末日 {check["raw_last_date"]}，应有最新交易日 {check["expected_trading_day"]}'
                     f'（判定时刻美东 {check["now_et"]}），'
                     + (f'剔除未收盘当日行 {"、".join(dropped)}，' if dropped else '')
                     + f'合并窗口 ≥{check["window_start"]} 共 {check["window_rows"]} 行，'
                     f'重叠 {report["overlap_days"]} 日（{report["overlap_start"]}…{report["overlap_end"]}），'
                     f'容差 {report["tolerance"]}，超差0，最大差 {report["max_difference"]}（{report["max_difference_date"]}），'
                     f'09-25及以前旧值保留；{cboe_evidence_text(evidence)}')
    except Exception as ex:
        evidence = evidence or getattr(ex, 'wx_cboe_evidence', None)
        if evidence is not None and text is not None and 'body_prefix' not in evidence:
            evidence = dict(evidence, body_prefix=text[:200])
        detail = f'：{ex}' if isinstance(ex, SourceError) else ''
        check = check or (getattr(ex, 'wx_session_check', None) if isinstance(ex, SourceError) else None)
        if check:
            detail += (f"；判定时刻美东 {check['now_et']}，应有最新交易日 {check['expected_trading_day']}"
                       + (f"，剔除未收盘当日行 {'、'.join(check['dropped_unclosed_rows'])}"
                          if check.get('dropped_unclosed_rows') else ''))
        stats = getattr(ex, 'wx_gate_stats', None) if isinstance(ex, SourceError) else None
        if stats:
            # 与 R9 相同：在原因后写出重叠统计与超差日（最多 5 条）。
            rows = stats['exceed_rows'][:5]
            shown = '、'.join(f"{r['date']}（基准 {r['baseline']}，下载 {r['downloaded']}，差 {r['diff']}）" for r in rows)
            more = f"，共 {stats['exceed_count']} 日" if stats['exceed_count'] > len(rows) else ''
            detail += (f"；重叠 {stats['overlap_days']} 日（{stats['overlap_start']}…{stats['overlap_end']}），"
                       f"容差 {stats['tolerance']}，超差 {stats['exceed_count']} 日，"
                       f"最大差 {stats['max_difference']}（{stats['max_difference_date']}）；"
                       f"超差日 {shown or '无'}{more}")
        if evidence is not None:
            detail += f'；{cboe_evidence_text(evidence)}'
        log[name] = f'下载失败（{type(ex).__name__}）{detail}，使用旧数据'


def main():
    src = os.environ.get("WX_PRICE_SOURCE", "yahoo").lower()
    if src != "yahoo":
        raise SystemExit("仅支持 Yahoo。Massive 未纳入 M17 校验，暂停使用")
    from . import source_yahoo as Y
    now = Y.et_now()
    log = {"_price_source": src}
    for t in C.UNITS:
        try:
            update_etf_yahoo(t, log, now)
        except Y.GroupWriteError:
            raise
        except Exception as ex:
            log[t] = f"失败：{type(ex).__name__} {str(ex)[:80]}"
    for name in C.EXT: update_ext(name, log)
    log["_run_at"] = dt.datetime.now().isoformat(timespec="seconds")
    atomic_write(C.STORE / "update_log.json", json.dumps(log, ensure_ascii=False, indent=1))
    for k, v in log.items(): print(f"{k}: {v}")

if __name__ == "__main__":
    main()
