"""Keep virtual address reservations separate from resident and committed memory."""

import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import sys
import subprocess
import unittest
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "plugins" / "codex-memory-guard"
sys.path.insert(0, str(ROOT / "scripts"))

import codex_memory_guard as cli
from cmg import process_tree
from cmg.analyzer import analyze_codex_tree
from cmg.reaper import plan_and_reap


class MemoryMetricTests(unittest.TestCase):
    @staticmethod
    def snapshot():
        # ps reports KiB. The two workers each reserve 8 GiB with only 4 MiB resident.
        listing = ("101 1 8192 32768 03:05 00:00 codex codex app-server\n"
                   "102 101 4096 8388608 02:00 00:00 node node sample-mcp.js\n"
                   "103 101 4096 8388608 00:40 00:00 node node sample-mcp.js\n")
        with patch.object(process_tree, "IS_MACOS", False), \
                patch.object(process_tree.subprocess, "run", return_value=subprocess.CompletedProcess(
                    [], 0, stdout=listing, stderr="")):
            return process_tree._snapshot_posix()

    def test_virtual_reservations_are_never_counted_as_commit(self):
        system, rows = self.snapshot()
        self.assertIsNone(rows[1].commit_bytes)
        self.assertEqual(rows[1].virtual_size_bytes, 8 * 1024 ** 3)
        self.assertEqual(rows[1].to_dict()["rss_mb"], 4)
        servers = {"demo": {"command": "node", "args": ["sample-mcp.js"]}}
        report = analyze_codex_tree(system, rows, servers)
        self.assertIsNone(report.total_commit_bytes)
        data = report.to_dict()
        self.assertEqual(data["codex_tree"]["rss_gb"], .02)
        self.assertEqual(data["codex_tree"]["virtual_size_gb"], 16.03)
        self.assertNotIn("commit_gb", data["codex_tree"])
        self.assertNotIn("private_ws_gb", data["codex_tree"])
        self.assertEqual(data["app_servers"][0]["virtual_size_mb"], 32)
        self.assertEqual(data["mcp_summary"]["duplicate_rss_mb"], 4)
        self.assertEqual(data["mcp_summary"]["groups"]["demo"][0]["virtual_size_mb"], 8192)
        preview = plan_and_reap(report, min_age_sec=0).to_dict()
        self.assertNotIn("estimated_freed_commit_mb", preview["summary"])
        self.assertNotIn("commit_mb", preview["decisions"][0])

    def test_posix_human_json_and_public_report_use_matching_units(self):
        snapshot = self.snapshot()
        for mode in (["audit"], ["audit", "--share"], ["audit", "--json"], ["reap"]):
            with self.subTest(mode=mode), patch.object(cli, "take_snapshot", return_value=snapshot), \
                    patch.object(cli, "load_config", return_value={}), redirect_stdout(io.StringIO()) as capture:
                self.assertEqual(cli.main(mode), 0)
                raw = capture.getvalue()
                if len(mode) == 1:
                    self.assertIn("RSS", raw)
                    self.assertNotIn("16.03 GB Commit", raw)
                else:
                    obj = json.loads(raw)
                    self.assertEqual(obj["codex_tree"]["virtual_size_gb"], 16.03)
                    self.assertNotIn("commit_gb", obj["codex_tree"])
                    if "--share" in mode:
                        self.assertNotIn("sample-mcp.js", raw)
                        self.assertNotIn('"pid"', raw)
                        self.assertNotIn("null", raw)

    def test_public_audit_keeps_verified_shared_backend_after_first_bridge_exits(self):
        from cmg import mux
        system, original = self.snapshot()
        host = original[0]
        daemon = process_tree.ProcessInfo(105, host.pid, "python",
                                          "python -I -B codex_memory_guard.py mux daemon",
                                          host.creation_ts + 1, 8192, 8192, None, 0)
        worker = process_tree.ProcessInfo(106, 105, "python", "private-tool", host.creation_ts + 2,
                                          100 * 2**20, 100 * 2**20, None, 0)
        info = {"host": "127.0.0.1", "pid": 105, "port": 18300, "token": "test-value"}
        status = {"ok": True, "pid": 105, "backends": [{"pid": 106, "attached_clients": 1, "running": True}]}

        def read():
            with patch.object(cli, "take_snapshot", return_value=(system, [host, daemon, worker])), \
                    patch.object(cli, "load_config", return_value={}), \
                    patch.object(mux, "load_daemon_info", return_value=info), \
                    patch.object(mux, "_send_control_command", return_value=status), \
                    redirect_stdout(io.StringIO()) as out:
                cli.main(["audit", "--share"])
            self.assertNotIn("private-tool", out.getvalue())
            self.assertNotIn("test-value", out.getvalue())
            return json.loads(out.getvalue())["codex_tree"]

        self.assertEqual(read()["rss_gb"], .11)
        daemon.ppid = 1
        self.assertEqual(read()["rss_gb"], .11)
        worker.ppid = 109
        self.assertEqual(read()["rss_gb"], .01)
        worker.ppid = daemon.pid
        status["pid"] = 110
        self.assertEqual(read()["rss_gb"], .01)
        status.clear()
        self.assertEqual(read()["rss_gb"], .01)

    def test_windows_metrics_remain_unchanged(self):
        system = process_tree.SystemMemoryInfo(1000, 500, 500)
        row = process_tree.ProcessInfo(12, 1, "codex.exe", "codex app-server", 1,
                                       1024 ** 3, 2 * 1024 ** 3, 3 * 1024 ** 3, 0)
        tree = analyze_codex_tree(system, [row], {}).to_dict()["codex_tree"]
        self.assertEqual((tree["private_ws_gb"], tree["working_set_gb"], tree["commit_gb"]), (1, 2, 3))
        self.assertNotIn("virtual_size_gb", tree)
