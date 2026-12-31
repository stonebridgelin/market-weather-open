"""收据文件 data/forward/rwarn_forward_receipts.csv（只追加，设计 4.3）。在取得并核验令牌之后写入；
每个有效令牌一行。载荷不回写，因而没有循环依赖。"""
from __future__ import annotations
import csv, os

FILE = "rwarn_forward_receipts.csv"
COLS = ["date", "payload_hash", "attest_hash", "tsa", "gen_time", "accuracy_s", "accuracy_source",
        "conservative_time", "tsr_file", "tsr_sha256", "valid", "evidence"]


def path(data_dir):
    return os.path.join(data_dir, FILE)


def _writer(path, columns):
    """csv 每次整行调用 write，表头与数据行分别同步。"""
    from .fsio import append_line

    class Sink:
        def write(self, text):
            append_line(path, text.encode("utf-8"))

    writer = csv.DictWriter(Sink(), fieldnames=columns, lineterminator="\n")
    if not os.path.exists(path) or os.path.getsize(path) == 0:
        writer.writeheader()
    return writer


def append(data_dir: str, row: dict):
    key = ("date", "attest_hash", "tsr_sha256")
    if row.get("tsr_sha256") and any(all(r[k] == row.get(k) for k in key) for r in load(data_dir)):
        return
    _writer(path(data_dir), COLS).writerow({k: row.get(k) for k in COLS})


def load(data_dir: str) -> list[dict]:
    p = path(data_dir)
    if not os.path.exists(p):
        return []
    with open(p, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))
