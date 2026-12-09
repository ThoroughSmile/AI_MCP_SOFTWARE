#!/usr/bin/env python3
"""MCP Manager — a small, local-first MCP control panel.

Run with: python app.py
Then open: http://127.0.0.1:8766

Standard-library only. Configuration is stored outside the repository in
~/.mcp-manager/config.json. The app binds to localhost only by default.
"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import uuid
import webbrowser
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse

APP_NAME = "MCP Manager"
APP_VERSION = "0.1.0"
HOST = "127.0.0.1"
PORT = int(os.environ.get("MCP_MANAGER_PORT", "8766"))
DATA_DIR = Path(os.environ.get("MCP_MANAGER_HOME", str(Path.home() / ".mcp-manager"))).expanduser()
CONFIG_PATH = DATA_DIR / "config.json"
INTEGRATIONS_DIR = DATA_DIR / "integrations"

DEFAULT_CONFIG: dict[str, Any] = {"servers": [], "integration_settings": {}}
CONFIG_LOCK = threading.RLock()
LOG_LOCK = threading.RLock()
LOGS: deque[dict[str, str]] = deque(maxlen=300)

BUILTIN_INTEGRATIONS: dict[str, dict[str, Any]] = {
    "generic": {
        "id": "generic",
        "name": "Generic MCP Server",
        "description": "Standard connection, process and tool visibility for any MCP server.",
        "icon": "plug",
        "kind": "generic",
        "fields": [],
    },
    "memory": {
        "id": "memory",
        "name": "Memory MCP",
        "description": "Recognized memory integration with a dedicated view for the existing Memory Dashboard.",
        "icon": "brain",
        "kind": "memory",
        "dashboard_url": "http://127.0.0.1:8765",
        "fields": [
            {"key": "dashboard_url", "label": "Memory Dashboard URL", "type": "url", "default": "http://127.0.0.1:8765", "help": "The existing Memory Dashboard remains a separate local service in this first version."}
        ],
    },
    "workspace": {
        "id": "workspace",
        "name": "Workspace MCP",
        "description": "Recognized workspace integration with workspace and access preferences.",
        "icon": "folder",
        "kind": "workspace",
        "fields": [
            {"key": "workspace_root", "label": "Workspace root", "type": "text", "default": "", "help": "Saved to the server's WORKSPACE_ROOT environment variable."},
            {"key": "read_chunk_lines", "label": "Read size preference", "type": "range", "min": 40, "max": 1000, "step": 20, "default": 140, "suffix": " lines", "help": "Stored as a manager preference. The current Workspace MCP must be updated to consume this setting before it changes its actual read limit."},
            {"key": "access_mode", "label": "Preferred access mode", "type": "select", "options": ["restricted", "safe", "operator", "unrestricted"], "default": "safe", "help": "Stored as a manager preference. It does not change the legacy Workspace MCP's access mode yet."},
        ],
    },
}


def log(level: str, message: str) -> None:
    entry = {"time": time.strftime("%H:%M:%S"), "level": level.upper(), "message": str(message)[:1000]}
    with LOG_LOCK:
        LOGS.appendleft(entry)


def ensure_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    INTEGRATIONS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")


def load_config() -> dict[str, Any]:
    ensure_storage()
    with CONFIG_LOCK:
        try:
            data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("servers", []), list):
                raise ValueError("Configuration must contain a servers array.")
            data.setdefault("servers", [])
            data.setdefault("integration_settings", {})
            return data
        except Exception as exc:
            log("ERROR", f"Could not read configuration: {exc}")
            raise


def save_config(data: dict[str, Any]) -> None:
    ensure_storage()
    temporary = CONFIG_PATH.with_suffix(".json.tmp")
    with CONFIG_LOCK:
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temporary.replace(CONFIG_PATH)


def clean_id(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]+", "-", value.strip().lower()).strip("-_")
    return value[:64] or uuid.uuid4().hex[:8]


def integrations_catalog() -> dict[str, dict[str, Any]]:
    catalog = {key: dict(value) for key, value in BUILTIN_INTEGRATIONS.items()}
    for path in INTEGRATIONS_DIR.glob("*.json"):
        try:
            item = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(item, dict):
                continue
            integration_id = clean_id(str(item.get("id") or path.stem))
            if integration_id in catalog:
                continue
            fields = item.get("fields", [])
            if not isinstance(fields, list):
                fields = []
            # Manifest integrations are declarative: no executable code is loaded.
            safe_fields = []
            for field in fields[:30]:
                if not isinstance(field, dict) or not field.get("key"):
                    continue
                ftype = field.get("type", "text")
                if ftype not in {"text", "url", "number", "range", "select", "checkbox"}:
                    ftype = "text"
                safe = {"key": clean_id(str(field["key"])), "label": str(field.get("label", field["key"]))[:100], "type": ftype, "default": field.get("default", ""), "help": str(field.get("help", ""))[:300]}
                if ftype in {"number", "range"}:
                    safe.update({k: field[k] for k in ("min", "max", "step", "suffix") if k in field})
                if ftype == "select":
                    safe["options"] = [str(x)[:100] for x in field.get("options", [])[:30]]
                safe_fields.append(safe)
            catalog[integration_id] = {
                "id": integration_id,
                "name": str(item.get("name", integration_id))[:100],
                "description": str(item.get("description", "Community integration"))[:300],
                "icon": str(item.get("icon", "puzzle"))[:30],
                "kind": "manifest",
                "fields": safe_fields,
                "dashboard_url": str(item.get("dashboard_url", ""))[:500],
                "manifest_path": str(path),
            }
        except Exception as exc:
            log("WARNING", f"Skipped integration manifest {path.name}: {exc}")
    return catalog


class MCPProcess:
    """One managed MCP stdio process using newline-delimited JSON-RPC."""

    def __init__(self, server_id: str, definition: dict[str, Any]):
        self.server_id = server_id
        self.definition = definition
        self.process: subprocess.Popen[str] | None = None
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.write_lock = threading.Lock()
        self.tools: list[dict[str, Any]] = []
        self.stderr_tail: deque[str] = deque(maxlen=60)
        self.started_at: float | None = None
        self.error: str | None = None
        self._reader_threads: list[threading.Thread] = []

    def alive(self) -> bool:
        return self.process is not None and self.process.poll() is None

    def _read_stdout(self) -> None:
        assert self.process and self.process.stdout
        for line in iter(self.process.stdout.readline, ""):
            raw = line.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    self.messages.put(obj)
            except json.JSONDecodeError:
                log("WARNING", f"[{self.server_id}] Non-JSON stdout: {raw[:300]}")
        if self.process and self.process.poll() is not None:
            self.messages.put({"_process_exit": self.process.returncode})

    def _read_stderr(self) -> None:
        assert self.process and self.process.stderr
        for line in iter(self.process.stderr.readline, ""):
            text = line.rstrip()
            if text:
                self.stderr_tail.append(text)
                log("SERVER", f"[{self.server_id}] {text[:500]}")

    def _send(self, message: dict[str, Any]) -> None:
        if not self.alive() or not self.process or not self.process.stdin:
            raise RuntimeError("MCP process is not running.")
        data = json.dumps(message, separators=(",", ":"))
        with self.write_lock:
            self.process.stdin.write(data + "\n")
            self.process.stdin.flush()

    def _request(self, request_id: int, method: str, params: dict[str, Any] | None = None, timeout: float = 8.0) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if not self.alive():
                raise RuntimeError(f"MCP process exited during {method}.")
            try:
                item = self.messages.get(timeout=min(0.25, max(0.05, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if item.get("id") == request_id:
                if "error" in item:
                    err = item["error"]
                    raise RuntimeError(f"{method} failed: {err.get('message', err)}")
                return item.get("result", {})
        raise TimeoutError(f"Timed out waiting for {method} response.")

    def start(self) -> list[dict[str, Any]]:
        if self.alive():
            return self.tools
        command = str(self.definition.get("command", "")).strip()
        args = self.definition.get("args", [])
        if not command:
            raise ValueError("A command is required.")
        if not isinstance(args, list) or not all(isinstance(x, (str, int, float)) for x in args):
            raise ValueError("Arguments must be an array of strings or numbers.")
        cwd = str(self.definition.get("cwd", "")).strip() or None
        if cwd and not Path(cwd).expanduser().is_dir():
            raise ValueError(f"Working directory does not exist: {cwd}")
        custom_env = self.definition.get("env", {})
        if not isinstance(custom_env, dict):
            raise ValueError("Environment variables must be an object.")
        env = os.environ.copy()
        for key, value in custom_env.items():
            if not isinstance(key, str) or not isinstance(value, (str, int, float)):
                raise ValueError("Environment variable names and values must be strings.")
            env[key] = str(value)

        resolved = shutil.which(command)
        executable = resolved or command
        try:
            self.process = subprocess.Popen(
                [executable, *[str(x) for x in args]],
                cwd=str(Path(cwd).expanduser()) if cwd else None,
                env=env,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except Exception as exc:
            self.error = str(exc)
            raise RuntimeError(f"Could not start process: {exc}") from exc

        self._reader_threads = [
            threading.Thread(target=self._read_stdout, name=f"mcp-out-{self.server_id}", daemon=True),
            threading.Thread(target=self._read_stderr, name=f"mcp-err-{self.server_id}", daemon=True),
        ]
        for thread in self._reader_threads:
            thread.start()
        self.started_at = time.time()
        try:
            self._request(1, "initialize", {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "mcp-manager", "version": APP_VERSION},
            }, timeout=10)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = self._request(2, "tools/list", {}, timeout=8)
            tools = result.get("tools", []) if isinstance(result, dict) else []
            self.tools = tools if isinstance(tools, list) else []
            self.error = None
            log("INFO", f"[{self.server_id}] Connected. {len(self.tools)} tool(s) discovered.")
            return self.tools
        except Exception as exc:
            self.error = str(exc)
            self.stop()
            tail = " | ".join(list(self.stderr_tail)[-4:])
            if tail:
                self.error += f" | Server output: {tail}"
            raise RuntimeError(self.error) from exc

    def stop(self) -> None:
        proc = self.process
        if proc is None:
            return
        if proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=2.5)
            except Exception:
                try:
                    proc.kill()
                    proc.wait(timeout=2)
                except Exception:
                    pass
        self.process = None
        self.tools = []
        log("INFO", f"[{self.server_id}] Stopped.")


RUNTIMES: dict[str, MCPProcess] = {}
RUNTIME_LOCK = threading.RLock()


def get_server(server_id: str) -> dict[str, Any] | None:
    config = load_config()
    for item in config.get("servers", []):
        if item.get("id") == server_id:
            return item
    return None


def runtime_status(server: dict[str, Any]) -> dict[str, Any]:
    sid = server["id"]
    with RUNTIME_LOCK:
        runtime = RUNTIMES.get(sid)
        if runtime and runtime.alive():
            return {"status": "running", "tools": runtime.tools, "tool_count": len(runtime.tools), "uptime": int(time.time() - (runtime.started_at or time.time()))}
        if runtime and runtime.error:
            return {"status": "error", "error": runtime.error, "tools": [], "tool_count": 0}
    return {"status": "stopped", "tools": [], "tool_count": 0}


def start_server(server_id: str) -> dict[str, Any]:
    server = get_server(server_id)
    if not server:
        raise KeyError("Server not found.")
    with RUNTIME_LOCK:
        runtime = RUNTIMES.get(server_id)
        if runtime and runtime.alive():
            return {"status": "running", "tools": runtime.tools, "tool_count": len(runtime.tools)}
        runtime = MCPProcess(server_id, server)
        RUNTIMES[server_id] = runtime
    tools = runtime.start()
    detected = server.get("integration", "generic")
    tool_names = {str(tool.get("name", "")).strip().lower() for tool in tools if isinstance(tool, dict)}
    # The current Memory MCP has a distinctive minimal tool pair. Recognize it
    # automatically when imported as a generic server; never guess other types.
    workspace_signature = "WORKSPACE_ROOT" in (server.get("env") or {}) or any(
        "workspace-server" in str(arg).lower() for arg in server.get("args", [])
    )
    detected_type = None
    if detected == "generic" and {"recall", "remember"}.issubset(tool_names):
        detected_type = "memory"
    elif detected == "generic" and workspace_signature:
        detected_type = "workspace"
    if detected_type:
        config = load_config()
        for item in config.get("servers", []):
            if item.get("id") == server_id:
                item["integration"] = detected_type
                detected = detected_type
                break
        save_config(config)
        log("INFO", f"[{server_id}] Automatically recognized as {detected_type.title()} MCP.")
    return {"status": "running", "tools": tools, "tool_count": len(tools), "integration": detected}


def stop_server(server_id: str) -> None:
    with RUNTIME_LOCK:
        runtime = RUNTIMES.get(server_id)
    if runtime:
        runtime.stop()


def public_state() -> dict[str, Any]:
    config = load_config()
    servers = []
    for server in config.get("servers", []):
        entry = dict(server)
        entry.update(runtime_status(server))
        servers.append(entry)
    return {"servers": servers, "integrations": list(integrations_catalog().values()), "integration_settings": config.get("integration_settings", {}), "app": {"name": APP_NAME, "version": APP_VERSION, "data_dir": str(DATA_DIR), "config_path": str(CONFIG_PATH)}}


def validate_server(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    name = str(payload.get("name", "")).strip()[:100]
    command = str(payload.get("command", "")).strip()[:500]
    if not name or not command:
        raise ValueError("Name and command are required.")
    args = payload.get("args", [])
    if isinstance(args, str):
        try:
            args = json.loads(args) if args.strip().startswith("[") else args.split()
        except json.JSONDecodeError as exc:
            raise ValueError("Arguments must be a JSON array or a space-separated string.") from exc
    if not isinstance(args, list):
        raise ValueError("Arguments must be an array.")
    env = payload.get("env", {})
    if isinstance(env, str):
        try:
            env = json.loads(env or "{}")
        except json.JSONDecodeError as exc:
            raise ValueError("Environment variables must be valid JSON.") from exc
    if not isinstance(env, dict):
        raise ValueError("Environment variables must be a JSON object.")
    integration = clean_id(str(payload.get("integration", "generic")))
    catalog = integrations_catalog()
    if integration not in catalog:
        integration = "generic"
    sid = clean_id(str(payload.get("id") or (existing or {}).get("id") or name))
    settings = payload.get("settings", (existing or {}).get("settings", {}))
    if not isinstance(settings, dict):
        settings = {}
    record = {
        "id": sid,
        "name": name,
        "command": command,
        "args": [str(x) for x in args],
        "env": {str(k): str(v) for k, v in env.items()},
        "cwd": str(payload.get("cwd", "")).strip(),
        "integration": integration,
        "settings": settings,
    }
    if existing:
        record["settings"] = existing.get("settings", settings)
    if integration == "workspace" and record["settings"].get("workspace_root"):
        record["env"]["WORKSPACE_ROOT"] = str(record["settings"]["workspace_root"])
    return record


HTML = r'''<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>MCP Manager</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#111a2e;--panel2:#16213a;--line:#26344f;--text:#edf2ff;--muted:#9baac5;--accent:#8b9cff;--accent2:#65d6c2;--danger:#f27c8b;--warn:#e9bd71;--shadow:0 18px 50px #0004}
*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% -10%,#24345c 0,transparent 42%),var(--bg);color:var(--text);font:14px/1.5 Inter,ui-sans-serif,system-ui,-apple-system,"Segoe UI",sans-serif;min-height:100vh}
button,input,textarea,select{font:inherit}button{cursor:pointer}.shell{display:grid;grid-template-columns:248px 1fr;min-height:100vh}.sidebar{padding:26px 18px;border-right:1px solid var(--line);background:#0a1020d9;display:flex;flex-direction:column;gap:28px}.brand{display:flex;align-items:center;gap:12px;padding:0 8px}.brandmark{width:38px;height:38px;border-radius:12px;background:linear-gradient(135deg,#8795ff,#57cfbd);display:grid;place-items:center;color:#081020;font-weight:900;font-size:18px;box-shadow:0 8px 24px #7185ff44}.brand strong{font-size:15px;letter-spacing:.02em}.brand small{display:block;color:var(--muted);font-size:11px}.nav-label{padding:0 10px;color:#6e7e9e;text-transform:uppercase;font-size:10px;font-weight:800;letter-spacing:.14em;margin-bottom:8px}.nav{display:grid;gap:5px}.nav button{display:flex;align-items:center;gap:12px;padding:11px 12px;border:1px solid transparent;background:transparent;color:#aab8d2;border-radius:11px;text-align:left;transition:.15s}.nav 
@media(max-width:1000px){.shell{grid-template-columns:205px 1fr}.main{padding:24px}.server-grid,.integration-grid{grid-template-columns:1fr}.hero{align-items:flex-start;flex-direction:column}}
@media(max-width:680px){.shell{display:block}.sidebar{position:relative;padding:14px;gap:12px;border-right:0;border-bottom:1px solid var(--line)}.brand{padding:0}.nav{display:flex;overflow:auto}.nav-label,.side-bottom{display:none}.nav button{white-space:nowrap;padding:8px 10px}.main{padding:20px 14px 42px}.topbar h1{font-size:22px}.stats{grid-template-columns:1fr}.two-col,.form-grid{grid-template-columns:1fr}.hero{padding:20px}.top-actions .pill{display:none}.log{grid-template-columns:55px 54px 1fr;font-size:10px}}
</style>
</head>
<body>
<div class="shell">
<aside class="sidebar">
  <div class="brand"><div class="brandmark">M</div><div><strong>MCP Manager</strong><small>Local integration control</small></div></div>
  <div><div class="nav-label">Workspace</div><nav class="nav">
    <button class="active" data-page="overview"><span class="ico">⌂</span>Overview</button>
    <button data-page="servers"><span class="ico">◈</span>MCP Servers</button>
    <button data-page="integrations"><span class="ico">▦</span>Integrations</button>
  </nav></div>
  <div><div class="nav-label">Tools</div><nav class="nav"><button data-page="developer"><span class="ico">⌘</span>Developer</button></nav></div>
  <div class="side-bottom"><div class="side-status"><span class="dot"></span> Local application</div><div id="dataPath">Configuration stored locally</div><div style="margin-top:8px">MCP Manager v0.1.0</div></div>
</aside>
<main class="main">
  <header class="topbar"><div><div class="eyebrow" id="crumb">CONTROL CENTER / OVERVIEW</div><h1 id="pageTitle">Overview</h1></div><div class="top-actions"><span class="pill">● Local only</span><button class="btn" onclick="exportConfig()">Export config</button><button class="btn primary" onclick="openAddModal()">＋ Add MCP</button></div></header>
  <section id="page-overview">
    <div class="hero"><div><div class="eyebrow">YOUR LOCAL MCP ENVIRONMENT</div><h2>One place for your MCP ecosystem.</h2><p>Manage server processes, inspect available tools, and open purpose-built interfaces for integrations the Manager recognizes.</p></div><button class="btn primary" onclick="openAddModal()">Connect your first MCP →</button></div>
    <div class="grid stats"><div class="stat"><div class="stat-top"><span>Configured servers</span><span>◈</span></div><div class="stat-num" id="statConfigured">0</div><div class="stat-foot">Saved in this Manager</div></div><div class="stat"><div class="stat-top"><span>Running servers</span><span>●</span></div><div class="stat-num" id="statRunning">0</div><div class="stat-foot">Processes started by this app</div></div><div class="stat"><div class="stat-top"><span>Discovered tools</span><span>⌘</span></div><div class="stat-num" id="statTools">0</div><div class="stat-foot">Across running MCP servers</div></div></div>
    <div class="section-head"><div><h2>Your MCP servers</h2><p>Processes configured and managed from this dashboard.</p></div><button class="btn small" onclick="navigate('servers')">View all →</button></div>
    <div id="overviewServers" class="grid server-grid"></div>
    <div class="section-head"><div><h2>Specialized integrations</h2><p>Interfaces that understand what a connected MCP system does.</p></div><button class="btn small" onclick="navigate('integrations')">Explore →</button></div>
    <div id="overviewIntegrations" class="grid integration-grid"></div>
  </section>
  <section id="page-servers" class="hide"><div class="section-head"><div><h2>Configured servers</h2><p>Start a separate managed process, inspect tools, edit settings or remove a configuration. This does not attach to a process already launched by LM Studio or Bionic.</p></div><div class="row"><button class="btn small" onclick="importConfig()">Import JSON</button><button class="btn primary small" onclick="openAddModal()">＋ Add MCP</button></div></div><div id="serverList" class="grid server-grid"></div></section>
  <section id="page-integrations" class="hide"><div class="section-head"><div><h2>Integration library</h2><p>Native views for known systems, plus declarative integrations you add yourself.</p></div></div><div id="integrationList" class="grid integration-grid"></div><div id="integrationDetail" class="hide" style="margin-top:20px"></div></section>
  <section id="page-developer" class="hide"><div class="grid two-col"><div class="panel"><div class="eyebrow">DEVELOPER TOOLS</div><h2 style="margin-top:6px">Configuration & diagnostics</h2><p>Inspect the local configuration, export client settings, and review process output.</p><div class="notice">MCP Manager stores its own configuration. It does not overwrite LM Studio or Bionic configuration files in this version.</div><div class="row" style="margin-top:14px;flex-wrap:wrap"><button class="btn" onclick="exportConfig()">Export server config</button><button class="btn" onclick="showManifest()">Integration manifest example</button></div></div><div class="panel"><div class="eyebrow">APP STORAGE</div><h2 style="margin-top:6px">Local data location</h2><p id="developerPath" style="overflow-wrap:anywhere;margin-top:10px"></p><p class="muted" style="font-size:11px;margin-top:7px">Custom integration manifests: <code id="integrationPath">integrations/</code></p><div class="notice warn">Server c
  <div class="footer-note">MCP Manager is a local control panel. Server processes remain independent; recognized integrations add management interfaces without replacing the MCP server.</div>
</main>
</div>
<div class="modal-backdrop" id="serverModal" onclick="if(event.target===this)closeModal()"><div class="modal"><div class="modal-head"><h2 id="modalTitle">Add MCP Server</h2><button class="close" onclick="closeModal()">×</button></div><p class="muted" style="font-size:12px">Add a standard MCP server using its launch command. The Manager will test its MCP handshake when you connect it.</p><div class="form-grid"><div class="field"><label>Display name</label><input id="fName" placeholder="Workspace MCP"></div><div class="field"><label>Integration type</label><select id="fIntegration"></select></div></div><div class="field"><label>Command</label><input id="fCommand" placeholder="node"></div><div class="field"><label>Arguments (JSON array)</label><textarea id="fArgs" placeholder='["D:\\AI\\MCPs\\workspace-server.mjs"]'></textarea><small>Use a JSON array to preserve spaces in file paths.</small></div><div class="field"><label>Environment variables (JSON object)</label><textarea id="fEnv" plac
<div class="modal-backdrop" id="manifestModal" onclick="if(event.target===this)this.classList.remove('open')"><div class="modal"><div class="modal-head"><h2>Custom integration manifest</h2><button class="close" onclick="document.getElementById('manifestModal').classList.remove('open')">×</button></div><p class="muted">Create a JSON file in the local <code>integrations</code> folder to add a declarative integration panel. No code execution is loaded from manifests.</p><pre class="code" id="manifestCode"></pre><div class="modal-foot"><span class="muted" style="font-size:11px">Refresh the dashboard after adding a manifest.</span><button class="btn" onclick="copyText(document.getElementById('manifestCode').textContent)">Copy example</button></div></div></div>
<div class="toast" id="toast"></div>
<input id="importFile" type="file" accept="application/json,.json" class="hide">
<script>
let state={servers:[],integrations:[],app:{}};let editingId=null;let selectedIntegration=null;
const $=id=>document.getElementById(id);
function esc(s){return String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));}
function safeUrl(s){try{const u=new URL(String(s||''),window.location.href);return ['http:','https:'].includes(u.protocol)?u.href:'#'}catch(e){return '#'}}
function toast(message,error=false){const t=$('toast');t.textContent=message;t.className='toast show'+(error?' error':'');clearTimeout(window._toastTimer);window._toastTimer=setTimeout(()=>t.className='toast',4300)}
async function api(path,opts={}){const r=await fetch(path,{headers:{'Content-Type':'application/json'},...opts});const d=await r.json().catch(()=>({error:'Invalid server response'}));if(!r.ok)throw new Error(d.error||r.statusText);return d}
function navigate(page){document.querySelectorAll('[data-page]').forEach(b=>b.classList.toggle('active',b.dataset.page===page));['overview','servers','integrations','developer'].forEach(p=>$('page-'+p).classList.toggle('hide',p!==page));const names={overview:'Overview',servers:'MCP Servers',integrations:'Integrations',developer:'Developer'};$('pageTitle').textContent=names[page];$('crumb').textContent='CONTROL CENTER / '+page.toUpperCase();if(page==='developer')refreshLogs();}
document.querySelectorAll('[data-page]').forEach(b=>b.addEventListener('click',()=>navigate(b.dataset.page)));
function iconFor(id){return ({memory:'◉',workspace:'▣',generic:'◇',plug:'◇',brain:'◉',folder:'▣',puzzle:'▦'})[id]||'▦'}
function statusBadge(s){return `<span class="status ${s.status==='running'?'running':s.status==='error'?'error':''}">${s.status==='running'?'● Running':s.status==='error'?'! Error':'○ Stopped'}</span>`}
function serverCard(s){const integration=state.integrations.find(x=>x.id===s.integration);return `<article class="server-card"><div class="card-head"><div class="server-icon">${iconFor(s.integration)}</div><div class="card-title"><strong>${esc(s.name)}</strong><small>${esc(integration?.name||'Generic MCP Server')}</small></div>${statusBadge(s)}</div><div class="card-details"><span>${esc(s.command)}</span><span>·</span><span>${s.tool_count||0} tools</span>${s.uptime?`<span>· ${Math.floor(s.uptime/60)}m uptime</span>`:''}</div>${s.error?`<div class="notice warn">${esc(s.error)}</div>`:''}<div class="card-actions">${s.status==='running'?`<button class="btn small" onclick="stopServer('${esc(s.id)}')">Stop</button>`:`<button class="btn primary small" onclick="startServer('${esc(s.id)}')">Connect</button>`}<button class="btn small" onclick="editServer('${esc(s.id)}')">Configure</button>${s.integration!=='generic'?`<button class="btn small" onclick="openIntegration('${esc(s.integration)}','${
function integrationCard(i){const count=state.servers.filter(s=>s.integration===i.id).length;return `<article class="integration-card"><div class="integration-heading"><div class="integration-icon">${iconFor(i.icon||i.id)}</div><div><h3>${esc(i.name)}</h3><span class="tag">${i.kind==='generic'?'General support':i.kind==='manifest'?'Community manifest':'Built-in integration'}</span></div></div><p>${esc(i.description)}</p><div class="row"><span class="muted" style="font-size:11px">${count} configured server${count===1?'':'s'}</span><span class="spacer"></span><button class="btn small" onclick="openIntegration('${esc(i.id)}')">Open interface →</button></div></article>`}
function render(){const servers=state.servers||[];$('statConfigured').textContent=servers.length;$('statRunning').textContent=servers.filter(s=>s.status==='running').length;$('statTools').textContent=servers.reduce((a,s)=>a+(s.tool_count||0),0);$('dataPath').textContent=state.app?.data_dir||'Local configuration';$('developerPath').textContent=state.app?.data_dir||'';$('integrationPath').textContent=(state.app?.data_dir||'')+'/integrations/';
$('overviewServers').innerHTML=servers.length?servers.slice(0,4).map(serverCard).join(''):`<div class="empty" style="grid-column:1/-1"><div class="empty-icon">◇</div><h3>No MCP servers configured</h3><p>Add a server to manage its process, inspect its tools, and attach a specialized integration interface.</p><button class="btn primary" onclick="openAddModal()">Add your first MCP</button></div>`;
$('serverList').innerHTML=servers.length?servers.map(serverCard).join(''):`<div class="empty" style="grid-column:1/-1"><h3>Your server list is empty</h3><p>Import an existing client configuration or add an MCP server.</p><button class="btn primary" onclick="openAddModal()">Add MCP server</button></div>`;
const integrations=state.integrations||[];$('overviewIntegrations').innerHTML=integrations.filter(i=>i.id!=='generic').slice(0,4).map(integrationCard).join('');$('integrationList').innerHTML=integrations.map(integrationCard).join('');
$('fIntegration').innerHTML=integrations.map(i=>`<option value="${esc(i.id)}">${esc(i.name)}</option>`).join('');}
async function refresh(){try{state=await api('/api/state');render()}catch(e){toast(e.message,true)}}
function openAddModal(integrationId='generic'){editingId=null;$('modalTitle').textContent='Add MCP Server';$('deleteServerBtn').style.display='none';$('fName').value='';$('fCommand').value='';$('fArgs').value='';$('fEnv').value='{}';$('fCwd').value='';$('fIntegration').value=integrationId;$('serverModal').classList.add('open')}
function closeModal(){$('serverModal').classList.remove('open')}
function editServer(id){const s=state.servers.find(x=>x.id===id);if(!s)return;editingId=id;$('modalTitle').textContent='Configure MCP Server';$('deleteServerBtn').style.display='inline-block';$('fName').value=s.name;$('fCommand').value=s.command;$('fArgs').value=JSON.stringify(s.args||[],null,2);$('fEnv').value=JSON.stringify(s.env||{},null,2);$('fCwd').value=s.cwd||'';$('fIntegration').value=s.integration||'generic';$('serverModal').classList.add('open')}
async function saveServer(){try{const payload={name:$('fName').value,command:$('fCommand').value,args:JSON.parse($('fArgs').value||'[]'),env:JSON.parse($('fEnv').value||'{}'),cwd:$('fCwd').value,integration:$('fIntegration').value};if(editingId)payload.id=editingId;await api('/api/servers',{method:'POST',body:JSON.stringify(payload)});closeModal();await refresh();toast('Server configuration saved.')}catch(e){toast(e.message,true)}}
async function deleteEditingServer(){if(!editingId||!confirm('Remove this server from MCP Manager? The MCP server files will not be deleted.'))return;try{await api('/api/servers/'+encodeURIComponent(editingId),{method:'DELETE'});closeModal();await refresh();toast('Server removed from Manager.')}catch(e){toast(e.message,true)}}
async function startServer(id){toast('Starting MCP process and checking handshake…');try{const r=await api('/api/servers/'+encodeURIComponent(id)+'/start',{method:'POST',body:'{}'});await refresh();toast(`Connected. ${r.tool_count} tool(s) discovered.`)}catch(e){await refresh();toast(e.message,true)}}
async function stopServer(id){try{await api('/api/servers/'+encodeURIComponent(id)+'/stop',{method:'POST',body:'{}'});await refresh();toast('MCP process stopped.')}catch(e){toast(e.message,true)}}
function showTools(id){const s=state.servers.find(x=>x.id===id);if(!s)return;const tools=s.tools||[];const body=tools.length?tools.map(t=>`<div class="tool"><strong>${esc(t.name)}</strong><p>${esc(t.description||'No description provided.')}</p></div>`).join(''):'<div class="notice">No tools are currently available. Connect the server and refresh its state.</div>';const w=window.open('','_blank','width=700,height=700');if(!w){toast('Popup blocked. Allow popups to view the tool list.',true);return;}w.document.write(`<!doctype html><title>${esc(s.name)} tools</title><body style="background:#0b1020;color:#edf2ff;font:14px system-ui;padding:25px"><h2>${esc(s.name)} — MCP tools</h2>${body}</body>`);w.document.close()}
function openIntegration(id,serverId){selectedIntegration=id;const integration=state.integrations.find(i=>i.id===id);if(!integration)return;navigate('integrations');$('integrationDetail').classList.remove('hide');const matching=state.servers.filter(s=>s.integration===id);const selected=serverId||matching[0]?.id||'';const server=state.servers.find(s=>s.id===selected);const settings=(integration.kind==='memory'?(state.integration_settings?.[id]||server?.settings||{}):(server?.settings||state.integration_settings?.[id]||{}));if(integration.kind==='workspace'&&!settings.workspace_root&&server?.env?.WORKSPACE_ROOT)settings.workspace_root=server.env.WORKSPACE_ROOT;const fields=integration.fields||[];let form='';for(const f of fields){const v=settings[f.key]??f.default??'';form+=fieldHtml(f,v)}
let extra='';if(integration.kind==='memory'){const url=settings.dashboard_url||integration.dashboard_url||'http://127.0.0.1:8765';extra=`<div class="section-head"><div><h2>Memory Dashboard</h2><p>The existing Memory Dashboard remains its own local service. This view opens it inside MCP Manager.</p></div><a class="btn small" href="${esc(safeUrl(url))}" target="_blank" rel="noreferrer">Open separately ↗</a></div><div class="frame-wrap"><iframe src="${esc(safeUrl(url))}" title="Memory Dashboard" loading="lazy" onerror="this.parentElement.innerHTML='<div class=frame-placeholder>Dashboard unavailable. Start the existing Memory Dashboard or update its URL above.</div>'"></iframe></div><div class="notice">If the embedded dashboard is blank or blocked, use “Open separately”. Browser security settings on the existing dashboard may prevent embedding.</div>`}
if(integration.kind==='workspace'){extra=`<div class="notice warn">Workspace integration preferences are being stored by MCP Manager. The workspace root is passed as WORKSPACE_ROOT. Read size and access mode are saved as preferences but do not change the legacy Workspace MCP until its server-side adapter supports them.</div>`}else if(integration.kind==='manifest'&&integration.dashboard_url){extra=`<div class="section-head"><div><h2>Integration dashboard</h2><p>Provided by this integration manifest.</p></div><a class="btn small" href="${esc(safeUrl(integration.dashboard_url))}" target="_blank" rel="noreferrer">Open separately ↗</a></div><div class="frame-wrap"><iframe src="${esc(safeUrl(integration.dashboard_url))}" title="${esc(integration.name)}"></iframe></div>`}
$('integrationDetail').innerHTML=`<div class="panel"><div class="row"><div><div class="eyebrow">SPECIALIZED INTEGRATION</div><h2 style="margin-top:4px">${esc(integration.name)}</h2><p>${esc(integration.description)}</p></div><span class="spacer"></span><button class="btn small" onclick="$('integrationDetail').classList.add('hide')">Close</button></div><div class="field"><label>Connected MCP server</label><select id="integrationServer" onchange="openIntegration('${esc(id)}',this.value)"><option value="">No server configured</option>${matching.map(s=>`<option value="${esc(s.id)}" ${s.id===selected?'selected':''}>${esc(s.name)}</option>`).join('')}</select></div>${server?`<div class="row"><span>${statusBadge(server)}</span><span class="muted" style="font-size:11px">${server.tool_count||0} discovered tools</span><span class="spacer"></span><button class="btn small" onclick="editServer('${esc(server.id)}')">Server settings</button></div>`:`<div class="notice">Connect a server using this int
}
function fieldHtml(f,v){const id='if_'+f.key;let control='';if(f.type==='range'){control=`<div class="row"><input id="${esc(id)}" type="range" min="${f.min??0}" max="${f.max??100}" step="${f.step??1}" value="${esc(v)}" oninput="$('val_${esc(id)}').textContent=this.value+'${esc(f.suffix||'')}'"><span class="range-value" id="val_${esc(id)}">${esc(v)}${esc(f.suffix||'')}</span></div>`}else if(f.type==='select'){control=`<select id="${esc(id)}">${(f.options||[]).map(o=>`<option ${String(o)===String(v)?'selected':''}>${esc(o)}</option>`).join('')}</select>`}else if(f.type==='checkbox'){control=`<input id="${esc(id)}" type="checkbox" ${v?'checked':''}>`}else{control=`<input id="${esc(id)}" type="${f.type==='url'?'url':f.type==='number'?'number':'text'}" value="${esc(v)}">`};return `<div class="field"><label>${esc(f.label)}</label>${control}${f.help?`<small>${esc(f.help)}</small>`:''}</div>`}
async function saveIntegrationSettings(id,serverId){const integration=state.integrations.find(i=>i.id===id);const settings={};for(const f of integration.fields||[]){const el=$('if_'+f.key);if(el)settings[f.key]=f.type==='checkbox'?el.checked:f.type==='number'||f.type==='range'?Number(el.value):el.value}try{const global=integration.kind==='memory'||!serverId;const endpoint=global?'/api/integrations/'+encodeURIComponent(id)+'/settings':'/api/servers/'+encodeURIComponent(serverId)+'/settings';await api(endpoint,{method:'POST',body:JSON.stringify({settings})});await refresh();openIntegration(id,serverId);toast('Integration settings saved.')}catch(e){toast(e.message,true)}}
async function exportConfig(){try{const r=await api('/api/export');const blob=new Blob([JSON.stringify(r,null,2)],{type:'application/json'});downloadBlob(blob,'mcp-manager-export.json');toast('Configuration export downloaded.')}catch(e){toast(e.message,true)}}
function downloadBlob(blob,name){const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();URL.revokeObjectURL(a.href)}
function importConfig(){$('importFile').click()}
$('importFile').addEventListener('change',async e=>{const file=e.target.files[0];if(!file)return;try{const obj=JSON.parse(await file.text());const r=await api('/api/import',{method:'POST',body:JSON.stringify(obj)});await refresh();toast(`Imported ${r.imported} server(s).`)}catch(err){toast(err.message,true)}e.target.value=''})
async function refreshLogs(){try{const r=await api('/api/logs');$('logList').innerHTML=r.logs.length?r.logs.map(l=>`<div class="log"><time>${esc(l.time)}</time><b>${esc(l.level)}</b><span>${esc(l.message)}</span></div>`).join(''):'<p class="muted">No log entries yet.</p>'}catch(e){toast(e.message,true)}}
function showManifest(){const example={id:'my-integration',name:'My MCP Integration',description:'A custom management panel for an MCP server.',icon:'puzzle',fields:[{key:'service_url',label:'Service URL',type:'url',default:'http://127.0.0.1:9000',help:'URL used by this service.'},{key:'refresh_seconds',label:'Refresh interval',type:'number',default:30,min:5,max:300}]};$('manifestCode').textContent=JSON.stringify(example,null,2);$('manifestModal').classList.add('open')}
async function copyText(text){try{await navigator.clipboard.writeText(text);toast('Copied to clipboard.')}catch(e){toast('Clipboard access unavailable in this browser.',true)}}
refresh();setInterval(refresh,7000);
</script>
</body></html>'''


class Handler(BaseHTTPRequestHandler):
    server_version = f"MCPManager/{APP_VERSION}"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep request noise out of the console; meaningful events go to the dashboard log.
        return

    def _json(self, status: int, data: Any) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 2_000_000:
            raise ValueError("Request body is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path == "/" or path == "/index.html":
            body = HTML.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        try:
            if path == "/api/state":
                self._json(200, public_state())
            elif path == "/api/logs":
                with LOG_LOCK:
                    self._json(200, {"logs": list(LOGS)})
            elif path == "/api/export":
                config = load_config()
                exported = {"mcpServers": {s["id"]: {"command": s["command"], "args": s.get("args", []), "env": s.get("env", {}), **({"cwd": s["cwd"]} if s.get("cwd") else {})} for s in config.get("servers", [])}}
                self._json(200, exported)
            else:
                self._json(404, {"error": "Not found."})
        except Exception as exc:
            self._json(500, {"error": str(exc)})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path == "/api/servers":
                config = load_config()
                existing = None
                incoming_id = payload.get("id")
                if incoming_id:
                    existing = next((s for s in config["servers"] if s.get("id") == clean_id(str(incoming_id))), None)
                    if existing:
                        stop_server(existing["id"])
                record = validate_server(payload, existing)
                if existing:
                    config["servers"] = [record if s.get("id") == existing["id"] else s for s in config["servers"]]
                    record["id"] = existing["id"]
                else:
                    if any(s.get("id") == record["id"] for s in config["servers"]):
                        record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
                    config["servers"].append(record)
                save_config(config)
                log("INFO", f"Saved server configuration: {record['name']}.")
                self._json(200, {"server": record})
                return
            if path == "/api/import":
                source = payload.get("mcpServers", payload)
                if not isinstance(source, dict):
                    raise ValueError("Import must contain an mcpServers object.")
                config = load_config()
                imported = 0
                for sid, item in source.items():
                    if not isinstance(item, dict) or not item.get("command"):
                        continue
                    record = validate_server({"id": sid, "name": sid, "command": item.get("command"), "args": item.get("args", []), "env": item.get("env", {}), "cwd": item.get("cwd", ""), "integration": item.get("integration", "generic")})
                    previous = next((s for s in config["servers"] if s["id"] == record["id"]), None)
                    if previous:
                        record["settings"] = previous.get("settings", {})
                        config["servers"] = [record if s["id"] == record["id"] else s for s in config["servers"]]
                    else:
                        config["servers"].append(record)
                    imported += 1
                save_config(config)
                log("INFO", f"Imported {imported} MCP server configuration(s).")
                self._json(200, {"imported": imported})
                return
            match = re.fullmatch(r"/api/servers/([^/]+)/start", path)
            if match:
                result = start_server(unquote(match.group(1)))
                self._json(200, result)
                return
            match = re.fullmatch(r"/api/servers/([^/]+)/stop", path)
            if match:
                stop_server(unquote(match.group(1)))
                self._json(200, {"status": "stopped"})
                return
            match = re.fullmatch(r"/api/integrations/([^/]+)/settings", path)
            if match:
                integration_id = clean_id(unquote(match.group(1)))
                if integration_id not in integrations_catalog():
                    raise KeyError("Integration not found.")
                settings = payload.get("settings", {})
                if not isinstance(settings, dict):
                    raise ValueError("Settings must be an object.")
                config = load_config()
                config.setdefault("integration_settings", {})[integration_id] = settings
                save_config(config)
                log("INFO", f"Saved global settings for {integration_id}.")
                self._json(200, {"settings": settings})
                return
            match = re.fullmatch(r"/api/servers/([^/]+)/settings", path)
            if match:
                sid = unquote(match.group(1))
                config = load_config()
                server = next((s for s in config["servers"] if s["id"] == sid), None)
                if not server:
                    raise KeyError("Server not found.")
                settings = payload.get("settings", {})
                if not isinstance(settings, dict):
                    raise ValueError("Settings must be an object.")
                server["settings"] = settings
                if server.get("integration") == "workspace" and settings.get("workspace_root"):
                    server.setdefault("env", {})["WORKSPACE_ROOT"] = str(settings["workspace_root"])
                save_config(config)
                log("INFO", f"Saved {server.get('name')} integration settings.")
                self._json(200, {"settings": settings})
                return
            self._json(404, {"error": "Not found."})
        except KeyError as exc:
            self._json(404, {"error": str(exc).strip("'")})
        except Exception as exc:
            log("ERROR", str(exc))
            self._json(400, {"error": str(exc)})

    def do_DELETE(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        match = re.fullmatch(r"/api/servers/([^/]+)", path)
        if not match:
            self._json(404, {"error": "Not found."})
            return
        sid = unquote(match.group(1))
        try:
            stop_server(sid)
            config = load_config()
            before = len(config["servers"])
            config["servers"] = [s for s in config["servers"] if s.get("id") != sid]
            if len(config["servers"]) == before:
                self._json(404, {"error": "Server not found."})
                return
            save_config(config)
            with RUNTIME_LOCK:
                RUNTIMES.pop(sid, None)
            log("INFO", f"Removed server configuration: {sid}.")
            self._json(200, {"removed": sid})
        except Exception as exc:
            self._json(400, {"error": str(exc)})


def shutdown_runtimes() -> None:
    with RUNTIME_LOCK:
        items = list(RUNTIMES.values())
    for runtime in items:
        runtime.stop()


def main() -> None:
    ensure_storage()
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    server.daemon_threads = True
    log("INFO", f"{APP_NAME} {APP_VERSION} started at http://{HOST}:{PORT}")
    print(f"{APP_NAME} {APP_VERSION}")
    print(f"Dashboard: http://{HOST}:{PORT}")
    print(f"Configuration: {CONFIG_PATH}")
    print("Press Ctrl+C to stop MCP Manager and its managed MCP processes.")
    try:
        threading.Timer(0.7, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
        server.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\nShutting down MCP Manager...")
    finally:
        shutdown_runtimes()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
