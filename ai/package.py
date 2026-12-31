"""从网站已发布数据生成发给 AI 的资料包（任务卡 S19 第 4 节）。"""
import csv
import datetime as dt
import hashlib
import http.client
import json
import math
import queue
import re
import threading
import time
from pathlib import Path

from web_build.build import public_ai_day

from . import calc
from .calc import MISS, fmt
from .common import ET, ROOT, Stop, next_week_friday, read_days

ORDER = "SPY QQQ IWM SMH XLK XLF XLE XLV XLI XLY XLP XLU XLB".split()
SEED = Path(__file__).with_name("seed.csv")
PROMPT = Path(__file__).with_name("prompt.md")
FORWARD_START = "2026-11-12"  # 与前端 continuous.js 同一缺省分界
OPEN_RESULTS = ("未到期", "等数据")


def table(header, rows):
    def line(row):
        return "| " + " | ".join(str(x) for x in row) + " |"

    return "\n".join([line(header), "|" + "---|" * len(header), *(line(r) for r in rows)])


def _json(path):
    return json.loads(Path(path).read_text(encoding="utf-8"))


def load_site(source_dir):
    """读主数据并核对同一版本；行业两文件另行核对，不一致时整组按缺失。"""
    base = Path(source_dir) / "data"
    try:
        latest, history, build, disp = (_json(base / f"{n}.json")
                                        for n in ("latest", "history", "build", "wprime_display"))
        trend = _json(base / "trend_r.json") if build.get("trend_display") is True else None
        docs = [latest, history, disp] + ([trend] if trend is not None else [])
        if any(d["version"] != build["version"] for d in docs):
            raise Stop(1, "主数据不是同一发布版本")
        target = latest["row"]["date"]
        if not history["rows"] or history["rows"][-1]["date"] != target:
            raise Stop(1, "latest.json 与 history.json 最新记录日不一致")
    except Stop:
        raise
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Stop(1, f"主数据读取失败（{type(e).__name__}）")
    sectors = sectors_history = None
    try:
        s, h = _json(base / "sectors.json"), _json(base / "sectors_history.json")
        if (s["available"] is True and h["available"] is True and s["as_of"] == h["as_of"]
                and s["source_sha256"] == h["latest_sha256"]):
            sectors, sectors_history = s, h
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return dict(target=target, history=history, disp=disp, trend=trend, sectors=sectors,
                sectors_history=sectors_history)


def target_date(source_dir):
    try:
        d = _json(Path(source_dir) / "data" / "latest.json")["row"]["date"]
        if not isinstance(d, str) or len(d) != 10:
            raise ValueError
        return d
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise Stop(1, f"latest.json 读取失败（{type(e).__name__}）")


def market_series(payload_file, gaps):
    """VIX 与高收益利差：payload 中的数值按实际观测日取，更早的用 seed.csv。"""
    series = {"VIX": {}, "HY_OAS": {}}
    try:
        seed = open(SEED, encoding="utf-8", newline="")
    except FileNotFoundError:
        seed = None
    if seed is not None:
        with seed:
            for r in csv.DictReader(seed):
                series[r["series"]][r["date"]] = float(r["close"])
    public = {"VIX": {}, "HY_OAS": {}}
    try:
        for line in Path(payload_file).read_text(encoding="utf-8").splitlines():
            r = json.loads(line)
            for name, value, source in (("VIX", "vix_avail", "vix"), ("HY_OAS", "oas_avail", "oas")):
                d = (r["inputs"].get(source) or {}).get("observation_date")
                x = r.get(value)
                if d and x is not None:
                    if type(x) not in (int, float) or not math.isfinite(x) or x <= 0:
                        raise ValueError("行情数值无效")
                    public[name][d] = x
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as e:
        raise Stop(1, f"公开载荷读取失败（{type(e).__name__}）")
    for name, values in public.items():
        for d, x in sorted(values.items()):
            old = series[name].get(d)
            if name == "VIX" and old is not None and abs(old - x) > 0.02:
                gaps.append(f"{name} {d} 早期历史与公开记录相差超过 0.02，采用公开记录值 {x:.2f}。")
            series[name][d] = x
    return series


def display_series(site):
    """与前端 displayRows() 同一分界：分界日之前取 backtest_rows，分界日起取 history。"""
    disp, rows = site["disp"], site["history"]["rows"]
    split = disp.get("forward_start") or disp.get("launch_date") or FORWARD_START
    main = {r["date"]: r for r in disp["rows"]}
    spx, lamps = {}, {}
    for r in disp["backtest_rows"]:
        if r["date"] < split:
            spx[r["date"]], lamps[r["date"]] = r.get("spx_close"), r
    for r in rows:
        if r["date"] >= split:
            spx[r["date"]] = r.get("spx_close")
            lamps[r["date"]] = main.get(r["date"], {})
    spx = {d: x for d, x in spx.items() if d <= site["target"] and x is not None}
    return spx, lamps


def unit_table(site, d, p):
    s, h = site["sectors"], site["sectors_history"]
    units = {u["unit"]: u for u in s["units"]} if s else {}
    closes = {code: {r["date"]: r["close"] for r in rows} for code, rows in h["units"].items()} if h else {}
    rows = []
    for code in ORDER:
        u = units.get(code, {})
        exact = u if u.get("date") == d else {}
        c = closes.get(code, {})
        ret1 = c[d] / c[p] - 1 if c.get(d) and c.get(p) else None
        row = [code, u.get("name") or MISS, fmt(ret1, "+.1%")]
        row += [fmt(exact.get(k), "+.1%") for k in ("ret_22d", "pct_vs_ma50", "pct_vs_ma200")]
        row += [fmt(exact.get("temp_score"), "+.0f"), fmt(exact.get("temp_change_5d"), "+.0f")]
        rows.append(row)
    return ["代码", "名称", "1 日", "22 日", "相对 50 日均线", "相对 200 日均线", "温度", "温度 5 日变化"], rows


FAST_GAP = "行业数据为收盘后快版，温度当晚更新。"


def yahoo_daily(code, timeout):
    """只取公开日线，不带密钥、不跟随重定向。"""
    conn = http.client.HTTPSConnection("query1.finance.yahoo.com", timeout=timeout)
    try:
        conn.request("GET", f"/v8/finance/chart/{code}?range=1y&interval=1d&events=div%2Csplits%2CcapitalGains",
                     headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        response = conn.getresponse()
        if response.status != 200:
            raise ValueError("行情请求未成功")
        chart = json.loads(response.read(2_000_000))["chart"]
        result, = chart["result"]
        if chart.get("error") or result["meta"]["symbol"] != code:
            raise ValueError("行情代码不符")
        return result
    finally:
        conn.close()


def quick_values(result, days):
    """Yahoo Close 已按拆股调整。1 日用价格，22 日和均线按 wx 的含分红总回报指数。"""
    def date(ts):
        return dt.datetime.fromtimestamp(ts, ET).date().isoformat()

    stamps = result["timestamp"]
    prices = result["indicators"]["quote"][0]["close"]
    if len(days) != 200 or len(stamps) != len(prices) or [date(t) for t in stamps[-200:]] != days:
        raise ValueError("末日或交易日窗口不符")
    prices = prices[-200:]
    if not all(type(x) in (int, float) and math.isfinite(x) and x > 0 for x in prices):
        raise ValueError("日线价格缺失")
    cash = {}
    for kind in ("dividends", "capitalGains"):
        for event in result.get("events", {}).get(kind, {}).values():
            day, amount = date(event["date"]), event["amount"]
            if not math.isfinite(amount) or amount < 0:
                raise ValueError("分配金额无效")
            cash[day] = cash.get(day, 0) + amount
    tr = [1.0]
    for i in range(1, 200):
        tr.append(tr[-1] * (prices[i] + cash.get(days[i], 0)) / prices[i - 1])
    values = [tr[-1] / tr[-23] - 1, *(tr[-1] / (math.fsum(tr[-n:]) / n) - 1 for n in (50, 200))]
    if not all(map(math.isfinite, values)):
        raise ValueError("总回报无效")
    return [fmt(round(prices[-1], 2) / round(prices[-2], 2) - 1, "+.1%"),
            *(fmt(round(value, 4), "+.1%") for value in values)]


def quick_quotes(days, budget=60):
    """按代码隔离故障。仅主线程收集限时内得到的结果，慢请求不能拖住分析。"""
    deadline = time.monotonic() + budget
    done = queue.Queue()

    def worker(codes):
        for code in codes:
            for _ in range(2):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return
                try:
                    values = quick_values(yahoo_daily(code, min(5, remaining)), days)
                except Exception:
                    continue
                if time.monotonic() <= deadline:
                    done.put((code, values))
                break

    workers = [threading.Thread(target=worker, args=(ORDER[i::4],), daemon=True) for i in range(4)]
    for thread in workers:
        thread.start()
    for thread in workers:
        thread.join(max(0, deadline - time.monotonic()))
    results = {}
    while not done.empty():
        code, values = done.get_nowait()
        results[code] = values
    return results


def supplement(pack, cal, now):
    """analyze 放开业务锁后调用。只替换原资料包中对应的行业表、日期与缺口。"""
    d, system = pack["date"], pack["system"]
    previous = system["sector_date"]
    if previous == d:
        return None
    early = _json(ROOT / "fwd/nyse_sessions.json")["early_closes"]
    close = dt.datetime.fromisoformat(d + "T" + early.get(d, "16:00:00")).replace(tzinfo=ET)
    if now < close + dt.timedelta(minutes=15):
        return None
    values = quick_quotes(cal.between(cal.shift(d, -199), d))
    units = system["units"]
    rows = [[code, name, *values.get(code, [MISS] * 4), MISS, MISS] for code, name, *_ in units["rows"]]
    old_gap = sector_gap(previous, d)
    gap = FAST_GAP if values else sector_gap(None, d)
    sector_date = d if values else None
    gaps = [gap if item == old_gap else item for item in system["gaps"]]
    message = pack["message"].replace(table(units["columns"], units["rows"]), table(units["columns"], rows), 1)
    message = message.replace(f"；行业 {previous or MISS}；", f"；行业 {sector_date or MISS}；", 1)
    message = message.replace(old_gap, gap, 1)
    return dict(pack, message=message, system=dict(system, sector_date=sector_date, gaps=gaps,
                                                 units=dict(units, rows=rows)))


def sector_gap(day, target):
    if not day:
        return "行业数据缺失或两份行业文件不一致，行业全部写缺失。"
    return f"行业数据日期为 {day}，与记录日 {target} 不同；按精确日期取不到的写缺失。"


def observation_states(previous, days, cal, asof, values):
    """以前各次分析留下的观察：未了结的与本次刚有结论的，由程序判定。"""
    reported = {}
    for day in previous:
        for o in day.get("observations", []):
            reported[o["id"]] = o["result"]
    out = []
    for day in previous:
        for w in day.get("watch", []):
            if reported.get(w["id"]) not in (None, *OPEN_RESULTS):
                continue
            span = cal.between(w["start_date"], w["due_date"])
            if not span:
                continue
            result, evidence = calc.decide(w, span, values.get(w["item"], {}), asof, shift=cal.shift)
            out.append(dict(id=w["id"], from_date=day["date"], text=w["text"], item=w["item"], op=w["op"],
                            threshold=w["threshold"], mode=w["mode"], start_date=w["start_date"],
                            due_date=w["due_date"], result=result, evidence=evidence))
    return out


def build(cfg, cal, data_dir, target):
    site = load_site(cfg["source_dir"])
    if site["target"] != target:
        raise Stop(1, "读取期间最新记录日发生变化")
    d, p = target, cal.prev(target)
    gaps = []
    series = market_series(cfg["payload_file"], gaps)
    spx, lamps = display_series(site)
    if not spx:
        raise Stop(1, "没有标普收盘数据")
    days = cal.between(min(spx), d)
    ind = calc.indicators(days, spx, series["VIX"], series["HY_OAS"])
    empty = {}
    a, b = ind.get(p, empty), ind.get(d, empty)
    record = {r["date"]: r for r in site["history"]["rows"]}
    trend = None
    if site["trend"] is not None and not site["trend"].get("degraded"):
        trend = {r["date"]: r["r"] for r in site["trend"]["rows"]}

    def official(day):
        h, w = record.get(day, {}), lamps.get(day, {})
        return dict(L1=h.get("L1"), L2=h.get("L2"), L3=h.get("L3"), G2=w.get("g2"))

    header = ["日期", "SPX 收盘", "距 90 日高点", "红灯", "等待熄灭天数", "W′", "黄灯", "L1", "L2", "L3"]
    if trend is not None:
        header.append("长期趋势 R")
    history = []
    for n in range(-4, 1):
        day = cal.shift(d, n)
        w, off = lamps.get(day, {}), official(day)
        dd = ind.get(day, empty).get("drawdown90")
        cells = [w.get("red_display"), w.get("red_off_streak"), w.get("w_prime"), off["G2"], off["L1"], off["L2"],
                 off["L3"]] + ([trend.get(day)] if trend is not None else [])
        history.append([day, fmt(spx.get(day), ".2f"), fmt(-dd if dd is not None else None, ".1%"),
                        *(MISS if x is None else x for x in cells)])

    thresholds_header = ["灯", "指标", p, d, "触发线", "今天状态", "与前一日相比"]
    rows_a = a or dict(spx=None)
    rows_b = b or dict(spx=None)
    thresholds, bad = calc.threshold_rows(rows_a, rows_b, official(p), official(d))
    if bad:
        gaps.append(f"程序算出的 {'、'.join(bad)} 状态与正式灯不一致，以正式灯为准，该灯的离触发线写缺失。")

    today = lamps.get(d, {})
    n_lit = today.get("n_prime")
    message = (f"W′ 今天亮 {n_lit} 盏，至少 2 盏才触发。" if n_lit is not None
               else f"W′：{MISS if today.get('w_prime') is None else today['w_prime']}。")
    streak = today.get("red_off_streak")
    if today.get("red_display") == 1 and today.get("w_prime") == 0 and streak is not None:
        message += f"红灯在等待熄灭：已连续 {streak} 天未触发，再有 {3 - streak} 个交易日未触发即熄灭。"

    oas_date = b.get("oas_date")
    if oas_date and oas_date < p:
        gaps.append(f"高收益利差观测日 {oas_date}，落后超过 1 个交易日，未采用过期报价。")

    ma = fmt(b["spx"] / b["ma50"] - 1, "+.2%") if b.get("ma50") and b.get("spx") else MISS
    high = fmt(-b["drawdown252"], ".1%") if b.get("drawdown252") is not None else MISS
    other = (f"SPX 1 日 {fmt(b.get('ret1'), '+.2%')}，5 日 {fmt(b.get('ret5'), '+.2%')}，"
             f"20 日 {fmt(b.get('ret20'), '+.2%')}；相对 50 日均线 {ma}；距 252 日高点 {high}；"
             f"VIX {fmt(b.get('vix'), '.2f')}。")
    if b.get("vix") is None:
        gaps.append(f"{d} VIX 缺失。")

    units_header, units = unit_table(site, d, p)
    sector_date = site["sectors"]["as_of"] if site["sectors"] else None
    if sector_date != d:
        gaps.append(sector_gap(sector_date, d))
    if d not in spx:
        gaps.append(f"{d} 标普收盘缺失。")

    values = {
        "SPX": spx,
        "SPX_VS_MA200": {k: round((r["spx"] / r["ma200"] - 1) * 100, 10) for k, r in ind.items()
                         if r["spx"] and r["ma200"]},
        "DRAWDOWN90": {k: round(r["drawdown90"] * 100, 10) for k, r in ind.items() if r["drawdown90"] is not None},
        "VIX": series["VIX"],
    }
    for item, key in (("G2", "g2"), ("RED", "red_display"), ("YELLOW", "g2"), ("WPRIME", "w_prime")):
        values[item] = {k: r[key] for k, r in lamps.items() if r.get(key) is not None}
    previous = read_days(data_dir, d)
    for day in previous:
        day["watch"] = [w for w in day.get("watch", []) if w.get("item") != "HY_OAS"]
        public_ai_day(day)
    observations = observation_states(previous, days, cal, d, values)

    last = previous[-1] if previous else None
    prev_ai = None
    last_text = "无"
    if last:
        is_prev = last["date"] == p
        prev_ai = dict(date=last["date"], is_previous_session=is_prev, one_line=last["one_line"],
                       risk_view=last["risk_view"])
        rv = last["risk_view"]
        quotes = "\n".join(f"- {q['name']} {q['value']}（{q['change'] or '变化未记录'}，{q['date']}）"
                           for q in last.get("web_quotes", [])) or "无"
        last_text = (f"日期：{last['date']}（{'上一交易日' if is_prev else '不是上一交易日，上一交易日没有分析'}）\n"
                     f"一句话：{last['one_line']}\n环境：{last['environment']}\n"
                     f"AI 看法：{rv['level']}；理由：{'；'.join(rv['reasons'])}；"
                     f"什么情况说明看错了：{'；'.join(rv['wrong_if'])}\n当时网上查到的行情：\n{quotes}")

    review_ids = [o["id"] for o in observations if o["result"] not in OPEN_RESULTS]
    obs_text = "\n".join(
        f"- id {o['id']}（{o['from_date']} 提出）：{o['text']}｜{o['mode']}，{o['start_date']} 至 {o['due_date']}｜"
        f"程序结论：{o['result']}｜依据：{o['evidence']}" for o in observations) or "无"

    next_days = [cal.shift(d, n) for n in range(1, 6)]
    end = next_week_friday(d)
    gap_text = "\n".join(gaps) or "无"
    system_text = "\n\n".join([
        f"### 数据日期\n系统最新记录日 {d}；行业 {sector_date or MISS}；高收益利差实际观测日 {oas_date or MISS}"
        "（系统用前一交易日的值，缺值时沿用更早的）。",
        "### 最近 5 个交易日\n" + table(header, history),
        "### 离触发线\n" + table(thresholds_header, thresholds),
        message,
        "### 其他变量\n" + other,
        "### 市场与行业\n" + table(units_header, units),
        "### 数据缺口\n" + gap_text,
    ])
    prompt_bytes = PROMPT.read_bytes()
    text = prompt_bytes.decode("utf-8").split("-->", 1)[1].lstrip()
    fill = dict(TODAY=d, PREV=p, NEXT=next_days[0], NEXT5="、".join(next_days), END=end,
                REVIEW_IDS="、".join(review_ids) or "无", SYSTEM=system_text, LAST=last_text, OPEN=obs_text)
    # 单遍替换：填入的内容里即使有花括号占位也不会再展开
    text = re.sub(r"\{(TODAY|PREV|NEXT|NEXT5|END|REVIEW_IDS|SYSTEM|LAST|OPEN)\}", lambda m: fill[m[1]], text)

    lamp_values = [dict(name=name, value=value) for name, value in (
        ("红灯", today.get("red_display")), ("黄灯", today.get("g2")), ("W′", today.get("w_prime")),
        ("L1", official(d)["L1"]), ("L2", official(d)["L2"]), ("L3", official(d)["L3"]))]
    return dict(
        schema="mw-ai-package/1", date=d, prev=p, next=next_days[0], end=end, message=text,
        prompt_sha256=hashlib.sha256(prompt_bytes).hexdigest(),
        lamps=lamp_values, spx_close=spx.get(d), prev_ai=prev_ai, observations=observations,
        system=dict(record_date=d, sector_date=sector_date, oas_date=oas_date,
                    history=dict(columns=header, rows=[[str(x) for x in r] for r in history]),
                    thresholds=dict(columns=thresholds_header, rows=[[str(x) for x in r] for r in thresholds]),
                    note=message, other=other,
                    units=dict(columns=units_header, rows=[[str(x) for x in r] for r in units]),
                    gaps=gaps),
    )
