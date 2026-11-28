from ctypes import POINTER, Structure, byref, c_ulonglong, sizeof, wintypes
import sys


class MemoryStatus(Structure):
    _fields_ = [
        ("length", wintypes.DWORD),
        ("load", wintypes.DWORD),
        ("total_physical", c_ulonglong),
        ("available_physical", c_ulonglong),
        ("total_page_file", c_ulonglong),
        ("available_page_file", c_ulonglong),
        ("total_virtual", c_ulonglong),
        ("available_virtual", c_ulonglong),
        ("available_extended_virtual", c_ulonglong),
    ]


class SystemResourceSampler:
    def __init__(self):
        self._previous_times = None
        self._system_times = self._memory_status = None
        if sys.platform != "win32":
            return

        from ctypes import WinDLL

        kernel = WinDLL("kernel32")
        self._system_times = kernel.GetSystemTimes
        self._system_times.argtypes = (POINTER(wintypes.FILETIME),) * 3
        self._system_times.restype = wintypes.BOOL
        self._memory_status = kernel.GlobalMemoryStatusEx
        self._memory_status.argtypes = (POINTER(MemoryStatus),)
        self._memory_status.restype = wintypes.BOOL

    def reset(self):
        self._previous_times = None

    def sample(self) -> tuple[int | None, int | None]:
        if self._system_times is None:
            return None, None
        memory = MemoryStatus(length=sizeof(MemoryStatus))
        memory_usage = memory.load if self._memory_status(byref(memory)) else None
        return self._sample_cpu(), memory_usage

    def _sample_cpu(self):
        idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
        if not self._system_times(byref(idle), byref(kernel), byref(user)):
            return None
        idle_ticks, kernel_ticks, user_ticks = (
            value.dwHighDateTime << 32 | value.dwLowDateTime for value in (idle, kernel, user)
        )
        total_ticks = kernel_ticks + user_ticks  # Kernel time includes idle time.
        previous = self._previous_times
        self._previous_times = idle_ticks, total_ticks
        if previous is None:
            return None
        idle_delta = idle_ticks - previous[0]
        total_delta = total_ticks - previous[1]
        if total_delta <= 0 or not 0 <= idle_delta <= total_delta:
            return None
        return round(100 * (total_delta - idle_delta) / total_delta)
