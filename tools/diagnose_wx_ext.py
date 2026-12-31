"""附注C：外部URL只读诊断；默认模式不导入wx/fwd、不读.env、不写STORE。

入口：`uv run python tools/diagnose_wx_ext.py ...` 或 `uv run python -m tools.diagnose_wx_ext ...`（二者等价）。
--preflight 模式导入本仓库的 wx；任何下载之前先检查 STORE 的 ext/ 四个目标文件。
v10：VIX 走 CBOE（与正式运行同一组判定函数，判定时刻由 preflight(now=...) 注入，缺省为处理该序列时的 UTC 时刻）。"""
import argparse
import os
import stat
import sys
import datetime as dt
import gzip
import hashlib
import io
import json
from pathlib import Path
import time
import tempfile
import urllib
import urllib.parse
import urllib.request
import urllib.error
from urllib.error import HTTPError

URLS = {
    'VIX': 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX_History.csv',
    'VIX3M': 'https://cdn.cboe.com/api/global/us_indices/daily_prices/VIX3M_History.csv',
    'HY_OAS': 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLH0A0HYM2',
    'IG_OAS': 'https://fred.stlouisfed.org/graph/fredgraph.csv?id=BAMLC0A0CM',
}


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def probe(name, url, profile):
    if profile == 'wx_default':
        headers = {'User-Agent': 'stock-risk/1.0', 'Accept-Encoding': 'gzip'}
        timeout = 60
    else:
        headers, timeout = {'Accept': '*/*'}, 30
        if urllib.parse.urlsplit(url).hostname != 'fred.stlouisfed.org':
            headers['User-Agent'] = 'Mozilla/5.0 (market_weather R-fwd recorder)'
    result = dict(name=name, url=url, profile=profile, timeout_seconds=timeout,
                  request_headers=headers, status=None, location_host=None, error=None)
    start = time.monotonic()
    try:
        with urllib.request.build_opener(NoRedirect).open(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
            result['status'] = r.status
            raw = r.read(2_000_000)
            if raw[:2] == b'\x1f\x8b':
                raw = gzip.decompress(raw)
            result['prefix'] = raw[:200].decode('utf-8', 'replace')
    except urllib.error.HTTPError as e:
        result['status'], result['error'] = e.code, type(e).__name__
        result['location_host'] = urllib.parse.urlsplit(e.headers.get('Location', '')).hostname
        try:
            result['prefix_bytes'] = e.read(200).decode('utf-8', 'replace')
        except Exception as read_error:
            result['prefix_read_failure'] = type(read_error).__name__
    except Exception as e:
        result['error'] = type(e).__name__
    result['elapsed_seconds'] = round(time.monotonic() - start, 3)
    return result


def fetch_cboe(url):
    """v10：与正式运行相同的 CBOE 请求（wx.update.get_cboe）；返回 (正文, 证据)。"""
    from wx.update import get_cboe
    return get_cboe(url)


def fetch_source_bytes(url, timeout=30):
    from wx.update import get_fred
    text, raw, status, headers = get_fred(url, return_raw=True)
    return raw, status, headers, text


META_UNAVAILABLE = '不可得：未取得 Yahoo chart 元数据（无 200 chart 响应或结构不合规）'


def fetch_yahoo_bars(name):
    """返回 (bars, 校验后原始字节)；bars.attrs['meta_observed'] 为最后一次 chart 响应的元数据实际值。

    R9：严格会话把校验失败转成字符串粘滞标记，异常属性会丢失；因此在本次调用期间记录每次 parse_chart
    的元数据（成功取 attrs，失败取异常的 wx_meta_observed），失败时附到抛出的异常上。不改判定。"""
    from wx import ext_sources as X
    from wx import source_yahoo as Y
    captured, observed = [], []
    original_factory, original_parse = Y._external_session, X.parse_chart
    def capture_factory(symbol, now):
        session = original_factory(symbol, now)
        captured.append(session)
        return session
    def recording_parse(raw, symbol, now):
        try:
            out = original_parse(raw, symbol, now)
        except Exception as ex:
            observed.append(getattr(ex, 'wx_meta_observed', None))
            raise
        observed.append(out.attrs.get('meta_observed'))
        return out
    Y._external_session, X.parse_chart = capture_factory, recording_parse
    try:
        bars, _, _ = Y.fetch('^' + name, '2025-06-01', strict_external=True)
    except Exception as ex:
        ex.wx_meta_observed = observed[-1] if observed and observed[-1] else META_UNAVAILABLE
        raise
    finally:
        Y._external_session, X.parse_chart = original_factory, original_parse
    raw = captured[0].chart_raw[-1] if captured and captured[0].chart_raw else None
    bars = bars.rename(columns={'close': 'value'})
    bars.attrs['meta_observed'] = observed[-1] if observed and observed[-1] else META_UNAVAILABLE
    return bars, raw if isinstance(raw, bytes) else None


def _lstat_status(path):
    """返回 (状态文字, stat结果或None, 是否出错)。只做 lstat，不读不写、不创建。"""
    try:
        return None, os.lstat(path), False
    except FileNotFoundError:
        return '不存在', None, False
    except OSError as ex:
        return f'检查出错：{type(ex).__name__}', None, True


def check_store_targets(store, names):
    """v8：对实际解析出的STORE路径检查四个目标；存在（含空文件、坏文件）或检查出错都拒绝。

    返回 (是否可预演, {路径: 状态})。"""
    statuses, ok = {}, True
    ext = store / 'ext'
    for folder in (store, ext):
        text, info, failed = _lstat_status(folder)
        if info is not None:
            text = '目录' if stat.S_ISDIR(info.st_mode) else '存在但不是目录'
            failed = not stat.S_ISDIR(info.st_mode)
        statuses[str(folder)] = text
        ok = ok and not failed
    for name in names:
        path = ext / f'{name}.csv'
        text, info, failed = _lstat_status(path)
        if info is not None:
            text = '存在（空文件）' if info.st_size == 0 else f'存在（{info.st_size} 字节）'
            failed = True
        statuses[str(path)] = text
        ok = ok and not failed
    return ok, statuses


class PremiseInvalid(Exception):
    """R7/R8：预演后 STORE 复查失败（报告已写出）。继承 Exception，库调用方可用 except Exception 接住；
    命令行入口 main() 捕获后把原因打印到 stderr，退出码 1。"""


def write_report(target, report):
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('x', encoding='utf-8', newline='\n') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write('\n')


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument('--out', required=True)
    ap.add_argument('--preflight', action='store_true', help='四条外部序列完整只读预演')
    ap.add_argument('--seed-dir', help='TradingView 种子目录')
    a = ap.parse_args()
    target = Path(a.out)
    if target.exists():
        raise SystemExit('诊断回执已存在，不覆盖')
    if a.preflight:
        try:
            done = preflight(a, target)
        except PremiseInvalid as ex:
            print(f'预演未放行：{ex}', file=sys.stderr)
            raise SystemExit(1)
        if not done:
            raise SystemExit('预演拒绝运行：STORE 的 ext/ 已有目标文件或检查出错，见报告')
        return
    report = dict(started_at_utc=dt.datetime.now(dt.timezone.utc).isoformat(),
                  note='默认请求构造对照；不继承WX_USER_AGENT等环境覆盖；单轮结果不证明根因；全部请求禁止重定向', results=[])
    for name, url in URLS.items():
        for profile in ['wx_default', 'recorder_default']:
            r = probe(name, url, profile)
            report['results'].append(r)
            print(name, profile, r['status'], r['error'], r['elapsed_seconds'], flush=True)
    report['finished_at_utc'] = dt.datetime.now(dt.timezone.utc).isoformat()
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open('x', encoding='utf-8', newline='\n') as f:
        json.dump(report, f, ensure_ascii=False, indent=2)
        f.write('\n')


def preflight(args, target, now=None):
    """返回 True 表示四条序列都已预演；False 表示前置检查拒绝（已写报告，未下载）。

    now：CBOE 当日完整性的判定时刻（带时区）；缺省取处理 VIX 时的 UTC 时刻。"""
    started_at_utc = dt.datetime.now(dt.timezone.utc).isoformat()
    import wx
    from wx import config as C
    from wx import update as U
    from wx.ext_sources import (CBOE_PARSER_RULES_VERSION, FRED_PARSER_RULES_VERSION, SEED_SHA256,
                                YAHOO_PARSER_RULES_VERSION, SourceError, full_history_diff, load_baseline,
                                merge_fred, merge_vix, prepare_cboe_vix)

    seed_dir = Path(args.seed_dir) if args.seed_dir else C.SEED_TV
    store = C.STORE.resolve()
    if target.resolve() == store or store in target.resolve().parents:
        raise SystemExit('预演报告不得写入STORE')
    versions = {'fred': FRED_PARSER_RULES_VERSION, 'yahoo': YAHOO_PARSER_RULES_VERSION,
                'cboe': CBOE_PARSER_RULES_VERSION}
    report = {'started_at_utc': started_at_utc, 'read_only': True,
              'parser_rules_versions': versions,
              'seed_dir': str(seed_dir.resolve()),
              'wx_import_path': str(Path(wx.__file__).resolve().parent),
              'store_path': str(store)}
    ok, statuses = check_store_targets(store, list(C.EXT))
    report['store_targets_before'] = statuses
    if not ok:
        report.update(status='拒绝运行',
                      refusal_reason='STORE 的 ext/ 中已有目标文件（含空文件或坏文件）或检查出错；'
                                     '临时 absent.csv 只在 ext/ 为空时与正式运行等价',
                      results=[], finished_at_utc=dt.datetime.now(dt.timezone.utc).isoformat())
        write_report(target, report)
        return False
    rows = []
    for name, (url, kind, seed_name) in C.EXT.items():
        item = {'sequence': name, 'seed_sha256': SEED_SHA256[name],
                'parser_rules_version': versions[kind],
                'cutoff': '2026-09-24' if kind == 'fred' else '2026-09-25', 'status': '不可放行'}
        item['stage'] = 'baseline'
        text = None
        try:
            seed_path = seed_dir / f'{seed_name}, 1D.csv'
            with tempfile.TemporaryDirectory(prefix='wx-ext-preflight-') as scratch:
                baseline, baseline_source, seed_digest = load_baseline(name, Path(scratch) / 'absent.csv', seed_path,
                                                                        item['cutoff'])
            item.update(baseline=baseline_source, seed_sha256=seed_digest or SEED_SHA256[name],
                        baseline_date_range=[baseline.date.iloc[0], baseline.date.iloc[-1]])
            item['stage'] = 'download'
            if kind == 'fred':
                raw, http_status, headers, text = fetch_source_bytes(url)
                item['http_status'] = http_status
                item['download_raw_sha256'] = hashlib.sha256(raw).hexdigest()
                decoded = gzip.decompress(raw) if raw[:2] == b'\x1f\x8b' or (headers.get('Content-Encoding') or '').lower() == 'gzip' else raw
                item['download_decoded_sha256'] = hashlib.sha256(decoded).hexdigest()
                item['stage'] = 'parse'
                downloaded = U.parse_ext(decoded.decode('utf-8', 'replace'), kind)
                item.update(U.fred_skip_summary(baseline, downloaded))
                item['download_date_range'] = [downloaded.date.iloc[0], downloaded.date.iloc[-1]]
                item['stage'] = 'merge_gate'
                merged, stats = merge_fred(baseline, downloaded)
            elif kind == 'cboe':
                # v10：只写 CBOE 证据，不写 meta_observed；全期差异只作信息字段。
                text, evidence = fetch_cboe(url)
                item['cboe_evidence'] = evidence
                item['http_status'] = evidence['final_status']
                item['download_raw_sha256'] = evidence['download_raw_sha256']
                item['download_decoded_sha256'] = evidence.get('download_decoded_sha256')
                item['stage'] = 'parse'
                parsed = U.parse_ext(text, kind)
                item['download_date_range'] = [parsed.date.iloc[0], parsed.date.iloc[-1]]
                item['stage'] = 'session_check'
                full, window, check = prepare_cboe_vix(text, now or dt.datetime.now(dt.timezone.utc))
                item['session_check'] = check
                item['full_history_diff'] = full_history_diff(baseline, full)
                item['stage'] = 'merge_gate'
                merged, stats = merge_vix(baseline, window)
            else:
                downloaded, raw = fetch_yahoo_bars(name)
                item['meta_observed'] = downloaded.attrs.get('meta_observed', META_UNAVAILABLE)
                item['download_date_range'] = [downloaded.date.iloc[0], downloaded.date.iloc[-1]]
                item['stage'] = 'merge_gate'
                if raw is None:
                    item['download_raw_sha256'] = '不可得：wx.source_yahoo.fetch 未暴露校验后的原始响应字节'
                    item['raw_sha_unavailable_reason'] = '生产校验器返回 bars，但无原始响应字节接口'
                else:
                    item['download_raw_sha256'] = hashlib.sha256(raw).hexdigest()
                    item['download_decoded_sha256'] = hashlib.sha256(raw).hexdigest()
                merged, stats = merge_vix(baseline, downloaded)
            item.update(status='可放行', stage='complete',
                        merged_last_date=merged.date.iloc[-1], **stats)
        except Exception as ex:
            item['status'] = '不可放行'
            if hasattr(ex, 'wx_status'):
                item['http_status'] = ex.wx_status
            if hasattr(ex, 'wx_raw_sha256'):
                item['download_raw_sha256'] = ex.wx_raw_sha256
            if hasattr(ex, 'wx_download_raw_unavailable'):
                item['download_raw_sha256'] = ex.wx_download_raw_unavailable
            if hasattr(ex, 'wx_prefix_sha256'):
                item['error_body_prefix_sha256'] = ex.wx_prefix_sha256
            if hasattr(ex, 'wx_prefix'):
                item['error_body_prefix'] = ex.wx_prefix[:200]
            if hasattr(ex, 'wx_read_failure'):
                item['response_read_failure'] = ex.wx_read_failure
            if kind == 'cboe':
                if hasattr(ex, 'wx_cboe_evidence'):
                    item['cboe_evidence'] = ex.wx_cboe_evidence
                    item['http_status'] = ex.wx_cboe_evidence.get('final_status')
                    item['download_raw_sha256'] = ex.wx_cboe_evidence.get('download_raw_sha256') or '不可得：下载未成功'
                    if 'body_prefix' in ex.wx_cboe_evidence:
                        item['error_body_prefix'] = ex.wx_cboe_evidence['body_prefix'][:200]
                elif text is not None:
                    item['error_body_prefix'] = text[:200]
                if hasattr(ex, 'wx_session_check'):
                    item['session_check'] = ex.wx_session_check
            if kind == 'yahoo' and 'meta_observed' not in item and item.get('stage') == 'download':
                item['meta_observed'] = getattr(ex, 'wx_meta_observed', META_UNAVAILABLE)
            if hasattr(ex, 'wx_gate_stats'):   # R9：合并闸门失败时写出完整重叠统计
                item.update(ex.wx_gate_stats)
            item['failure'] = type(ex).__name__
            item['failure_reason'] = str(ex)[:300]
            if isinstance(ex, SourceError):
                item['failure_reason'] = str(ex)
            if item.get('stage') == 'download':
                item['download_raw_sha256'] = item.get('download_raw_sha256', '不可得：下载未成功')
        rows.append(item)
    report['results'] = rows
    # R7：预演后复查 STORE。与预演前不一致或复查出错 → 初始化前提失效，总结论强制不可放行、退出码非零。
    try:
        after = check_store_targets(store, list(C.EXT))[1]
        report['store_targets_after'] = after
        premise_reason = None if after == statuses else '预演前后 STORE 目标状态不一致：' + '；'.join(
            f'{p}：{statuses.get(p, "未登记")} → {after.get(p, "未登记")}'
            for p in sorted(set(statuses) | set(after)) if statuses.get(p) != after.get(p))
    except Exception as ex:
        report['store_targets_after'] = f'复查出错：{type(ex).__name__}'
        premise_reason = f'预演后 STORE 复查出错：{type(ex).__name__}'
    report['init_premise_valid'] = premise_reason is None
    if premise_reason is not None:
        report['init_premise_invalid_reason'] = premise_reason
    all_pass = bool(rows) and all(r['status'] == '可放行' for r in rows)
    report['overall_conclusion'] = '可放行' if all_pass and premise_reason is None else '不可放行'
    report['status'] = '已完成'
    report['finished_at_utc'] = dt.datetime.now(dt.timezone.utc).isoformat()
    write_report(target, report)
    if premise_reason is not None:
        raise PremiseInvalid(f'{premise_reason}（init_premise_valid=false），总结论不可放行，见报告')
    return True


if __name__ == '__main__':
    if not __package__:
        # 直接以脚本路径启动时，wx 从本仓库导入（导入来源写入报告）。
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    main()
