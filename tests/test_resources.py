import os
import time
import unittest
from unittest import mock

from agenttree import resources
from agenttree.resources import (
    ResourceMonitor,
    parse_ioreg,
    parse_meminfo,
    parse_nvidia,
    parse_proc_stat,
    parse_vm_stat,
    read_amd,
)
from support import TestCase

GIBIBYTE = 1024**3

VM_STAT = """\
Mach Virtual Memory Statistics: (page size of 16384 bytes)
Pages free:                               10000.
Pages active:                            400000.
Pages purgeable:                          20000.
Pages wired down:                        100000.
"Translation faults":                 900000000.
Anonymous pages:                         300000.
Pages occupied by compressor:             50000.
"""


class ThisMachineTest(unittest.TestCase):
    """Reads the machine that runs the tests."""

    def test_sample(self):
        monitor = ResourceMonitor()
        deadline = time.time() + 1
        while time.time() < deadline:
            pass  # keeps one core busy
        monitor.sample()
        sample = monitor.latest()
        self.assertGreater(sample["cpu"], 0)
        self.assertLessEqual(sample["cpu"], 100)
        self.assertGreater(sample["memory"]["used"], 0)
        self.assertGreater(sample["memory"]["total"], sample["memory"]["used"])
        self.assertIsInstance(sample["gpus"], list)
        self.assertEqual(monitor.recent(), [sample])


    def test_gpu_reading_can_be_turned_off(self):
        with mock.patch.object(resources, "read_gpus") as read_gpus:
            monitor = ResourceMonitor(gpu=False)
            monitor.sample()
        read_gpus.assert_not_called()
        self.assertEqual(monitor.latest()["gpus"], [])


class CpuTest(unittest.TestCase):
    def test_proc_stat(self):
        busy, total = parse_proc_stat("cpu  100 0 50 800 40 0 10 0 30 0\ncpu0 1 2 3 4\n")
        self.assertEqual((busy, total), (160, 1000))
        self.assertIsNone(parse_proc_stat(""))

    def test_percentage_covers_the_time_since_the_last_sample(self):
        readings = [(100, 1000), (150, 1200), (150, 1200), (10, 50)]
        with mock.patch.object(resources, "read_cpu_times", side_effect=readings):
            monitor = ResourceMonitor()
            for _ in readings[1:]:
                monitor.sample()
        self.assertEqual([sample["cpu"] for sample in monitor.recent()], [25.0, None, None])


class MemoryTest(unittest.TestCase):
    def test_meminfo(self):
        text = "MemTotal:       16384000 kB\nMemFree: 1 kB\nMemAvailable:    4096000 kB\n"
        expected = {"used": 12288000 * 1024, "total": 16384000 * 1024}
        self.assertEqual(parse_meminfo(text), expected)
        self.assertIsNone(parse_meminfo(""))

    def test_vm_stat(self):
        memory = parse_vm_stat(VM_STAT, f"{16 * GIBIBYTE}\n")
        pages = 300000 + 100000 + 50000 - 20000
        self.assertEqual(memory, {"used": pages * 16384, "total": 16 * GIBIBYTE})
        self.assertIsNone(parse_vm_stat("", ""))


class GpuTest(TestCase):
    def test_nvidia(self):
        text = "NVIDIA GeForce RTX 5050, 12, 2048, 8192, 63\nNVIDIA Spark, 7, [N/A], [N/A], 50\n"
        first, second = parse_nvidia(text)
        self.assertEqual(first["name"], "NVIDIA GeForce RTX 5050")
        self.assertEqual((first["load"], first["temperature"]), (12, 63))
        self.assertEqual(first["memory"], {"used": 2 * GIBIBYTE, "total": 8 * GIBIBYTE})
        self.assertEqual((second["load"], second["memory"]), (7, None))
        self.assertEqual(parse_nvidia(""), [])

    def test_amd(self):
        folder = self.temporary_folder()
        values = {
            "gpu_busy_percent": "42\n",
            "mem_info_vram_used": f"{4 * GIBIBYTE}\n",
            "mem_info_vram_total": f"{16 * GIBIBYTE}\n",
        }
        for name, value in values.items():
            with open(os.path.join(folder, name), "w") as file:
                file.write(value)
        [gpu] = read_amd(folder)
        self.assertEqual(gpu["load"], 42)
        self.assertEqual(gpu["memory"], {"used": 4 * GIBIBYTE, "total": 16 * GIBIBYTE})
        self.assertEqual(read_amd(os.path.join(folder, "missing")), [])

    def test_apple(self):
        text = '"PerformanceStatistics" = {"Device Utilization %"=31,"x"=1}\n"model" = "Apple M2"\n'
        [gpu] = parse_ioreg(text)
        self.assertEqual((gpu["name"], gpu["load"], gpu["memory"]), ("Apple M2", 31, None))
        self.assertEqual(parse_ioreg(""), [])

    def test_missing_command(self):
        self.assertEqual(resources.run_command(["agent-tree-no-such-command"]), "")


if __name__ == "__main__":
    unittest.main()
