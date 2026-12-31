"""T05 阶段 1：池文件登记与状态规则（设计 v1.4 第 2 节；第 7 节第 1、9、10、11 项）。

- 池文件原字节哈希由本文件独立计算（hashlib），与签发登记值、stocks/config.py 常量逐字比较。
- 状态规则的期望值按设计第 2 节两条规则在测试里直接写出，不调用被测函数求期望（CLAUDE.md 第 7 条）。
"""
import csv
import hashlib
import io
from pathlib import Path

import pytest

from stocks import config as C
from stocks import universe as U

REPO = Path(__file__).resolve().parents[1]
POOL = REPO / "stocks" / "universe_v1.csv"
CA = REPO / "stocks" / "corporate_actions.csv"
SIGNED_SHA = "6e0178ed0373787a9af4212de4acbd5596c967cd97fb5c98c71cc23c14ec587f"     # reviews/T05/签发.md
TABLE = [("信息技术", "XLK"), ("金融", "XLF"), ("医疗保健", "XLV"), ("可选消费", "XLY"), ("工业", "XLI"),
         ("必需消费", "XLP"), ("能源", "XLE"), ("公用事业", "XLU"), ("原材料", "XLB"), ("通信服务", None),
         ("房地产", None)]                                                          # 设计第 2 节表，逐字抄录
HEADER = "ticker,name,gics_sector,sector_etf,added_date,status,status_date,approval_ref"


def raw_rows():
    return list(csv.DictReader(io.StringIO(POOL.read_bytes().decode("utf-8"), newline="")))


def pool_bytes(rows):
    lines = [HEADER] + [",".join(r) for r in rows]
    return ("\n".join(lines) + "\n").encode("utf-8")


ROW = ["AAA", "Alpha Inc.", "信息技术", "XLK", "2026-10-31", "active", "2026-10-31", "docs/x.md"]


def row(**kw):
    r = dict(zip(HEADER.split(","), ROW))
    r.update(kw)
    return [r[k] for k in HEADER.split(",")]


# ================================================================ 7.1 池文件登记哈希核对
def test_7_1_pool_file_hash_equals_signed_value():
    assert hashlib.sha256(POOL.read_bytes()).hexdigest() == SIGNED_SHA
    assert C.UNIVERSE_SHA256 == SIGNED_SHA
    assert len(C.UNIVERSE_SHA256) == 64                    # 修复 2（Gemini W1 I01）：登记哈希长度
    assert C.UNIVERSE_REL == "stocks/universe_v1.csv" and C.UNIVERSE_VERSION == "v1"


def test_7_1_pool_file_bytes_utf8_lf_101_rows():
    b = POOL.read_bytes()
    assert b"\r" not in b and b.endswith(b"\n") and not b.startswith(b"\xef\xbb\xbf")
    assert b.decode("utf-8").splitlines()[0] == HEADER
    assert len(raw_rows()) == 101


def test_2_tickers_unique_and_table_mapping():
    rows = raw_rows()
    tickers = [r["ticker"] for r in rows]
    assert len(set(tickers)) == len(tickers) == 101
    table = dict(TABLE)
    for r in rows:
        assert r["gics_sector"] in table, r
        etf = table[r["gics_sector"]]
        assert r["sector_etf"] == (etf if etf else "null"), r
        assert r["status"] in ("active", "delisted")
        if r["status"] == "active":
            assert r["status_date"] == r["added_date"], r
        assert r["name"] and r["approval_ref"]


def test_2_sector_distribution_matches_signoff():
    """签发文件登记的行业分布。"""
    want = {"信息技术": 24, "医疗保健": 15, "金融": 15, "工业": 14, "通信服务": 9, "可选消费": 8, "必需消费": 8,
            "能源": 3, "公用事业": 3, "房地产": 1, "原材料": 1}
    got = {}
    for r in raw_rows():
        got[r["gics_sector"]] = got.get(r["gics_sector"], 0) + 1
    assert got == want


def test_2_config_sector_table_matches_design():
    assert C.SECTORS == TABLE
    assert C.BENCHMARKS == ["SPY", "XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB"]
    assert C.YAHOO_SYMBOL == {"BRK.B": "BRK-B"}


def test_2_read_universe_round_trips_pool_file():
    rows = U.read_universe(POOL.read_bytes())
    raw = raw_rows()
    assert [r["ticker"] for r in rows] == [r["ticker"] for r in raw]
    for got, want in zip(rows, raw):
        assert got["name"] == want["name"] and got["gics_sector"] == want["gics_sector"]
        assert got["sector_etf"] == (None if want["sector_etf"] == "null" else want["sector_etf"])
        assert got["status"] == want["status"] and got["status_date"] == want["status_date"]


def test_2_read_universe_keeps_na_and_true_as_tickers():
    """CLAUDE.md 第 5 条：NA、TRUE 是真实代码，不得被当作缺失或布尔。"""
    rows = U.read_universe(pool_bytes([row(ticker="NA"), row(ticker="TRUE"), row(ticker="NULL")]))
    assert [r["ticker"] for r in rows] == ["NA", "TRUE", "NULL"]


def test_2_ca_file_is_header_only_lf():
    b = CA.read_bytes()
    assert b == b"ticker,date,type,ratio,note\n"
    assert hashlib.sha256(b).hexdigest() == C.CA_SHA256
    assert len(C.CA_SHA256) == 64                          # 修复 2（Gemini W1 I01）：登记哈希长度
    assert C.CA_HEADER == "ticker,date,type,ratio,note"


# ================================================================ 7.9 / 7.12：池文件不合规 → UniverseError（universe_invalid）
BAD = {
    "duplicate_ticker": [row(), row()],                                        # 7.9 重复 ticker
    "unknown_sector": [row(gics_sector="科技")],
    "wrong_etf_for_sector": [row(sector_etf="XLF")],
    "null_sector_gets_etf": [row(gics_sector="通信服务", sector_etf="XLK")],
    "mapped_sector_gets_null": [row(sector_etf="null")],
    "bad_status": [row(status="inactive")],
    "active_status_date_differs": [row(status_date="2026-11-01")],
    "bad_date": [row(added_date="2026/10/31", status_date="2026/10/31")],
    "delisted_bad_date": [row(status="delisted", status_date="soon")],
    "empty_ticker": [row(ticker="")],
    "empty_name": [row(name="")],
    "empty_approval": [row(approval_ref="")],
}


@pytest.mark.parametrize("case", list(BAD), ids=list(BAD))
def test_2_read_universe_rejects(case):
    with pytest.raises(U.UniverseError):
        U.read_universe(pool_bytes(BAD[case]))


def test_2_read_universe_rejects_bad_header_and_empty():
    with pytest.raises(U.UniverseError):
        U.read_universe(("ticker,name,gics_sector,sector_etf,added_date,status,status_date\n"
                         "AAA,a,信息技术,XLK,2026-10-31,active,2026-10-31\n").encode("utf-8"))
    with pytest.raises(U.UniverseError):
        U.read_universe((HEADER + "\n").encode("utf-8"))
    with pytest.raises(U.UniverseError):
        U.read_universe(b"\xff\xfe")


# ================================================================ 7.10 状态规则：是否更新按 D_ref_prev，输出按 d_ref
def _r(status="active", status_date="2026-10-31"):
    return {"ticker": "AAA", "name": "a", "gics_sector": "信息技术", "sector_etf": "XLK", "added_date": "2026-10-31",
            "status": status, "status_date": status_date, "approval_ref": "x"}


CASES = [
    # (说明, 行, D_ref_prev, d_ref, 进入更新列表, 输出 delisted)
    ("active", _r(), "2026-11-02", "2026-11-03", True, False),
    ("future_delisting", _r("delisted", "2026-12-01"), "2026-11-02", "2026-11-03", True, False),
    ("effective_delisting", _r("delisted", "2026-11-01"), "2026-11-02", "2026-11-03", False, True),
    ("crossing_round", _r("delisted", "2026-11-03"), "2026-11-02", "2026-11-03", True, True),   # (D_ref_prev, d_ref]
    ("boundary_prev_equal", _r("delisted", "2026-11-02"), "2026-11-02", "2026-11-03", False, True),
    ("boundary_dref_plus1", _r("delisted", "2026-11-04"), "2026-11-02", "2026-11-03", True, False),
]


@pytest.mark.parametrize("case", CASES, ids=[c[0] for c in CASES])
def test_7_10_status_rules(case):
    _, r, prev, dref, in_list, delisted = case
    assert U.in_update_list(r, prev) is in_list
    assert U.delisted_effective(r, dref) is delisted


def test_7_10_update_list_benchmarks_first_then_pool_by_rule():
    rows = [dict(_r(), ticker="AAA"), dict(_r("delisted", "2026-11-01"), ticker="BBB"),
            dict(_r("delisted", "2026-11-03"), ticker="CCC"), dict(_r(), ticker="DDD")]
    got = U.update_list(rows, "2026-11-02")
    assert got == ["SPY", "XLK", "XLF", "XLV", "XLY", "XLI", "XLP", "XLE", "XLU", "XLB", "AAA", "CCC", "DDD"]


def test_7_10_update_list_count_derived_from_pool():
    rows = U.read_universe(POOL.read_bytes())
    assert len(U.update_list(rows, "2026-11-02")) == 10 + 101          # 全部 active：数量由池推导
