"""存证摘要（设计 4.3）：规范 JSON，保存为 data/forward/attest/<date>.attest.json（规范字节，无结尾换行）；
attest_hash = SHA-256(文件字节)。同一日只生成一次；已存在则原样复用（只重试同一摘要的存证）。"""
from __future__ import annotations
from .fsio import write_new, LocalStoreError
import json, os
from . import canon
from .config import sha256_bytes

SCHEMA = "rfwd-attest-1"


def build(date: str, payload_hash: str, payload_lines: int, mr_info: dict, snapshot_manifest_hash: str,
          P: dict, fwd_params_sha256: str) -> dict:
    return dict(schema=SCHEMA, date=date, run_id=f"{date}-{payload_hash[:16]}", payload_hash=payload_hash,
                payload_file_lines=payload_lines, mr_file_lines=mr_info.get("file_lines"),
                mr_last_line_hash=mr_info.get("last_line_hash"), snapshot_manifest_hash=snapshot_manifest_hash,
                design_sha256=P["design_sha256"], params_sha256=fwd_params_sha256,
                rwarn_params_sha256=P["rwarn_params_sha256"], chain_genesis=P["chain_genesis"])


def snapshot_manifest_from_payload(payload: dict) -> str:
    """由载荷的 inputs 还原当次运行的快照清单哈希：与 daily 中
    canon.hash_obj([{source, sha256, received_at, file} …按来源名排序]) 逐字段相同（载荷只引用本次运行保存的快照）。"""
    from . import canon
    inp = payload["inputs"]
    return canon.hash_obj([dict(source=n, sha256=inp[n]["snapshot_sha256"], received_at=inp[n]["received_at"],
                                file=inp[n]["snapshot_file"]) for n in sorted(inp) if inp[n]["snapshot_sha256"] is not None])


def rebuild_from_payload(payload: dict, payload_hash: str, payload_lines: int, P: dict, fwd_params_sha256: str) -> dict:
    """Gemini-B1：载荷已入链而摘要未写出时，按载荷确定性还原该日存证摘要。"""
    mr = payload["mr"]
    return build(payload["date"], payload_hash, payload_lines,
                 dict(file_lines=mr.get("file_lines"), last_line_hash=mr.get("last_line_hash")),
                 snapshot_manifest_from_payload(payload), P, fwd_params_sha256)


def file_path(data_dir: str, date: str) -> str:
    return os.path.join(data_dir, "attest", f"{date}.attest.json")


def write_once(data_dir: str, summary: dict) -> tuple[str, bytes]:
    p = file_path(data_dir, summary["date"])
    os.makedirs(os.path.dirname(p), exist_ok=True)
    b = canon.line_bytes(summary)
    if os.path.exists(p):
        with open(p, "rb") as f:
            old = f.read()
        if old != b:
            raise LocalStoreError(f"{summary['date']} 已有不同的存证摘要，拒绝生成第二份（每日唯一）")
        return sha256_bytes(old), old
    write_new(p, b)
    return sha256_bytes(b), b


def read(data_dir: str, date: str) -> tuple[str, bytes] | None:
    p = file_path(data_dir, date)
    if not os.path.exists(p):
        return None
    with open(p, "rb") as f:
        b = f.read()
    return sha256_bytes(b), b
