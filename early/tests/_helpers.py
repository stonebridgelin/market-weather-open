"""测试共用辅助：构造生产格式的 wprime_forward.jsonl、payloads、display_backtest、research_init 与预建锁。"""
from __future__ import annotations

import datetime as dt
import json
import os
from pathlib import Path

from fwd import attest as fwd_attest
from fwd import canon
from fwd.config import Env, load_params
from wprime import chain as wp_chain
from wprime import constants as wp_const
from wprime import daily as wp_daily

from early import shadow, state


def make_lock_file(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    return path


def make_env(fwd_dir: Path) -> Env:
    return Env(params=load_params(), data_dir=str(fwd_dir))


def append_payload(
    fwd_dir: Path,
    date: str,
    *,
    spx_close: float | None = 5000.0,
    oas_avail: float | None = 3.5,
    frozen_at: str | None = "2026-12-07T23:30:00+00:00",
    L1: int | None = 0,
    L2: int | None = 0,
    L3: int | None = 0,
    L4: int | None = 0,
    L5: int | None = None,
    W: int | None = 0,
) -> dict:
    fwd_dir.mkdir(parents=True, exist_ok=True)
    pl_path = fwd_dir / "rwarn_forward_payloads.jsonl"
    prev_hash = "0" * 64
    if pl_path.exists():
        lines = [l for l in pl_path.read_bytes().split(b"\n") if l]
        if lines:
            prev_hash = wp_chain.sha(lines[-1])
    payload = {
        "schema": "rfwd-payload-1",
        "date": date,
        "snapshot_frozen_at": frozen_at,
        "spx_close": spx_close,
        "oas_avail": oas_avail,
        "L1": L1,
        "L2": L2,
        "L3": L3,
        "L4": L4,
        "L5": L5,
        "W": W,
        "inputs": {
            "spx": {"snapshot_sha256": None},
            "vix": {"snapshot_sha256": None},
            "oas": {"snapshot_sha256": None},
        },
        "prev_payload_hash": prev_hash,
    }
    raw_line = canon.line_bytes(payload)
    with pl_path.open("ab") as fh:
        fh.write(raw_line + b"\n")
    att_dir = fwd_dir / "attest"
    att_dir.mkdir(parents=True, exist_ok=True)
    att = {"date": date, "snapshot_manifest_hash": fwd_attest.snapshot_manifest_from_payload(payload)}
    (att_dir / f"{date}.attest.json").write_text(json.dumps(att), encoding="utf-8")
    return payload


def append_wprime_main_row(
    wdir: Path,
    date: str,
    *,
    status: str = "computed",
    phase: str = "live",
    W_prime: int | None = 0,
    L1: int | None = 0,
    L2: int | None = 0,
    L3: int | None = 0,
    G2: int | None = 0,
    A_prime: int | None = 4,
    n_prime: int | None = 0,
) -> dict:
    """按 wprime/chain.py 规范格式向 wprime_forward.jsonl 追加一条合法链式主行。"""
    wdir.mkdir(parents=True, exist_ok=True)
    main_path = wdir / wp_const.MAIN_FILE
    lines, _ = wp_chain.read_complete_lines(str(main_path))
    prev_hash = wp_const.GENESIS if not lines else json.loads(lines[-1])["row_hash"]
    row = wp_daily._blank(date, phase)
    row.update(
        status=status,
        W_prime=W_prime,
        L1=L1,
        L2=L2,
        L3=L3,
        G2=G2,
        A_prime=A_prime,
        n_prime=n_prime,
        computed_at="2026-12-07T23:31:00+00:00",
        prev_hash=prev_hash,
    )
    sealed, raw_bytes = wp_chain.seal_row(row)
    wp_chain.append_line(str(main_path), raw_bytes)
    return sealed


def write_b0_inputs_files(
    base_dir: Path,
    *,
    backtest_rows: list[dict],
    d_launch: str = "2026-12-07",
    extension_rows: list[dict] | None = None,
    forward_start: str | None = None,
    published_v4: dict | None = None,
) -> dict:
    """写入 display_backtest.json（及可选 display_rebase.json、wprime_display.json），返回 project_b0_inputs 配置。"""
    base_dir.mkdir(parents=True, exist_ok=True)
    bt_path = base_dir / "display_backtest.json"
    bt_doc = {
        "manifest": {"D_launch": d_launch},
        "rows": backtest_rows,
    }
    bt_path.write_text(json.dumps(bt_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    cfg = {"display_backtest_path": str(bt_path)}

    if extension_rows is not None and forward_start is not None:
        rb_path = base_dir / "display_rebase.json"
        rb_doc = {
            "forward_start": forward_start,
            "extension_rows": extension_rows,
        }
        rb_path.write_text(json.dumps(rb_doc, ensure_ascii=False, indent=2), encoding="utf-8")
        cfg["display_rebase_path"] = str(rb_path)

    if published_v4 is not None:
        pub_path = base_dir / "wprime_display.json"
        pub_path.write_text(json.dumps(published_v4, ensure_ascii=False, indent=2), encoding="utf-8")
        cfg["display_published_path"] = str(pub_path)

    return cfg


def write_valid_research_init(
    shadow_dir: Path,
    *,
    init_date: str | None = None,
    warmup_end_date: str = "2026-12-04",
    spx_val: float = 5000.0,
    oas_val: float = 3.5,
    state_warmup_rows: list[dict] | None = None,
) -> str:
    """生成通过严格日期与长度校验的 research_init.json 与 research_init.sha256。

    新语义（预热含锚点日）：init_date 缺省等于 warmup_end_date（锚点日 F）。
    """
    end_d = dt.date.fromisoformat(warmup_end_date)
    # 构造 225 个合法严格递增工作日（避开周末）
    days: list[str] = []
    cur = end_d
    while len(days) < 225:
        if cur.weekday() < 5:
            days.append(cur.isoformat())
        cur -= dt.timedelta(days=1)
    days.reverse()

    payload = {
        "schema": shadow.RESEARCH_INIT_SCHEMA,
        "init_date": init_date if init_date is not None else warmup_end_date,
        "warmup_end_date": warmup_end_date,
        "spx_warmup": [{"date": d, "close": spx_val} for d in days],
        "oas_aligned_warmup": [oas_val] * 30,
        "hy_valid_deltas_warmup": [0.0] * 252,
        "state_warmup_rows": state_warmup_rows or [],
    }
    return shadow.save_research_init(shadow_dir, payload)


def make_valid_compare_line(date: str, *, matched: bool = True, counted: bool = True) -> dict:
    code_ver = state.early_code_version()
    fields = {
        "W_prime": 0,
        "L1": 0,
        "L2": 0,
        "L3": 0,
        "G2": 0,
        "b0_red": 0,
        "b0_off_streak": 0,
    }
    res_digest = state.canon_sha256(fields)
    return {
        "date": date,
        "compared_at": f"{date}T22:45:00+00:00",
        "matched": matched,
        "counted": counted,
        "reason": "matched" if matched else "field_mismatch",
        "third_party_b0_matched": True if matched else False,
        "published_v4_checked": True if matched else False,
        "published_v4_status": "verified" if matched else "mismatch",
        "code_version": code_ver,
        "early_code_version": code_ver,
        "formal_code_version": code_ver,
        "early_input_digest": "a" * 64,
        "formal_input_digest": "a" * 64,
        "early_result_digest": res_digest,
        "formal_result_digest": res_digest,
        "fields": fields,
    }


def write_topic_file(path: Path, topic: str, mode: int = 0o600) -> str:
    """写入合规的 ntfy 独立秘密主题文件并返回字符串路径（G1）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{topic}\n", encoding="utf-8")
    os.chmod(path, mode)
    return str(path)


# 影子日志真实完整表头（独立写出，不导入被测常量；复审修复第 2 轮 B05）
SHADOW_LOG_HEADER = (
    "date,recorded_at,record_status,source,spx_close,w_prime,b0_red,b0_off_streak,base10_red,g2,"
    "r_trend,b0_or_r,b0_then_r,combo_reason,hy_state,hy_prompt_new,hy_prompt_low,hy_invalid_reason"
)


def write_shadow_log_rows(path: Path, rows: list[tuple[str, str, str]]) -> None:
    """按真实完整表头写 shadow_log.csv；rows 为 (date, record_status, source)，其余列留空，CRLF 行尾与 csv 写入一致。"""
    n_rest = SHADOW_LOG_HEADER.count(",") + 1 - 4
    lines = [SHADOW_LOG_HEADER]
    for d, status, source in rows:
        lines.append(",".join([d, "2026-01-01T00:00:00+00:00", status, source] + [""] * n_rest))
    path.write_bytes(("\r\n".join(lines) + "\r\n").encode("utf-8"))
