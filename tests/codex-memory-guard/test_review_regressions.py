"""Regression cases from the native marketplace review."""

import json
import os
import concurrent.futures
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

REPO = Path(__file__).resolve().parents[2]
ROOT = REPO / "plugins" / "codex-memory-guard"
sys.path.insert(0, str(ROOT / "scripts"))

from cmg import mux
from cmg.doctor import resolve_npm_bin_entrypoint, run_doctor
from cmg.toml_edit import load_config, parse_toml, upsert_section_keys


class PersistenceTests(unittest.TestCase):
    def test_comment_on_an_array_element_cannot_drop_following_keys(self):
        original = ('[mcp_servers.demo]\r\nargs = [\r\n  "a#b", # [do not count ]\r\n'
                    '  "c", # more\r\n]\r\nenabled = false\r\nstartup_timeout_sec = 90\r\n'
                    '# preserved\r\n[plugins."another@personal"]\r\nenabled = true\r\n')
        output = upsert_section_keys(original, ["mcp_servers", "demo"], {"args": ["new"]})
        expected = parse_toml(original)
        expected["mcp_servers"]["demo"]["args"] = ["new"]
        self.assertEqual(parse_toml(output), expected)
        self.assertIn("enabled = false\r\nstartup_timeout_sec = 90\r\n# preserved", output)

    def test_explicit_npx_executable_keeps_both_original_launchers(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = Path(tmp) / "node_modules"
            pkg = nm / "demo-mcp"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text('{"name":"demo-mcp","version":"1.0.0","bin":"cli.js"}')
            (pkg / "cli.js").write_text("void 0;")
            cfg = Path(tmp) / "config.toml"
            for flags in (["--package", "demo-mcp"], ["-p", "demo-mcp"], ["--package=demo-mcp"],
                          ["-p=demo-mcp"], ["--prefix", "elsewhere"], ["--call"]):
                args = [*flags, "demo-mcp", "--stdio"]
                with self.subTest(flags=flags):
                    cfg.write_text('[mcp_servers.demo]\ncommand = "npx"\nargs = ' + json.dumps(args) + "\n")
                    before = cfg.read_bytes()
                    with patch("cmg.doctor.install_npm_package_globally") as install:
                        result = run_doctor(cfg, fix_npx=True, install_global=True, search_roots=[nm], node_exe="node")
                        install.assert_not_called()
                    self.assertEqual(result.applied_fixes, [])
                    self.assertEqual(before, cfg.read_bytes())
                    backend = mux.SharedMcpBackend("demo", load_config(cfg)["mcp_servers"]["demo"])
                    with patch("cmg.doctor._candidate_node_modules_roots", return_value=[nm]), \
                            patch("cmg.mux.shutil.which", side_effect=lambda x: x):
                        self.assertEqual(backend._build_launch_command()[0], ["npx", *args])

    def test_pinned_entrypoint_requires_matching_name_version_and_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            modules = [Path(tmp) / k for k in ("first", "second", "third")]
            for root, name, version in zip(modules, ("@suite/demo", "other", "@suite/demo"),
                                           ("2.0.0", "1.0.0", "1.0.0")):
                package = root / "@suite/demo"
                package.mkdir(parents=True)
                (package / "entry.js").write_text("void 0;")
                (package / "package.json").write_text(
                    json.dumps({"name": name, "version": version, "bin": "./entry.js"}))
            self.assertEqual(resolve_npm_bin_entrypoint("@suite/demo@1.0.0", modules),
                             (modules[2] / "@suite/demo/entry.js").resolve())
            for spec in ("@suite/demo@latest", "@suite/demo@^1", "@suite/demo@1.0.1"):
                self.assertIsNone(resolve_npm_bin_entrypoint(spec, modules))
            self.assertIsNone(resolve_npm_bin_entrypoint("@suite/demo@1.0.0", modules[:2]))

    def test_unverifiable_version_leaves_doctor_and_mux_launchers_unchanged(self):
        with tempfile.TemporaryDirectory() as tmp:
            nm = Path(tmp) / "node_modules"
            pkg = nm / "demo-mcp"
            pkg.mkdir(parents=True)
            (pkg / "package.json").write_text('{"name":"demo-mcp","version":"2.0.0","bin":"server.js"}')
            (pkg / "server.js").write_text("void 0;")
            cfg = Path(tmp) / "config.toml"
            cfg.write_text('[mcp_servers.demo]\ncommand = "npx"\nargs = ["-y", "demo-mcp@1.0.0"]\n')
            before = cfg.read_bytes()
            result = run_doctor(cfg, fix_npx=True, search_roots=[nm], node_exe="node")
            self.assertEqual([], result.applied_fixes)
            self.assertEqual(before, cfg.read_bytes())
            backend = mux.SharedMcpBackend("demo", load_config(cfg)["mcp_servers"]["demo"])
            with patch("cmg.doctor._candidate_node_modules_roots", return_value=[nm]), \
                    patch("cmg.mux.shutil.which", side_effect=lambda x: x):
                self.assertEqual(backend._build_launch_command()[0], ["npx", "-y", "demo-mcp@1.0.0"])


class MuxLifecycleTests(unittest.TestCase):
    def setUp(self):
        self.backend = mux.SharedMcpBackend("demo", {})
        self.one, self.two = Mock(client_id=1), Mock(client_id=2)
        self.backend.ensure_started = Mock()
        self.backend._write_backend = Mock(return_value=True)
        self.backend.attach_client(self.one)
        self.backend.attach_client(self.two)

    def test_cancellation_is_scoped_to_sender_and_rewritten(self):
        for c in (self.one, self.two):
            self.backend.handle_client_message(c, {"method": "tools/call", "id": 2})
        note = {"jsonrpc": "2.0", "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "client cancelled"}}
        self.backend.handle_client_message(self.one, note)
        forwarded = self.backend._write_backend.call_args.args[0]
        self.assertEqual(1, forwarded["params"]["requestId"])
        self.assertEqual("client cancelled", forwarded["params"]["reason"])
        self.assertEqual(2, note["params"]["requestId"])
        self.backend._dispatch_backend_message({"id": 1, "result": {}})
        count = self.backend._write_backend.call_count
        self.backend.handle_client_message(self.one, note)
        self.backend.handle_client_message(self.two, {**note, "params": {"requestId": "2"}})
        self.assertEqual(count, self.backend._write_backend.call_count)
        self.backend.handle_client_message(self.two, note)
        self.assertEqual(2, self.backend._write_backend.call_args.args[0]["params"]["requestId"])

    def test_init_route_survives_starter_disconnect(self):
        b = self.backend
        b.handle_client_message(self.one, {"id": 5, "method": "initialize"})
        b.handle_client_message(self.two, {"id": "client2", "method": "initialize"})
        b.detach_client(1)
        b._dispatch_backend_message({"id": 1, "result": {"capabilities": {}}})
        self.two.send_json.assert_called_once_with(
            {"jsonrpc": "2.0", "id": "client2", "result": {"capabilities": {}}})
        self.one.send_json.assert_not_called()
        self.assertFalse(b._init_in_flight)
        b.handle_client_message(self.two, {"id": 10, "method": "initialize"})
        self.assertEqual(b._write_backend.call_count, 1)
        self.assertEqual(self.two.send_json.call_count, 2)

    def test_failed_init_write_can_retry(self):
        b = self.backend
        b._write_backend.side_effect = [False, True]
        b.handle_client_message(self.one, {"id": 5, "method": "initialize"})
        self.assertFalse(b._pending)
        self.assertFalse(b._init_in_flight)
        b.handle_client_message(self.two, {"id": 8, "method": "initialize"})
        self.assertEqual(2, b._write_backend.call_count)

    def test_closed_backend_cannot_forward_old_requests_to_a_new_process(self):
        backend = self.backend
        old = backend._proc = Mock()
        backend._cached_init_result = {"capabilities": {}}
        backend._handle_backend_exit(old)
        self.one.close.assert_called_once()
        self.two.close.assert_called_once()
        self.assertEqual(backend.status_dict()["attached_clients"], 0)
        backend.attach_client(Mock(client_id=3))
        backend._proc = Mock()
        for message in [{"id": 9, "method": "tools/call"}, {"method": "notifications/initialized"},
                        {"id": 1, "method": "initialize"}, {"method": "notifications/example"}]:
            backend.handle_client_message(self.one, message)
        backend._write_backend.assert_not_called()

    def _bridge_disconnect(self, shutdown):
        import threading
        import time

        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            script = ROOT / "scripts" / "codex_memory_guard.py"
            code = ("import sys,json\nfor line in sys.stdin:\n"
                    " m=json.loads(line)\n"
                    " if m['method']=='test/exit': break\n"
                    " print(json.dumps({'id':m['id'],'result':{'capabilities':{}}}),flush=True)\n")
            mux.save_registry({"demo": {"command": sys.executable, "args": ["-I", "-c", code]}}, state)
            daemon = mux.McpMuxDaemon(state)
            daemon.start()
            worker = threading.Thread(target=daemon.serve_forever, daemon=True)
            worker.start()
            try:
                with subprocess.Popen([sys.executable, "-B", "-I", str(script), "mux", "--state-dir",
                                       str(state), "attach", "demo"], stdin=subprocess.PIPE,
                                      stdout=subprocess.PIPE, stderr=subprocess.PIPE) as client:
                    try:
                        client.stdin.write(b'{"jsonrpc":"2.0","method":"initialize","id":1}\n')
                        client.stdin.flush()
                        deadline = time.monotonic() + 8
                        while time.monotonic() < deadline:
                            backend = daemon._backends.get("demo")
                            if backend and backend.status_dict()["initialized_cached"]:
                                break
                            if client.poll() is not None:
                                self.fail("Bridge exited before initialization")
                            time.sleep(.02)
                        else:
                            self.fail("No initialize response")
                        if shutdown:
                            daemon.stop()
                        else:
                            client.stdin.write(b'{"jsonrpc":"2.0","method":"test/exit"}\n')
                            client.stdin.flush()
                        # No stdin EOF or subsequent client request is needed.
                        self.assertEqual(client.wait(timeout=5), 0)
                        self.assertFalse(client.stdin.closed)
                        self.assertEqual(json.loads(client.stdout.readline())["id"], 1)
                        self.assertEqual(client.stdout.read(), b"")
                        self.assertEqual(client.stderr.read(), b"")
                    finally:
                        if client.poll() is None:
                            client.kill()
                            client.wait(timeout=5)
            finally:
                daemon.stop()
                worker.join(timeout=4)

    def test_bridge_observes_daemon_shutdown_with_idle_stdin(self):
        self._bridge_disconnect(shutdown=True)

    def test_bridge_observes_backend_exit_with_idle_stdin(self):
        self._bridge_disconnect(shutdown=False)

    def test_stale_pid_never_triggers_forced_shutdown(self):
        with tempfile.TemporaryDirectory() as temp, \
                subprocess.Popen([sys.executable, "-I", "-c", "import sys; sys.stdin.read()"],
                                 stdin=subprocess.PIPE) as other:
            try:
                state = Path(temp)
                mux._write_private_json(mux.daemon_info_path(state),
                                        dict(host="127.0.0.1", pid=other.pid, port=0, token="fixture"))
                with patch.object(mux, "_send_control_command", return_value=None), \
                        patch.object(mux, "terminate_pid", create=True) as kill:
                    outcome = mux.mux_stop(state)
                    kill.assert_not_called()
                    self.assertFalse(outcome["stopped"])
                    self.assertIsNone(other.poll())
                    self.assertTrue(mux.daemon_info_path(state).is_file())
            finally:
                other.stdin.close()
                other.wait(timeout=5)

    def test_parallel_processes_discover_one_live_daemon(self):
        # Exercise real independent CLI bridges without user data or shared services.
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            script = ROOT / "scripts" / "codex_memory_guard.py"
            program = (
                "import sys; from pathlib import Path; "
                "sys.path.insert(0,str(Path(sys.argv[1]).parent)); "
                "from cmg.mux import ensure_daemon_running; "
                "info=ensure_daemon_running(Path(sys.argv[1]),Path(sys.argv[2])); "
                "print(info['pid'],info['port'])"
            )

            def connect(_):
                return subprocess.check_output([sys.executable, "-I", "-B", "-c", program,
                                                str(script), str(state)], timeout=26)

            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
                    endpoints = list(pool.map(connect, range(4)))
                self.assertEqual(len(set(endpoints)), 1)
                info = mux.load_daemon_info(state)
                self.assertTrue(mux._is_daemon_alive(info))
                self.assertEqual(list(map(int, endpoints[0].split())), [info["pid"], info["port"]])
            finally:
                result = mux.mux_stop(state)
            self.assertTrue(result["stopped"])
            self.assertFalse(mux.daemon_info_path(state).exists())

    def test_only_one_daemon_can_publish_per_state_directory(self):
        with tempfile.TemporaryDirectory() as temp:
            state = Path(temp)
            first = mux.McpMuxDaemon(state_dir=state)
            second = mux.McpMuxDaemon(state_dir=state)
            try:
                first.start()
                info = mux.load_daemon_info(state)
                with self.assertRaises(RuntimeError):
                    second.start()
                self.assertEqual(info, mux.load_daemon_info(state))
                first.stop()
                second.start()
                self.assertEqual(second.bound_port, mux.load_daemon_info(state)["port"])
            finally:
                first.stop()
                second.stop()
