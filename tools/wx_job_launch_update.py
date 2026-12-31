"""wx_job 第 3 步更新子进程的固定启动脚本（设计 T04 v1.6 第 2.1 节第 1 步：R5-B01、Gemini R5-S01）。

Linux 命令末尾另传包装器 PID。取锁或导入业务前设置父死亡信号并复核 PID，失败退 6。
只由 tools/wx_job.py 调用：python wx_job_launch_update.py <项目根> <store_writer.lock 路径>
1. 以非阻塞方式取 store_writer.lock 的操作系统独占锁；取不到立即以非零退出，绝不等待；
2. 取得后向标准输出写一行 LOCKED，再从标准输入等待包装进程回写的一行 GO；
   读到 EOF（包装进程已死、管道关闭）或其他内容立即退出，不导入 wx.update、不写 STORE；
3. 收到 GO 才导入并执行 wx.update（等同于在项目根执行 python -m wx.update）。
   锁一直持有到本进程结束，由操作系统释放。
"""
import importlib.util
import os
import sys
from pathlib import Path

_LOCK_FILE = None          # 模块级引用：锁句柄存活到进程结束


def _try_lock(path):
    source = Path(__file__).resolve().parents[1] / "wx" / "fs_primitives.py"
    spec = importlib.util.spec_from_file_location("_mw_fs_primitives", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    lock = module.FileLock(path)
    return lock if lock.try_acquire() else None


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
    global _LOCK_FILE
    linux = sys.platform.startswith("linux")
    if linux:
        try:
            pid = sys.argv.pop(3)
            if not pid.isascii() or not pid.isdecimal() or int(pid) <= 0:
                raise ValueError
            expected_pid = int(pid)
        except (IndexError, ValueError):
            print("缺少有效的包装进程 PID，退出", file=sys.stderr)
            return 6
    if len(sys.argv) != 3:
        print("用法：wx_job_launch_update.py <项目根> <store_writer.lock 路径>", file=sys.stderr)
        return 2
    if linux:
        try:
            if not _die_with_parent(expected_pid):
                print("父进程 PID 与包装器不符，退出", file=sys.stderr)
                return 6
        except (AttributeError, OSError) as ex:
            print(f"无法设置父死亡信号：{ex}", file=sys.stderr)
            return 6
    root, lock_path = sys.argv[1], sys.argv[2]
    try:
        _LOCK_FILE = _try_lock(lock_path)
    except OSError as ex:
        print(f"无法打开 store_writer.lock：{type(ex).__name__}", file=sys.stderr)
        return 3
    if _LOCK_FILE is None:
        print("store_writer.lock 已被其他进程持有，立即退出（不等待）", file=sys.stderr)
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
    import runpy
    sys.argv = [os.path.join(root, "wx", "update.py")]
    runpy.run_module("wx.update", run_name="__main__", alter_sys=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
