"""从调用边界检查公共模块、包装器和更新启动器的隔离。"""
import ast
import os
from pathlib import Path
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[1]
TOOLS = ROOT / "tools"


@pytest.mark.parametrize("script", ["stocks_job", "stocks_job_launch_update", "stocks_job_launch_compute",
                                    "wx_job_launch_update", "job_common", "fs_primitives"])
def test_import_boundary(script):
    path = (ROOT / "wx" if script == "fs_primitives" else TOOLS) / (script + ".py")
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.ImportFrom):
            assert not any(item.name.startswith("_") for item in node.names)
            modules = [node.module]
        elif isinstance(node, ast.Import):
            modules = [item.name for item in node.names]
        else:
            continue
        for name in modules:
            assert "wx_job" not in name.split(".")
            if script in {"job_common", "fs_primitives"}:
                assert name.split(".")[0] in sys.stdlib_module_names or name == "wx.fs_primitives"


def isolated(tmp_path, *args):
    env = {key: os.environ[key] for key in ("PATH", "SYSTEMROOT", "WINDIR") if key in os.environ}
    return subprocess.run([sys.executable, "-I", "-B", *map(str, args)], cwd=tmp_path, env=env,
                          capture_output=True, text=True, timeout=45)


def test_job_common_absolute_path(tmp_path):
    result = isolated(tmp_path, TOOLS / "job_common.py")
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("name", ["wx", "stocks"])
def test_wrapper_direct_and_module_import(tmp_path, name):
    (tmp_path / "job_common.py").write_text("raise AssertionError('不应加载工作目录同名文件')")
    result = isolated(tmp_path, TOOLS / f"{name}_job.py", "--help")
    assert result.returncode == 0 and "--root" in result.stdout, result.stderr
    result = isolated(tmp_path, "-c", """
from pathlib import Path
import importlib
import sys
root, name = sys.argv[1:]
sys.path.insert(0, root)
wrapper = importlib.import_module('tools.' + name + '_job')
import job_common
from wx import fs_primitives
assert Path(job_common.__file__).resolve() == Path(root) / 'tools' / 'job_common.py'
assert wrapper.Job is job_common.Job
assert wrapper.FileLock is job_common.FileLock is fs_primitives.FileLock
assert wrapper.atomic_write_bytes is job_common.atomic_write_bytes is fs_primitives.atomic_write_bytes
assert 'wx.update' not in sys.modules and 'stocks.update' not in sys.modules
""", ROOT, name)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("module", ["wx", "wx.fs_primitives", "job_common"])
def test_wrong_cached_module_is_rejected(tmp_path, module):
    result = isolated(tmp_path, "-c", """
import runpy, sys, types
fake = types.ModuleType(sys.argv[2])
fake.__file__ = '/tmp/other.py'
sys.modules[sys.argv[2]] = fake
runpy.run_path(sys.argv[1])
""", TOOLS / "wx_job.py", module)
    assert result.returncode != 0 and "来源与当前项目不符" in result.stderr


@pytest.mark.parametrize("name", ["wx", "stocks"])
def test_wrapper_from_unrelated_directory(tmp_path, monkeypatch, name):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("PYTHONPATH", raising=False)
    if name == "stocks":
        from test_stocks_job import SProj
        project = SProj(tmp_path)
        child = project.spawn(init=True)
    else:
        from test_wx_job import Proj
        project = Proj(tmp_path)
        child = project.cli()
    output, _ = child.communicate(timeout=90)
    assert child.returncode == 0, output.decode("utf-8", "replace")
    assert project.txn()["state"] == "closed"
    assert project.runs_rows()[-1]["step"] == "done"
