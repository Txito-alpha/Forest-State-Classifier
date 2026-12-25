# -*- coding: utf-8 -*-
"""
runlog - 実行の足跡（どこまで進んだか・メモリ）をファイルに残す

QGIS が何も表示せずに落ちると、ログメッセージパネルの内容も消える。
処理の段階ごとに、時刻・このプロセスのメモリ使用量・空きメモリを
出力フォルダの <名前>_run.log に 1 行ずつ書き、そのたびにディスクへ
書き出す（flush + fsync）。落ちたあとでも、最後の行を見れば
どこで・どれだけメモリを使った状態で止まったかが分かる。

QGIS API には依存しない。

License: GPL v2
"""

from __future__ import annotations

import ctypes
import os
import platform
import sys
import threading
import time
from typing import Optional, Tuple

MB = 1024 * 1024


# ---------------------------------------------------------------------------
# メモリ
# ---------------------------------------------------------------------------
if sys.platform == "win32":
    from ctypes import wintypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                    ("PrivateUsage", ctypes.c_size_t)]

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [("dwLength", wintypes.DWORD),
                    ("dwMemoryLoad", wintypes.DWORD),
                    ("ullTotalPhys", ctypes.c_ulonglong),
                    ("ullAvailPhys", ctypes.c_ulonglong),
                    ("ullTotalPageFile", ctypes.c_ulonglong),
                    ("ullAvailPageFile", ctypes.c_ulonglong),
                    ("ullTotalVirtual", ctypes.c_ulonglong),
                    ("ullAvailVirtual", ctypes.c_ulonglong),
                    ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]


_WIN = {}


def _win_api():
    """引数の型を決めた関数（ほかのモジュールの windll の設定は変えない）。"""
    if not _WIN:
        kernel32 = ctypes.WinDLL("kernel32")
        kernel32.GetCurrentProcess.restype = wintypes.HANDLE
        kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(_MemoryStatusEx)]
        kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
        try:
            psapi = ctypes.WinDLL("psapi")
            get_info = psapi.GetProcessMemoryInfo
        except (OSError, AttributeError):
            get_info = kernel32.K32GetProcessMemoryInfo
        get_info.argtypes = [wintypes.HANDLE,
                             ctypes.POINTER(_ProcessMemoryCounters),
                             wintypes.DWORD]
        get_info.restype = wintypes.BOOL
        _WIN.update(kernel32=kernel32, get_info=get_info)
    return _WIN


def _windows_status():
    ms = _MemoryStatusEx()
    ms.dwLength = ctypes.sizeof(ms)
    if _win_api()["kernel32"].GlobalMemoryStatusEx(ctypes.byref(ms)):
        return ms
    return None


def _windows_memory() -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """(このプロセスの専用メモリ, 空き物理メモリ, コミット可能な残り) バイト。"""
    used = avail = commit = None
    pmc = _ProcessMemoryCounters()
    pmc.cb = ctypes.sizeof(pmc)
    api = _win_api()
    process = api["kernel32"].GetCurrentProcess()
    if api["get_info"](process, ctypes.byref(pmc), pmc.cb):
        used = int(pmc.PrivateUsage)
    ms = _windows_status()
    if ms is not None:
        avail = int(ms.ullAvailPhys)
        commit = int(ms.ullAvailPageFile)
    return used, avail, commit


def _windows_total() -> Optional[int]:
    ms = _windows_status()
    return int(ms.ullTotalPhys) if ms is not None else None


def _linux_memory() -> Tuple[Optional[int], Optional[int], Optional[int]]:
    used = avail = None
    with open("/proc/self/status", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("VmRSS:"):
                used = int(line.split()[1]) * 1024
    with open("/proc/meminfo", encoding="ascii") as fh:
        for line in fh:
            if line.startswith("MemAvailable:"):
                avail = int(line.split()[1]) * 1024
    return used, avail, None


def memory() -> Tuple[Optional[int], Optional[int], Optional[int]]:
    """(このプロセスの使用量, 空き物理メモリ, コミット可能な残り)。分からなければ None。"""
    try:
        if sys.platform == "win32":
            return _windows_memory()
        if os.path.exists("/proc/self/status"):
            return _linux_memory()
    except Exception:  # noqa: BLE001  足跡のための計測で処理を止めない
        return None, None, None
    return None, None, None


def total_memory() -> Optional[int]:
    try:
        if sys.platform == "win32":
            return _windows_total()
        with open("/proc/meminfo", encoding="ascii") as fh:
            for line in fh:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) * 1024
    except Exception:  # noqa: BLE001  足跡のための計測で処理を止めない
        return None
    return None


def _mb(value: Optional[int]) -> str:
    return "?" if value is None else "%d" % (value // MB)


def memory_text() -> str:
    used, avail, commit = memory()
    text = "使用 %sMB / 空き %sMB" % (_mb(used), _mb(avail))
    if commit is not None:
        text += " / コミット残 %sMB" % _mb(commit)
    return text


# ---------------------------------------------------------------------------
# 足跡ファイル
# ---------------------------------------------------------------------------
class RunLog:
    """1 行ごとにディスクへ書き出すログ。書けなくても処理は止めない。"""

    def __init__(self, path: str, interval: float = 2.0):
        self.path = path
        self.interval = interval
        self._lock = threading.Lock()
        self._last_time = 0.0
        self._last_key = None
        self._fh = None
        try:
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            self._fh = open(path, "a", encoding="utf-8")
        except OSError:
            self._fh = None

    def write(self, msg: str) -> None:
        if self._fh is None:
            return
        line = "%s [%s] %s | %s\n" % (
            time.strftime("%Y-%m-%d %H:%M:%S"),
            threading.current_thread().name, msg, memory_text())
        with self._lock:
            try:
                self._fh.write(line)
                self._fh.flush()
                os.fsync(self._fh.fileno())
            except (OSError, ValueError):
                pass

    def progress(self, pct: float, msg: str) -> None:
        """進捗の報告。段階が変わったときと、interval 秒ごとにだけ書く。"""
        key = (msg or "").split("…")[0]
        now = time.monotonic()
        if key != self._last_key or now - self._last_time >= self.interval:
            self._last_key = key
            self._last_time = now
            self.write("%3.0f%% %s" % (pct, msg))

    def header(self, title: str, extra: Optional[dict] = None) -> None:
        try:
            import numpy
            np_text = "%s (%s)" % (numpy.__version__,
                                   os.path.dirname(numpy.__file__))
        except ImportError:
            np_text = "?"
        try:
            from osgeo import gdal
            gdal_text = "%s / GDAL_CACHEMAX %s MB" % (
                gdal.__version__, gdal.GetCacheMax() // MB)
        except ImportError:
            gdal_text = "?"
        lines = [
            "=" * 60,
            title,
            "Python %s / %s" % (platform.python_version(), platform.platform()),
            "CPU %s コア / 物理メモリ %sMB" % (os.cpu_count(), _mb(total_memory())),
            "numpy %s" % np_text,
            "GDAL %s" % gdal_text,
            "osgeo.gdal_array: %s" % (
                "読み込み済み" if sys.modules.get("osgeo.gdal_array")
                else "使えない／未読み込み"),
        ]
        for k, v in (extra or {}).items():
            lines.append("%s: %s" % (k, v))
        for line in lines:
            self.write(line)

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None
