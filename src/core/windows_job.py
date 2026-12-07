"""Windows job ownership and committed-memory limits for the mesh worker."""

import ctypes as ct
from ctypes import wintypes as wt


class _BasicLimits(ct.Structure):
    _fields_ = [
        ("per_process_time", ct.c_longlong), ("per_job_time", ct.c_longlong),
        ("flags", wt.DWORD), ("min_working_set", ct.c_size_t), ("max_working_set", ct.c_size_t),
        ("active_processes", wt.DWORD), ("affinity", ct.c_size_t),
        ("priority_class", wt.DWORD), ("scheduling_class", wt.DWORD),
    ]


class _ExtendedLimits(ct.Structure):
    _fields_ = [
        ("basic", _BasicLimits), ("io_counters", ct.c_ulonglong * 6),
        ("process_limit", ct.c_size_t), ("job_limit", ct.c_size_t),
        ("peak_process", ct.c_size_t), ("peak_job", ct.c_size_t),
    ]


class WindowsJob:
    _EXTENDED_LIMITS = 9
    _JOB_MEMORY = 0x200
    _KILL_ON_CLOSE = 0x2000
    _PROCESS_RIGHTS = 0x0001 | 0x0100  # PROCESS_TERMINATE | PROCESS_SET_QUOTA

    def __init__(self, limit_bytes):
        kernel = ct.WinDLL("kernel32", use_last_error=True)

        def api(name, result, *args):
            function = getattr(kernel, name)
            function.restype = result
            function.argtypes = args
            return function

        create = api("CreateJobObjectW", wt.HANDLE, ct.c_void_p, wt.LPCWSTR)
        set_info = api("SetInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p, wt.DWORD)
        self._query = api("QueryInformationJobObject", wt.BOOL, wt.HANDLE, ct.c_int, ct.c_void_p,
                          wt.DWORD, ct.c_void_p)
        self._open = api("OpenProcess", wt.HANDLE, wt.DWORD, wt.BOOL, wt.DWORD)
        self._assign = api("AssignProcessToJobObject", wt.BOOL, wt.HANDLE, wt.HANDLE)
        self._terminate = api("TerminateJobObject", wt.BOOL, wt.HANDLE, wt.UINT)
        self._close = api("CloseHandle", wt.BOOL, wt.HANDLE)
        self._handle = create(None, None)
        if not self._handle:
            raise ct.WinError(ct.get_last_error())
        limits = _ExtendedLimits()
        limits.basic.flags = self._JOB_MEMORY | self._KILL_ON_CLOSE
        limits.job_limit = limit_bytes
        if not set_info(self._handle, self._EXTENDED_LIMITS, ct.byref(limits), ct.sizeof(limits)):
            error = ct.WinError(ct.get_last_error())
            self._close(self._handle)
            raise error

    def assign(self, pid):
        process = self._open(self._PROCESS_RIGHTS, False, pid)
        if not process:
            raise ct.WinError(ct.get_last_error())
        try:
            if not self._assign(self._handle, process):
                raise ct.WinError(ct.get_last_error())
        finally:
            self._close(process)

    def peak_commit(self):
        limits = _ExtendedLimits()
        if not self._query(self._handle, self._EXTENDED_LIMITS, ct.byref(limits), ct.sizeof(limits), None):
            raise ct.WinError(ct.get_last_error())
        return limits.peak_job

    def terminate(self):
        if not self._terminate(self._handle, 1):
            raise ct.WinError(ct.get_last_error())

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self._close(self._handle)
