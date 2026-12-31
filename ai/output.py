"""submit_analysis 的参数结构与校验（任务卡 S19 第 6 节）。"""
import datetime as dt
import math

from web_build import build as site_rules

from . import calc
from .common import DATE_RX, dumps

ENVIRONMENT = ["改善", "转差", "没有明显变化", "无法判断"]
LEVELS = ["偏高", "中性", "偏低", "无法判断"]
DIRECTIONS = ["改善", "转差", "持平", "无法比较"]
MANUAL_RESULTS = ["已发生", "未发生", "尚无法判断"]


class Invalid(Exception):
    pass


def _str(limit, nullable=False):
    return dict(type=["string", "null"] if nullable else "string", maxLength=limit)


def _day():
    """events、watch 的日期：不合规时只删该条（见 validate），这里不让整次失败。"""
    return dict(_str(10), format="date")


def _obj(**props):
    return dict(type="object", properties=props, required=list(props), additionalProperties=False)


def _arr(item, maximum, minimum=0):
    return dict(type="array", items=item, maxItems=maximum, minItems=minimum)


_IDS = _arr(_str(20), 20)
SCHEMA = _obj(
    one_line=_str(120),       # 提示词仍要求不超过 80 字，程序上限放宽
    environment=dict(type="string", enum=ENVIRONMENT),
    risk_view=_obj(level=dict(type="string", enum=LEVELS), reasons=_arr(_str(300), 3, 1),
                   wrong_if=_arr(_str(300), 3, 1)),
    drivers=_arr(_obj(text=_str(300), source_ids=_IDS), 5),
    changes=_arr(_obj(topic=_str(40), direction=dict(type="string", enum=DIRECTIONS), text=_str(300)), 6),
    web_quotes=_arr(_obj(name=_str(80), value=_str(40), change=_str(40, True), date=_str(10), source_ids=_IDS), 10),
    review=_arr(_obj(id=_str(20), text=_str(300), result=dict(type=["string", "null"], enum=MANUAL_RESULTS + [None]),
                     source_ids=_IDS), 40),
    watch=_arr(_obj(text=_str(300), item=dict(type=["string", "null"], enum=calc.ITEMS + [None]),
                    op=dict(type=["string", "null"], enum=list(calc.OPS) + [None]),
                    threshold=dict(type=["number", "null"]), mode=dict(type="string", enum=calc.MODES),
                    start_date=_day(), due_date=_day()), 5),
    events=_arr(_obj(date=_day(), time_et=_str(20, True), name=_str(200), source_ids=_IDS), 10),
    sources=_arr(_obj(id=_str(20), title=_str(200), url=_str(500)), 20),
    gaps=_arr(_str(300), 20),
)
TOOL = dict(name="submit_analysis", description="提交最终分析结果。查完资料后调用且只调用一次。", input_schema=SCHEMA)


def _check(value, schema, path):
    kinds = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if schema.get("format") == "date":
        return
    if value is None:
        if "null" not in kinds:
            raise Invalid(f"{path} 不可为空")
        return
    kind = kinds[0]
    if kind == "object":
        if not isinstance(value, dict) or set(value) != set(schema["properties"]):
            raise Invalid(f"{path} 缺字段或多出字段")
        for k, sub in schema["properties"].items():
            _check(value[k], sub, f"{path}.{k}")
    elif kind == "array":
        if not isinstance(value, list) or not schema["minItems"] <= len(value) <= schema["maxItems"]:
            raise Invalid(f"{path} 不是数组或条数不符")
        for i, item in enumerate(value):
            _check(item, schema["items"], f"{path}[{i}]")
    elif kind == "string":
        if not isinstance(value, str) or not value.strip() or len(value) > schema.get("maxLength", 300):
            raise Invalid(f"{path} 不是非空字符串或超长")
    elif kind == "number":
        if type(value) not in (int, float) or not math.isfinite(value):
            raise Invalid(f"{path} 不是有限数字")
    if "enum" in schema and value not in schema["enum"]:
        raise Invalid(f"{path} 枚举值不符")


def _date(value, path):
    try:
        if not DATE_RX.fullmatch(value):
            raise ValueError
        dt.date.fromisoformat(value)
    except ValueError:
        raise Invalid(f"{path} 日期格式不符")


def _is_date(value):
    try:
        _date(value, "")
        return True
    except (Invalid, TypeError):
        return False


def public_problem(obj) -> str | None:
    """通用公开规则：SCAN、BANNED_IDS、FORBIDDEN_FIELDS、键名检查。命中返回简短说明（不含命中内容）。"""
    text = dumps(obj).decode("utf-8")
    if any(rx.search(text) for rx in site_rules.SCAN):
        return "公开内容扫描规则"
    if any(x in text for x in site_rules.BANNED_IDS):
        return "被禁业务标识"

    def keys(o):
        if isinstance(o, dict):
            for k, v in o.items():
                yield k
                yield from keys(v)
        elif isinstance(o, list):
            for v in o:
                yield from keys(v)

    if site_rules.FORBIDDEN_FIELDS & set(keys(obj)) or site_rules.site_key_problems("data/ai.json", obj):
        return "受保护的键名"
    return None


def validate(data, package, search_urls, cal):
    """返回可保存的正文字段；不合格抛 Invalid。"""
    _check(data, SCHEMA, "$")
    d, nxt, end = package["date"], package["next"], package["end"]

    # 来源：必须 https 且出现在本次各轮搜索结果里
    ids = [s["id"] for s in data["sources"]]
    if len(set(ids)) != len(ids):
        raise Invalid("sources 编号重复")
    sources = [s for s in data["sources"] if s["url"].startswith("https://") and s["url"] in search_urls]
    good = {s["id"] for s in sources}
    out = {k: data[k] for k in ("one_line", "environment", "risk_view", "changes")}
    removed = 0
    for key in ("drivers", "web_quotes", "events"):
        kept = []
        for item in data[key]:
            left = [i for i in item["source_ids"] if i in good]
            if left:
                kept.append(dict(item, source_ids=left))
            else:
                removed += 1
        out[key] = kept
    quotes = [q for q in out["web_quotes"] if _is_date(q["date"])]      # 只查保留下来的条目
    dated = [e for e in out["events"] if _is_date(e["date"]) and d < e["date"] <= end]
    late = len(out["events"]) - len(dated) + len(out["web_quotes"]) - len(quotes)
    out["events"], out["web_quotes"] = dated, quotes

    states = {o["id"]: o for o in package["observations"]}
    need = {i for i, o in states.items() if o["result"] not in ("未到期", "等数据")}
    got = [r["id"] for r in data["review"]]
    if len(set(got)) != len(got) or set(got) != need:
        raise Invalid("review 与本次有结论的观察编号不一一对应")
    reviews = {r["id"]: r for r in data["review"]}
    observations = []
    for ident, o in states.items():
        r = reviews.get(ident)
        manual = None
        if r:
            if o["result"] == "待人工":
                if r["result"] is None:
                    raise Invalid("待人工的观察缺 result")
                manual = r["result"]
            elif r["result"] is not None:
                raise Invalid("程序已判定的观察不得改判")
        observations.append(dict(o, note=r["text"] if r else None, manual_result=manual,
                                 source_ids=[i for i in r["source_ids"] if i in good] if r else []))
    out["observations"] = observations

    watch = []
    last = cal.shift(nxt, 4)
    for n, w in enumerate(data["watch"], 1):
        if not (_is_date(w["start_date"]) and _is_date(w["due_date"])
                and nxt <= w["start_date"] <= w["due_date"] <= last
                and w["start_date"] in cal.set and w["due_date"] in cal.set):
            late += 1
            continue
        if w["item"] is None:
            if w["op"] is not None or w["threshold"] is not None:
                raise Invalid("watch 无 item 时 op、threshold 须为 null")
        elif w["op"] is None or w["threshold"] is None:
            raise Invalid("watch 有 item 时须有 op 与 threshold")
        if w["item"] == "G2" and w["threshold"] not in (0, 1):
            raise Invalid("G2 只能按 0 或 1 判定")
        watch.append(dict(w, id=f"{d}-{n}"))
    out["watch"] = watch
    out["sources"] = sources
    out["gaps"] = list(data["gaps"])
    if removed:
        out["gaps"].append(f"有 {removed} 条因来源无法核对已删除")
    if late:
        out["gaps"].append(f"有 {late} 条因日期不合规已删除")
    problem = public_problem(out)
    if problem:
        raise Invalid(f"命中{problem}")
    return out
