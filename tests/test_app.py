import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

TEST_HOME = tempfile.TemporaryDirectory(prefix="mcp-manager-tests-")
os.environ["MCP_MANAGER_HOME"] = TEST_HOME.name
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import app


class ManagerUnitTests(unittest.TestCase):
    def test_atomic_json_write_creates_unique_temp_and_backup(self):
        with tempfile.TemporaryDirectory(prefix="manager-json-") as folder:
            target = Path(folder) / "settings.json"
            target.write_text('{"old": true}', encoding="utf-8")
            backup = app.atomic_json_write(target, {"new": True}, make_backup=True)
            self.assertTrue(backup)
            self.assertTrue(Path(backup).is_file())
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"new": True})
            self.assertFalse(list(Path(folder).glob("*.tmp")))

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


if __name__ == "__main__":
    unittest.main()
