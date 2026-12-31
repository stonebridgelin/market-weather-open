"""通过 launcher 命令行验收，Linux 系统调用由本机替身提供。"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

LAUNCH = """
import ctypes
import errno
import os
import runpy
import signal
import sys
from types import SimpleNamespace

launcher, parent, result, *args = sys.argv[1:]
sys.platform = "linux"
signal.SIGKILL = 9
os.getppid = lambda: int(parent)

def prctl(option, sig, *unused):
    assert option == 1 and sig == 9
    print("PRCTL", file=sys.stderr, flush=True)
    ctypes.set_errno(errno.EPERM)
    return int(result)

ctypes.CDLL = lambda *args, **kwargs: SimpleNamespace(prctl=prctl)
# 锁文件是否打开由真实文件系统检验；替身只提供 Windows 缺少的 flock。
sys.modules["fcntl"] = SimpleNamespace(LOCK_EX=2, LOCK_NB=4, flock=lambda fd, mode: None)
sys.argv = [launcher, *args]
runpy.run_path(launcher, run_name="__main__")
"""


@pytest.mark.parametrize("kind", ["update", "compute"])
@pytest.mark.parametrize(
    "expected, actual, prctl, code",
    [("4242", "4243", "0", 6), ("4242", "4242", "-1", 6),
     (None, "4242", "0", 6), ("bad", "4242", "0", 6),
     ("0", "4242", "0", 6), ("4242", "4242", "0", 0)],
)
def test_r3_linux_launcher(tmp_path, kind, expected, actual, prctl, code):
    pkg = tmp_path / "stocks"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / f"{kind}.py").write_text(
        "from pathlib import Path\nimport sys\n"
        "Path('ran').write_text(repr(sys.argv[1:]), encoding='utf-8')\n",
        encoding="utf-8",
    )
    lock = tmp_path / "writer.lock"
    plan = tmp_path / "plan.json"
    update = kind == "update"
    args = [str(tmp_path)]
    if update:
        args += [str(lock), str(plan)]
    if expected is not None:
        args.append(expected)
    launcher = ROOT / "tools" / f"stocks_job_launch_{kind}.py"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH") if key in os.environ}
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", LAUNCH, str(launcher), actual, prctl, *args],
        cwd=tmp_path, env=env, input="GO\n", capture_output=True, encoding="utf-8", timeout=15,
    )
    assert run.returncode == code, (run.stdout, run.stderr)
    assert ("PRCTL" in run.stderr) is (expected == "4242")
    assert lock.exists() is (update and code == 0)
    assert run.stdout.splitlines() == (["LOCKED"] if update and code == 0 else [])
    ran = tmp_path / "ran"
    if code == 0:
        assert ran.read_text(encoding="utf-8") == repr(["--plan", str(plan)] if update else [])
    else:
        assert not ran.exists()


@pytest.mark.parametrize("kind", ["update", "compute"])
def test_r4_linux_launcher_without_pid_exits_6(tmp_path, kind):
    """修复 R4 守护：调用方没跟上 PID 参数时，Linux 分支在取锁与导入之前以 6 退出，并明确报出原因。"""
    pkg = tmp_path / "stocks"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / f"{kind}.py").write_text(
        "from pathlib import Path\nPath('ran').write_text('ran', encoding='utf-8')\n", encoding="utf-8",
    )
    lock = tmp_path / "writer.lock"
    args = [str(tmp_path), str(lock), str(tmp_path / "plan.json")] if kind == "update" else [str(tmp_path)]
    launcher = ROOT / "tools" / f"stocks_job_launch_{kind}.py"
    env = {key: os.environ[key] for key in ("SYSTEMROOT", "WINDIR", "PATH") if key in os.environ}
    run = subprocess.run(
        [sys.executable, "-I", "-B", "-X", "utf8", "-c", LAUNCH, str(launcher), "4242", "0", *args],
        cwd=tmp_path, env=env, input="GO\n", capture_output=True, encoding="utf-8", timeout=15,
    )
    assert run.returncode == 6, (run.stdout, run.stderr)
    assert "缺少有效的包装进程 PID" in run.stderr
    assert "PRCTL" not in run.stderr
    assert run.stdout == ""
    assert not lock.exists()
    assert not (tmp_path / "ran").exists()
