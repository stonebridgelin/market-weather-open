"""测试公共设置：把仓库根目录放进导入路径，使测试能导入 wx 包。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

"""仓库根 conftest：测试环境的密钥变量隔离，对全仓库测试生效（T04 W1-I01-3、W3-I02）。

每个测试开始前，从进程环境中移除所有命中 wx_job 密钥识别规则（tools/wx_job.py 的 is_secret_env：名字规则、
前缀、URL 用户信息值规则）的宿主变量，使测试结果不取决于运行的机器（例如宿主的 *SESSION* 变量恰含测试路径片段时，
wx_job 会按"路径含密钥拒绝运行"规则停止）。只改测试进程环境，不放宽生产检查。
需要合成密钥的测试在此之后自行注入（如 tests/test_wx_job.py 的合成标记、各用例传给 wx_job 的合成环境）。
"""
import importlib.util
import os
import sys
from pathlib import Path

import pytest
import tests  # noqa: F401  提前固定 tests 指向仓库根的测试目录，避免被 web_build/tests 顶替

_WX_JOB = Path(__file__).resolve().parents[1] / "tools" / "wx_job.py"
if "wx_job" in sys.modules:
    _wx_job = sys.modules["wx_job"]
else:                                              # 以模块名 wx_job 注册，与 tests/test_wx_job.py 的导入共用同一对象
    _spec = importlib.util.spec_from_file_location("wx_job", _WX_JOB)
    _wx_job = importlib.util.module_from_spec(_spec)
    sys.modules["wx_job"] = _wx_job
    _spec.loader.exec_module(_wx_job)


def _isolate(mp):
    for k, v in list(os.environ.items()):
        if _wx_job.is_secret_env(k, v):
            mp.delenv(k, raising=False)


@pytest.fixture(autouse=True)
def _isolated_secrets(monkeypatch):
    _isolate(monkeypatch)


@pytest.fixture
def isolate_secret_env():
    """返回隔离函数，供在用例内先设置宿主变量、再验证隔离效果的测试调用。"""
    return _isolate
