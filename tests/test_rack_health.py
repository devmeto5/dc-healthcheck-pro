import importlib.util
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


SCRIPT = Path(__file__).resolve().parents[1] / "rack-health" / "rack_health.py"
spec = importlib.util.spec_from_file_location("rack_health", SCRIPT)
rack_health = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rack_health)


class RackHealthTests(unittest.TestCase):
    def test_missing_ipmitool_leaves_chassis_status_unverified(self):
        report = Mock()
        with patch.object(rack_health, "read", return_value=""), patch.object(
            rack_health.shutil, "which", return_value=None
        ):
            rack_health.motherboard(report)
        report.add.assert_any_call("SKIP", "BMC chassis status", "ipmitool is unavailable.")

    def test_ram_warning_threshold(self):
        for available, expected in ((512000, "PASS"), (511999, "WARN")):
            with self.subTest(available=available):
                report = Mock()
                meminfo = f"MemTotal: 10240000 kB\nMemAvailable: {available} kB\n"
                with patch.object(rack_health, "read", return_value=meminfo):
                    rack_health.memory(report)
                self.assertEqual(report.add.call_args_list[0].args[:2], (expected, "RAM availability"))

    def test_standby_smart_drive_is_skipped(self):
        with patch.object(rack_health, "command", return_value=(99, "", "")):
            self.assertEqual(
                rack_health.smart_status(("/dev/sda", "sata")),
                ("SKIP", "SMART /dev/sda", "Drive is in standby."),
            )

    def test_default_run_makes_no_outbound_requests(self):
        report = Mock()
        args = SimpleNamespace(internet_url=None, speed_url=None)
        with patch.object(rack_health, "https_probe") as probe:
            rack_health.network_probes(report, args)
            probe.assert_not_called()


if __name__ == "__main__":
    unittest.main()
