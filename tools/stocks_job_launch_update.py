"""stocks_job 更新子进程的固定启动脚本（设计 T05 v1.4 第 3.2 节第 1 项；同 wx_job_launch_update.py 的握手协议）。

Linux 的命令末尾还须附包装器 PID。

只由 tools/stocks_job.py 调用：python stocks_job_launch_update.py <项目根> <stocks_store_writer.lock 路径> <plan.json>
1. 非阻塞取 stocks_store_writer.lock 的操作系统独占锁；取不到立即非零退出，绝不等待；
2. 取得后向标准输出写一行 LOCKED，再从标准输入等待一行 GO；EOF 或其他内容立即退出，不导入 stocks.update；
3. 收到 GO 才导入并执行 stocks.update --plan <plan.json>；导入的 stocks 包不在 <项目根>/stocks 下 → 非零退出。
   锁一直持有到本进程结束，由操作系统释放。
0. 取锁之前（迁移实现 1 修复 R2 F1）：Linux 上设 PR_SET_PDEATHSIG=SIGKILL，包装进程被杀时本进程随之结束；
   设定失败或设定前包装进程已结束 → 以 6 退出，不取锁。
"""
import importlib.util
import os
import sys
from pathlib import Path

_LOCK_FILE = None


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


def _try_lock(path):
    source = Path(__file__).resolve().parents[1] / "wx" / "fs_primitives.py"
    spec = importlib.util.spec_from_file_location("_mw_fs_primitives", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lock = module.FileLock(path)
    return lock if lock.try_acquire() else None


def main() -> int:
    global _LOCK_FILE
    linux = sys.platform.startswith("linux")
    if linux:
        try:
            expected_pid = int(sys.argv.pop(4), 10)
            if expected_pid <= 0:
                raise ValueError
        except (IndexError, ValueError):
            print("缺少有效的包装进程 PID，退出", file=sys.stderr)
            return 6
    else:
        expected_pid = 0
    if len(sys.argv) != 4:
        print("用法：stocks_job_launch_update.py <项目根> <stocks_store_writer.lock 路径> <plan.json>", file=sys.stderr)
        return 2
    root, lock_path, plan = sys.argv[1], sys.argv[2], sys.argv[3]
    try:
        if not _die_with_parent(expected_pid):
            print("父进程 PID 与包装进程不符，退出，不取锁", file=sys.stderr)
            return 6
    except OSError as ex:
        print(f"无法设定随包装进程结束：{ex}", file=sys.stderr)
        return 6
    try:
        _LOCK_FILE = _try_lock(lock_path)
    except OSError as ex:
        print(f"无法打开 stocks_store_writer.lock：{type(ex).__name__}", file=sys.stderr)
        return 3
    if _LOCK_FILE is None:
        print("stocks_store_writer.lock 已被其他进程持有，立即退出（不等待）", file=sys.stderr)
        return 3
    sys.stdout.write("LOCKED\n")
    sys.stdout.flush()
    line = sys.stdin.readline()
    if line.rstrip("\r\n") != "GO":
        print("未收到 GO（EOF 或其他内容），退出，不写 STORE", file=sys.stderr)
        return 4
    try:
        sys.stdin.close()
    except OSError:
        pass
    sys.path.insert(0, root)
    import stocks
    where = os.path.normcase(os.path.abspath(os.path.dirname(stocks.__file__)))
    if where != os.path.normcase(os.path.abspath(os.path.join(root, "stocks"))):
        print(f"导入的 stocks 不在项目根下：{where}", file=sys.stderr)
        return 5
    import runpy
    sys.argv = [os.path.join(root, "stocks", "update.py"), "--plan", plan]
    runpy.run_module("stocks.update", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
