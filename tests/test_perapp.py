import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path
from unittest import mock

sys.path.append(str(Path(__file__).parent.parent))

from wifi_tracker_modules import perapp
from wifi_tracker_modules import perapp_collector as pc
from wifi_tracker_modules.app_manager import AppManager
from wifi_tracker_modules.data_manager import DataManager

TCP_FLOW = (
    "ipv4 2 tcp 6 431999 ESTABLISHED src=192.168.1.100 dst=142.214.1.4 sport=8080 "
    "dport=443 packets=12 bytes=1234 src=142.214.1.4 dst=192.168.1.100 sport=443 "
    "dport=8080 packets=45 bytes=67890 [ASSURED] mark=0 zone=0 use=2"
)

UDP_FLOW = (
    "ipv4 2 udp 17 29 src=192.168.1.100 dst=8.8.8.8 sport=5353 dport=53 packets=1 "
    "bytes=50 src=8.8.8.8 dst=192.168.1.100 sport=53 dport=5353 packets=1 bytes=200 "
    "mark=0 zone=0 use=2"
)


class TestPerappParsers(unittest.TestCase):
    def test_parse_conntrack_tcp(self):
        proto, t0, t1 = pc.parse_conntrack_line(TCP_FLOW)
        self.assertEqual(proto, "tcp")
        self.assertEqual(t0["src"], "192.168.1.100")
        self.assertEqual(t0["sport"], "8080")
        self.assertEqual(t0["bytes"], "1234")
        self.assertEqual(t1["src"], "142.214.1.4")
        self.assertEqual(t1["bytes"], "67890")

    def test_parse_conntrack_udp(self):
        proto, t0, t1 = pc.parse_conntrack_line(UDP_FLOW)
        self.assertEqual(proto, "udp")
        self.assertEqual(t0["bytes"], "50")
        self.assertEqual(t1["bytes"], "200")

    def test_parse_conntrack_without_accounting(self):
        # No bytes= counters (accounting disabled) -> None
        line = (
            "ipv4 2 tcp 6 431999 ESTABLISHED src=1.2.3.4 dst=5.6.7.8 sport=100 dport=80 "
            "src=5.6.7.8 dst=1.2.3.4 sport=80 dport=100 [ASSURED] mark=0 zone=0 use=2"
        )
        self.assertIsNone(pc.parse_conntrack_line(line))

    def test_parse_conntrack_garbage(self):
        self.assertIsNone(pc.parse_conntrack_line("not a conntrack line"))
        self.assertIsNone(pc.parse_conntrack_line(""))

    def test_hex_ip_v4(self):
        self.assertEqual(pc.hex_ip(False, "6401A8C0"), "192.168.1.100")
        self.assertEqual(pc.hex_ip(False, "0100007F"), "127.0.0.1")

    def test_hex_ip_v6(self):
        self.assertEqual(pc.hex_ip(True, "20010db8000000000000000000000001"), "2001:db8::1")

    def test_parse_proc_net(self):
        with tempfile.NamedTemporaryFile("w", delete=False) as f:
            f.write(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when "
                "retrnsmt   uid  timeout inode\n"
                "   3: 6401A8C0:1F90 0401D68E:01BB 01 00000000:00000000 00:00000000 "
                "00000000  1000        0 5678 1 0000000000000000 100 0 0 10 0\n"
            )
            path = f.name
        try:
            result = pc.parse_proc_net(path)
            self.assertEqual(result[5678], ("192.168.1.100", 8080, "142.214.1.4", 443))
        finally:
            os.unlink(path)

    def test_flow_to_socket_connected(self):
        proto, t0, t1 = pc.parse_conntrack_line(TCP_FLOW)
        sockets = {
            "6": {5678: ("192.168.1.100", 8080, "142.214.1.4", 443)},
            "17": {},
        }
        index = pc.build_socket_index(sockets)
        self.assertEqual(pc.flow_to_socket(proto, t0, t1, index), (5678, True))

    def test_flow_to_socket_unconnected_udp(self):
        proto, t0, t1 = pc.parse_conntrack_line(UDP_FLOW)
        # Local UDP socket bound but not connected (raddr 0.0.0.0:0)
        sockets = {
            "6": {},
            "17": {999: ("192.168.1.100", 5353, "0.0.0.0", 0)},
        }
        index = pc.build_socket_index(sockets)
        self.assertEqual(pc.flow_to_socket(proto, t0, t1, index), (999, True))

    def test_flow_to_socket_no_match(self):
        proto, t0, t1 = pc.parse_conntrack_line(TCP_FLOW)
        index = pc.build_socket_index({"6": {}, "17": {}})
        self.assertIsNone(pc.flow_to_socket(proto, t0, t1, index))


class TestCollectorAccumulation(unittest.TestCase):
    def test_collector_baselines_then_accumulates(self):
        collector = pc.Collector(interface="wlan0", interval=1)
        sockets = {
            "6": {5678: ("192.168.1.100", 8080, "142.214.1.4", 443)},
            "17": {},
        }
        original_read_flows = pc.read_flows
        original_read_sockets = pc.read_sockets
        original_pid_map = pc.build_pid_map
        original_process_name = pc.process_name
        original_process_command = pc.process_command
        try:

            def fake_flows_1():
                return [pc.parse_conntrack_line(TCP_FLOW)]

            pc.read_flows = fake_flows_1
            pc.read_sockets = lambda: sockets
            pc.build_pid_map = lambda: {5678: 1234}
            pc.process_name = lambda pid: "brave"
            pc.process_command = lambda pid: "brave"

            # First sample: baselines all flows, records nothing
            collector.sample()
            self.assertEqual(collector.app_cum, {})

            def fake_flows_2():
                line = TCP_FLOW.replace("bytes=1234", "bytes=2234").replace(
                    "bytes=67890", "bytes=77890"
                )
                return [pc.parse_conntrack_line(line)]

            pc.read_flows = fake_flows_2
            collector.sample()
            self.assertEqual(
                collector.app_cum,
                {
                    "brave": {
                        "sent": 1000,
                        "recv": 10000,
                        "commands": {"brave": {"sent": 1000, "recv": 10000}},
                    }
                },
            )
        finally:
            pc.read_flows = original_read_flows
            pc.read_sockets = original_read_sockets
            pc.build_pid_map = original_pid_map
            pc.process_name = original_process_name
            pc.process_command = original_process_command

    def test_collector_accumulates_commands_separately(self):
        collector = pc.Collector(interface="wlan0", interval=1)
        sockets = {
            "6": {
                5678: ("192.168.1.100", 8080, "142.214.1.4", 443),
                9999: ("192.168.1.100", 8081, "142.214.1.4", 443),
            },
            "17": {},
        }
        flow2 = TCP_FLOW.replace("sport=8080", "sport=8081").replace("dport=8080", "dport=8081")
        original_read_flows = pc.read_flows
        original_read_sockets = pc.read_sockets
        original_pid_map = pc.build_pid_map
        original_process_name = pc.process_name
        original_process_command = pc.process_command
        try:
            pc.read_sockets = lambda: sockets
            pc.build_pid_map = lambda: {5678: 1234, 9999: 5678}
            pc.process_name = lambda pid: "uv"
            pc.process_command = lambda pid: "uv add" if pid == 1234 else "uv sync"

            def fake_flows_baseline():
                return [pc.parse_conntrack_line(TCP_FLOW), pc.parse_conntrack_line(flow2)]

            pc.read_flows = fake_flows_baseline
            collector.sample()
            self.assertEqual(collector.app_cum, {})

            def fake_flows_delta():
                line1 = TCP_FLOW.replace("bytes=1234", "bytes=3234").replace(
                    "bytes=67890", "bytes=87890"
                )
                line2 = flow2.replace("bytes=1234", "bytes=2234").replace(
                    "bytes=67890", "bytes=77890"
                )
                return [pc.parse_conntrack_line(line1), pc.parse_conntrack_line(line2)]

            pc.read_flows = fake_flows_delta
            collector.sample()
            self.assertEqual(collector.app_cum["uv"]["sent"], 3000)
            self.assertEqual(collector.app_cum["uv"]["recv"], 30000)
            self.assertEqual(
                collector.app_cum["uv"]["commands"]["uv add"], {"sent": 2000, "recv": 20000}
            )
            self.assertEqual(
                collector.app_cum["uv"]["commands"]["uv sync"], {"sent": 1000, "recv": 10000}
            )
        finally:
            pc.read_flows = original_read_flows
            pc.read_sockets = original_read_sockets
            pc.build_pid_map = original_pid_map
            pc.process_name = original_process_name
            pc.process_command = original_process_command


class TestProcessCommand(unittest.TestCase):
    def test_parses_basename_and_subcommand(self):
        with mock.patch("builtins.open", return_value=BytesIO(b"uv\x00add\x00requests\x00\x00")):
            self.assertEqual(pc.process_command(1234), "uv add")

    def test_basename_of_full_path(self):
        with mock.patch(
            "builtins.open",
            return_value=BytesIO(b"/usr/bin/uv\x00sync\x00\x00"),
        ):
            self.assertEqual(pc.process_command(1234), "uv sync")

    def test_drops_flag_argument(self):
        with mock.patch(
            "builtins.open",
            return_value=BytesIO(b"/usr/bin/python3\x00-m\x00pip\x00\x00"),
        ):
            self.assertEqual(pc.process_command(1234), "python3")

    def test_falls_back_to_comm_when_cmdline_empty(self):
        with (
            mock.patch("builtins.open", return_value=BytesIO(b"")),
            mock.patch.object(pc, "process_name", return_value="uv"),
        ):
            self.assertEqual(pc.process_command(1234), "uv")

    def test_falls_back_to_comm_when_cmdline_unreadable(self):
        with (
            mock.patch("builtins.open", side_effect=OSError),
            mock.patch.object(pc, "process_name", return_value="uv"),
        ):
            self.assertEqual(pc.process_command(1234), "uv")


class TestPerappRootReexec(unittest.TestCase):
    def test_reexec_uses_safe_path_and_sanitized_env(self):
        with (
            mock.patch.object(perapp.os, "execvpe") as mock_exec,
            mock.patch.dict(
                os.environ,
                {"PYTHONPATH": "/tmp/evil", "PYTHONHOME": "/tmp/evil"},
            ),
        ):
            perapp.reexec_as_root("install", "wlan0")
        _program, cmd, env = mock_exec.call_args[0]
        self.assertEqual(cmd[0], "sudo")
        self.assertEqual(cmd[1], "env")
        self.assertIn("-P", cmd)
        self.assertLess(cmd.index("-P"), cmd.index("-m"))
        self.assertIn("wlan0", cmd)
        self.assertNotIn("PYTHONPATH", env)
        self.assertNotIn("PYTHONHOME", env)
        self.assertIn("PATH", env)


class TestPerappSnapshot(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.snap = Path(self.test_dir) / "per_app.json"
        self.snap.write_text(
            json.dumps(
                {
                    "timestamp": "2026-07-31T23:00:00",
                    "interface": "wlan0",
                    "apps": {"brave": {"sent": 10, "recv": 20}},
                }
            )
        )
        os.environ["WIFI_TRACKER_PERAPP_FILE"] = str(self.snap)

    def tearDown(self):
        os.environ.pop("WIFI_TRACKER_PERAPP_FILE", None)
        shutil.rmtree(self.test_dir)

    def test_read_snapshot_fresh(self):
        snapshot = perapp.read_snapshot()
        self.assertIsNotNone(snapshot)
        self.assertEqual(snapshot["apps"]["brave"]["recv"], 20)

    def test_read_snapshot_stale(self):
        old = time.time() - 100
        os.utime(self.snap, (old, old))
        self.assertIsNone(perapp.read_snapshot())

    def test_read_snapshot_missing(self):
        self.snap.unlink()
        self.assertIsNone(perapp.read_snapshot())

    def test_read_snapshot_invalid_json(self):
        self.snap.write_text("not json")
        self.assertIsNone(perapp.read_snapshot())


class TestPerappHistory(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.hist = Path(self.test_dir) / "per_app_history.json"
        self.hist.write_text(
            json.dumps(
                {
                    "days": {
                        "2026-07-20": {"brave": {"sent": 1, "recv": 2}},
                        "2026-08-08": {"brave": {"sent": 10, "recv": 20}},
                        "2026-08-09": {"firefox": {"sent": 5, "recv": 50}},
                    }
                }
            )
        )
        os.environ["WIFI_TRACKER_PERAPP_HISTORY"] = str(self.hist)

    def tearDown(self):
        os.environ.pop("WIFI_TRACKER_PERAPP_HISTORY", None)
        shutil.rmtree(self.test_dir)

    def _today(self):
        return datetime.now().strftime("%Y-%m-%d")

    def test_read_history_returns_all_days(self):
        history = perapp.read_history()
        self.assertIsNotNone(history)
        self.assertEqual(len(history), 3)

    def test_read_history_filters_by_days(self):
        history = perapp.read_history(days=2)
        cutoff = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        for day in history:
            self.assertGreaterEqual(day, cutoff)

    def test_read_history_missing(self):
        self.hist.unlink()
        self.assertIsNone(perapp.read_history())

    def test_read_history_invalid_json(self):
        self.hist.write_text("not json")
        self.assertIsNone(perapp.read_history())


class TestCollectorHistoryPersistence(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.hist_path = str(Path(self.test_dir) / "per_app_history.json")
        self._orig_history_path = pc.HISTORY_PATH
        pc.HISTORY_PATH = self.hist_path

    def tearDown(self):
        pc.HISTORY_PATH = self._orig_history_path
        shutil.rmtree(self.test_dir)

    def _collector(self):
        collector = pc.Collector(interface="wlan0", interval=1)
        return collector

    def test_persists_day_bucket(self):
        today = datetime.now().strftime("%Y-%m-%d")
        collector = self._collector()
        sockets = {"6": {5678: ("192.168.1.100", 8080, "142.214.1.4", 443)}, "17": {}}
        original_read_flows = pc.read_flows
        original_read_sockets = pc.read_sockets
        original_pid_map = pc.build_pid_map
        original_process_name = pc.process_name
        original_process_command = pc.process_command
        try:
            pc.read_sockets = lambda: sockets
            pc.build_pid_map = lambda: {5678: 1234}
            pc.process_name = lambda pid: "brave"
            pc.process_command = lambda pid: "brave"

            def fake_baseline():
                return [pc.parse_conntrack_line(TCP_FLOW)]

            pc.read_flows = fake_baseline
            collector.sample()

            def fake_delta():
                line = TCP_FLOW.replace("bytes=1234", "bytes=2234").replace(
                    "bytes=67890", "bytes=77890"
                )
                return [pc.parse_conntrack_line(line)]

            pc.read_flows = fake_delta
            collector.sample()
            collector.write_history()
        finally:
            pc.read_flows = original_read_flows
            pc.read_sockets = original_read_sockets
            pc.build_pid_map = original_pid_map
            pc.process_name = original_process_name
            pc.process_command = original_process_command

        with open(self.hist_path) as f:
            saved = json.load(f)
        self.assertEqual(saved["days"][today]["brave"], {"sent": 1000, "recv": 10000})

    def test_day_rollover_buckets_data_separately(self):
        import wifi_tracker_modules.perapp_collector as collector_mod

        class FakeDate:
            current = "2026-08-09"

            @classmethod
            def now(cls):
                return datetime.fromisoformat(cls.current + "T12:00:00")

            @classmethod
            def strftime(cls, fmt):
                return cls.now().strftime(fmt)

        collector = self._collector()
        sockets = {
            "6": {5678: ("192.168.1.100", 8080, "142.214.1.4", 443)},
            "17": {},
        }
        original_read_flows = pc.read_flows
        original_read_sockets = pc.read_sockets
        original_pid_map = pc.build_pid_map
        original_process_name = pc.process_name
        original_process_command = pc.process_command
        original_dt = collector_mod.datetime
        try:
            FakeDate.current = "2026-08-04"
            collector_mod.datetime = FakeDate
            pc.read_sockets = lambda: sockets
            pc.build_pid_map = lambda: {5678: 1234}
            pc.process_name = lambda pid: "brave"
            pc.process_command = lambda pid: "brave"

            def baseline():
                return [pc.parse_conntrack_line(TCP_FLOW)]

            pc.read_flows = baseline
            collector.sample()

            def delta():
                line = TCP_FLOW.replace("bytes=1234", "bytes=2234").replace(
                    "bytes=67890", "bytes=77890"
                )
                return [pc.parse_conntrack_line(line)]

            pc.read_flows = delta
            collector.sample()
            collector.write_history()

            def next_day_delta():
                line = TCP_FLOW.replace("bytes=1234", "bytes=3234").replace(
                    "bytes=67890", "bytes=87890"
                )
                return [pc.parse_conntrack_line(line)]

            FakeDate.current = "2026-08-05"
            pc.read_flows = next_day_delta
            collector.sample()
            collector.write_history()
        finally:
            collector_mod.datetime = original_dt
            pc.read_flows = original_read_flows
            pc.read_sockets = original_read_sockets
            pc.build_pid_map = original_pid_map
            pc.process_name = original_process_name
            pc.process_command = original_process_command

        with open(self.hist_path) as f:
            saved = json.load(f)
        self.assertEqual(saved["days"]["2026-08-04"]["brave"], {"sent": 1000, "recv": 10000})
        self.assertEqual(saved["days"]["2026-08-05"]["brave"], {"sent": 1000, "recv": 10000})


class _FakeProcessManager:
    def _log_error(self, msg):
        pass

    def get_top_network_apps(self, limit=10, ssid=None):
        return []


class _FakeDisplayManager:
    def format_bytes(self, size):
        return str(size)


class TestAppManagerCollector(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.data_file = Path(self.test_dir) / "usage.json"
        self.limits_file = Path(self.test_dir) / "limits.json"
        self.data_file.write_text("{}")
        self.limits_file.write_text("{}")
        self.data_manager = DataManager(str(self.data_file), str(self.limits_file))
        self.snap = Path(self.test_dir) / "per_app.json"

    def tearDown(self):
        os.environ.pop("WIFI_TRACKER_PERAPP_FILE", None)
        shutil.rmtree(self.test_dir)

    def _write_snapshot(self, recv):
        self.snap.write_text(
            json.dumps(
                {
                    "timestamp": "2026-07-31T23:00:00",
                    "interface": "wlan0",
                    "apps": {"brave": {"sent": 0, "recv": recv}},
                }
            )
        )

    def test_check_high_usage_uses_collector(self):
        os.environ["WIFI_TRACKER_PERAPP_FILE"] = str(self.snap)
        self.data_manager.update_usage("TestNet", 1000, 1000)
        app_manager = AppManager(self.data_manager, _FakeProcessManager(), _FakeDisplayManager())

        # First check: baseline, nothing recorded
        self._write_snapshot(1000)
        app_manager.check_high_usage_apps("TestNet", set())
        self.assertEqual(self.data_manager.usage_data["TestNet"].get("app_usage", {}), {})

        # Second check: delta of 4000 recorded
        self._write_snapshot(5000)
        app_manager.check_high_usage_apps("TestNet", set())
        entries = self.data_manager.usage_data["TestNet"]["app_usage"]["brave"]["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["recv"], 4000)

    def test_check_high_usage_falls_back_without_collector(self):
        app_manager = AppManager(self.data_manager, _FakeProcessManager(), _FakeDisplayManager())
        self.data_manager.update_usage("TestNet", 1000, 1000)
        app_manager.check_high_usage_apps("TestNet", set())
        # No snapshot file -> no collector data recorded, no crash
        self.assertEqual(self.data_manager.usage_data["TestNet"].get("app_usage", {}), {})


class TestRecordAppDeltas(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.data_file = Path(self.test_dir) / "usage.json"
        self.limits_file = Path(self.test_dir) / "limits.json"
        self.data_file.write_text("{}")
        self.limits_file.write_text("{}")
        self.data_manager = DataManager(str(self.data_file), str(self.limits_file))

    def tearDown(self):
        shutil.rmtree(self.test_dir)

    def test_record_app_deltas(self):
        self.data_manager.update_usage("TestNet", 1000, 1000)
        self.data_manager.record_app_deltas(
            "TestNet", {"brave": {"sent": 0, "recv": 100}, "spotify": {"sent": 5, "recv": 0}}
        )
        usage = self.data_manager.usage_data["TestNet"]["app_usage"]
        self.assertEqual(usage["brave"]["entries"][0]["recv"], 100)
        self.assertEqual(usage["spotify"]["entries"][0]["sent"], 5)

    def test_record_app_deltas_ignores_zero(self):
        self.data_manager.update_usage("TestNet", 1000, 1000)
        self.data_manager.record_app_deltas("TestNet", {"idle": {"sent": 0, "recv": 0}})
        self.assertEqual(self.data_manager.usage_data["TestNet"].get("app_usage", {}), {})


if __name__ == "__main__":
    unittest.main()
