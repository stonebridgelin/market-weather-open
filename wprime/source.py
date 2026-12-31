"""源载荷（记录器当日载荷，只读）与源资格（设计 §4）。

- 主记录只绑定源载荷哈希与计算版本，不含源资格。源资格在评价/运行报告时由冻结版
  `fwd.ontime.evaluate_on_time` 推导（完整公开日清单历史 + 评价时的合格令牌）。
- 唯一正向入口：R-fwd 核验结果中该日的**日期与 payload_hash 同时**等于 W′ 行（或暖机记录）绑定的
  source_payload_hash，且 on_time is True → `src_ontime`；其他任何结果一律 `src_ineligible`，原样保留 R-fwd 原因。
- 无法取得公开日清单历史（day_list 为 None）时只能出运维初判，不得产出评价资格。
"""
from __future__ import annotations
import json
from fwd import payload as PL
from fwd.config import sha256_bytes

SRC_ONTIME = "src_ontime"
SRC_INELIGIBLE = "src_ineligible"

# 报告归组（只用于报告，不影响资格）；按顺序取第一个命中的组
GROUPS = [
    ("源载荷哈希不符", ("源载荷哈希不符",)),
    ("无载荷", ("无源载荷", "本地载荷缺失")),
    ("链断", ("链不可信",)),
    ("冲突", ("冲突",)),
    ("补写", ("补写",)),
    ("输入迟到", ("输入截止之后", "取得晚于", "晚于 18:00", "读取在输入截止之后")),
    ("日清单缺失", ("日清单缺该日", "日清单首次出现", "日清单的 payload_hash")),
    ("校时失败", ("校时", "时钟", "单调")),
    ("无合格令牌", ("没有合格令牌", "令牌证据不足", "没有存证摘要", "存证摘要中的 payload_hash")),
]


def load_payloads(fwd_data_dir: str) -> dict:
    """{date: dict(payload, hash, line)}；line 为 1 起的行号。末行不完整时 fwd 抛 ChainError（不处理）。"""
    out = {}
    for i, l in enumerate(PL.read_lines(fwd_data_dir)):
        p = json.loads(l)
        out.setdefault(p["date"], dict(payload=p, hash=sha256_bytes(l), line=i + 1))
    return out


def group_of(reasons: list[str]) -> str:
    for g, keys in GROUPS:
        if any(k in r for r in reasons for k in keys):
            return g
    return "其他"


def classify(rfwd_results: list[dict] | None, date: str, bound_hash: str | None) -> dict:
    """rfwd_results：fwd.ontime.evaluate_on_time 的完整输出（以完整日清单历史调用）；None = 无法取得公开历史。"""
    if rfwd_results is None:
        return dict(date=date, eligibility=None, group=None,
                    reasons=["无法取得公开日清单历史：只能出运维初判，不产出评价资格"], rfwd_reasons=[])
    if bound_hash is None:
        return dict(date=date, eligibility=SRC_INELIGIBLE, group="无载荷", reasons=["无源载荷"], rfwd_reasons=[])
    mine = [r for r in rfwd_results if r["date"] == date]
    if not mine:
        return dict(date=date, eligibility=SRC_INELIGIBLE, group="无载荷", reasons=["R-fwd 核验结果中无该日"],
                     rfwd_reasons=[])
    hit = [r for r in mine if r["payload_hash"] == bound_hash]
    if not hit:
        rr = [x for r in mine for x in r["reasons"]]
        return dict(date=date, eligibility=SRC_INELIGIBLE, group="源载荷哈希不符", reasons=["源载荷哈希不符"] + rr,
                    rfwd_reasons=rr)
    r = hit[0]
    if r["on_time"] is True and not r["reasons"]:
        return dict(date=date, eligibility=SRC_ONTIME, group=None, reasons=[], rfwd_reasons=[])
    rr = list(r["reasons"]) or ["R-fwd 未判按时（无原因）"]
    return dict(date=date, eligibility=SRC_INELIGIBLE, group=group_of(rr), reasons=rr, rfwd_reasons=list(r["reasons"]))


def rfwd_results(fwd_data_dir: str, P: dict, day_list: dict | None, roots: dict, inter: dict,
                 compromised: dict | None = None) -> list[dict] | None:
    """只读调用冻结版 R-fwd 按时判定。day_list = fwd.publish.day_list_history(...)；None → 返回 None（只出初判）。"""
    if day_list is None:
        return None
    from fwd import ontime
    return ontime.evaluate_on_time(fwd_data_dir, P, day_list, roots, inter, compromised)


def prelim(fwd_data_dir: str, P: dict, roots: dict, inter: dict, compromised: dict | None = None) -> dict:
    """运维初判（不读日清单；仅供查看，不进入任何评价）：{date: dict(payload_hash, on_time, reasons)}。"""
    from fwd import ontime
    return {r["date"]: dict(payload_hash=r["payload_hash"], on_time=r["on_time"], reasons=r["reasons"])
            for r in ontime.evaluate_on_time(fwd_data_dir, P, None, roots, inter, compromised)}
