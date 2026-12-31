"""观测数据：种子（≤ seed_end，TradingView/FRED 导出存档）+ 前瞻快照（首次取到的值为准）。

- 种子：签发前一次性把 run.load_inputs 用的原文件复制到 data/forward/seed/ 并登记哈希；读取逻辑与
  run.load_inputs 相同（含 VIX 实现修正 F1）。
- 快照：每次冻结的原文件存 data/forward/snapshots/<run_date>/，索引 index.jsonl（只追加）。
- 某观测日在 seed_end 之后的值 = 最早（按 received_at）包含该日的已使用快照中的值；之后快照中的不同值
  只记入修订档（rwarn_forward_revisions.csv），不改变已用的值。
"""
from __future__ import annotations
from .fsio import write_new, append_line, LocalStoreError
import json, os, shutil
import pandas as pd
from . import canon
from .config import sha256_file, sha256_bytes
from .sources import parse_body, EXT
from .timeutil import parse_iso

SEED_FILES = {
    "spx_tv": "SP_DLY_SPX, 1D.csv",
    "vix_tv": "CBOE_DLY_VIX, 1D.csv",
    "oas_tv": "FRED_BAMLH0A0HYM2, 1D.csv",
    "vix_fred": "fred_VIXCLS.json",
    "mr_1": "market_risk_v2_0_signals.csv",
    "mr_2": "market_risk_v2_0_signals_2023plus.csv",
}


def archive_seed(run_mod, root: str, data_dir: str) -> dict:
    """把 run.load_inputs 实际读取的种子文件复制进 data/forward/seed（只复制，不改原文件）。"""
    d = os.path.join(data_dir, "seed"); os.makedirs(d, exist_ok=True)
    src = {
        "spx_tv": os.path.join(run_mod.TV, SEED_FILES["spx_tv"]),
        "vix_tv": os.path.join(run_mod.TV, SEED_FILES["vix_tv"]),
        "oas_tv": os.path.join(run_mod.TV, SEED_FILES["oas_tv"]),
        "vix_fred": run_mod.VIX_FRED,
        "mr_1": os.path.join(run_mod.EXT, SEED_FILES["mr_1"]),
        "mr_2": os.path.join(run_mod.EXT, SEED_FILES["mr_2"]),
    }
    man = {}
    for k, p in src.items():
        dst = os.path.join(d, SEED_FILES[k])
        if os.path.exists(dst):
            if sha256_file(dst) != sha256_file(p):
                raise RuntimeError(f"种子存档 {dst} 已存在且与原文件不同，拒绝覆盖")
        else:
            shutil.copyfile(p, dst)
        man[k] = dict(file=SEED_FILES[k], source=p, sha256=sha256_file(dst), bytes=os.path.getsize(dst))
    with open(os.path.join(d, "seed_manifest.json"), "w", encoding="utf-8") as f:
        json.dump(man, f, ensure_ascii=False, indent=1)
    return man


def _tv(path):
    s = pd.read_csv(path, parse_dates=["time"]).set_index("time")["close"].astype(float)
    return s[~s.index.duplicated(keep="last")].sort_index()


def load_seed(data_dir: str, seed_end: str, verify: bool = True) -> dict:
    """与 run.load_inputs 相同的读取与 F1 拼接，截至 seed_end。返回 spx/vix/oas 观测序列与 mr(system_level)。"""
    d = os.path.join(data_dir, "seed")
    if verify:
        with open(os.path.join(d, "seed_manifest.json"), encoding="utf-8") as f:
            man = json.load(f)
        for k, m in man.items():
            if sha256_file(os.path.join(d, m["file"])) != m["sha256"]:
                raise RuntimeError(f"种子存档 {m['file']} 哈希不符")
    p = lambda k: os.path.join(d, SEED_FILES[k])
    spx = _tv(p("spx_tv")); oas = _tv(p("oas_tv"))
    with open(p("vix_fred"), encoding="utf-8") as f:
        vx = json.load(f)
    vx = vx["observations"] if isinstance(vx, dict) else vx
    vix = pd.Series({pd.Timestamp(o["date"]): float(o["value"]) for o in vx if o["value"] not in (".", "")}).sort_index()
    cboe = _tv(p("vix_tv"))
    vix = pd.concat([vix, cboe[cboe.index > vix.index.max()]]).sort_index()
    m1 = pd.read_csv(p("mr_1"), comment="#", parse_dates=["date"]); m2 = pd.read_csv(p("mr_2"), comment="#", parse_dates=["date"])
    mr = pd.concat([m1, m2]).drop_duplicates("date", keep="first").set_index("date").sort_index()["system_level"].astype(float)
    end = pd.Timestamp(seed_end)
    cut = lambda s: s[s.index <= end]
    return dict(spx=cut(spx), vix=cut(vix), oas=cut(oas), mr=cut(mr))


class SnapshotIndex:
    """data/forward/snapshots/index.jsonl：每行一个快照记录（规范 JSON）。"""

    def __init__(self, data_dir: str):
        self.dir = os.path.join(data_dir, "snapshots")
        self.path = os.path.join(self.dir, "index.jsonl")
        self._cache: dict[tuple[str, str], pd.Series] = {}   # 键 (source, sha256)：同一字节按来源解析结果不同（C3）

    def records(self) -> list[dict]:
        if not os.path.exists(self.path):
            return []
        with open(self.path, "rb") as f:
            return [json.loads(l) for l in f.read().split(b"\n") if l.strip()]

    def save(self, run_date: str, name: str, kind: str, body: bytes, received_at: str, http_date: str | None,
             used: bool, tag: str = "") -> dict:
        d = os.path.join(self.dir, run_date); os.makedirs(d, exist_ok=True)
        h = sha256_bytes(body)
        fn = f"{name}_{tag or h[:12]}.{EXT[kind]}"
        fp = os.path.join(d, fn)
        write_new(fp, body)
        rec = dict(run_date=run_date, source=name, kind=kind, file=f"{run_date}/{fn}", sha256=h,
                   received_at=received_at, http_date=http_date, used=used)
        if rec not in self.records():
            append_line(self.path, canon.line_bytes(rec) + b"\n")
        return rec

    def parsed(self, rec: dict) -> pd.Series:
        """按记录的 kind 与 source 解析快照原文（与实时取数同一规则；旧 cboe_csv 快照仍按其 kind 解析）。"""
        k = (rec["source"], rec["sha256"])
        if k not in self._cache:
            fp = os.path.join(self.dir, rec["file"])
            with open(fp, "rb") as f:
                b = f.read()
            if sha256_bytes(b) != rec["sha256"]:
                raise RuntimeError(f"快照 {rec['file']} 哈希不符")
            self._cache[k] = parse_body(rec["kind"], b, rec["source"])
        return self._cache[k]


class Store:
    def __init__(self, seed: dict, index: SnapshotIndex, seed_end: str):
        self.seed = seed
        self.index = index
        self.seed_end = pd.Timestamp(seed_end)

    def used_records(self, name: str, upto=None) -> list[dict]:
        recs = [r for r in self.index.records() if r["source"] == name and r["used"]]
        if upto is not None:
            recs = [r for r in recs if parse_iso(r["received_at"]) <= upto]
        return sorted(recs, key=lambda r: parse_iso(r["received_at"]))

    def first_seen(self, name: str, upto=None) -> tuple[pd.Series, dict]:
        """seed_end 之后每个观测日的首次取值及其来源快照。"""
        vals, src = {}, {}
        for r in self.used_records(name, upto):
            s = self.index.parsed(r)
            s = s[s.index > self.seed_end]
            for d, v in s.items():
                if d not in vals:
                    vals[d] = float(v); src[d] = r
        return pd.Series(vals, dtype=float).sort_index(), src

    def obs(self, name: str, upto=None) -> pd.Series:
        fs, _ = self.first_seen(name, upto)
        base = self.seed[name]
        return pd.concat([base[base.index <= self.seed_end], fs]).sort_index()

    def revisions(self, name: str, rec: dict) -> list[dict]:
        """新快照 rec 与已有首次取值不同的观测日（不含 rec 本身首次提供的日期）。"""
        fs, src = self.first_seen(name, parse_iso(rec["received_at"]))
        s = self.index.parsed(rec)
        out = []
        for d, v in s[s.index > self.seed_end].items():
            if d in fs.index and src[d]["sha256"] != rec["sha256"] and float(v) != fs[d]:
                out.append(dict(source=name, obs_date=str(d.date()), first_value=fs[d], new_value=float(v),
                                first_snapshot=src[d]["file"], new_snapshot=rec["file"]))
        return out


def _reject_constant(value):
    raise ValueError(f"非法 JSON 常量 {value}")


def check_local(env, log):
    """先报告残留，再按当日载荷和索引核对完整证据。"""
    from pathlib import Path
    from . import attest, closures, payload

    root = Path(env.data_dir)
    path = root
    try:
        dirs = [root / n for n in ("snapshots", "attest", "tsa", "clock")] + [Path(closures.EVID)]
        leftovers = sorted(str(p) for d in dirs for p in d.rglob(".fwdtmp.*"))
        if leftovers:
            log("【警告，残留临时件】" + "、".join(leftovers))
        index = root / "snapshots/index.jsonl"
        if index.exists():
            with index.open("rb") as stream:
                for i, line in enumerate(stream, 1):
                    path = index
                    if not line.endswith(b"\n"):
                        raise ValueError(f"第 {i} 行缺 LF")
                    rec = json.loads(line, parse_constant=_reject_constant)
                    path = index.parent / rec["file"]
                    if not path.resolve().is_relative_to(index.parent.resolve()):
                        raise ValueError("索引路径越界")
                    if sha256_file(path) != rec["sha256"]:
                        raise ValueError("快照 SHA-256 不符")
        path = payload.path(root)
        for i, line in enumerate(payload.read_lines(root), 1):
            path = payload.path(root)
            row = json.loads(line)
            path = Path(attest.file_path(root, row["date"]))
            if path.exists():
                expected = attest.rebuild_from_payload(row, sha256_bytes(line), i, env.params,
                                                       row["code"]["params_sha256"])
                if path.read_bytes() != canon.line_bytes(expected):
                    raise ValueError("存证摘要与载荷不符")
    except (OSError, ValueError, TypeError, KeyError, payload.ChainError) as exc:
        msg = f"【停止，需人工处置】{path}：{exc}"
        log(msg)
        raise LocalStoreError(msg) from exc
