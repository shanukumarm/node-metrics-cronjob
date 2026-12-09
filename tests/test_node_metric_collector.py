import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import node_metric_collector as collector


def exposition(cpu0_idle=60, cpu0_user=10, cpu1_idle=60, cpu1_user=10, nodename="worker-1"):
    return f'''# HELP node_uname_info Labeled system information
node_uname_info{{nodename="{nodename}",sysname="Linux"}} 1
node_cpu_seconds_total{{cpu="0",mode="idle"}} {cpu0_idle}
node_cpu_seconds_total{{cpu="0",mode="user"}} {cpu0_user}
node_cpu_seconds_total{{cpu="1",mode="idle"}} {cpu1_idle}
node_cpu_seconds_total{{cpu="1",mode="user"}} {cpu1_user}
node_memory_MemTotal_bytes 1000
node_memory_MemAvailable_bytes 250
node_filesystem_size_bytes{{device="/dev/root",fstype="ext4",mountpoint="/"}} 2000
node_filesystem_avail_bytes{{mountpoint="/",fstype="ext4",device="/dev/root"}} 500
node_filesystem_size_bytes{{device="tmpfs",fstype="tmpfs",mountpoint="/run"}} 400
'''


class MetricsParserTests(unittest.TestCase):
    def test_parses_labels_independent_of_order_and_unescapes_values(self):
        parsed = collector.parse_metrics(
            'sample_metric{second="line\\nnext",first="a\\\"b\\\\c"} 2.5\n'
        )
        self.assertEqual(
            parsed["sample_metric"][0][0],
            {"second": "line\nnext", "first": 'a"b\\c'},
        )

    def test_collects_available_memory_and_root_filesystem(self):
        parsed = collector.parse_metrics(exposition())
        self.assertEqual(collector.node_name(parsed), "worker-1")
        self.assertEqual(collector.memory_values(parsed), (1000, 250))
        self.assertEqual(collector.root_filesystem_values(parsed), (2000, 500))

    def test_zero_available_memory_is_valid(self):
        parsed = collector.parse_metrics(exposition().replace("MemAvailable_bytes 250", "MemAvailable_bytes 0"))
        self.assertEqual(collector.memory_values(parsed), (1000, 0))

    def test_rejects_missing_required_metric(self):
        with self.assertRaisesRegex(collector.CollectorError, "MemAvailable"):
            collector.memory_values({"node_memory_MemTotal_bytes": [({}, 1000)]})

    def test_rejects_zero_denominator(self):
        with self.assertRaisesRegex(collector.CollectorError, "greater than zero"):
            collector.single_value({"capacity": [({}, 0)]}, "capacity")


class CpuCalculationTests(unittest.TestCase):
    def test_first_sample_is_a_baseline(self):
        parsed = collector.parse_metrics(exposition())
        with tempfile.TemporaryDirectory() as temporary_directory:
            report, state = collector.collect_node(parsed, Path(temporary_directory), 100)
        self.assertIsNone(report["cpu_percent"])
        self.assertEqual(report["cpu_status"], "warming up: first sample")
        self.assertEqual(state["timestamp"], 100)

    def test_calculates_interval_utilization_across_all_cpus(self):
        parsed = collector.parse_metrics(
            exposition(cpu0_idle=70, cpu0_user=15, cpu1_idle=70, cpu1_user=10)
        )
        old = {
            "timestamp": 100,
            "counters": {
                "0": {"idle": 60, "user": 10},
                "1": {"idle": 60, "user": 10},
            },
        }
        result, status = collector.cpu_utilization(collector.cpu_counters(parsed), old, 160)
        self.assertAlmostEqual(result, 20.0)
        self.assertEqual(status, "ok")

    def test_counter_reset_starts_a_new_baseline(self):
        counters = {"0": {"idle": 4, "user": 1}}
        old = {"timestamp": 100, "counters": {"0": {"idle": 10, "user": 2}}}
        result, status = collector.cpu_utilization(counters, old, 160)
        self.assertIsNone(result)
        self.assertEqual(status, "warming up: CPU counter reset")

    def test_guest_counters_are_not_double_counted(self):
        counters = {"0": {"idle": 60, "user": 15, "system": 15, "guest": 10}}
        old = {
            "timestamp": 100,
            "counters": {"0": {"idle": 50, "user": 10, "system": 10, "guest": 5}},
        }
        result, status = collector.cpu_utilization(counters, old, 160)
        self.assertAlmostEqual(result, 50.0)
        self.assertEqual(status, "ok")


class RetentionTests(unittest.TestCase):
    def test_prunes_only_old_reports_with_the_report_name(self):
        with tempfile.TemporaryDirectory() as temporary_directory:
            directory = Path(temporary_directory)
            old_report = directory / "node_metrics_old.txt"
            recent_report = directory / "node_metrics_recent.txt"
            unrelated = directory / "notes.txt"
            state_directory = directory / ".state"
            state_directory.mkdir()
            old_state = state_directory / "old-node.json"
            for path in (old_report, recent_report, unrelated):
                path.write_text("sample", encoding="utf-8")
            old_state.write_text("{}", encoding="utf-8")
            old_timestamp = 1_000_000
            recent_timestamp = 2_000_000
            old_report.touch()
            recent_report.touch()
            unrelated.touch()
            os.utime(old_report, (old_timestamp, old_timestamp))
            os.utime(recent_report, (recent_timestamp, recent_timestamp))
            os.utime(old_state, (old_timestamp, old_timestamp))

            collector.prune_expired_files(directory, retention_days=1, now=2_000_000)

            self.assertFalse(old_report.exists())
            self.assertFalse(old_state.exists())
            self.assertTrue(recent_report.exists())
            self.assertTrue(unrelated.exists())


class CollectionFlowTests(unittest.TestCase):
    def test_prefers_one_address_family_for_dual_stack_dns(self):
        ipv4 = (collector.socket.AF_INET, collector.socket.SOCK_STREAM, 6, "", ("10.0.0.1", 9100))
        ipv6 = (collector.socket.AF_INET6, collector.socket.SOCK_STREAM, 6, "", ("fd00::1", 9100, 0, 0))
        with patch.object(collector.socket, "getaddrinfo", return_value=[ipv6, ipv4]):
            self.assertEqual(collector.resolve_exporters("node-exporter", 9100), ["10.0.0.1"])

    def test_scrapes_every_endpoint_and_writes_one_report(self):
        first = collector.parse_metrics(exposition())
        second = collector.parse_metrics(
            exposition(
                cpu0_idle=70,
                cpu0_user=15,
                cpu1_idle=70,
                cpu1_user=10,
                nodename="worker-2",
            )
        )
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(
                os.environ,
                {
                    "METRICS_DIR": temporary_directory,
                    "NODE_EXPORTER_SERVICE": "node-exporter",
                    "METRICS_RETENTION_DAYS": "7",
                },
            ), patch.object(collector, "resolve_exporters", return_value=["10.0.0.1", "10.0.0.2"]), patch.object(
                collector,
                "fetch_endpoint",
                side_effect=[("10.0.0.1", first), ("10.0.0.2", second)],
            ):
                report_path = collector.run()

            report = report_path.read_text(encoding="utf-8")
            self.assertIn("Ready node exporters scraped: 2", report)
            self.assertIn("Node: worker-1", report)
            self.assertIn("Node: worker-2", report)
            self.assertTrue((Path(temporary_directory) / ".state").is_dir())

    def test_failed_endpoint_does_not_write_partial_report(self):
        first = collector.parse_metrics(exposition())
        with tempfile.TemporaryDirectory() as temporary_directory:
            with patch.dict(
                os.environ,
                {
                    "METRICS_DIR": temporary_directory,
                    "NODE_EXPORTER_SERVICE": "node-exporter",
                    "METRICS_RETENTION_DAYS": "7",
                },
            ), patch.object(collector, "resolve_exporters", return_value=["10.0.0.1", "10.0.0.2"]), patch.object(
                collector,
                "fetch_endpoint",
                side_effect=[("10.0.0.1", first), collector.CollectorError("offline")],
            ):
                with self.assertRaisesRegex(collector.CollectorError, "offline"):
                    collector.run()

            self.assertEqual(list(Path(temporary_directory).glob("node_metrics_*.txt")), [])


if __name__ == "__main__":
    unittest.main()
