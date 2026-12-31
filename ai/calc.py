"""纯计算。移植自只读仓库 market_diary（提交 0097b4f），不导入该仓库：
- indicators：diary/formula.py 的 calculate（公式版本 f1，窗口与舍入规则不变）；
  两处差别：按交易日历排列，缺标普收盘的日子记缺失；输出的 ret1 用普通涨跌幅（波动计算仍用对数收益）。
- metrics、direction、threshold_rows：diary/report.py 的 metrics、direction、thresholds。
- decide：diary/observations.py 的 decide。
"""
import math
import operator

MISS = "缺失"
OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le, "=": operator.eq}
MODES = ["期间任一天", "期间每一天", "到期当天"]
ITEMS = ["SPX", "SPX_VS_MA200", "DRAWDOWN90", "VIX", "G2", "RED", "YELLOW", "WPRIME"]


def fmt(v, spec=""):
    return MISS if v is None else format(v, spec)


def _std(x):
    m = math.fsum(x) / len(x)
    return math.sqrt(math.fsum((v - m) ** 2 for v in x) / (len(x) - 1))


def indicators(days, spx, vix_by, hy):
    """days 为连续交易日（升序）；返回 {日期: 指标}。"""
    c = [spx.get(d) for d in days]
    vix = [vix_by.get(d) for d in days]
    obs = [next((d for d in reversed(days[max(0, i - 3): i]) if d in hy), None) for i in range(len(days))]
    oas = [hy.get(d) for d in obs]
    ret = [None] + [math.log(b / a) if a and b else None for a, b in zip(c, c[1:])]

    def full(x, i, k):
        return x[i - k + 1: i + 1] if i - k + 1 >= 0 and None not in x[i - k + 1: i + 1] else None

    def mean(w):
        return math.fsum(w) / len(w) if w else None

    def flag(ok, *need):
        return None if None in need else int(ok())

    out = {}
    for i, d in enumerate(days):
        ma50, ma200, old = (mean(full(c, j, k)) if j >= 0 else None for j, k in ((i, 50), (i, 200), (i - 20, 200)))
        h90, h252 = (max(w) if (w := full(c, i, k)) else None for k in (90, 252))
        rv20, rv252 = (_std(w) if (w := full(ret, i, k)) else None for k in (20, 252))
        w = [v for v in vix[i - 251: i + 1] if v is not None] if i >= 251 and vix[i] is not None else []
        w = w if len(w) >= 250 else None  # 容许窗口内最多缺 2 天
        q80 = None
        if w:
            z, p = sorted(w), 0.8 * (len(w) - 1)
            q80 = z[int(p)] + (z[int(p) + 1] - z[int(p)]) * (p - int(p))
        o60, o10 = full(oas, i, 60), full(oas, i, 10)
        reb = round(oas[i] / min(o60) - 1, 9) if o60 else None
        mom = round(oas[i] / oas[i - 20] - 1, 9) if i >= 20 and oas[i] and oas[i - 20] else None
        pull = round(max(o10) - oas[i], 9) if o10 else None
        bits = [flag(lambda: reb >= 0.15, reb), flag(lambda: mom >= 0.075, mom), flag(lambda: pull <= 0.15, pull)]
        x = c[i]
        out[d] = dict(
            spx=x, ret1=x / c[i - 1] - 1 if x and i >= 1 and c[i - 1] else None,
            ret5=x / c[i - 5] - 1 if x and i >= 5 and c[i - 5] else None,
            ret20=x / c[i - 20] - 1 if x and i >= 20 and c[i - 20] else None,
            ma50=ma50, ma200=ma200,
            drawdown90=1 - x / h90 if h90 else None,
            drawdown252=1 - x / h252 if h252 else None,
            rv_ratio=rv20 / rv252 if rv20 is not None and rv252 else None,
            vix=vix[i], vix_q80=q80, oas=oas[i], oas_date=obs[i],
            oas_reb60=reb, oas_mom20=mom, oas_pull10=pull,
            l1=flag(lambda: x < ma200, x, ma200),
            l2=flag(lambda: vix[i] > q80, vix[i], q80),
            l3=flag(lambda: rv20 > 1.5 * rv252, rv20, rv252),
            g2=0 if 0 in bits else None if None in bits else 1,
        )
    return out


def direction(old, new, old_on, on):
    if None in (old, new, old_on, on):
        return MISS
    if old_on != on:
        return "今日触发" if on else "今日解除"
    if old == new:
        return "基本不变"
    if on:
        return "接近解除" if new < old else "更深入触发区"
    return "接近触发" if new > old else "远离触发"


def metrics(r):
    """返回 [(灯, 指标名, 显示值, 触发线, 计算状态, 距离)]。"""
    ma = r.get("ma200")
    l1 = r["spx"] / ma - 1 if ma and r.get("spx") else None
    v, q = r.get("vix"), r.get("vix_q80")
    out = []

    def add(name, title, raw, spec, line, threshold, sign, flag, display=None):
        distance = (None if raw is None or threshold is None
                    else sign * (float(format(raw, spec).rstrip("%")) - threshold))
        out.append((name, title, display or fmt(raw, spec), line, flag, distance))

    add("L1", "收盘相对 200 日均线", l1, ".2%", "低于 0%", 0, -1, r.get("l1"))
    add("L2", "VIX（括号内为当日 80% 分位）", v, ".2f", "高于分位值", round(q, 2) if q else None, 1,
        r.get("l2"), f"{fmt(v, '.2f')}（{fmt(q, '.2f')}）")
    add("L3", "20 日波动 ÷ 252 日波动", r.get("rv_ratio"), ".2f", "高于 1.50", 1.5, 1, r.get("l3"))
    for key, title, th, sign, line in [
        ("oas_reb60", "利差较 60 日低点反弹", 0.15, 1, "≥15%"),
        ("oas_mom20", "利差 20 日涨幅", 0.075, 1, "≥7.5%"),
        ("oas_pull10", "利差距 10 日高点回落（百分点）", 0.15, -1, "≤0.15"),
    ]:
        x = r.get(key)
        add("G2", title, x, ".1%" if sign > 0 else ".2f", line, th * 100 if sign > 0 else th, sign,
            None if x is None else sign * (x - th) >= 0)
    return out


def threshold_rows(a, b, official_a, official_b):
    """a、b 为前一日与当日指标；official_* 为 {L1, L2, L3, G2: 正式灯值}。
    返回 (表行, 与正式灯不一致的灯)。不一致时以正式灯为准，该灯的数值与变化写缺失。"""
    bad = [name for name, key in (("L1", "l1"), ("L2", "l2"), ("L3", "l3"), ("G2", "g2"))
           if any(off.get(name) is not None and r.get(key) is not None and off[name] != r[key]
                  for r, off in ((a, official_a), (b, official_b)))]

    def lamp(x):
        return MISS if x is None else "亮" if x else "灭"

    rows = []
    for old, new in zip(metrics(a), metrics(b)):
        key, title, value, line, on, distance = new
        old_value, old_on, old_distance = old[2], old[4], old[5]
        if key != "G2":
            on, old_on = official_b.get(key), official_a.get(key)
        state = lamp(on) if key != "G2" or on is None else "满足" if on else "不满足"
        change = direction(old_distance, distance, old_on, on)
        if key == "G2":
            old_value = MISS if old_on is None else "满足" if old_on else "不满足"
            value, line = state, "—"
        if key in bad:
            old_value = value = change = MISS
            if key == "G2":
                state = MISS
        rows.append([key, title, old_value, value, line, state, change])
    ga, gb = official_a.get("G2"), official_b.get("G2")
    rows.append(["G2", "三项须同时满足", lamp(ga), lamp(gb), "三项都满足", lamp(gb), "—"])
    return rows, bad


def decide(rule, days, values, asof, shift=None):
    """days 为规则开始到到期的交易日；shift(d, n) 返回 d 之后第 n 个交易日。返回 (结论, 依据)。"""
    due = days[-1]
    if not rule["item"]:
        return ("待人工" if asof >= due else "未到期", "请按原标准核对美国市场事件")
    mode = rule["mode"]
    check = OPS[rule["op"]]
    tested, evidence, pending = [], [], False
    for d in [due] if mode == "到期当天" else days:
        if d > asof:
            continue
        x = values.get(d)
        if x is None:
            pending = True
            evidence.append(f"{d} 缺失")
            continue
        evidence.append(f"{d} {rule['item']}={x}")
        tested.append(check(x, rule["threshold"]))
    if mode == "期间任一天" and any(tested):
        result = "成立"
    elif mode == "期间每一天" and False in tested:
        result = "不成立"
    elif asof < due:
        result = "未到期"
    elif pending:
        result = "等数据" if asof < shift(due, 5) else "无法判断"
    elif not tested:
        result = "无法判断"
    else:
        result = "成立" if all(tested) else "不成立"
    return result, "；".join(evidence) or f"{days[0]} 至 {due} 尚无正式结果"
