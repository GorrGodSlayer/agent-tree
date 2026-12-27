"""Measures CPU, memory and GPU use of this machine.

Percentages are None where a system does not provide them. GPUs are read from nvidia-smi
(Windows and Linux), the amdgpu driver (Linux) and ioreg (macOS).
"""
import ctypes
import functools
import glob
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque

from agenttree.system import WINDOWS

SAMPLE_INTERVAL = 3
HISTORY_SECONDS = 300
COMMAND_TIMEOUT = 5
MEBIBYTE = 1024 * 1024
NVIDIA_QUERY = [
    "nvidia-smi",
    "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
    "--format=csv,noheader,nounits",
]
IOREG_QUERY = ["ioreg", "-r", "-d", "1", "-w", "0", "-c", "IOAccelerator"]
MACOS_USED_PAGES = ("Anonymous pages", "Pages wired down", "Pages occupied by compressor")

if WINDOWS:
    from ctypes import wintypes

    class MemoryStatus(ctypes.Structure):
        _fields_ = [
            ("length", wintypes.DWORD),
            ("load", wintypes.DWORD),
            ("total", ctypes.c_uint64),
            ("available", ctypes.c_uint64),
            ("total_page_file", ctypes.c_uint64),
            ("available_page_file", ctypes.c_uint64),
            ("total_virtual", ctypes.c_uint64),
            ("available_virtual", ctypes.c_uint64),
            ("available_extended_virtual", ctypes.c_uint64),
        ]


def run_command(command):
    """Return the output of a command, or an empty string if it fails."""
    # Without this flag, a console window would flash up when running under pythonw.
    flags = subprocess.CREATE_NO_WINDOW if WINDOWS else 0
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=COMMAND_TIMEOUT,
            creationflags=flags,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.decode("utf-8", "replace") if result.returncode == 0 else ""


def read_text(path):
    try:
        with open(path, encoding="utf-8") as file:
            return file.read()
    except OSError:
        return ""


def to_number(text):
    try:
        return float(text)
    except ValueError:
        return None  # nvidia-smi prints "[N/A]" for values a card does not report


def read_cpu_times():
    """Return the busy and total CPU time since the machine started, in any unit."""
    if WINDOWS:
        return _cpu_times_windows()
    if sys.platform == "darwin":
        return _cpu_times_macos()
    return parse_proc_stat(read_text("/proc/stat"))


def _cpu_times_windows():
    idle, kernel, user = (wintypes.FILETIME() for _ in range(3))
    times = [ctypes.byref(value) for value in (idle, kernel, user)]
    if not ctypes.windll.kernel32.GetSystemTimes(*times):
        return None
    idle, kernel, user = (
        (value.dwHighDateTime << 32) | value.dwLowDateTime for value in (idle, kernel, user)
    )
    total = kernel + user  # kernel time includes idle time
    return total - idle, total


@functools.lru_cache(maxsize=None)
def _macos_host():
    """Every request for the host port adds a reference to it, so ask only once."""
    library = ctypes.CDLL("/usr/lib/libSystem.dylib")
    return library, library.mach_host_self()


def _cpu_times_macos():
    host_cpu_load_info = 3
    library, host = _macos_host()
    ticks = (ctypes.c_uint32 * 4)()  # user, system, idle, nice
    count = ctypes.c_uint32(len(ticks))
    if library.host_statistics(host, host_cpu_load_info, ticks, ctypes.byref(count)) != 0:
        return None
    return sum(ticks) - ticks[2], sum(ticks)


def parse_proc_stat(text):
    fields = text.split("\n")[0].split()
    if len(fields) < 5 or fields[0] != "cpu":
        return None
    # user, nice, system, idle, iowait, irq, softirq, steal. Guest time is part of user time.
    values = [int(value) for value in fields[1:9]]
    idle = sum(values[3:5])
    return sum(values) - idle, sum(values)


def read_memory():
    """Return the used and total memory in bytes."""
    if WINDOWS:
        status = MemoryStatus(length=ctypes.sizeof(MemoryStatus))
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            return None
        return {"used": status.total - status.available, "total": status.total}
    if sys.platform == "darwin":
        return parse_vm_stat(run_command(["vm_stat"]), run_command(["sysctl", "-n", "hw.memsize"]))
    return parse_meminfo(read_text("/proc/meminfo"))


def parse_meminfo(text):
    sizes = {name: int(size) * 1024 for name, size in re.findall(r"(\w+):\s+(\d+) kB", text)}
    if "MemTotal" not in sizes or "MemAvailable" not in sizes:
        return None
    return {"used": sizes["MemTotal"] - sizes["MemAvailable"], "total": sizes["MemTotal"]}


def parse_vm_stat(text, total):
    page_size = re.search(r"page size of (\d+) bytes", text)
    if not page_size or not total.strip().isdigit():
        return None
    pages = dict(re.findall(r'"?([\w -]+)"?:\s+(\d+)\.', text))
    used = sum(int(pages.get(name, 0)) for name in MACOS_USED_PAGES)
    used -= int(pages.get("Pages purgeable", 0))
    return {"used": used * int(page_size.group(1)), "total": int(total)}


def parse_nvidia(text):
    gpus = []
    for line in text.strip().splitlines():
        fields = [field.strip() for field in line.rsplit(",", 4)]
        if len(fields) != 5:
            continue
        load, used, total, temperature = (to_number(field) for field in fields[1:])
        memory = None
        if used is not None and total:
            memory = {"used": used * MEBIBYTE, "total": total * MEBIBYTE}
        gpus.append(
            {"name": fields[0], "load": load, "memory": memory, "temperature": temperature}
        )
    return gpus


def read_amd(cards="/sys/class/drm/card*/device"):
    gpus = []
    for folder in sorted(glob.glob(cards)):
        load = to_number(read_text(os.path.join(folder, "gpu_busy_percent")))
        if load is None:
            continue
        used = to_number(read_text(os.path.join(folder, "mem_info_vram_used")))
        total = to_number(read_text(os.path.join(folder, "mem_info_vram_total")))
        memory = {"used": used, "total": total} if used is not None and total else None
        gpus.append({"name": "AMD GPU", "load": load, "memory": memory, "temperature": None})
    return gpus


def parse_ioreg(text):
    gpus = []
    loads = re.findall(r'"Device Utilization %"=(\d+)', text)
    names = re.findall(r'"model" = "?<?"?([^">]+)', text)
    for index, load in enumerate(loads):
        name = names[index] if index < len(names) else "GPU"
        # Apple GPUs share the machine's memory.
        gpus.append({"name": name, "load": float(load), "memory": None, "temperature": None})
    return gpus


def read_gpus():
    if sys.platform == "darwin":
        return parse_ioreg(run_command(IOREG_QUERY))
    gpus = parse_nvidia(run_command(NVIDIA_QUERY))
    if not WINDOWS:
        gpus += read_amd()
    return gpus


class ResourceMonitor:
    """Samples the machine at a fixed interval and keeps the last few minutes."""

    def __init__(self, gpu=True):
        self.gpu = gpu
        self.history = deque(maxlen=HISTORY_SECONDS // SAMPLE_INTERVAL)
        self.previous_times = read_cpu_times()

    def sample(self):
        times = read_cpu_times()
        self.history.append(
            {
                "t": time.time(),
                "cpu": self._cpu_percent(times),
                "memory": read_memory(),
                "gpus": read_gpus() if self.gpu else [],
            }
        )
        self.previous_times = times

    def _cpu_percent(self, times):
        if not times or not self.previous_times:
            return None
        busy = times[0] - self.previous_times[0]
        total = times[1] - self.previous_times[1]
        if total <= 0 or busy < 0:
            return None  # nothing elapsed, or the counters started over
        return round(100 * busy / total, 1)

    def latest(self):
        return self.history[-1] if self.history else None

    def recent(self):
        """All samples, oldest first."""
        return list(self.history)

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            time.sleep(SAMPLE_INTERVAL)
            try:
                self.sample()
            except (OSError, ValueError):
                pass  # try again at the next interval
