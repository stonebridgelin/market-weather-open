"""两项作业的文件、锁和 /1 恢复。所有现场均为临时目录中的合成数据。"""
import datetime as dt
import errno
import hashlib
import json
import os
import stat
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from wx import fs_primitives as fs
import test_wx_job as wx_cases
import test_wx_job_history60 as history
import test_stocks_job as stocks_cases
import stocks_job as stocks

wx = wx_cases.J


def test_unique_temporaries_and_mode(tmp_path, monkeypatch):
    target = tmp_path / "test.csv"
    sibling = tmp_path / "test.csv.tmp"
    sibling.write_bytes(b"other")
    mask = os.umask(0o022)
    try:
        fs.atomic_write_bytes(target, b"old")
    finally:
        os.umask(mask)
    assert stat.S_IMODE(target.stat().st_mode) == 0o644
    target.chmod(0o640)
    barrier = threading.Barrier(2, timeout=5)
    seen = []
    replace = os.replace

    def together(src, dst):
        seen.append(src)
        barrier.wait()
        replace(src, dst)

    monkeypatch.setattr(os, "replace", together)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(lambda data: fs.atomic_write_bytes(target, data), [b"one", b"two"]))
    assert len(set(seen)) == 2
    assert stat.S_IMODE(target.stat().st_mode) == 0o640
    assert target.read_bytes() in (b"one", b"two")
    assert sibling.read_bytes() == b"other"
    assert set(tmp_path.iterdir()) == {sibling, target}


@pytest.mark.parametrize("stage", ["write", "fsync", "replace", "directory"])
def test_atomic_write_faults(tmp_path, monkeypatch, stage):
    target = tmp_path / "test.csv"
    target.write_bytes(b"old")
    sync = os.fsync

    def fault(*args):
        if stage == "directory" and not stat.S_ISDIR(os.fstat(args[0]).st_mode):
            return sync(*args)
        raise OSError(errno.EIO, "注入失败")

    monkeypatch.setattr(os, "fsync" if stage == "directory" else stage, fault)
    with pytest.raises(OSError) as error:
        fs.atomic_write_text(target, "new")
    assert isinstance(error.value, fs.DirSyncFailed) == (stage == "directory")
    assert target.read_bytes() == (b"new" if stage == "directory" else b"old")
    assert list(tmp_path.iterdir()) == [target]


def test_short_write(tmp_path, monkeypatch):
    write = os.write
    monkeypatch.setattr(os, "write", lambda fd, data: write(fd, data[:2]))
    fs.atomic_write_bytes(tmp_path / "x", b"12345")
    assert (tmp_path / "x").read_bytes() == b"12345"


def test_contention_and_flock_errors(tmp_path, monkeypatch):
    import fcntl
    held = fs.FileLock(tmp_path / "job.lock")
    assert held.try_acquire()
    try:
        assert not fs.FileLock(held.path).try_acquire()
    finally:
        held.release()

    def denied(*args):
        raise PermissionError(errno.EACCES, "注入权限错误")

    monkeypatch.setattr(fcntl, "flock", denied)
    with pytest.raises(PermissionError):
        held.try_acquire()


@pytest.mark.parametrize("job", [wx, stocks])
@pytest.mark.parametrize("lock", ["wrapper_lock", "writer"])
def test_job_lock_io_exit(tmp_path, monkeypatch, job, lock, capsys):
    opts = job.Options(root=tmp_path, environ={})
    path = getattr(job.Ctx(opts), lock).path
    acquire = job.FileLock.try_acquire

    def denied(self):
        if self.path == path:
            raise PermissionError(errno.EACCES, "注入权限错误")
        return acquire(self)

    monkeypatch.setattr(job.FileLock, "try_acquire", denied)
    assert job.run(opts) == 19
    assert path.name in capsys.readouterr().err
    assert not job.Ctx(opts).txn_path.exists()


def test_recovery_preserves_distinct_observations_and_missing_file(tmp_path, capsys):
    proj = wx_cases.Proj(tmp_path)
    rel = "aggs/SPY.csv"
    target = proj.store / rel
    before = target.read_bytes()
    proj.set_control(update={"actions": [{"op": "write", "rel": rel, "text": "partial"}],
                             "log": {"SPY": "失败"}})
    assert proj.run() == 25
    run = proj.last_run()
    assert target.read_bytes() == before
    copy = run / "restore_evidence" / rel
    assert copy.read_bytes() == b"partial"
    assert rel in capsys.readouterr().err
    note = json.loads(Path(str(copy) + ".json").read_text())
    assert note["sha256"] == hashlib.sha256(b"partial").hexdigest()
    assert note["current_exists"] is True and dt.datetime.fromisoformat(note["saved_at"]).tzinfo
    entry = next(e for e in proj.txn()["files"] if e["rel"] == rel)
    for value in (b"partial", b"another", None):
        if value is None:
            target.unlink()
        else:
            target.write_bytes(value)
        wx._restore_group(proj.store, run / "store_before", run / "store_partial", [entry])
        assert target.read_bytes() == before
    assert copy.read_bytes() == b"partial"
    assert Path(str(copy) + "_1").read_bytes() == b"another"
    assert not json.loads(Path(str(copy) + "_2.json").read_text())["current_exists"]


@pytest.mark.parametrize("phase,code", [("judge", 14), ("gate", 12), ("quarantine", 19)])
def test_failed_evidence_stops_before_overwrite(tmp_path, monkeypatch, phase, code, capsys):
    proj = wx_cases.Proj(tmp_path)
    rel = "aggs/SPY.csv"
    if phase == "gate":
        wx_cases.make_open_txn(proj, monkeypatch)
    else:
        proj.set_control(update={"actions": [{"op": "write", "rel": rel, "text": "partial\n"}],
                                 "log": {"SPY": "失败"}})
    replace = os.replace

    def injected(src, dst):
        if "restore_evidence" in Path(dst).parts:
            raise OSError("现场写入失败")
        if phase == "quarantine" and dst == proj.txn_path and json.loads(Path(src).read_bytes())["state"] == "quarantined":
            raise OSError("隔离写入失败")
        replace(src, dst)

    monkeypatch.setattr(os, "replace", injected)
    assert proj.run() == code
    assert (proj.store / rel).read_bytes() == b"partial\n"
    assert proj.txn()["state"] == ("open" if phase == "quarantine" else "quarantined")
    err = capsys.readouterr().err
    assert "现场写入失败" in err
    if phase == "quarantine":
        assert "隔离写入失败" in err


def test_history60_sync_failure_after_commit(tmp_path, monkeypatch):
    proj = wx_cases.Proj(tmp_path)
    history.setup(proj, history.mk_hist())
    sync = wx.fsync_parent

    def fail(path):
        if path.name == "history60.json":
            raise fs.DirSyncFailed("注入目录故障")
        return sync(path)

    monkeypatch.setattr(wx, "fsync_parent", fail)
    assert proj.run() == 0
    assert (proj.site / "history60.json").is_file()
    row, = history.h60_rows(proj)
    assert row["result"] == "alarm" and "已更新" in row["detail"] and "父目录同步失败" in row["detail"]


def test_stocks_evidence_on_nonzero_update(tmp_path, capsys):
    proj = stocks_cases.SProj(tmp_path).ready()
    before = proj.managed()
    proj.advance(stocks_cases.D_HALF)
    rel = "aggs/BBB.csv"
    proj.set_control(yahoo={"actions": {"BBB": [{"op": "write", "rel": rel, "text": "partial"},
                                                 {"op": "exit", "code": 1}]}})
    assert proj.run() == 22
    assert proj.managed() == before
    copy = proj.last_run() / "restore_evidence" / rel
    assert copy.read_bytes() == b"partial"
    assert json.loads(Path(str(copy) + ".json").read_text())["sha256"] == hashlib.sha256(b"partial").hexdigest()
    assert rel in capsys.readouterr().err


def test_retry_syncs_equal_bytes_after_interruption(tmp_path, monkeypatch):
    proj = wx_cases.Proj(tmp_path)
    rel = "aggs/SPY.csv"
    before = (proj.store / rel).read_bytes()
    wx_cases.make_open_txn(proj, monkeypatch)
    original = fs.fsync_parent
    synced = []

    def interrupt(path):
        if path == proj.store / rel:
            synced.append(path)
            raise fs.DirSyncFailed("恢复目标同步失败")
        original(path)

    with monkeypatch.context() as patch:
        patch.setattr(fs, "fsync_parent", interrupt)
        assert proj.run() == 12
    assert (proj.store / rel).read_bytes() == before
    assert proj.txn()["state"] == "quarantined"
    owner = __import__(wx._restore_group.__module__)
    with monkeypatch.context() as patch:
        patch.setattr(owner, "fsync_parent", interrupt)
        assert proj.run() == 12
    assert synced == [proj.store / rel] * 2
    assert proj.run() == 0


@pytest.mark.parametrize("job", ["wx", "stocks"])
@pytest.mark.parametrize("phase", ["replace", "dirsync"])
def test_txn_close_failure_reports_visible_state(tmp_path, monkeypatch, capsys, job, phase):
    """N18-B-01：仅在本轮写 closed 时故障，核对真实文件、退出码和两处提示。"""
    proj = wx_cases.Proj(tmp_path) if job == "wx" else stocks_cases.SProj(tmp_path).ready()
    formal = proj.formal()
    replace, sync = os.replace, fs.fsync_parent
    faults = []

    def fail_replace(src, dst):
        if dst == proj.txn_path and json.loads(Path(src).read_bytes())["state"] == "closed":
            faults.append("replace")
            raise OSError("注入替换失败")
        replace(src, dst)

    def fail_sync(path):
        if path == proj.txn_path and proj.txn()["state"] == "closed":
            faults.append("dirsync")
            raise fs.DirSyncFailed("注入替换后父目录同步失败")
        sync(path)

    if phase == "replace":
        monkeypatch.setattr(os, "replace", fail_replace)
    else:
        monkeypatch.setattr(fs, "fsync_parent", fail_sync)
    capsys.readouterr()
    assert proj.run() == 13
    assert faults == [phase]
    run = proj.last_run()
    rows = [r for r in proj.runs_rows() if r["run_id"] == run.name]
    close, = [r for r in rows if r["step"] == "txn_close"]
    assert close["result"] == "stop"
    assert proj.txn()["run_id"] == run.name
    assert proj.txn()["state"] == ("closed" if phase == "dirsync" else "open")
    assert proj.formal() == formal and not (run / "staging").exists()
    for message in (close["detail"], capsys.readouterr().err):
        if phase == "dirsync":
            assert "已替换为 closed、持久性未确认" in message and "事务保持 open" not in message
        else:
            assert "事务保持 open" in message and "已替换为 closed" not in message
