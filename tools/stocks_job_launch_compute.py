"""stocks_job 计算子进程的固定启动脚本（设计 T05 v1.4 第 3.2 节第 4 项）。

Linux 的命令末尾还须附包装器 PID。

只由 tools/stocks_job.py 以 `python -I -B` 调用：python -I -B stocks_job_launch_compute.py <项目根>
- -I：不读 PYTHON* 变量，不把脚本目录、当前目录与用户目录加入导入路径；-B：不写字节码缓存。
- 本面板无模型、无冻结副本：把项目根插入 sys.path 首位后执行 stocks.compute；导入的 stocks 不在
  <项目根>/stocks 下时立即非零退出。读源只由 STOCKS_* 环境变量给出（STORE、池文件、公司行动文件）。
- 迁移实现 1 修复 R2 F1：Linux 上先设 PR_SET_PDEATHSIG=SIGKILL，包装进程被杀时本进程随之结束；
  设定失败或设定前包装进程已结束 → 以 6 退出。
"""
import os
import sys


def _die_with_parent(expected_pid: int) -> bool:
    """迁移实现 1 修复 R2 F1：Linux 上令本进程在父进程（包装器）结束时收到 SIGKILL（prctl PR_SET_PDEATHSIG），
    包装器被杀时本进程随之结束、操作系统释放其锁，不依赖 systemd cgroup 清理。返回 False 表示当前父 PID 与包装器传入的值不同
    （例如本进程已被收养），调用方应立即退出。Windows 由作业对象 KILL_ON_JOB_CLOSE 保证，其他平台不设，均返回 True。
    注意：该信号跟随创建本进程的父线程；包装器只在主线程启动子进程。"""
    if not sys.platform.startswith("linux"):
        return True
    import ctypes
    import signal
    # 比较包装器传入的 PID，避免把启动前接管本进程的父进程误认成包装器。
    libc = ctypes.CDLL(None, use_errno=True)
    if libc.prctl(1, int(signal.SIGKILL), 0, 0, 0) != 0:      # 1 = PR_SET_PDEATHSIG
        err = ctypes.get_errno()
        raise OSError(err, f"prctl(PR_SET_PDEATHSIG) 失败：{os.strerror(err)}")
    return os.getppid() == expected_pid


def main() -> int:
    linux = sys.platform.startswith("linux")
    if linux:
        try:
            expected_pid = int(sys.argv.pop(2), 10)
            if expected_pid <= 0:
                raise ValueError
        except (IndexError, ValueError):
            print("缺少有效的包装进程 PID，退出", file=sys.stderr)
            return 6
    else:
        expected_pid = 0
    if len(sys.argv) != 2:
        print("用法：python -I -B stocks_job_launch_compute.py <项目根>", file=sys.stderr)
        return 2
    root = os.path.abspath(sys.argv[1])
    try:
        if not _die_with_parent(expected_pid):
            print("父进程 PID 与包装进程不符，退出", file=sys.stderr)
            return 6
    except OSError as ex:
        print(f"无法设定随包装进程结束：{ex}", file=sys.stderr)
        return 6
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="backslashreplace")
        except (AttributeError, ValueError):
            pass
    sys.path.insert(0, root)
    import stocks
    where = os.path.normcase(os.path.abspath(os.path.dirname(stocks.__file__)))
    if where != os.path.normcase(os.path.join(root, "stocks")):
        print(f"导入的 stocks 不在项目根下：{where}", file=sys.stderr)
        return 5
    import runpy
    sys.argv = [os.path.join(root, "stocks", "compute.py")]
    runpy.run_module("stocks.compute", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
