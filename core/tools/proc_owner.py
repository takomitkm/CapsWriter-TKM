# coding: utf-8
"""子进程所有权：Windows Job Object kill-on-close。

为什么不用 pid 文件 + 镜像名：`python.exe` 的另一个实例可能同名，pid 还会
被系统复用；单靠这些无法证明"这个进程是我拉起来的"，误杀别家进程的代价
很大（P1-3）。

Windows 上把子进程放进一个 Job Object 并设
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE：只要本进程还持有 job 句柄，子进程就是
我们的；句柄一关（正常退出、异常崩溃），整棵子进程树由内核回收，不依赖
我们能不能跑到收尾代码。POSIX 上退化为 no-op（进程组由父进程管理）。
"""
from __future__ import annotations

import os
import subprocess

IS_WIN = os.name == 'nt'

# Windows 常量
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
_JobObjectExtendedLimitInformation = 9
_PROCESS_SET_QUOTA = 0x0100
_PROCESS_TERMINATE = 0x0001
_PROCESS_QUERY_INFORMATION = 0x0400


class ProcessOwner:
    """持有一个 Job Object 句柄；close() 时内核回收整棵子进程树。"""

    def __init__(self, pid: int):
        self.pid = int(pid)
        self._job = None
        if IS_WIN:
            self._job = self._create_job()

    # ---------------------------------------------------------------- win32
    @staticmethod
    def _create_job():
        import ctypes
        from ctypes import wintypes

        class JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('PerProcessUserTimeLimit', ctypes.c_int64),
                ('PerJobUserTimeLimit', ctypes.c_int64),
                ('LimitFlags', wintypes.DWORD),
                ('MinimumWorkingSetSize', ctypes.c_size_t),
                ('MaximumWorkingSetSize', ctypes.c_size_t),
                ('ActiveProcessLimit', wintypes.DWORD),
                ('Affinity', ctypes.c_size_t),
                ('PriorityClass', wintypes.DWORD),
                ('SchedulingClass', wintypes.DWORD),
            ]

        class IO_COUNTERS(ctypes.Structure):
            _fields_ = [
                ('ReadOperationCount', ctypes.c_uint64),
                ('WriteOperationCount', ctypes.c_uint64),
                ('OtherOperationCount', ctypes.c_uint64),
                ('ReadTransferCount', ctypes.c_uint64),
                ('WriteTransferCount', ctypes.c_uint64),
                ('OtherTransferCount', ctypes.c_uint64),
            ]

        class JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
            _fields_ = [
                ('BasicLimitInformation', JOBOBJECT_BASIC_LIMIT_INFORMATION),
                ('IoInfo', IO_COUNTERS),
                ('ProcessMemoryLimit', ctypes.c_size_t),
                ('JobMemoryLimit', ctypes.c_size_t),
                ('PeakProcessMemoryUsed', ctypes.c_size_t),
                ('PeakJobMemoryUsed', ctypes.c_size_t),
            ]

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.CreateJobObjectW.restype = wintypes.HANDLE
        job = kernel32.CreateJobObjectW(None, None)
        if not job:
            return None
        info = JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
        info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        ok = kernel32.SetInformationJobObject(
            job, _JobObjectExtendedLimitInformation,
            ctypes.byref(info), ctypes.sizeof(info))
        if not ok:
            kernel32.CloseHandle(job)
            return None
        return job

    def _assign(self) -> bool:
        if not IS_WIN or not self._job:
            return False
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.WinDLL('kernel32', use_last_error=True)
        kernel32.OpenProcess.restype = wintypes.HANDLE
        handle = kernel32.OpenProcess(
            _PROCESS_SET_QUOTA | _PROCESS_TERMINATE | _PROCESS_QUERY_INFORMATION,
            False, self.pid)
        if not handle:
            return False
        try:
            return bool(kernel32.AssignProcessToJobObject(self._job, handle))
        finally:
            kernel32.CloseHandle(handle)

    # ---------------------------------------------------------------- API
    def attach(self, proc: subprocess.Popen) -> bool:
        """把已拉起的进程放进 job。失败返回 False（调用方应记日志）。"""
        if not IS_WIN:
            return False
        if proc is None or not hasattr(proc, 'pid'):
            return False
        return self._assign()

    def close(self) -> None:
        """关闭 job 句柄：设置了 kill-on-close 时，内核立即回收整棵树。"""
        if self._job:
            try:
                import ctypes
                ctypes.WinDLL('kernel32', use_last_error=True).CloseHandle(self._job)
            except Exception:
                pass
            self._job = None

    def __del__(self):
        self.close()
