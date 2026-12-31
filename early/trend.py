"""P2 唯一版本。输入为按交易日排列的收盘，缺失用 None，索引从零开始。"""
from collections import Counter
from datetime import date
from fractions import Fraction as F
from statistics import median

PASS, FAIL, UNKNOWN = "通过", "失败", "不可评"


def verdict(results):
    if FAIL in results:
        return FAIL
    return UNKNOWN if UNKNOWN in results else PASS


def trend(c):
    ma = [None] * len(c)
    r = [None] * len(c)
    total, valid = 0, 0
    for i, price in enumerate(c):
        if price is not None:
            total += price
            valid += 1
        if i >= 200 and c[i-200] is not None:
            total -= c[i-200]
            valid -= 1
        if valid == 200:
            ma[i] = total / F(200)
            if i >= 219 and ma[i-20] is not None:
                r[i] = int(price < ma[i] < ma[i-20])
    return ma, r


def bottom(c, first, last):
    return min((i for i in range(first, last+1) if c[i] is not None), key=c.__getitem__)


def ledger(c):
    """先按每段自己的冻结峰检查 E10，再按开段时已知的信息合并。"""
    chains = []
    active = None
    valid = 0
    for i, price in enumerate(c):
        if price is None:
            continue
        valid += 1
        if valid < 252:
            continue
        high, peak = max((c[j], j) for j in range(i-251, i+1) if c[j] is not None)
        opened = 100 * price <= 95 * high
        if active is None:
            if not opened:
                continue
            active = high
            prev = chains[-1] if chains else None
            if prev and (peak == prev["peak"] or peak <= bottom(c, prev["peak"], i-1)):
                prev["merged"] = True
                prev["peak"] = min(peak, prev["peak"])
                prev["end"] = None
            else:
                chains.append(dict(peak=peak, start=i, e10=None, end=None, merged=False))
        current = chains[-1]
        if current["e10"] is None and price * 10 <= active * 9:
            current["e10"] = i
        if not opened:
            current["end"] = i
            active = None

    events = []
    for e in chains:
        if e["e10"] is None:
            continue
        censored = e["end"] is None
        v = bottom(c, e["peak"], len(c)-1 if censored else e["end"])
        distance = v - e["peak"]
        e.update(P=c[e["peak"]], valley=v, distance=distance, censored=censored,
                 slow=not censored and distance >= 120)
        events.append(e)
    return events


def score_event(c, r, event):
    a, v = event["peak"], event["valley"]
    e = dict(event, coverage=None, na_days=r[a:v].count(None), delay=None,
             delay_censored=None, reason=None)
    if not e["slow"]:
        e["reason"] = "右截尾" if e["censored"] else "非慢熊"
        return e
    e["delay"] = next((j-v for j in range(v, len(r)) if r[j] == 0), None)
    e["delay_censored"] = e["delay"] is None
    if None in c[a:v+1]:
        e["reason"] = "收盘缺口"
        return e
    # 逐日损失按前一日状态归属，缺失状态不获覆盖。
    loss = covered = F(0)
    for j in range(a+1, v+1):
        if c[j] < c[j-1]:
            decline = 1 - F(c[j]) / c[j-1]
            loss += decline
            if r[j-1] == 1:
                covered += decline
    e["coverage"] = covered / loss
    return e


def coverage(values):
    known = [x for x in values if x is not None]
    missing = len(values) - len(known)
    low = median(known + [F(0)] * missing) if values else None
    high = median(known + [F(1)] * missing) if values else None
    status = UNKNOWN
    if values:
        if low >= F(1, 2):
            status = PASS
        elif high < F(1, 2):
            status = FAIL
    return dict(count=len(values), gaps=missing, observed=median(known) if known else None,
                low=low, high=high, status=status)


def ratio(n, d):
    return F(n, d) if d else None


def risk(c, r, days, horizon):
    counts, hits = [0, 0], [0, 0]
    beyond = gaps = unknown = 0
    for i in days:
        if i + horizon >= len(c):
            beyond += 1
            continue
        window = c[i+1:i+1+horizon]
        if None in window:
            gaps += 1
            continue
        state = r[i]
        if state is None:
            unknown += 1
            continue
        counts[state] += 1
        hits[state] += int(10 * min(window) <= 9 * c[i])
    p0, p1 = (ratio(h, n) for h, n in zip(hits, counts))
    rr = p1 / p0 if p0 and p1 is not None else None
    result = dict(n=counts, hits=hits, p0=p0, p1=p1, rr=rr,
                  difference=None if None in (p0, p1) else p1-p0,
                  beyond=beyond, gaps=gaps, excluded=beyond+gaps, unknown=unknown)
    if horizon == 60:
        result["status"] = UNKNOWN if rr is None else PASS if rr >= F(3, 2) else FAIL
    return result


def disturbance(dates, r, days):
    years = Counter({dates[i][:4]: 0 for i in days})
    prev = None
    valid = 0
    for i, state in enumerate(r):
        if state is None:
            continue
        if i in days:
            valid += 1
            if prev == 0 and state == 1:
                years[dates[i][:4]] += 1
        prev = state
    annual = ratio(sum(years.values())*252, valid)
    return dict(years=dict(years), valid=valid, annual=annual,
                worst=[y for y in years if years[y] == max(years.values())],
                status=UNKNOWN if annual is None else PASS if annual <= 3 else FAIL)


def summary(dates, c, r, events, days, descriptive=False):
    inside = set()
    for e in events:
        stop = len(c) if e["censored"] else e["end"]+1
        inside.update(range(e["peak"], stop))
    outside = [r[i] for i in days if i not in inside and r[i] is not None]
    selected = [e for e in events if e["peak"] in days]
    slow = [e for e in selected if e["slow"]]
    y = risk(c, r, days, 60)
    cover = coverage([e["coverage"] for e in slow])
    noise = disturbance(dates, r, days)
    result = dict(y60=y, y120=risk(c, r, days, 120), coverage=cover, disturbance=noise,
                  events=len(selected), censored=sum(e["censored"] for e in selected),
                  outside=dict(n=len(outside), ones=sum(outside),
                               share=ratio(sum(outside), len(outside))),
                  delays=[dict(peak=dates[e["peak"]], days=e["delay"],
                               censored=e["delay_censored"]) for e in slow])
    if descriptive:
        for metric in (y, cover, noise):
            del metric["status"]
    else:
        result["status"] = verdict([m["status"] for m in (y, cover, noise)])
    return result


def market(name, dates, prices):
    start, end = {"spx": ("1960-09-01", "1996-12-31"),
                  "nikkei": ("1949-05-16", "2026-11-20")}[name]
    if len(dates) != len(prices) or not dates or dates != sorted(set(dates)):
        raise ValueError("交易日顺序或数量异常")
    if dates[0] < start or dates[-1] > end or any(date.fromisoformat(d).isoformat() != d for d in dates):
        raise ValueError("交易日越界")
    c = [None if x is None else F(str(x)) for x in prices]
    if any(x is not None and x <= 0 for x in c):
        raise ValueError("非法收盘")
    ma, r = trend(c)
    events = [score_event(c, r, e) for e in ledger(c)]
    metrics = summary(dates, c, r, events, range(len(c)))
    if name == "nikkei":
        days = {i for i, d in enumerate(dates) if "1989-01-01" <= d <= "2009-12-31"}
        metrics["subperiod"] = summary(dates, c, r, events, sorted(days), True)
    daily = [dict(date=d, close=c[i], ma200=ma[i], ma200_lag20=ma[i-20] if i >= 20 else None,
                  R=r[i]) for i, d in enumerate(dates)]
    for e in events:
        for key in ("peak", "start", "e10", "end", "valley"):
            if e[key] is not None:
                e[key] = dates[e[key]]
    return dict(daily=daily, events=events, metrics=metrics)


def evaluate(spx, nikkei):
    results = dict(spx=market("spx", **spx), nikkei=market("nikkei", **nikkei))
    results["status"] = verdict([m["metrics"]["status"] for m in results.values()])
    return results
