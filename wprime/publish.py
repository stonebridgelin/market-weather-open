"""公开文件白名单与发布清单扫描（设计 §5.5）。第一阶段只生成并核对清单；实际复制到公开仓库由第二阶段 build.py 调用。

公开：每日存证摘要（只含 commit 与哈希）、收据、令牌与证书链（attest/wprime/）。
不公开：主行明文、盐、诊断档、初判档、事故、暖机与上线文件。
扫描：不得出现 G2、W_prime、reb60、mom20、pull10、L1–L5 等字段名或任何主行明文；不得出现未加盐的 row_hash 或盐。
"""
from __future__ import annotations
import json, os, re
from . import constants as K, records as R
from .chain import read_complete_lines

FORBIDDEN_KEYS = {"G2", "W_prime", "W", "reb60", "mom20", "pull10", "L1", "L2", "L3", "L4", "L5", "L4_payload",
                  "L4_recomputed", "A_prime", "n_prime", "row_hash", "salt_hex", "prev_hash", "hy_obs_date", "upto"}
_DATE = r"\d{4}-\d{2}-\d{2}"
_TAG = r"[a-z0-9]+_\d+"
WHITELIST = [
    re.compile(rf"^{K.PUBLIC_PREFIX}/attest/{_DATE}\.json$"),
    re.compile(rf"^{K.PUBLIC_PREFIX}/{re.escape(K.RECEIPT_FILE)}$"),
    re.compile(rf"^{K.PUBLIC_PREFIX}/tsa/{_DATE}/{_TAG}(\.tsq|\.tsr|\.verify\.json|_resp_certs\.pem|_chain_used\.pem|_crl\d+\.crl)$"),
]


# ---------------------------------------------------------------- 网站公开出口扫描（两级预警展示设计 v6 §2、v9 §B.3）
# 切换后网站公开 W′ 投影（data/wprime_display.json、latest.json 的 wprime 对象与 roles 新键、build.json 新字段）。
# 扫描按"文件路径＋JSON 位置＋允许键"：W′ 专属键只允许出现在表内位置；穷举位置（显示文件全部位置、latest.json 的
# wprime 对象）的每个键都须在表内；row_hash、盐、prev_hash 与主行明文在所有路径全局禁止。
# 与 web_build/build.py 的同名表与 site_key_problems 同步（测试核对）。既有 T03 字段（W、L1–L5 等）不在受管键内，照常通过。
SITE_DISPLAY = "data/wprime_display.json"
SITE_EXCEPTIONS = {
    (SITE_DISPLAY, "$"): ["backtest_end", "backtest_rows", "backtest_start", "launch_date", "rows", "schema",
                          "switch_record_date", "version"],
    (SITE_DISPLAY, "$.backtest_rows[*]"): ["a_prime", "date", "g2", "n_prime", "source", "spx_close", "tier", "w_prime"],
    (SITE_DISPLAY, "$.rows[*]"): ["a_prime", "commit", "date", "g2", "n_prime", "phase", "reason", "reason_text",
                                  "status", "tier", "w_prime"],
    ("data/latest.json", "$"): ["wprime"],
    ("data/latest.json", "$.wprime"): ["a_prime", "date", "g2", "n_prime", "phase", "reason", "reason_text", "status",
                                       "tier", "w_prime"],
    ("data/latest.json", "$.roles"): ["g2_yellow", "w_prime_red"],
    ("data/build.json", "$"): ["wprime_display_sha256"],
}
SITE_EXHAUSTIVE = {(SITE_DISPLAY, "$"), (SITE_DISPLAY, "$.backtest_rows[*]"), (SITE_DISPLAY, "$.rows[*]"),
                   ("data/latest.json", "$.wprime")}
SITE_POLICED = {"G2", "W_prime", "A_prime", "n_prime", "reb60", "mom20", "pull10", "L4_payload", "L4_recomputed",
                "hy_obs_date", "g2", "w_prime", "a_prime", "tier", "wprime", "w_prime_red", "g2_yellow",
                "wprime_display_sha256", "backtest_rows", "backtest_start", "backtest_end", "switch_record_date",
                "reason_text", "source_payload_hash", "forward_start", "display_rebase_sha256"}
SITE_GLOBAL_BANNED = {"row_hash", "salt_hex", "prev_hash", "salt"}
# 补充 B §8：/3 的精确键表（/2 表不变；新键只在显示文件顶层与 build.json 顶层）
SCHEMA_3 = "mw-wprime-display/3"
SITE_EXCEPTIONS_3 = dict(SITE_EXCEPTIONS)
SITE_EXCEPTIONS_3[(SITE_DISPLAY, "$")] = sorted(SITE_EXCEPTIONS[(SITE_DISPLAY, "$")] + ["display_rebase_sha256", "forward_start"])
SITE_EXCEPTIONS_3[("data/build.json", "$")] = ["display_rebase_sha256", "wprime_display_sha256"]


def _positions(o, pos="$"):
    if isinstance(o, dict):
        for k, v in o.items():
            yield pos, k
            yield from _positions(v, f"{pos}.{k}")
    elif isinstance(o, list):
        for v in o:
            yield from _positions(v, f"{pos}[*]")


def site_key_problems(rel: str, o, schema: str | None = None) -> list[str]:
    table = SITE_EXCEPTIONS_3 if schema == SCHEMA_3 else SITE_EXCEPTIONS
    probs = []
    for pos, k in _positions(o):
        allowed = table.get((rel, pos))
        if k in SITE_GLOBAL_BANNED:
            probs.append(f"{rel} {pos}：含全局禁止的键 {k}")
        elif (rel, pos) in SITE_EXHAUSTIVE or rel == SITE_DISPLAY:
            if allowed is None or k not in allowed:
                probs.append(f"{rel} {pos}：键 {k} 不在扫描例外表内")
        elif k in SITE_POLICED and (allowed is None or k not in allowed):
            probs.append(f"{rel} {pos}：W′ 键 {k} 出现在扫描例外表外的位置")
    return probs


def scan_site(files: dict, paths: R.Paths) -> list[str]:
    """files：{网站发布相对路径: 字节}（不含 attest/wprime/，那部分用 scan）。返回问题列表。"""
    probs, secrets_hex, plain = [], set(), []
    for l in read_complete_lines(paths.main)[0]:
        try:
            secrets_hex.add(json.loads(l)["row_hash"]); plain.append(l)
        except Exception:
            pass
    for l in read_complete_lines(paths.salts)[0]:
        try:
            secrets_hex.add(json.loads(l)["salt_hex"])
        except Exception:
            pass
    schema = None
    if SITE_DISPLAY in files:
        try:
            schema = json.loads(files[SITE_DISPLAY]).get("schema")
        except Exception:
            schema = None                              # 无法解析的显示文件在下方逐文件报告
    for rel, b in sorted(files.items()):
        low = b.lower()
        if any(h.encode() in low for h in secrets_hex):
            probs.append(f"{rel}：含未加盐的 row_hash 或盐")
        if any(l in b for l in plain):
            probs.append(f"{rel}：含主行明文")
        if rel.endswith(".json"):
            try:
                o = json.loads(b)
            except Exception:
                probs.append(f"{rel}：JSON 无法解析"); continue
            probs += site_key_problems(rel, o, schema)
    return probs


def manifest(paths: R.Paths) -> dict:
    """{公开仓库内相对路径: 本地文件}。"""
    files = {}
    if os.path.isdir(paths.attest):
        for fn in sorted(os.listdir(paths.attest)):
            if fn.endswith(".json"):
                files[f"{K.PUBLIC_PREFIX}/attest/{fn}"] = os.path.join(paths.attest, fn)
    if os.path.exists(paths.receipts):
        files[f"{K.PUBLIC_PREFIX}/{K.RECEIPT_FILE}"] = paths.receipts
    if os.path.isdir(paths.tsa):
        for d in sorted(os.listdir(paths.tsa)):
            dd = os.path.join(paths.tsa, d)
            if os.path.isdir(dd):
                for fn in sorted(os.listdir(dd)):
                    files[f"{K.PUBLIC_PREFIX}/tsa/{d}/{fn}"] = os.path.join(dd, fn)
    return files


def _keys(o):
    if isinstance(o, dict):
        for k, v in o.items():
            yield k
            yield from _keys(v)
    elif isinstance(o, list):
        for v in o:
            yield from _keys(v)


def scan(files: dict, paths: R.Paths) -> list[str]:
    """逐文件核对：路径白名单、摘要 schema、收据列、禁用字段名、明文主行 / row_hash / 盐不得出现。返回问题列表。"""
    probs = []
    secrets_hex = set()
    lines, _ = read_complete_lines(paths.main)
    plain = []
    for l in lines:
        try:
            o = json.loads(l)
            secrets_hex.add(o["row_hash"]); plain.append(l)
        except Exception:
            pass
    sl, _ = read_complete_lines(paths.salts)
    for l in sl:
        try:
            secrets_hex.add(json.loads(l)["salt_hex"])
        except Exception:
            pass
    for rel, src in files.items():
        if not any(w.match(rel) for w in WHITELIST):
            probs.append(f"{rel}：不在公开白名单"); continue
        with open(src, "rb") as f:
            b = f.read()
        low = b.lower()
        for h in secrets_hex:
            if h.encode() in low or bytes.fromhex(h) in b:
                probs.append(f"{rel}：含未加盐的 row_hash 或盐"); break
        for l in plain:
            if l in b:
                probs.append(f"{rel}：含主行明文"); break
        if rel.endswith(".json"):
            try:
                o = json.loads(b)
            except Exception:
                probs.append(f"{rel}：JSON 无法解析"); continue
            bad = sorted(set(_keys(o)) & FORBIDDEN_KEYS)
            if bad:
                probs.append(f"{rel}：含禁用字段 {bad}")
            if rel.startswith(f"{K.PUBLIC_PREFIX}/attest/") and (not isinstance(o, dict) or sorted(o) != sorted(K.SUMMARY_KEYS)):
                probs.append(f"{rel}：摘要字段不符合 schema")
        elif rel.endswith(".csv"):
            first = b.split(b"\n", 1)[0]
            if first != R.receipt_header():
                probs.append(f"{rel}：收据列名不符")
    return probs
