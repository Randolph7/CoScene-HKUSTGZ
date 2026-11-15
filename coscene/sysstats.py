"""Host CPU / memory / GPU sampler for the /nodes dashboard.

No hard dependencies: uses psutil when installed, otherwise /proc (Linux, Jetson) or the Win32 API.
GPUs come from nvidia-smi (desktop NVIDIA) or the Jetson sysfs load file. A background thread samples
once per second so HTTP requests never wait on a subprocess.
"""
from __future__ import annotations

import collections
import os
import platform
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

try:
    import psutil
except ImportError:
    psutil = None

HISTORY = 120          # seconds of history kept
JETSON_LOAD = [Path("/sys/devices/gpu.0/load"), Path("/sys/devices/platform/gpu.0/load")]


class _CpuTimes:
    """Overall CPU percent between successive calls, without psutil."""

    def __init__(self):
        self.prev = self._read()

    def _read(self):
        if sys.platform == "win32":
            import ctypes
            from ctypes import wintypes
            idle, kernel, user = wintypes.FILETIME(), wintypes.FILETIME(), wintypes.FILETIME()
            if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel),
                                                          ctypes.byref(user)):
                return None
            v = lambda ft: (ft.dwHighDateTime << 32) | ft.dwLowDateTime
            return v(idle), v(kernel) + v(user)        # kernel time already includes idle
        try:
            fields = [int(x) for x in Path("/proc/stat").read_text().split("\n", 1)[0].split()[1:]]
        except (OSError, ValueError):
            return None
        return fields[3] + (fields[4] if len(fields) > 4 else 0), sum(fields)

    def percent(self):
        cur = self._read()
        prev, self.prev = self.prev, cur
        if cur is None or prev is None or cur[1] <= prev[1]:
            return None
        return round(100.0 * (1 - (cur[0] - prev[0]) / (cur[1] - prev[1])), 1)


def _memory():
    if psutil is not None:
        m = psutil.virtual_memory()
        return {"used_mb": round((m.total - m.available) / 2**20), "total_mb": round(m.total / 2**20)}
    if sys.platform == "win32":
        import ctypes

        class MEMORYSTATUSEX(ctypes.Structure):
            _fields_ = [("dwLength", ctypes.c_ulong), ("dwMemoryLoad", ctypes.c_ulong),
                        ("ullTotalPhys", ctypes.c_ulonglong), ("ullAvailPhys", ctypes.c_ulonglong),
                        ("ullTotalPageFile", ctypes.c_ulonglong), ("ullAvailPageFile", ctypes.c_ulonglong),
                        ("ullTotalVirtual", ctypes.c_ulonglong), ("ullAvailVirtual", ctypes.c_ulonglong),
                        ("ullAvailExtendedVirtual", ctypes.c_ulonglong)]
        m = MEMORYSTATUSEX()
        m.dwLength = ctypes.sizeof(m)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(m)):
            return None
        return {"used_mb": round((m.ullTotalPhys - m.ullAvailPhys) / 2**20),
                "total_mb": round(m.ullTotalPhys / 2**20)}
    try:
        info = {}
        for line in Path("/proc/meminfo").read_text().splitlines():
            key, value = line.split(":", 1)
            info[key] = int(value.split()[0])
        total, avail = info["MemTotal"], info.get("MemAvailable", info.get("MemFree", 0))
        return {"used_mb": round((total - avail) / 1024), "total_mb": round(total / 1024)}
    except (OSError, ValueError, KeyError):
        return None


def _num(text):
    try:
        return float(text)
    except ValueError:
        return None


class SysStats:
    def __init__(self, interval: float = 1.0):
        self.interval = interval
        self.lock = threading.Lock()
        self.history = collections.deque(maxlen=HISTORY)
        self.latest = None
        self.cores = os.cpu_count() or 1
        self._cpu = None if psutil is not None else _CpuTimes()
        self.smi = shutil.which("nvidia-smi")
        if self.smi is None and sys.platform == "win32":
            cand = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "nvidia-smi.exe"
            self.smi = str(cand) if cand.exists() else None
        self.jetson = next((p for p in JETSON_LOAD if p.exists()), None)
        self.cpu_name = self._cpu_name()
        self.os_name = f"{platform.system()} {platform.release()}"
        self.thread = None

    @staticmethod
    def _cpu_name():
        if sys.platform == "win32":
            return os.environ.get("PROCESSOR_IDENTIFIER", "")
        try:
            for line in Path("/proc/cpuinfo").read_text().splitlines():
                if line.lower().startswith(("model name", "hardware")):
                    return line.split(":", 1)[1].strip()
        except OSError:
            pass
        return ""

    def start(self):
        if self.thread is None:
            if psutil is not None:
                psutil.cpu_percent(percpu=True)       # prime the counters
            self.thread = threading.Thread(target=self._run, name="sysstats", daemon=True)
            self.thread.start()
        return self

    def _gpus(self):
        if self.smi:
            try:
                flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
                out = subprocess.run(
                    [self.smi, "--query-gpu=index,name,utilization.gpu,memory.used,memory.total,"
                               "temperature.gpu,power.draw", "--format=csv,noheader,nounits"],
                    capture_output=True, text=True, timeout=3, creationflags=flags).stdout
                gpus = []
                for line in out.strip().splitlines():
                    f = [x.strip() for x in line.split(",")]
                    if len(f) >= 7:
                        gpus.append({"index": int(f[0]), "name": f[1], "util": _num(f[2]),
                                     "mem_used_mb": _num(f[3]), "mem_total_mb": _num(f[4]),
                                     "temp_c": _num(f[5]), "power_w": _num(f[6])})
                return gpus
            except (OSError, subprocess.SubprocessError, ValueError):
                return []
        if self.jetson:
            try:
                load = int(self.jetson.read_text().strip()) / 10.0     # 0..1000 -> percent
                return [{"index": 0, "name": "Jetson GPU", "util": round(load, 1), "mem_used_mb": None,
                         "mem_total_mb": None, "temp_c": None, "power_w": None, "shared_memory": True}]
            except (OSError, ValueError):
                return []
        return []

    def _sample(self):
        if psutil is not None:
            per_core = psutil.cpu_percent(percpu=True)
            cpu = round(sum(per_core) / len(per_core), 1) if per_core else None
        else:
            per_core, cpu = None, self._cpu.percent()
        gpus = self._gpus()
        utils = [g["util"] for g in gpus if g["util"] is not None]
        sample = {"t": time.time(), "cpu": cpu, "per_core": per_core, "mem": _memory(), "gpus": gpus}
        with self.lock:
            self.latest = sample
            self.history.append({"t": round(sample["t"], 2), "cpu": cpu,
                                 "gpu": round(sum(utils) / len(utils), 1) if utils else None})

    def _run(self):
        while True:
            started = time.monotonic()
            try:
                self._sample()
            except Exception as exc:      # never let the sampler die silently mid-demo
                print(f"[sysstats] sample failed: {exc!r}")
            time.sleep(max(0.2, self.interval - (time.monotonic() - started)))

    def snapshot(self, history: bool = True) -> dict:
        with self.lock:
            latest = dict(self.latest) if self.latest else None
            hist = list(self.history) if history else []
        return {"cpu_name": self.cpu_name, "cores": self.cores, "os": self.os_name,
                "arch": platform.machine(), "python": platform.python_version(),
                "hostname": platform.node(), "psutil": psutil is not None,
                "gpu_source": "nvidia-smi" if self.smi else "jetson" if self.jetson else None,
                "latest": latest, "history": hist}
