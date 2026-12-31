"""R 上网站试运行：一次性冻结历史回算文件生成器（V2.2 任务卡第二节、第三节、第六节）。

硬规则：
- 只在 R 生效日确认之后（正式 research_inputs.jsonl 已存在首条有效正式记录，且该记录交易日 == effective_date）一次性生成；
- 严禁读取 data/shadow/shadow_test/ 等影子期测试目录，禁止通过符号链接越界；
- 正式输入、回算产物与 .sha256 文件一律限定在正式 data/shadow/ 根目录内；
- 使用与 W′ 的 L1 同一 SPX 收盘历史（按生效日冻结视图 Store.obs("spx", upto)）和 early/trend.py（校验 SHA-256）；
- 起止日固定：起 = R 第一个可计算日，止 = prev_session(effective_date)；
- 产物只写 data/shadow/，并生成 .sha256；若产物或 .sha256 已存在，禁止覆盖改写。
"""
from __future__ import annotations

import argparse
import datetime as dt
from hashlib import sha256
import json
import os
from pathlib import Path

import pandas as pd

from . import TREND_PY_SHA256, state

BACKFILL_SCHEMA = "mw-trend-r-backfill/1"
ALLOWED_STATUSES = frozenset({"ok", "missing"})


def _has_shadow_test(path: Path) -> bool:
    raw_norm = Path(os.path.normpath(os.path.abspath(str(path))))
    real_path = path.resolve()
    for p in (raw_norm, real_path):
        if any(seg.lower() == "shadow_test" for seg in p.parts):
            return True
    return False


def _validate_shadow_root(shadow_root: Path) -> Path:
    if not isinstance(shadow_root, Path):
        raise TypeError("shadow_root 须为 Path")
    if shadow_root.is_symlink():
        raise ValueError(f"禁止将符号链接用作正式 data/shadow/ 根目录：{shadow_root}")
    if _has_shadow_test(shadow_root):
        raise ValueError(f"严禁将 shadow_test 用作正式目录：{shadow_root}")
    raw_norm = Path(os.path.normpath(os.path.abspath(str(shadow_root))))
    real_root = shadow_root.resolve()
    for p in (raw_norm, real_root):
        parts = [seg.lower() for seg in p.parts]
        if len(parts) < 2 or parts[-2:] != ["data", "shadow"]:
            raise ValueError(f"正式目录必须为 data/shadow/：{shadow_root}")
    return real_root


def _validate_path_in_shadow_root(path: Path, shadow_root: Path, label: str) -> Path:
    """同时校验原始配置路径与解析后真实路径：不含 shadow_test、不通过符号链接越界、严格落在正式 data/shadow/ 内。"""
    if _has_shadow_test(path):
        raise ValueError(f"严禁将影子期测试路径用于公开回算（{label}：{path}）")
    real_root = _validate_shadow_root(shadow_root)
    raw_root = Path(os.path.normpath(os.path.abspath(str(shadow_root))))
    raw_path = Path(os.path.normpath(os.path.abspath(str(path))))
    real_path = path.resolve()
    if path.is_symlink():
        raise ValueError(f"禁止将符号链接用于 {label}：{path}")
    for cand, base in ((raw_path, raw_root), (real_path, real_root)):
        try:
            rel = cand.relative_to(base)
        except ValueError as exc:
            raise ValueError(f"{label} 必须位于正式 data/shadow/ 目录内：{path}") from exc
        if len(rel.parts) == 0:
            raise ValueError(f"{label} 不能指向目录本身：{path}")
    return real_path


def _compute_review_date(cal, effective_date: str) -> str:
    """R 复盘日 = R 生效日起满 12 个月后的首个 NYSE 交易日。"""
    eff = dt.date.fromisoformat(effective_date)
    try:
        target = eff.replace(year=eff.year + 1)
    except ValueError:
        # 闰年 2 月 29 日 -> 次年 3 月 1 日
        target = dt.date(eff.year + 1, 3, 1)
    sessions = cal.sessions(target.isoformat(), f"{eff.year + 2}-01-31")
    if len(sessions) == 0:
        return target.isoformat()
    return str(sessions[0].date())


def _load_and_validate_formal_inputs(research_inputs_path: Path) -> dict[str, dict]:
    """直接读取并严格校验传入的正式 research_inputs.jsonl 文件（核验与实际读取同一文件）。"""
    try:
        raw = research_inputs_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise RuntimeError(f"正式 research_inputs.jsonl 无法读取：{exc}") from exc

    records: dict[str, dict] = {}
    last_date: str | None = None
    for lineno, line in enumerate(raw.splitlines(), 1):
        if not line.strip():
            continue
        try:
            rec = json.loads(line)
        except ValueError as exc:
            raise RuntimeError(f"正式 research_inputs.jsonl 第 {lineno} 行 JSON 损坏") from exc
        if not isinstance(rec, dict):
            raise RuntimeError(f"正式 research_inputs.jsonl 第 {lineno} 行不是 JSON 对象")
        d = rec.get("date")
        if not isinstance(d, str) or not state.is_valid_iso_date(d):
            raise RuntimeError(f"正式 research_inputs.jsonl 第 {lineno} 行日期非法：{d!r}")
        if d in records:
            raise RuntimeError(f"正式 research_inputs.jsonl 存在重复日期：{d}")
        if last_date is not None and d <= last_date:
            raise RuntimeError(f"正式 research_inputs.jsonl 日期非严格递增：{last_date} -> {d}")
        last_date = d

        status = rec.get("status")
        if not isinstance(status, str) or status not in ALLOWED_STATUSES:
            raise RuntimeError(f"正式 research_inputs.jsonl {d} status 缺失或非法：{status!r}")
        if "r_trend" not in rec:
            raise RuntimeError(f"正式 research_inputs.jsonl {d} 缺少 r_trend 字段")
        rv = rec["r_trend"]
        if status == "missing":
            if rv is not None:
                raise RuntimeError(f"正式 research_inputs.jsonl {d} missing 记录的 r_trend 须为 null：{rv!r}")
        else:
            if rv is not None and (type(rv) is not int or rv not in (0, 1)):
                raise RuntimeError(f"正式 research_inputs.jsonl {d} r_trend 取值非法：{rv!r}")
        records[d] = rec
    return records


def confirm_effective_date_from_formal_inputs(
    research_inputs_path: Path,
    effective_date: str,
    *,
    shadow_root: Path = Path("data/shadow"),
) -> str:
    """核验 R 生效日已在正式 research_inputs.jsonl 中确认（首条有效正式记录日期 == effective_date）。

    - 生效日确认前（文件不存在或无有效正式记录）尝试生成回算文件 -> 立即拒绝；
    - 首次正式计算失败（status == "missing"）导致生效日顺延时，首条有效正式记录日即为新生效日；
    - 直接读取并校验传入的 research_inputs_path 本身。
    """
    real_ri = _validate_path_in_shadow_root(research_inputs_path, shadow_root, "research_inputs_path")
    if not state.is_valid_iso_date(effective_date):
        raise ValueError(f"effective_date 格式非法：{effective_date!r}")
    if not real_ri.is_file():
        raise RuntimeError("正式 research_inputs.jsonl 尚不存在，生效日未确认，拒绝生成回算文件")

    records = _load_and_validate_formal_inputs(real_ri)
    valid_dates = sorted(d for d, rec in records.items() if rec["status"] == "ok")
    if not valid_dates:
        raise RuntimeError("正式 research_inputs.jsonl 尚无有效正式记录，生效日未确认，拒绝生成回算文件")
    first_valid = valid_dates[0]
    if first_valid != effective_date:
        raise RuntimeError(
            f"请求的 R 生效日 ({effective_date}) 与正式 research_inputs.jsonl 首条有效记录日 ({first_valid}) 不符，拒绝生成回算文件"
        )
    return first_valid


def generate_trend_r_backfill(
    *,
    fwd_data_dir: Path,
    research_inputs_path: Path,
    output_path: Path,
    effective_date: str,
    shadow_root: Path = Path("data/shadow"),
    env=None,
    now: dt.datetime | None = None,
) -> dict:
    """一次性生成并冻结 data/shadow/trend_r_backfill.json 与 .sha256。"""
    from fwd import payload as fwd_payload
    from fwd.cal import master_calendar
    from fwd.store import SnapshotIndex, Store, load_seed
    from fwd.timeutil import parse_iso

    real_out = _validate_path_in_shadow_root(output_path, shadow_root, "output_path")
    sha_path = output_path.with_name(output_path.name + ".sha256")
    real_sha = _validate_path_in_shadow_root(sha_path, shadow_root, "sha256_path")
    confirm_effective_date_from_formal_inputs(research_inputs_path, effective_date, shadow_root=shadow_root)

    resolved_env = state.resolve_default_env(fwd_data_dir, env=env)
    cal = state.load_recorder_calendar(fwd_data_dir, env=resolved_env)
    if not cal.is_session(effective_date):
        raise ValueError(f"R 生效日 {effective_date} 不是合法 NYSE 交易日")

    prev_ts = cal.prev(effective_date)
    backfill_end = str(prev_ts.date())

    # 取生效日已核准载荷的冻结截点（不引入生效日之后的数据）
    pl_lines = fwd_payload.read_lines(str(fwd_data_dir))
    target_pl = None
    target_pl_hash = None
    for line in pl_lines:
        obj = json.loads(line)
        if str(obj.get("date")) == effective_date:
            target_pl = obj
            target_pl_hash = sha256(line).hexdigest()
            break
    if target_pl is None or not target_pl.get("snapshot_frozen_at"):
        raise RuntimeError(f"缺少 R 生效日 {effective_date} 的已冻结记录器载荷，无法生成回算文件")

    P = resolved_env.params
    upto = parse_iso(target_pl["snapshot_frozen_at"])
    store = Store(load_seed(str(fwd_data_dir), P["seed_end"]), SnapshotIndex(str(fwd_data_dir)), P["seed_end"])
    master_ts = master_calendar(store.seed["spx"].index, cal, P["seed_end"], backfill_end)
    spx_obs = store.obs("spx", upto).reindex(master_ts)
    closes = [None if pd.isna(v) else float(v) for v in spx_obs.tolist()]

    formula_sha = state.verify_trend_sha256()
    if formula_sha != TREND_PY_SHA256:
        raise RuntimeError("early/trend.py SHA-256 核验失败")
    _, r_vals = state.compute_trend_r(closes)

    first_idx = next((i for i, v in enumerate(r_vals) if v is not None), None)
    if first_idx is None:
        raise RuntimeError(f"截至 {backfill_end} 无任何可计算 R 的交易日，无法生成回算文件")

    rows = [
        {
            "date": str(master_ts[i].date()),
            "r": r_vals[i],
            "source": "backfill",
        }
        for i in range(first_idx, len(master_ts))
    ]
    if rows[-1]["date"] != backfill_end:
        raise RuntimeError(f"回算末日 ({rows[-1]['date']}) 与 prev_session({effective_date}) ({backfill_end}) 不符")

    review_date = _compute_review_date(cal, effective_date)
    doc = {
        "schema": BACKFILL_SCHEMA,
        "effective_date": effective_date,
        "backfill_start": rows[0]["date"],
        "backfill_end": backfill_end,
        "review_date": review_date,
        "formula_sha256": formula_sha,
        "source_payload_hash": target_pl_hash,
        "snapshot_frozen_at": target_pl["snapshot_frozen_at"],
        "generated_at": (now or dt.datetime.now(dt.timezone.utc)).isoformat(timespec="seconds"),
        "rows": rows,
    }

    if real_out.exists():
        if not real_sha.exists() or sha_path.is_symlink():
            raise RuntimeError(f"{output_path} 已存在但缺少有效 {sha_path.name}，拒绝覆盖")
        sha_parts = real_sha.read_text(encoding="utf-8").strip().split()
        if not sha_parts:
            raise RuntimeError(f"{sha_path} 为空，拒绝覆盖")
        expected = sha_parts[0]
        raw_old = real_out.read_bytes()
        actual = sha256(raw_old).hexdigest()
        if actual != expected:
            raise RuntimeError(f"{output_path} SHA-256 校验失败，拒绝继续")
        old_doc = json.loads(raw_old.decode("utf-8"))
        old_frozen = {k: v for k, v in old_doc.items() if k != "generated_at"}
        new_frozen = {k: v for k, v in doc.items() if k != "generated_at"}
        if old_frozen != new_frozen:
            raise RuntimeError(f"已有回算文件 {output_path} 冻结内容与本次请求不一致，拒绝覆盖")
        return {
            "effective_date": effective_date,
            "backfill_start": rows[0]["date"],
            "backfill_end": backfill_end,
            "review_date": review_date,
            "n_rows": len(rows),
            "sha256": actual,
        }

    # 独立防覆盖保护：即使输出文件不存在，已有 .sha256 文件也不得覆盖
    if real_sha.exists() or sha_path.is_symlink():
        raise RuntimeError(f"摘要文件 {sha_path} 已存在，拒绝覆盖")

    real_out.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")
    digest = sha256(raw).hexdigest()
    # B03：首次写入使用排他创建模式（xb / x），避免检查与写入之间竞争覆盖
    try:
        with open(real_out, "xb") as fh:
            fh.write(raw)
        with open(real_sha, "x", encoding="utf-8") as fh:
            fh.write(f"{digest}  {real_out.name}\n")
    except FileExistsError as exc:
        raise RuntimeError(f"冻结回算产物或摘要文件已存在，拒绝覆盖：{exc}") from exc
    return {
        "effective_date": effective_date,
        "backfill_start": rows[0]["date"],
        "backfill_end": backfill_end,
        "review_date": review_date,
        "n_rows": len(rows),
        "sha256": digest,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R 上网站试运行：一次性生成并冻结历史回算文件")
    parser.add_argument("--fwd-data-dir", default="data/forward", help="记录器 data/forward 目录")
    parser.add_argument("--shadow-root", default="data/shadow", help="正式 data/shadow 根目录")
    parser.add_argument("--research-inputs", default="data/shadow/research_inputs.jsonl", help="正式 research_inputs.jsonl 路径")
    parser.add_argument("--output", default="data/shadow/trend_r_backfill.json", help="冻结回算文件输出路径（只写 data/shadow/）")
    parser.add_argument("--effective-date", required=True, help="已确认的 R 生效日 YYYY-MM-DD")
    args = parser.parse_args(argv)

    res = generate_trend_r_backfill(
        fwd_data_dir=Path(args.fwd_data_dir),
        research_inputs_path=Path(args.research_inputs),
        output_path=Path(args.output),
        effective_date=args.effective_date,
        shadow_root=Path(args.shadow_root),
    )
    print(json.dumps(res, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
