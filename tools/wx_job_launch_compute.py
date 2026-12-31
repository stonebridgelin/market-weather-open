"""wx_job 第 5 步推理子进程的固定启动脚本（设计 T04 v1.6 第 2.1 节第 5 步：R2-B01、R3-I01、Gemini-B1）。

Linux 命令末尾另传包装器 PID。取锁或导入业务前设置父死亡信号并复核 PID，失败退 6。
只由 tools/wx_job.py 以 `python -I -B` 调用：python -I -B wx_job_launch_compute.py <runs/<run_id>/pkg>
- -I：不读 PYTHONPATH 等 PYTHON* 变量，不把脚本目录、当前目录与用户目录加入导入路径；-B：不写字节码缓存。
- 把 pkg 插入 sys.path 首位后执行 wx.compute，使 wx/config.py、wx/data.py 按模块位置读到的参数与
  公司行动文件只能是 pkg/wx/ 下的冻结副本。导入的 wx 包不在 pkg 下时立即以非零退出。
"""
import os
import sys


def _die_with_parent(expected_pid: int) -> bool:
    """Linux 先设父死亡信号，再排除启动期间已被其他进程收养的情况。"""
    import ctypes
    import signal

    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:  # PR_SET_PDEATHSIG
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))
    return os.getppid() == expected_pid


def main() -> int:
    linux = sys.platform.startswith("linux")
    if linux:
        try:
            pid = sys.argv.pop(2)
            if not pid.isascii() or not pid.isdecimal() or int(pid) <= 0:
                raise ValueError
            expected_pid = int(pid)
        except (IndexError, ValueError):
            print("缺少有效的包装进程 PID，退出", file=sys.stderr)
            return 6
    if len(sys.argv) != 2:
        print("用法：python -I -B wx_job_launch_compute.py <pkg 目录>", file=sys.stderr)
        return 2
    if linux:
        try:
            if not _die_with_parent(expected_pid):
                print("父进程 PID 与包装器不符，退出", file=sys.stderr)
                return 6
        except (AttributeError, OSError) as ex:
            print(f"无法设置父死亡信号：{ex}", file=sys.stderr)
            return 6
    pkg = os.path.abspath(sys.argv[1])
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    sys.path.insert(0, pkg)
    import wx
    where = os.path.normcase(os.path.abspath(os.path.dirname(wx.__file__)))
    if where != os.path.normcase(os.path.join(pkg, "wx")):
        print(f"导入的 wx 不在冻结副本中：{where}", file=sys.stderr)
        return 5
    import runpy
    sys.argv = [os.path.join(pkg, "wx", "compute.py")]
    runpy.run_module("wx.compute", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
