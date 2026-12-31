"""附注 B v3 §3 第 8 步：独立核对历史回算归档 v2。

不导入 tools/pack_history_replay.py：从源 history / build 原字节独立重算第 1–6 门的绑定关系，
再与 v1 归档、v2 归档逐行逐值（类型严格）比较。只用标准库，只读，不写任何文件。
用法：uv run python tools/verify_replay_v2.py --source-history H --source-build B --v1 V1 --v2 V2
全部通过时向标准输出打印 JSON 核对记录并以 0 退出；任一不符打印原因并以 1 退出。
"""
import argparse
import datetime
import hashlib
import json
import math
import sys

SIGNED_V1_SHA256 = 'f020517bedea8b4458825f747c44146659fd04b7aa6598c4a8efcdc5d4ccbd61'
V2_ARCHIVE_ID = 'historical-replay-20261030-v2'
CUTOFF = '2026-10-30'
V1_LAST_DAY = '2026-10-26'
FORWARD_FIRST_DAY = '2026-11-02'
ALLOWED_NEW = ['2026-10-27', '2026-10-28', '2026-10-29', '2026-10-30']
TOP = ['archive_id', 'end_date', 'kind', 'n_rows', 'rows', 'schema', 'source_generated_at_et', 'source_history_sha256', 'start_date']
FLAGS = ['W', 'W3', 'S1', 'L1', 'L2', 'L3', 'L4', 'L5', 'PU', 'SM1_state', 'SM2_state', 'SM3_state', 'SM4_state']
EVENTS = ['SM1_event', 'SM2_event', 'SM3_event', 'SM4_event']
FIELDS = sorted(['date', 'spx_close', 'n_lit', 'n_available', 'mr_A', 'mr_B'] + FLAGS + EVENTS)


class Mismatch(Exception):
    pass


def need(ok, message):
    if not ok:
        raise Mismatch(message)


def strict_load(raw, what):
    def no_constant(token):
        raise Mismatch(f'{what} 含非法数值 {token}')
    try:
        return json.loads(raw.decode('utf-8'), parse_constant=no_constant)
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise Mismatch(f'{what} 不是合法 JSON：{e}') from None


def is_day(s):
    if type(s) is not str or len(s) != 10:
        return False
    try:
        return datetime.date.fromisoformat(s).isoformat() == s
    except ValueError:
        return False


def value_ok(field, x):
    """T10 §4 类型 / 枚举 / 计数：独立写法（逐字段允许集合）。"""
    if x is None:
        return field != 'date'
    if field == 'date':
        return is_day(x)
    if field in EVENTS:
        return type(x) is str and x in {'', 'open', 'close'}
    if field in FLAGS:
        return type(x) is int and x in {0, 1}
    if field == 'spx_close':
        return type(x) in {int, float} and math.isfinite(x) and x > 0
    if field in ('n_lit', 'n_available'):
        return type(x) is int and x in range(6)
    if field in ('mr_A', 'mr_B'):
        return type(x) is int and -(2 ** 53 - 1) <= x <= 2 ** 53 - 1
    return False


def key(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False)


def verify(history_raw, build_raw, v1_raw, v2_raw):
    rec = {}
    # 第 1 步：各读一次的原字节
    rec['source_history_sha256'] = hashlib.sha256(history_raw).hexdigest()
    rec['source_build_sha256'] = hashlib.sha256(build_raw).hexdigest()
    hist, bld = strict_load(history_raw, '源 history'), strict_load(build_raw, '源 build')
    need(type(hist) is dict and type(hist.get('rows')) is list and len(hist['rows']) > 0, '源 history 结构不符')
    need(type(bld) is dict, '源 build 结构不符')
    src = hist['rows']
    need(all(type(r) is dict for r in src), '源行不是对象')
    # 第 2 步：截断前绑定
    rec['version'] = hist.get('version')
    need(type(rec['version']) is str and rec['version'] != '' and bld.get('version') == rec['version'], 'version 不一致')
    rec['payload_lines'], rec['source_rows'] = bld.get('payload_lines'), len(src)
    need(type(rec['payload_lines']) is int and rec['payload_lines'] == len(src), 'payload_lines 与源行数不符')
    tail_day = src[-1].get('date')
    rec['latest_record_date'], rec['prefix_end_date'] = bld.get('latest_record_date'), bld.get('prefix_end_date')
    need(rec['latest_record_date'] == tail_day, 'latest_record_date 与源末行不符')
    need('prefix_end_date' not in bld or rec['prefix_end_date'] == tail_day, 'prefix_end_date 与源末行不符')
    gen = bld.get('generated_at_et')
    try:
        need(type(gen) is str and datetime.datetime.fromisoformat(gen).utcoffset() is not None, '生成时间无时区')
    except ValueError:
        raise Mismatch('生成时间不合法') from None
    rec['source_generated_at_et'] = gen
    # 第 3 步：完整源日期
    days = [r.get('date') for r in src]
    need(all(is_day(d) for d in days), '源含非法日期')
    need(all(a < b for a, b in zip(days, days[1:])), '源日期重复或非升序')
    rec['source_dates_after_v1'] = [d for d in days if d > V1_LAST_DAY]
    rec['cut_dates'] = [d for d in days if d > CUTOFF]
    need(all(d >= FORWARD_FIRST_DAY for d in rec['cut_dates']), '源含截止日与 T0 之间的日期（如 10-31 / 11-01）')
    # 第 4 步：截断（只取行；字段校验按第 6 步放到新增日期门之后）
    kept = [r for r in src if r['date'] <= CUTOFF]
    # 第 5 步：v1 一致门（旧行只取白名单字段比较；缺字段记为与 v1 不同，不先做字段校验）
    rec['v1_sha256'] = hashlib.sha256(v1_raw).hexdigest()
    need(rec['v1_sha256'] == SIGNED_V1_SHA256, 'v1 归档 SHA 与签发不符')
    v1 = strict_load(v1_raw, 'v1')
    need(v1.get('end_date') == V1_LAST_DAY and v1.get('n_rows') == 707 and len(v1.get('rows', [])) == 707, 'v1 身份不符')
    head_src = [r for r in kept if r['date'] <= V1_LAST_DAY]
    rec['v1_rows_compared'] = len(head_src)
    need(len(head_src) == 707, f'截断结果 2026-10-26 及以前为 {len(head_src)} 行，不是 707')
    diff = [i for i, (r, b) in enumerate(zip(head_src, v1['rows']))
            if any(f not in r for f in FIELDS) or key({f: r[f] for f in FIELDS}) != key(b)]
    need(not diff, f'与 v1 不同的行序号 {diff[:5]}')
    head = [{f: r[f] for f in FIELDS} for r in head_src]
    # 第 6 步：新增日期门 → 新增行白名单 / 类型 / 枚举 / 计数
    tail_src = [r for r in kept if r['date'] > V1_LAST_DAY]
    rec['new_dates'] = [r['date'] for r in tail_src]
    need(all(d in ALLOWED_NEW for d in rec['new_dates']), '新增日期越出 10-27…10-30')
    need(len(kept) > 0 and kept[-1]['date'] == CUTOFF, '截断结果末行不是 2026-10-30')
    rec['missing_dates'] = [d for d in ALLOWED_NEW if d not in rec['new_dates']]
    tail = []
    for r in tail_src:
        need(all(f in r for f in FIELDS), f'源行 {r["date"]} 缺白名单字段')
        p = {f: r[f] for f in FIELDS}
        bad = [f for f in FIELDS if not value_ok(f, p[f])]
        need(not bad, f'源行 {r["date"]} 字段不合规 {bad}')
        need(p['n_lit'] is None or p['n_available'] is None or p['n_lit'] <= p['n_available'], f'源行 {r["date"]} 亮灯数大于可用数')
        tail.append(p)
    expected = head + tail
    # 产出 v2 与上述独立重算逐项相同
    v2 = strict_load(v2_raw, 'v2')
    need(type(v2) is dict and sorted(v2) == TOP, f'v2 外层键不是 9 个固定键：{sorted(v2) if type(v2) is dict else type(v2)}')
    need(sorted(v1) == TOP, 'v1 外层键异常')
    want = dict(schema='mw-historical-replay/1', kind='historical_replay', archive_id=V2_ARCHIVE_ID,
                source_history_sha256=rec['source_history_sha256'], source_generated_at_et=gen,
                start_date=expected[0]['date'], end_date=CUTOFF, n_rows=len(expected))
    for k, x in want.items():
        need(v2[k] == x and type(v2[k]) is type(x), f'v2.{k} = {v2[k]!r}，应为 {x!r}')
    need(type(v2['rows']) is list and len(v2['rows']) == len(expected), 'v2 行数不符')
    need(all(type(r) is dict and sorted(r) == FIELDS for r in v2['rows']), 'v2 行字段集合不是 23 个白名单字段')
    diff = [i for i, (a, b) in enumerate(zip(v2['rows'], expected)) if key(a) != key(b)]
    need(not diff, f'v2 与源投影不同的行序号 {diff[:5]}')
    need(v2_raw == (json.dumps(v2, ensure_ascii=False, sort_keys=True, indent=1) + '\n').encode('utf-8'), 'v2 不是固定序列化字节')
    rec.update(n_rows=len(expected), end_date=CUTOFF, v2_sha256=hashlib.sha256(v2_raw).hexdigest())
    return rec


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    for name in ('--source-history', '--source-build', '--v1', '--v2'):
        ap.add_argument(name, required=True)
    a = ap.parse_args(argv)
    raws = []
    for path in (a.source_history, a.source_build, a.v1, a.v2):
        with open(path, 'rb') as f:
            raws.append(f.read())
    try:
        rec = verify(*raws)
    except Mismatch as e:
        print('核对不通过：' + str(e))
        return 1
    print(json.dumps(rec, ensure_ascii=False, indent=1))
    return 0


if __name__ == '__main__':
    sys.exit(main())
