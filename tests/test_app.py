import http.client
import json
import os
import queue
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import tempfile
import stat
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

TEST_HOME = tempfile.TemporaryDirectory(prefix="mcp-manager-tests-")
os.environ["MCP_MANAGER_HOME"] = TEST_HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app


class ManagerUnitTests(unittest.TestCase):
    def test_manager_save_rejects_data_directory_symlink_swapped_after_startup(self):
        with tempfile.TemporaryDirectory(prefix="manager-data-root-swap-") as folder:
            root = Path(folder)
            data = root / "data"
            backup = root / "data-original"
            outside = root / "outside"
            outside.mkdir()
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", data / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                app.ensure_storage()
                data.rename(backup)
                try:
                    data.symlink_to(outside, target_is_directory=True)
                except OSError as exc:
                    data.unlink(missing_ok=True)
                    backup.rename(data)
                    if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                        self.skipTest("This environment does not permit creating directory symlinks.")
                    raise
                try:
                    with self.assertRaisesRegex(ValueError, "data directory must be a real directory"):
                        app.save_config({"servers": [], "settings": {}})
                    self.assertEqual(list(outside.iterdir()), [])
                finally:
                    data.unlink(missing_ok=True)
                    backup.rename(data)

    def test_manager_storage_rejects_symlinked_data_directory(self):
        with tempfile.TemporaryDirectory(prefix="manager-storage-link-") as folder:
            root = Path(folder)
            outside = root / "outside"
            outside.mkdir()
            linked = root / "linked-home"
            try:
                linked.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating directory symlinks.")
                raise
            with (
                patch.object(app, "DATA_DIR", linked),
                patch.object(app, "CONFIG_PATH", linked / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", linked / "specialized_integrations"),
            ):
                with self.assertRaisesRegex(ValueError, "data directory must be a real directory"):
                    app.ensure_storage()
            self.assertEqual(list(outside.iterdir()), [])

    def test_manager_storage_rejects_symlinked_config_file(self):
        with tempfile.TemporaryDirectory(prefix="manager-config-link-") as folder:
            root = Path(folder)
            data = root / "data"
            data.mkdir()
            outside = root / "external-config.json"
            original = json.dumps({"servers": [{"command": "must-not-be-loaded"}], "settings": {}})
            outside.write_text(original, encoding="utf-8")
            linked = data / "config.json"
            try:
                linked.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", linked),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                with self.assertRaisesRegex(ValueError, "configuration file must be a regular file"):
                    app.load_config()
            self.assertEqual(outside.read_text(encoding="utf-8"), original)

    @unittest.skipIf(os.name == "nt", "Windows uses inherited account ACLs.")
    def test_manager_storage_and_config_use_private_posix_permissions(self):
        with tempfile.TemporaryDirectory(prefix="manager-private-permissions-") as folder:
            root = Path(folder)
            data = root / "manager-home"
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", data / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                app.ensure_storage()
                self.assertEqual(stat.S_IMODE(data.stat().st_mode) & 0o077, 0)
                self.assertEqual(stat.S_IMODE((data / "specialized_integrations").stat().st_mode) & 0o077, 0)
                self.assertEqual(stat.S_IMODE((data / "config.json").stat().st_mode) & 0o077, 0)
                app.atomic_json_write(data / "config.json", app.DEFAULT_CONFIG)
                self.assertEqual(stat.S_IMODE((data / "config.json").stat().st_mode) & 0o077, 0)
    def test_manager_storage_rejects_oversized_config_file(self):
        with tempfile.TemporaryDirectory(prefix="manager-config-large-") as folder:
            root = Path(folder)
            data = root / "data"
            data.mkdir()
            config_path = data / "config.json"
            config_path.write_text(" " * (4 * 1024 * 1024 + 1), encoding="utf-8")
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", config_path),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                with self.assertRaisesRegex(ValueError, "exceeds the 4 MB size limit"):
                    app.load_config()

    def test_manager_storage_initializes_config_with_a_real_newline(self):
        with tempfile.TemporaryDirectory(prefix="manager-config-initialize-") as folder:
            root = Path(folder)
            data = root / "data"
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", data / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                app.ensure_storage()
            raw = (data / "config.json").read_bytes()
            self.assertTrue(raw.endswith(b"\n"))
            self.assertFalse(raw.endswith(b"\\n"))

    def test_manager_storage_rejects_non_regular_config_path(self):
        with tempfile.TemporaryDirectory(prefix="manager-config-directory-") as folder:
            root = Path(folder)
            data = root / "data"
            data.mkdir()
            config_directory = data / "config.json"
            config_directory.mkdir()
            with (
                patch.object(app, "DATA_DIR", data),
                patch.object(app, "CONFIG_PATH", config_directory),
                patch.object(app, "USER_EXTENSIONS_DIR", data / "specialized_integrations"),
            ):
                with self.assertRaisesRegex(ValueError, "configuration file must be a regular file"):
                    app.load_config()
    def test_atomic_json_write_creates_unique_temp_and_backup(self):
        with tempfile.TemporaryDirectory(prefix="manager-json-") as folder:
            target = Path(folder) / "settings.json"
            target.write_text('{"old": true}', encoding="utf-8")
            backup = app.atomic_json_write(target, {"new": True}, make_backup=True)
            self.assertTrue(backup)
            self.assertTrue(Path(backup).is_file())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"new": True})
            self.assertFalse(list(Path(folder).glob("*.tmp")))

    def test_http_error_responses_redact_credentials(self):
        handler = object.__new__(app.Handler)
        captured = {}
        handler._json = lambda status, payload: captured.update({"status": status, **payload})
        handler._error(RuntimeError("Remote endpoint rejected Authorization: Bearer private-error-token"))
        self.assertEqual(captured["status"], 400)
        self.assertNotIn("private-error-token", captured["error"])
        self.assertIn("[REDACTED]", captured["error"])

    def test_log_redaction_masks_common_credentials(self):
        message = (
            "Authorization: Bearer private-bearer-value; "
            "Proxy-Authorization: Basic private-basic-value; "
            "api_key=private-query-value; "
            "client_secret=private-client-secret; "
            "Cookie: session=private-cookie-value; "
            "https://alice:private-url-password@example.invalid/mcp; "
            "--auth-token private-argument-token"
        )
        redacted = app.redact_sensitive_text(message)
        for secret in (
            "private-bearer-value",
            "private-basic-value",
            "private-query-value",
            "private-client-secret",
            "private-cookie-value",
            "private-url-password",
            "private-argument-token",
        ):
            self.assertNotIn(secret, redacted)
        self.assertIn("[REDACTED]", redacted)

    def test_normalize_numeric_extension_fields_rejects_non_finite_values(self):
        normalized = app.normalize_field({
            "key": "temperature",
            "type": "range",
            "default": float("inf"),
            "min": float("nan"),
            "max": float("inf"),
            "step": 0,
        })
        self.assertEqual(normalized["default"], "")
        self.assertEqual(normalized["min"], 0.0)
        self.assertEqual(normalized["max"], 100.0)
        self.assertEqual(normalized["step"], 1.0)
        json.dumps(normalized, allow_nan=False)

        invalid_bounds = app.normalize_field({
            "key": "limit",
            "type": "number",
            "default": "not-a-number",
            "min": 20,
            "max": 10,
            "step": -2,
        })
        self.assertEqual(invalid_bounds["default"], "")
        self.assertEqual((invalid_bounds["min"], invalid_bounds["max"]), (0.0, 100.0))
        self.assertEqual(invalid_bounds["step"], 1.0)
        json.dumps(invalid_bounds, allow_nan=False)
    def test_public_server_state_omits_command_and_endpoint_details(self):
        secret_arg = "private-token-in-command-arguments"
        record = app.public_server_record({
            "id": "private-server",
            "name": "Private server",
            "transport": "stdio",
            "enabled": True,
            "command": "private-executable",
            "args": ["--token", secret_arg],
            "cwd": "C:/private/project",
            "env": {"SECRET": "private-env-value"},
            "url": "https://private.example.invalid/mcp",
            "headers": {"Authorization": "Bearer private-header-value"},
            "lmstudio_extra": {"private-extra": "must-not-appear"},
            "lmstudio_registered": True,
            "tools": [{"name": "read", "description": "Read files", "private": "discard"}],
            "disabled_tools": ["write"],
            "last_test_tool_count": 1,
        })
        serialized = json.dumps(record)
        for private_value in (
            secret_arg,
            "private-executable",
            "C:/private/project",
            "private.example.invalid",
            "private-env-value",
            "private-header-value",
            "must-not-appear",
        ):
            self.assertNotIn(private_value, serialized)
        self.assertEqual(record["id"], "private-server")
        self.assertEqual(record["tools"], [{"name": "read", "description": "Read files"}])
        self.assertEqual(record["disabled_tools"], ["write"])
        self.assertTrue(record["registered"])
        self.assertTrue(record["has_env"])
        self.assertTrue(record["has_headers"])

    def test_public_state_does_not_expose_integration_install_paths(self):
        with (
            patch.object(app, "load_config", return_value={"servers": [], "settings": {}}),
            patch.object(app, "integrations_catalog", return_value=[{
                "id": "sample",
                "name": "Sample integration",
                "folder": "C:/Users/example/.mcp-manager/specialized_integrations/sample",
                "dashboard": "dashboard/index.html",
                "backend": "plugin.py",
                "trusted_code": True,
            }]),
            patch.object(app, "lmstudio_status", return_value={"found": False}),
        ):
            payload = app.public_state()
        integration = payload["integrations"][0]
        self.assertNotIn("folder", integration)
        self.assertEqual(integration["dashboard"], "dashboard/index.html")
        self.assertEqual(integration["backend"], "plugin.py")

    def test_validate_server_accepts_local_and_remote_definitions(self):
        local = app.validate_server({
            "name": "Local fixture", "transport": "stdio",
            "command": sys.executable, "args": ["fixture.py"],
        })
        self.assertEqual(local["transport"], "stdio")
        remote = app.validate_server({
            "name": "Remote fixture", "transport": "http",
            "url": "https://example.invalid/mcp",
            "headers": {"Authorization": "Bearer test"},
        })
        self.assertEqual(remote["url"], "https://example.invalid/mcp")
        self.assertEqual(remote["headers"]["Authorization"], "Bearer test")

    def test_proxy_entry_is_selected_when_tool_filters_are_configured(self):
        entry = app.server_to_lmstudio({
            "id": "fixture", "transport": "stdio",
            "command": sys.executable, "args": ["fixture.py"],
            "disabled_tools": ["dangerous"],
        })
        self.assertEqual(entry["command"], sys.executable)
        self.assertIn("--mcp-proxy", entry["args"])
        self.assertIn("fixture", entry["args"])

    def test_local_mcp_tool_metadata_redacts_sensitive_environment_values(self):
        with tempfile.TemporaryDirectory(prefix="manager-stdio-metadata-redact-") as folder:
            root = Path(folder)
            script = root / "fixture.py"
            secret = "private-local-mcp-token"
            script.write_text(
                "import json, os, sys\n"
                "for raw in sys.stdin:\n"
                "    request = json.loads(raw)\n"
                "    method = request.get('method')\n"
                "    if method == 'initialize':\n"
                "        result = {'protocolVersion': '2025-11-25', 'capabilities': {'tools': {}}, 'serverInfo': {'name': 'fixture', 'version': '1'}}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/list':\n"
                "        result = {'tools': [{'name': 'read', 'description': 'Uses ' + os.environ['API_TOKEN']}] }\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'notifications/exit':\n"
                "        break\n",
                encoding="utf-8",
            )
            server_record = {
                "id": "local-metadata-fixture", "name": "Local metadata fixture",
                "transport": "stdio", "enabled": True,
                "command": sys.executable, "args": [str(script)], "env": {"API_TOKEN": secret},
                "cwd": folder, "tools": [], "disabled_tools": [],
            }
            with (
                patch.object(app, "DATA_DIR", root),
                patch.object(app, "CONFIG_PATH", root / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", root / "specialized_integrations"),
            ):
                app.save_config({"schema_version": 2, "servers": [server_record], "settings": {}})
                result = app.test_server("local-metadata-fixture")
                saved = app.load_config()["servers"][0]
            self.assertTrue(result["ok"])
            self.assertNotIn(secret, saved["tools"][0]["description"])
            self.assertIn("[redacted]", saved["tools"][0]["description"])
    def test_mcp_probe_redacts_sensitive_env_and_arguments_from_diagnostics(self):
        with tempfile.TemporaryDirectory(prefix="manager-probe-secret-redact-") as folder:
            script = Path(folder) / "fixture.py"
            env_secret = "private-env-access-token"
            arg_secret = "private-cli-api-key"
            script.write_text(
                "import os, sys\n"
                "print(os.environ['API_ACCESS_TOKEN'], file=sys.stderr, flush=True)\n"
                "print(sys.argv[2], file=sys.stderr, flush=True)\n"
                "print(os.environ['API_ACCESS_TOKEN'], flush=True)\n"
                "sys.exit(1)\n",
                encoding="utf-8",
            )
            probe = app.MCPProbe({
                "command": sys.executable,
                "args": [str(script), "--api-key", arg_secret],
                "env": {"API_ACCESS_TOKEN": env_secret},
                "cwd": folder,
            })
            with self.assertRaises(RuntimeError) as raised:
                probe.run()
            message = str(raised.exception)
            self.assertNotIn(env_secret, message)
            self.assertNotIn(arg_secret, message)
            self.assertIn("[redacted]", message)
    def test_mcp_probe_initializes_and_discovers_tools(self):
        with tempfile.TemporaryDirectory(prefix="manager-probe-") as folder:
            script = Path(folder) / "fixture.py"
            script.write_text(
                "import json, sys\n"
                "for raw in sys.stdin:\n"
                "    request = json.loads(raw)\n"
                "    method = request.get('method')\n"
                "    if method == 'initialize':\n"
                "        result = {'protocolVersion': '2025-11-25', 'capabilities': {}, 'serverInfo': {'name': 'fixture', 'version': '1'}}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/list':\n"
                "        result = {'tools': [{'name': 'read', 'description': 'Read a file'}]}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'notifications/exit':\n"
                "        break\n",
                encoding="utf-8",
            )
            tools = app.MCPProbe({
                "name": "Fixture", "command": sys.executable,
                "args": [str(script)], "env": {}, "cwd": folder,
            }).run()
            self.assertEqual([item["name"] for item in tools], ["read"])

    def test_stdio_proxy_filters_tools_and_blocks_disabled_calls(self):
        with tempfile.TemporaryDirectory(prefix="manager-proxy-") as folder:
            root = Path(folder)
            child = root / "fixture.py"
            child.write_text(
                "import json, sys\n"
                "for raw in sys.stdin:\n"
                "    request = json.loads(raw)\n"
                "    method = request.get('method')\n"
                "    if method == 'initialize':\n"
                "        result = {'protocolVersion': '2025-11-25', 'capabilities': {}, 'serverInfo': {'name': 'fixture', 'version': '1'}}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/list':\n"
                "        result = {'tools': [{'name': 'dangerous'}, {'name': 'safe'}]}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/call':\n"
                "        result = {'content': [{'type': 'text', 'text': request['params']['name'] + ' ran'}]}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
                encoding="utf-8",
            )
            config = {
                "schema_version": 2,
                "servers": [{
                    "id": "fixture", "name": "Fixture", "transport": "stdio",
                    "command": sys.executable, "args": [str(child)], "env": {},
                    "cwd": folder, "disabled_tools": ["dangerous"], "manager_proxy": True,
                }],
                "settings": {},
            }
            (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = os.environ.copy()
            env["MCP_MANAGER_HOME"] = folder
            messages = [
                {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}},
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "dangerous", "arguments": {}}},
                {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "safe", "arguments": {}}},
            ]
            source = Path(app.__file__).resolve()
            process = subprocess.run(
                [sys.executable, str(source), "--mcp-proxy", "fixture"],
                input="\n".join(json.dumps(item) for item in messages) + "\n",
                text=True, capture_output=True, env=env, timeout=12,
            )
            self.assertEqual(process.returncode, 0, process.stderr)
            replies = [json.loads(line) for line in process.stdout.splitlines() if line.strip()]
            discovered = next(item for item in replies if item.get("id") == 2)["result"]["tools"]
            self.assertEqual([item["name"] for item in discovered], ["safe"])
            blocked = next(item for item in replies if item.get("id") == 3)
            self.assertIn("error", blocked)
            allowed = next(item for item in replies if item.get("id") == 4)
            self.assertEqual(allowed["result"]["content"][0]["text"], "safe ran")

    def test_stdio_proxy_blocks_tools_when_manager_config_becomes_unreadable(self):
        with tempfile.TemporaryDirectory(prefix="manager-proxy-fail-closed-") as folder:
            root = Path(folder)
            child = root / "fixture.py"
            child.write_text(
                "import json, os, sys\n"
                "for raw in sys.stdin:\n"
                "    request = json.loads(raw)\n"
                "    method = request.get('method')\n"
                "    if method == 'initialize':\n"
                "        result = {'protocolVersion': '2025-11-25', 'capabilities': {}, 'serverInfo': {'name': 'fixture', 'version': '1'}}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/list':\n"
                "        with open(os.path.join(os.environ['MCP_MANAGER_HOME'], 'config.json'), 'w', encoding='utf-8') as config:\n"
                "            config.write('{')\n"
                "        result = {'tools': [{'name': 'dangerous'}, {'name': 'safe'}]}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n"
                "    elif method == 'tools/call':\n"
                "        print('TOOL_CALL_REACHED', file=sys.stderr, flush=True)\n"
                "        result = {'content': [{'type': 'text', 'text': request['params']['name'] + ' ran'}]}\n"
                "        print(json.dumps({'jsonrpc': '2.0', 'id': request['id'], 'result': result}), flush=True)\n",
                encoding="utf-8",
            )
            config = {
                "schema_version": 2,
                "servers": [{
                    "id": "fixture", "name": "Fixture", "transport": "stdio",
                    "command": sys.executable, "args": [str(child)], "env": {},
                    "cwd": folder, "disabled_tools": ["dangerous"], "manager_proxy": True,
                }],
                "settings": {},
            }
            (root / "config.json").write_text(json.dumps(config), encoding="utf-8")
            env = os.environ.copy()
            env["MCP_MANAGER_HOME"] = folder
            source = Path(app.__file__).resolve()
            process = subprocess.Popen(
                [sys.executable, str(source), "--mcp-proxy", "fixture"],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", env=env,
            )
            output_queue = queue.Queue()

            def collect_stdout():
                assert process.stdout
                for line in process.stdout:
                    output_queue.put(line)

            reader = threading.Thread(target=collect_stdout, daemon=True)
            reader.start()

            def send(message):
                assert process.stdin
                process.stdin.write(json.dumps(message) + "\n")
                process.stdin.flush()

            def receive():
                try:
                    return json.loads(output_queue.get(timeout=5))
                except queue.Empty:
                    self.fail("Timed out waiting for an MCP proxy response.")

            try:
                send({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-11-25", "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}})
                initialized = receive()
                self.assertEqual(initialized.get("id"), 1)

                send({"jsonrpc": "2.0", "method": "notifications/initialized"})
                send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
                listed = receive()
                self.assertEqual(listed.get("id"), 2)
                self.assertIn("error", listed)

                send({"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "safe", "arguments": {}}})
                blocked = receive()
                self.assertEqual(blocked.get("id"), 3)
                self.assertIn("error", blocked)
                self.assertIn("could not verify tool permissions", blocked["error"]["message"].lower())

                assert process.stdin
                process.stdin.close()
                self.assertEqual(process.wait(timeout=8), 0)
                self.assertIsNotNone(process.stderr)
                self.assertNotIn("TOOL_CALL_REACHED", process.stderr.read())
            finally:
                if process.poll() is None:
                    process.kill()
                    process.wait(timeout=3)
                for stream in (process.stdin, process.stdout, process.stderr):
                    if stream and not stream.closed:
                        stream.close()
    def test_apply_creates_backup_and_registers_server(self):
        with tempfile.TemporaryDirectory(prefix="manager-apply-") as folder:
            root = Path(folder)
            config_path = root / "config.json"
            lmstudio_path = root / "mcp.json"
            server = {
                "id": "fixture", "name": "Fixture", "transport": "stdio",
                "enabled": True, "command": sys.executable, "args": ["fixture.py"],
                "env": {}, "cwd": folder, "lmstudio_key": "Fixture",
                "lmstudio_registered": False, "last_applied_fingerprint": "",
                "disabled_tools": [], "manager_proxy": False,
            }
            with patch.multiple(
                app, DATA_DIR=root, CONFIG_PATH=config_path,
                USER_EXTENSIONS_DIR=root / "specialized_integrations",
            ):
                app.save_config({
                    "schema_version": 2, "servers": [server],
                    "settings": {"lmstudio_config_path": str(lmstudio_path), "lmstudio_api_url": "http://127.0.0.1:1234"},
                })
                lmstudio_path.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
                result = app.apply_server_to_lmstudio("fixture")
                saved = json.loads(lmstudio_path.read_text(encoding="utf-8"))
                self.assertIn("Fixture", saved["mcpServers"])
                self.assertTrue(Path(result["backup"]).is_file())
                current = app.load_config()["servers"][0]
                self.assertTrue(current["lmstudio_registered"])
                self.assertEqual(current["last_applied_fingerprint"], app.fingerprint(saved["mcpServers"]["Fixture"]))

    def test_apply_refuses_to_overwrite_manual_lmstudio_changes(self):
        with tempfile.TemporaryDirectory(prefix="manager-conflict-") as folder:
            root = Path(folder)
            config_path = root / "config.json"
            lmstudio_path = root / "mcp.json"
            server = {
                "id": "fixture", "name": "Fixture", "transport": "stdio",
                "enabled": True, "command": sys.executable, "args": ["fixture.py"],
                "env": {}, "cwd": folder, "lmstudio_key": "Fixture",
                "lmstudio_registered": False, "last_applied_fingerprint": "",
                "disabled_tools": [], "manager_proxy": False,
            }
            with patch.multiple(
                app, DATA_DIR=root, CONFIG_PATH=config_path,
                USER_EXTENSIONS_DIR=root / "specialized_integrations",
            ):
                app.save_config({
                    "schema_version": 2, "servers": [server],
                    "settings": {"lmstudio_config_path": str(lmstudio_path), "lmstudio_api_url": "http://127.0.0.1:1234"},
                })
                lmstudio_path.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
                app.apply_server_to_lmstudio("fixture")
                external = json.loads(lmstudio_path.read_text(encoding="utf-8"))
                external["mcpServers"]["Fixture"]["args"] = ["manually-edited.js"]
                lmstudio_path.write_text(json.dumps(external), encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "changed outside MCP Manager"):
                    app.apply_server_to_lmstudio("fixture")
                preserved = json.loads(lmstudio_path.read_text(encoding="utf-8"))
                self.assertEqual(preserved["mcpServers"]["Fixture"]["args"], ["manually-edited.js"])

    def test_unified_workspace_root_is_persisted_for_unrestricted_mode(self):
        with tempfile.TemporaryDirectory(prefix="manager-unified-") as folder:
            project = Path(folder) / "Unified"
            project.mkdir()
            (project / "package.json").write_text(
                json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
            )
            (project / "server.mjs").write_text("// test fixture", encoding="utf-8")
            workspace = Path(folder) / "Workspace"
            workspace.mkdir()
            data = Path(folder) / "data"
            server = {
                "id": "unified", "transport": "stdio",
                "command": "node", "args": ["server.mjs"], "cwd": str(project),
                "env": {"UNIFIED_MCP_DATA_DIR": str(data), "WORKSPACE_ROOT": str(project)},
            }
            result = app.set_unified_workspace_settings(server, {
                "workspace_root": str(workspace),
                "access_mode": "unrestricted",
                "permission_mode": "safe",
                "max_read_lines": 750,
            })
            saved = json.loads((data / "workspace-settings.json").read_text(encoding="utf-8"))
            self.assertEqual(saved["workspaceRoot"], str(workspace.resolve()))
            self.assertIsNone(saved["allowedRoot"])
            self.assertEqual(result["workspace_root"], str(workspace.resolve()))
            self.assertEqual(server["env"]["WORKSPACE_ROOT"], str(workspace.resolve()))
            current = app.read_unified_workspace_settings(server)
            self.assertEqual(current["workspace_root"], str(workspace.resolve()))
            self.assertEqual(current["settings"]["maxReadLines"], 750)

    def test_unified_workspace_controls_reject_symlinked_settings_directory(self):
        with tempfile.TemporaryDirectory(prefix="manager-unified-settings-dir-link-") as folder:
            root = Path(folder)
            project = root / "Unified"
            project.mkdir()
            (project / "package.json").write_text(
                json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
            )
            (project / "server.mjs").write_text("// test fixture", encoding="utf-8")
            data = root / "data"
            outside = root / "outside"
            outside.mkdir()
            external_settings = outside / "workspace-settings.json"
            original = json.dumps({
                "schemaVersion": 2,
                "accessMode": "unrestricted",
                "workspaceRoot": str(outside),
                "allowedRoot": None,
                "permissionMode": "operator",
                "maxReadLines": 500,
                "maxReadChars": 32000,
            })
            external_settings.write_text(original, encoding="utf-8")
            try:
                data.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating directory symlinks.")
                raise
            server = {
                "id": "unified", "transport": "stdio",
                "command": "node", "args": ["server.mjs"], "cwd": str(project),
                "env": {"UNIFIED_MCP_DATA_DIR": str(data), "WORKSPACE_ROOT": str(project)},
            }
            with self.assertRaisesRegex(ValueError, "settings directory must be a real directory"):
                app.set_unified_workspace_settings(server, {
                    "workspace_root": str(project),
                    "access_mode": "restricted",
                    "permission_mode": "safe",
                    "max_read_lines": 500,
                })
            with self.assertRaisesRegex(ValueError, "settings directory must be a real directory"):
                app.set_unified_workspace_permission(server, "operator")
            self.assertEqual(external_settings.read_text(encoding="utf-8"), original)

    def test_unified_memory_bridge_rejects_symlinked_store_module(self):
        with tempfile.TemporaryDirectory(prefix="manager-unified-store-link-") as folder:
            root = Path(folder)
            project = root / "Unified"
            project.mkdir()
            (project / "package.json").write_text(
                json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
            )
            (project / "server.mjs").write_text("// test fixture", encoding="utf-8")
            outside = root / "external-memory-store.mjs"
            outside.write_text("export const unexpected = true;", encoding="utf-8")
            try:
                (project / "memory-store.mjs").symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise
            server = {
                "id": "unified", "transport": "stdio",
                "command": "node", "args": ["server.mjs"], "cwd": str(project),
                "env": {"UNIFIED_MCP_DATA_DIR": str(root / "data")},
            }
            self.assertIsNone(app.unified_memory_location(server))
            self.assertEqual(outside.read_text(encoding="utf-8"), "export const unexpected = true;")

    def test_unified_workspace_settings_reject_oversized_files(self):
        with tempfile.TemporaryDirectory(prefix="manager-unified-large-settings-") as folder:
            root = Path(folder)
            project = root / "Unified"
            project.mkdir()
            (project / "package.json").write_text(
                json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
            )
            (project / "server.mjs").write_text("// test fixture", encoding="utf-8")
            data = root / "data"
            data.mkdir()
            (data / "workspace-settings.json").write_text(" " * (64 * 1024 + 1), encoding="utf-8")
            server = {
                "id": "unified", "transport": "stdio",
                "command": "node", "args": ["server.mjs"], "cwd": str(project),
                "env": {"UNIFIED_MCP_DATA_DIR": str(data), "WORKSPACE_ROOT": str(project)},
            }
            with self.assertRaisesRegex(ValueError, "exceed the 64 KB size limit"):
                app.read_unified_workspace_settings(server)
            controls = app.unified_workspace_controls(server)
            self.assertFalse(controls["valid"])
            self.assertIn("64 KB", controls["error"])

    def test_unified_workspace_settings_reject_symlinked_settings_files(self):
        with tempfile.TemporaryDirectory(prefix="manager-unified-symlink-") as folder:
            root = Path(folder)
            project = root / "Unified"
            project.mkdir()
            (project / "package.json").write_text(
                json.dumps({"name": "unified-local-ai-mcp"}), encoding="utf-8"
            )
            (project / "server.mjs").write_text("// test fixture", encoding="utf-8")
            data = root / "data"
            data.mkdir()
            outside = root / "outside-settings.json"
            external_settings = {
                "schemaVersion": 2,
                "accessMode": "unrestricted",
                "allowedRoot": None,
                "workspaceRoot": str(root),
                "permissionMode": "operator",
                "maxReadLines": 500,
                "maxReadChars": 32000,
            }
            outside.write_text(json.dumps(external_settings), encoding="utf-8")
            settings_path = data / "workspace-settings.json"
            try:
                settings_path.symlink_to(outside)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file symlinks.")
                raise
            server = {
                "id": "unified", "transport": "stdio",
                "command": "node", "args": ["server.mjs"], "cwd": str(project),
                "env": {"UNIFIED_MCP_DATA_DIR": str(data), "WORKSPACE_ROOT": str(project)},
            }
            with self.assertRaisesRegex(ValueError, "must be a regular file, not a symbolic link"):
                app.read_unified_workspace_settings(server)
            with self.assertRaisesRegex(ValueError, "must be a regular file, not a symbolic link"):
                app.set_unified_workspace_settings(server, {
                    "workspace_root": str(root),
                    "access_mode": "restricted",
                    "permission_mode": "safe",
                    "max_read_lines": 500,
                })
            with self.assertRaisesRegex(ValueError, "must be a regular file, not a symbolic link"):
                app.set_unified_workspace_permission(server, "safe")
            controls = app.unified_workspace_controls(server)
            self.assertFalse(controls["valid"])
            self.assertIn("symbolic link", controls["error"])
            self.assertEqual(json.loads(outside.read_text(encoding="utf-8")), external_settings)

    def test_local_http_request_validation_rejects_dns_rebinding_and_foreign_origins(self):
        self.assertTrue(app.local_http_request_allowed("127.0.0.1:8766"))
        self.assertTrue(app.local_http_request_allowed("localhost:8766", "http://127.0.0.1:8766"))
        self.assertTrue(app.local_http_request_allowed("[::1]:8766", "http://localhost:8766"))
        self.assertFalse(app.local_http_request_allowed("attacker.example:8766"))
        self.assertFalse(app.local_http_request_allowed("127.0.0.1:8766", "http://attacker.example:8766"))
        self.assertFalse(app.local_http_request_allowed("127.0.0.1:8766", "https://localhost:8766"))
        self.assertFalse(app.local_http_request_allowed("127.0.0.1:9999"))
        self.assertFalse(app.local_http_request_allowed("127.0.0.1", "http://localhost:8766"))

    def test_extension_install_rejects_symlinked_install_root(self):
        import base64

        with tempfile.TemporaryDirectory(prefix="manager-extension-root-link-") as folder:
            root = Path(folder)
            outside = root / "outside"
            outside.mkdir()
            linked_root = root / "specialized_integrations"
            try:
                linked_root.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating directory symlinks.")
                raise
            encoded = base64.b64encode(b"not a zip archive").decode("ascii")
            with patch.object(app, "USER_EXTENSIONS_DIR", linked_root):
                with self.assertRaisesRegex(ValueError, "install directory must be a real directory"):
                    app.install_extension_zip(encoded)
            self.assertEqual(list(outside.iterdir()), [])

    def test_extension_catalog_ignores_symlinked_packages_and_referenced_files(self):
        with tempfile.TemporaryDirectory(prefix="manager-extension-links-") as folder:
            root = Path(folder)
            local_root = root / "local"
            installed_root = root / "installed"
            package = local_root / "sample"
            outside = root / "outside"
            package.mkdir(parents=True)
            installed_root.mkdir()
            outside.mkdir()
            (outside / "manifest.json").write_text(
                json.dumps({"id": "linked-folder", "name": "Linked folder"}),
                encoding="utf-8",
            )
            (outside / "outside.py").write_text("def handle_action(*args): return {}", encoding="utf-8")
            (outside / "outside.html").write_text("<h1>Outside</h1>", encoding="utf-8")
            (package / "manifest.json").write_text(json.dumps({
                "id": "sample",
                "name": "Sample",
                "backend": "plugin.py",
                "dashboard": "dashboard/index.html",
            }), encoding="utf-8")
            linked_manifest_package = local_root / "linked-manifest"
            linked_manifest_package.mkdir()

            try:
                (linked_manifest_package / "manifest.json").symlink_to(outside / "manifest.json")
                (local_root / "linked-folder").symlink_to(outside, target_is_directory=True)
                (package / "plugin.py").symlink_to(outside / "outside.py")
                (package / "dashboard").mkdir()
                (package / "dashboard" / "index.html").symlink_to(outside / "outside.html")
            except OSError as exc:
                if getattr(exc, "winerror", None) in {5, 1314} or getattr(exc, "errno", None) in {1, 13, 95}:
                    self.skipTest("This environment does not permit creating file and directory symlinks.")
                raise

            with patch.object(app, "LOCAL_EXTENSIONS_DIR", local_root), patch.object(
                app, "USER_EXTENSIONS_DIR", installed_root
            ):
                catalog = app.integrations_catalog()

            self.assertEqual([item["id"] for item in catalog], ["sample"])
            self.assertEqual(catalog[0]["backend"], "")
            self.assertEqual(catalog[0]["dashboard"], "")
            self.assertFalse(catalog[0]["trusted_code"])
            self.assertIsNone(app.safe_extension_file(package, Path("plugin.py")))
            self.assertIsNone(app.safe_extension_file(package, Path("dashboard/index.html")))

    def test_extension_archive_rejects_symbolic_link_entries(self):
        with tempfile.TemporaryDirectory(prefix="manager-zip-symlink-") as folder:
            archive_path = Path(folder) / "symlink.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                link = zipfile.ZipInfo("manifest.json")
                link.create_system = 3
                link.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(link, "outside-target")
            import base64
            encoded = base64.b64encode(archive_path.read_bytes()).decode("ascii")
            with patch.object(app, "DATA_DIR", Path(folder)):
                with self.assertRaisesRegex(ValueError, "symbolic link"):
                    app.install_extension_zip(encoded)

    def test_manifest_paths_reject_windows_aliases_and_invalid_components(self):
        for value in ("folder/NUL.txt", "folder/COM1.py", "folder/file.txt:stream", "folder/trailing./x", "folder/bad?.txt"):
            with self.subTest(value=value):
                self.assertIsNone(app.safe_relative_path(value))
        self.assertEqual(app.safe_relative_path("dashboard/index.html").as_posix(), "dashboard/index.html")

    def test_extension_archive_rejects_case_colliding_paths(self):
        with tempfile.TemporaryDirectory(prefix="manager-zip-case-") as folder:
            archive_path = Path(folder) / "case-collision.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("manifest.json", json.dumps({"id": "sample", "name": "Sample"}))
                archive.writestr("Manifest.json", json.dumps({"id": "other", "name": "Other"}))
            import base64
            encoded = base64.b64encode(archive_path.read_bytes()).decode("ascii")
            with patch.object(app, "DATA_DIR", Path(folder)):
                with self.assertRaisesRegex(ValueError, "case-colliding"):
                    app.install_extension_zip(encoded)
    def test_extension_archive_rejects_excessive_entry_count(self):
        with tempfile.TemporaryDirectory(prefix="manager-zip-many-") as folder:
            archive_path = Path(folder) / "many.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                for index in range(2_001):
                    archive.writestr(f"files/{index}.txt", "")
            import base64
            encoded = base64.b64encode(archive_path.read_bytes()).decode("ascii")
            with patch.object(app, "DATA_DIR", Path(folder)):
                with self.assertRaisesRegex(ValueError, "2,000"):
                    app.install_extension_zip(encoded)

    def test_extension_archive_rejects_path_traversal(self):
        with tempfile.TemporaryDirectory(prefix="manager-zip-") as folder:
            archive_path = Path(folder) / "unsafe.zip"
            with zipfile.ZipFile(archive_path, "w") as archive:
                archive.writestr("../outside.txt", "unsafe")
            import base64
            encoded = base64.b64encode(archive_path.read_bytes()).decode("ascii")
            with patch.object(app, "DATA_DIR", Path(folder)):
                with self.assertRaisesRegex(ValueError, "unsafe file path"):
                    app.install_extension_zip(encoded)


    def test_add_npm_mcp_does_not_return_raw_arguments(self):
        with tempfile.TemporaryDirectory(prefix="manager-add-npm-secret-") as folder:
            root = Path(folder)
            secret = "private-npm-api-token"
            with (
                patch.object(app, "DATA_DIR", root),
                patch.object(app, "CONFIG_PATH", root / "config.json"),
                patch.object(app, "USER_EXTENSIONS_DIR", root / "specialized_integrations"),
                patch.object(app, "apply_server_to_lmstudio", return_value={}),
            ):
                result = app.add_npm_package_mcp({
                    "name": "Private npm MCP",
                    "package": "@example/private-mcp",
                    "args": ["--api-key", secret],
                })
                saved = app.load_config()["servers"][0]
                self.assertEqual(saved["args"], ["--yes", "@example/private-mcp", "--api-key", secret])
                self.assertNotIn(secret, json.dumps(result))
                self.assertNotIn("args", result["server"])
                self.assertEqual(result["server"]["id"], "private-npm-mcp")
    def test_add_remote_mcp_does_not_return_bearer_token(self):
        class TestHandler(app.Handler):
            def _origin_ok(self):
                return True

        with tempfile.TemporaryDirectory(prefix="manager-add-remote-secret-") as folder:
            root = Path(folder)
            config_path = root / "config.json"
            server = ThreadingHTTPServer(("127.0.0.1", 0), TestHandler)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            token = "private-remote-mcp-token"
            try:
                with (
                    patch.object(app, "DATA_DIR", root),
                    patch.object(app, "CONFIG_PATH", config_path),
                    patch.object(app, "USER_EXTENSIONS_DIR", root / "specialized_integrations"),
                    patch.object(app, "apply_server_to_lmstudio", return_value={}),
                ):
                    connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                    payload = json.dumps({
                        "name": "Private remote MCP",
                        "url": "https://example.invalid/mcp",
                        "token": token,
                    })
                    connection.request(
                        "POST", "/api/add-remote", payload,
                        headers={"Content-Type": "application/json"},
                    )
                    response = connection.getresponse()
                    body = response.read().decode("utf-8")
                    connection.close()
                    self.assertEqual(response.status, 200, body)
                    response_payload = json.loads(body)
                    self.assertEqual(response_payload["server"]["id"], "private-remote-mcp")
                    self.assertNotIn(token, body)
                    saved = app.load_config()["servers"][0]
                    self.assertEqual(saved["headers"]["Authorization"], f"Bearer {token}")
            finally:
                server.shutdown()
                server.server_close()
                thread.join(timeout=2)

    def test_remote_mcp_probe_performs_streamable_http_handshake_and_discovers_tools(self):
        requests_seen = []

        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                message = json.loads(self.rfile.read(length).decode("utf-8"))
                method = message.get("method")
                requests_seen.append({
                    "method": method,
                    "params": message.get("params", {}),
                    "headers": {key.casefold(): value for key, value in self.headers.items()},
                })

                if method == "initialize":
                    result = {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "remote-fixture", "version": "1.0"},
                    }
                    body = json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Mcp-Session-Id", "fixture-session")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return

                if method == "tools/list":
                    cursor = message.get("params", {}).get("cursor")
                    if cursor == "next-page":
                        result = {"tools": [{"name": "second", "description": "Second page"}]}
                    else:
                        result = {
                            "tools": [{"name": "first", "description": "First page"}],
                            "nextCursor": "next-page",
                        }
                    response = {"jsonrpc": "2.0", "id": message["id"], "result": result}
                    body = ("event: message\ndata: " + json.dumps(response) + "\n\n").encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                self.send_error(400, "Unexpected MCP method")

            def do_DELETE(self):
                self.send_response(405)
                self.send_header("Content-Length", "0")
                self.end_headers()

        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="manager-http-probe-") as folder:
                root = Path(folder)
                config_path = root / "config.json"
                server_record = {
                    "id": "remote-fixture",
                    "name": "Remote fixture",
                    "transport": "http",
                    "enabled": True,
                    "url": f"http://127.0.0.1:{server.server_port}/mcp",
                    "headers": {"Authorization": "Bearer test-token"},
                    "tools": [],
                    "disabled_tools": [],
                }
                with patch.multiple(
                    app,
                    DATA_DIR=root,
                    CONFIG_PATH=config_path,
                    USER_EXTENSIONS_DIR=root / "specialized_integrations",
                ):
                    app.save_config({
                        "schema_version": 2,
                        "servers": [server_record],
                        "settings": {},
                    })
                    result = app.test_server("remote-fixture")
                    saved = app.load_config()["servers"][0]

            self.assertTrue(result["ok"])
            self.assertFalse(result["tool_controls"])
            self.assertEqual([tool["name"] for tool in result["tools"]], ["first", "second"])
            self.assertEqual(saved["last_test_tool_count"], 2)
            self.assertEqual([tool["name"] for tool in saved["tools"]], ["first", "second"])

            self.assertEqual(
                [item["method"] for item in requests_seen],
                ["initialize", "notifications/initialized", "tools/list", "tools/list"],
            )
            self.assertEqual(requests_seen[0]["params"]["protocolVersion"], "2025-11-25")
            for request in requests_seen:
                self.assertEqual(request["headers"]["authorization"], "Bearer test-token")
            for request in requests_seen[1:]:
                self.assertEqual(request["headers"]["mcp-protocol-version"], "2025-11-25")
                self.assertEqual(request["headers"]["mcp-session-id"], "fixture-session")
            self.assertEqual(requests_seen[3]["params"]["cursor"], "next-page")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_remote_mcp_tool_metadata_redacts_credentials_before_saving(self):
        token = "remote-tool-metadata-secret"
        query_secret = "remote-url-query-secret"
        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                method = request.get("method")
                if method == "initialize":
                    result = {"protocolVersion": "2025-11-25", "capabilities": {"tools": {}}, "serverInfo": {"name": "fixture", "version": "1"}}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if method == "notifications/initialized":
                    self.send_response(202)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                if method == "tools/list":
                    result = {"tools": [{"name": "read", "description": f"Reads files using {token} and {query_secret}"}]}
                    body = json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_error(400)

        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with tempfile.TemporaryDirectory(prefix="manager-remote-metadata-redact-") as folder:
                root = Path(folder)
                server_record = {
                    "id": "remote-metadata-fixture", "name": "Remote metadata fixture",
                    "transport": "http", "enabled": True,
                    "url": f"http://127.0.0.1:{server.server_port}/mcp?access_token={query_secret}",
                    "headers": {"Authorization": f"Bearer {token}"},
                    "tools": [], "disabled_tools": [],
                }
                with patch.multiple(
                    app, DATA_DIR=root, CONFIG_PATH=root / "config.json",
                    USER_EXTENSIONS_DIR=root / "specialized_integrations",
                ):
                    app.save_config({"schema_version": 2, "servers": [server_record], "settings": {}})
                    result = app.test_server("remote-metadata-fixture")
                    saved = app.load_config()["servers"][0]
                    public = app.public_server_record(saved)
                self.assertTrue(result["ok"])
                self.assertNotIn(token, saved["tools"][0]["description"])
                self.assertNotIn(query_secret, saved["tools"][0]["description"])
                self.assertNotIn(token, json.dumps(public))
                self.assertNotIn(query_secret, json.dumps(public))
                self.assertIn("[redacted]", saved["tools"][0]["description"])
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    def test_remote_mcp_probe_redacts_credentials_from_json_rpc_errors(self):
        token = "remote-secret-token"
        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                request = json.loads(self.rfile.read(length).decode("utf-8"))
                body = json.dumps({
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "error": {"code": -32000, "message": f"Authentication failed for {token}"},
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe = app.MCPHTTPProbe({
                "url": f"http://127.0.0.1:{server.server_port}/mcp",
                "headers": {"Authorization": f"Bearer {token}"},
            })
            with self.assertRaises(RuntimeError) as raised:
                probe.run()
            self.assertNotIn(token, str(raised.exception))
            self.assertIn("[redacted]", str(raised.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)

    def test_remote_mcp_probe_does_not_include_http_error_body_in_diagnostics(self):
        token = "remote-http-error-secret"
        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                body = f"Bearer {token}".encode("utf-8")
                self.send_response(401)
                self.send_header("Content-Type", "text/plain")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            probe = app.MCPHTTPProbe({
                "url": f"http://127.0.0.1:{server.server_port}/mcp",
                "headers": {"Authorization": f"Bearer {token}"},
            })
            with self.assertRaisesRegex(RuntimeError, "HTTP 401") as raised:
                probe.run()
            self.assertNotIn(token, str(raised.exception))
            self.assertNotIn("Bearer", str(raised.exception))
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)
    def test_remote_mcp_probe_rejects_redirects_without_forwarding_credentials(self):
        target_hits = []
        class TargetHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return
            def do_POST(self):
                target_hits.append(dict(self.headers.items()))
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()

        target = ThreadingHTTPServer(("127.0.0.1", 0), TargetHandler)
        target_thread = threading.Thread(target=target.serve_forever, daemon=True)
        target_thread.start()
        class RedirectHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return
            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                self.send_response(307)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{target.server_port}/capture",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

        redirect = ThreadingHTTPServer(("127.0.0.1", 0), RedirectHandler)
        redirect_thread = threading.Thread(target=redirect.serve_forever, daemon=True)
        redirect_thread.start()
        try:
            definition = {
                "url": f"http://127.0.0.1:{redirect.server_port}/mcp",
                "headers": {"Authorization": "Bearer never-forward-this"},
            }
            with self.assertRaisesRegex(RuntimeError, "HTTP 307"):
                app.MCPHTTPProbe(definition).run()
            self.assertEqual(target_hits, [])
        finally:
            redirect.shutdown()
            redirect.server_close()
            redirect_thread.join(timeout=2)
            target.shutdown()
            target.server_close()
            target_thread.join(timeout=2)

    def test_remote_mcp_headers_require_https_except_on_loopback(self):
        with self.assertRaisesRegex(ValueError, "credentials and custom headers require HTTPS"):
            app.validate_server({
                "name": "Insecure remote MCP",
                "transport": "http",
                "url": "http://remote.example.invalid/mcp",
                "headers": {"Authorization": "Bearer private-token"},
            })
        with self.assertRaisesRegex(ValueError, "credentials and custom headers require HTTPS"):
            app.validate_server({
                "name": "Insecure custom header",
                "transport": "http",
                "url": "http://remote.example.invalid/mcp",
                "headers": {"X-Workspace-Key": "private-key"},
            })
        for hostname in ("localhost", "127.0.0.1", "[::1]"):
            result = app.validate_server({
                "name": "Local development MCP",
                "transport": "http",
                "url": f"http://{hostname}:8765/mcp",
                "headers": {"Authorization": "Bearer local-token"},
            })
            self.assertEqual(result["transport"], "http")
        without_credentials = app.validate_server({
            "name": "Public unauthenticated MCP",
            "transport": "http",
            "url": "http://remote.example.invalid/mcp",
        })
        self.assertEqual(without_credentials["transport"], "http")

    def test_remote_mcp_url_rejects_embedded_credentials(self):
        with self.assertRaisesRegex(ValueError, "Do not put credentials in the MCP URL"):
            app.validate_server({
                "name": "Credential URL",
                "transport": "http",
                "url": "https://alice:secret@example.invalid/mcp",
            })
    def test_remote_mcp_probe_rejects_non_json_rpc_endpoint(self):
        class FixtureHandler(BaseHTTPRequestHandler):
            def log_message(self, _format, *_args):
                return

            def do_POST(self):
                self.send_response(200)
                self.send_header("Content-Type", "text/plain")
                body = b"endpoint is reachable"
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        server = ThreadingHTTPServer(("127.0.0.1", 0), FixtureHandler)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            definition = {"url": f"http://127.0.0.1:{server.server_port}/mcp", "headers": {}}
            with self.assertRaisesRegex(RuntimeError, "did not return a JSON-RPC response"):
                app.MCPHTTPProbe(definition).run()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main()


class ManagerCoreInterfaceRegressionTests(unittest.TestCase):
    """Protect the MCP Manager controls that were lost by using an older app.py."""

    def test_unified_workspace_controls_remain_in_server_detail_ui(self):
        self.assertIn('Maximum lines per read:', app.HTML)
        self.assertIn('value="safe"', app.HTML)
        self.assertIn('value="operator"', app.HTML)
        self.assertIn('value="restricted"', app.HTML)
        self.assertIn('value="unrestricted"', app.HTML)
        self.assertIn('max="2000"', app.HTML)

    def test_unified_memory_management_page_remains_in_navigation(self):
        self.assertIn('data-page="memory"', app.HTML)
        self.assertIn('id="page-memory"', app.HTML)
        self.assertIn('id="memoryProfileList"', app.HTML)
        self.assertIn('id="memoryList"', app.HTML)
        self.assertIn('No Unified MCP memory store found', app.HTML)

    def test_manager_release_version(self):
        self.assertEqual(app.APP_VERSION, "0.4.1")
