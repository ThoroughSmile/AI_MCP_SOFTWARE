#!/usr/bin/env python3
"""MCP Manager v2 — local-first MCP configuration and integration manager.

Run: python app.py
Open: http://127.0.0.1:8766

Python 3.10+, standard library only. Configuration is stored outside this
repository in ~/.mcp-manager. Specialized integrations are installed as
packages in ~/.mcp-manager/specialized_integrations or placed in the
specialized_integrations folder beside this file.
"""
from __future__ import annotations

import base64
import hashlib
import importlib.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import types
import uuid
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import unquote, urlparse
from urllib.request import Request, urlopen

APP_NAME = "MCP Manager"
APP_VERSION = "0.2.0"
HOST = "127.0.0.1"
PORT = int(os.environ.get("MCP_MANAGER_PORT", "8766"))
APP_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.environ.get("MCP_MANAGER_HOME", str(Path.home() / ".mcp-manager"))).expanduser()
CONFIG_PATH = DATA_DIR / "config.json"
USER_EXTENSIONS_DIR = DATA_DIR / "specialized_integrations"
LOCAL_EXTENSIONS_DIR = APP_DIR / "specialized_integrations"
DEFAULT_LMSTUDIO_CONFIG = Path.home() / ".lmstudio" / "mcp.json"

DEFAULT_CONFIG: dict[str, Any] = {
    "schema_version": 2,
    "servers": [],
    "settings": {
        "lmstudio_config_path": str(DEFAULT_LMSTUDIO_CONFIG),
        "lmstudio_api_url": "http://127.0.0.1:1234",
    },
}
CONFIG_LOCK = threading.RLock()
LOG_LOCK = threading.RLock()
LOGS: deque[dict[str, str]] = deque(maxlen=400)
PLUGIN_MODULES: dict[str, Any] = {}


def log(level: str, message: str) -> None:
    with LOG_LOCK:
        LOGS.appendleft({"time": time.strftime("%H:%M:%S"), "level": level.upper(), "message": str(message)[:1000]})


def ensure_storage() -> None:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    USER_EXTENSIONS_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(DEFAULT_CONFIG, indent=2), encoding="utf-8")


def clean_id(value: str) -> str:
    value = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(value).strip().lower()).strip("-_")
    return value[:64] or uuid.uuid4().hex[:8]


def atomic_json_write(path: Path, data: dict[str, Any], make_backup: bool = False) -> str | None:
    path.parent.mkdir(parents=True, exist_ok=True)
    backup = None
    if make_backup and path.exists():
        stamp = time.strftime("%Y%m%d-%H%M%S")
        candidate = path.with_name(f"{path.name}.backup-{stamp}")
        counter = 1
        while candidate.exists():
            candidate = path.with_name(f"{path.name}.backup-{stamp}-{counter}")
            counter += 1
        shutil.copy2(path, candidate)
        backup = str(candidate)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    temporary.replace(path)
    return backup


def load_config() -> dict[str, Any]:
    ensure_storage()
    with CONFIG_LOCK:
        data = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Manager configuration must be a JSON object.")
        changed = False
        data.setdefault("servers", [])
        if not isinstance(data["servers"], list):
            raise ValueError("Manager configuration has an invalid servers list.")
        data.setdefault("settings", {})
        if not isinstance(data["settings"], dict):
            data["settings"] = {}
            changed = True
        for key, value in DEFAULT_CONFIG["settings"].items():
            if key not in data["settings"]:
                data["settings"][key] = value
                changed = True
        # Migrate the alpha's server records without deleting their saved data.
        for server in data["servers"]:
            if not isinstance(server, dict):
                continue
            if "specialized_integration_id" not in server:
                old = server.pop("integration", "")
                if old and old != "generic":
                    server["previous_integration_id"] = old
                server["specialized_integration_id"] = ""
                changed = True
            if "transport" not in server:
                server["transport"] = "http" if server.get("url") else "stdio"
                changed = True
            server.setdefault("enabled", True)
            server.setdefault("settings", {})
            server.setdefault("lmstudio_key", server.get("id", ""))
            server.setdefault("lmstudio_registered", False)
        if "integration_settings" in data:
            # Keep alpha preferences for reference, but do not treat them as built-in integrations.
            data.setdefault("legacy_integration_settings", data.pop("integration_settings"))
            changed = True
        if data.get("schema_version") != 2:
            data["schema_version"] = 2
            changed = True
        if changed:
            atomic_json_write(CONFIG_PATH, data, make_backup=True)
            log("INFO", "Migrated existing MCP Manager configuration to v2. Existing server records were retained.")
        return data


def save_config(data: dict[str, Any]) -> None:
    with CONFIG_LOCK:
        data["schema_version"] = 2
        atomic_json_write(CONFIG_PATH, data)


def lmstudio_config_path() -> Path:
    config = load_config()
    configured = str(config.get("settings", {}).get("lmstudio_config_path", "")).strip()
    return Path(configured).expanduser() if configured else DEFAULT_LMSTUDIO_CONFIG


def fingerprint(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def normalize_field(field: dict[str, Any]) -> dict[str, Any] | None:
    key = clean_id(str(field.get("key", "")))
    ftype = str(field.get("type", "text"))
    if not field.get("key") or ftype not in {"text", "password", "url", "number", "range", "select", "checkbox", "textarea"}:
        return None
    out = {
        "key": key,
        "label": str(field.get("label", key))[:100],
        "type": ftype,
        "default": field.get("default", ""),
        "help": str(field.get("help", ""))[:500],
    }
    if ftype in {"number", "range"}:
        for name, default in (("min", 0), ("max", 100), ("step", 1)):
            try:
                out[name] = float(field.get(name, default))
            except (TypeError, ValueError):
                out[name] = default
        out["suffix"] = str(field.get("suffix", ""))[:30]
    if ftype == "select":
        opts = field.get("options", [])
        out["options"] = [str(v)[:100] for v in opts[:50]] if isinstance(opts, list) else []
    return out


def safe_relative_path(value: Any) -> Path | None:
    """Normalize a manifest-relative path and reject traversal/absolute paths."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return None
    parsed = PurePosixPath(raw)
    if parsed.is_absolute() or ".." in parsed.parts or not parsed.parts or ":" in parsed.parts[0]:
        return None
    return Path(*parsed.parts)


def extension_directories() -> list[Path]:
    return [LOCAL_EXTENSIONS_DIR, USER_EXTENSIONS_DIR]


def integrations_catalog() -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for root in extension_directories():
        if not root.exists():
            continue
        for folder in root.iterdir():
            manifest_path = folder / "manifest.json"
            if not folder.is_dir() or not manifest_path.is_file():
                continue
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
                if not isinstance(manifest, dict):
                    continue
                iid = clean_id(str(manifest.get("id") or folder.name))
                fields = manifest.get("fields", [])
                normalized = [x for x in (normalize_field(f) for f in fields if isinstance(f, dict)) if x] if isinstance(fields, list) else []
                dashboard_path = safe_relative_path(manifest.get("dashboard", ""))
                backend_path = safe_relative_path(manifest.get("backend", ""))
                dashboard = str(dashboard_path) if dashboard_path else ""
                backend = str(backend_path) if backend_path and str(backend_path).lower().endswith(".py") else ""
                found[iid] = {
                    "id": iid,
                    "name": str(manifest.get("name", iid))[:100],
                    "description": str(manifest.get("description", "Specialized MCP integration."))[:400],
                    "version": str(manifest.get("version", "0.1.0"))[:30],
                    "icon": str(manifest.get("icon", "puzzle"))[:30],
                    "fields": normalized,
                    "dashboard": dashboard if dashboard and (folder / dashboard).is_file() else "",
                    "backend": backend if backend and (folder / backend).is_file() else "",
                    "folder": str(folder),
                    "source": "local" if root == LOCAL_EXTENSIONS_DIR else "installed",
                    "trusted_code": bool(backend and (folder / backend).is_file()),
                }
            except Exception as exc:
                log("WARNING", f"Could not load integration manifest in {folder.name}: {exc}")
    return sorted(found.values(), key=lambda item: item["name"].lower())


def get_integration(integration_id: str) -> dict[str, Any] | None:
    iid = clean_id(integration_id)
    return next((item for item in integrations_catalog() if item["id"] == iid), None)


def validate_server(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    name = str(payload.get("name", "")).strip()[:100]
    if not name:
        raise ValueError("Give this MCP server a name.")
    transport = str(payload.get("transport", "stdio")).lower()
    if transport not in {"stdio", "http"}:
        raise ValueError("Transport must be stdio or http.")
    args_raw = payload.get("args", [])
    if isinstance(args_raw, str):
        try:
            args_raw = json.loads(args_raw) if args_raw.strip().startswith("[") else args_raw.split()
        except json.JSONDecodeError as exc:
            raise ValueError("Arguments must be a JSON array or a space-separated string.") from exc
    if not isinstance(args_raw, list):
        raise ValueError("Arguments must be a JSON array.")
    env = payload.get("env", {})
    if isinstance(env, str):
        env = json.loads(env or "{}")
    if not isinstance(env, dict):
        raise ValueError("Environment variables must be a JSON object.")
    headers = payload.get("headers", {})
    if isinstance(headers, str):
        headers = json.loads(headers or "{}")
    if not isinstance(headers, dict):
        raise ValueError("HTTP headers must be a JSON object.")
    sid = clean_id(str(payload.get("id") or (existing or {}).get("id") or name))
    specialized_id = clean_id(str(payload.get("specialized_integration_id", ""))) if payload.get("specialized_integration_id") else ""
    if specialized_id and not get_integration(specialized_id):
        raise ValueError("That specialized integration is not installed.")
    record: dict[str, Any] = {
        "id": sid,
        "name": name,
        "transport": transport,
        "enabled": bool(payload.get("enabled", True)),
        "specialized_integration_id": specialized_id,
        "settings": (existing or {}).get("settings", {}),
        "lmstudio_key": str((existing or {}).get("lmstudio_key") or sid)[:100],
        "lmstudio_registered": bool((existing or {}).get("lmstudio_registered", False)),
        "last_applied_fingerprint": (existing or {}).get("last_applied_fingerprint", ""),
    }
    if transport == "stdio":
        command = str(payload.get("command", "")).strip()[:500]
        if not command:
            raise ValueError("A command is required for a local stdio server.")
        if payload.get("cwd") and not Path(str(payload["cwd"])).expanduser().is_dir():
            raise ValueError("The working directory does not exist.")
        record.update({
            "command": command,
            "args": [str(v) for v in args_raw[:100]],
            "env": {str(k): str(v) for k, v in env.items()},
            "cwd": str(payload.get("cwd", "")).strip()[:1000],
        })
    else:
        url = str(payload.get("url", "")).strip()[:2000]
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("Enter a valid http:// or https:// MCP endpoint URL.")
        record.update({
            "url": url,
            "headers": {str(k): str(v) for k, v in headers.items()},
        })
    if existing:
        # Preserve any LM Studio-specific properties we imported but do not edit.
        record["lmstudio_extra"] = existing.get("lmstudio_extra", {})
    return record


def server_to_lmstudio(server: dict[str, Any]) -> dict[str, Any]:
    if server.get("transport") == "http":
        entry: dict[str, Any] = {"url": server["url"]}
        if server.get("headers"):
            entry["headers"] = server["headers"]
    else:
        entry = {"command": server["command"], "args": server.get("args", [])}
        if server.get("env"):
            entry["env"] = server["env"]
        if server.get("cwd"):
            entry["cwd"] = server["cwd"]
    extras = server.get("lmstudio_extra", {})
    if isinstance(extras, dict):
        for key, value in extras.items():
            if key not in entry and key not in {"command", "args", "env", "cwd", "url", "headers"}:
                entry[key] = value
    return entry


def read_lmstudio_config() -> dict[str, Any]:
    path = lmstudio_config_path()
    if not path.exists():
        return {"mcpServers": {}}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("LM Studio's mcp.json is not a JSON object. It was not changed.")
    servers = data.get("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("LM Studio's mcp.json has an invalid mcpServers object. It was not changed.")
    return data


def apply_server_to_lmstudio(server_id: str) -> dict[str, Any]:
    config = load_config()
    server = next((x for x in config["servers"] if x.get("id") == server_id), None)
    if not server:
        raise KeyError("MCP server not found in Manager.")
    if not server.get("enabled", True):
        raise ValueError("This server is disabled in MCP Manager. Enable it before applying it to LM Studio.")
    manager_key = str(server.get("lmstudio_key") or server_id)
    lm_config = read_lmstudio_config()
    mcp_servers = lm_config.setdefault("mcpServers", {})
    existing_entry = mcp_servers.get(manager_key)
    if existing_entry is not None:
        if not server.get("lmstudio_registered"):
            raise ValueError(f"LM Studio already has a server named '{manager_key}'. Import it first or choose another server ID.")
        last_hash = server.get("last_applied_fingerprint", "")
        if last_hash and fingerprint(existing_entry) != last_hash:
            raise ValueError("The LM Studio entry has been changed outside MCP Manager. It was left untouched. Import it again or resolve the conflict before applying updates.")
    entry = server_to_lmstudio(server)
    mcp_servers[manager_key] = entry
    backup = atomic_json_write(lmstudio_config_path(), lm_config, make_backup=True)
    server["lmstudio_registered"] = True
    server["lmstudio_key"] = manager_key
    server["last_applied_fingerprint"] = fingerprint(entry)
    save_config(config)
    log("INFO", f"Applied '{server['name']}' to LM Studio configuration.")
    return {"key": manager_key, "backup": backup, "config_path": str(lmstudio_config_path())}


def remove_server_from_lmstudio(server_id: str) -> dict[str, Any]:
    config = load_config()
    server = next((x for x in config["servers"] if x.get("id") == server_id), None)
    if not server:
        raise KeyError("MCP server not found.")
    if not server.get("lmstudio_registered"):
        return {"removed": False, "message": "This Manager entry is not registered in LM Studio."}
    lm_config = read_lmstudio_config()
    key = str(server.get("lmstudio_key") or server_id)
    current = lm_config.get("mcpServers", {}).get(key)
    if current is None:
        server["lmstudio_registered"] = False
        server["last_applied_fingerprint"] = ""
        save_config(config)
        return {"removed": False, "message": "The entry was already absent from LM Studio."}
    if server.get("last_applied_fingerprint") and fingerprint(current) != server["last_applied_fingerprint"]:
        raise ValueError("The LM Studio entry has changed since MCP Manager last applied it. It was left untouched for safety.")
    del lm_config["mcpServers"][key]
    backup = atomic_json_write(lmstudio_config_path(), lm_config, make_backup=True)
    server["lmstudio_registered"] = False
    server["last_applied_fingerprint"] = ""
    save_config(config)
    log("INFO", f"Removed '{server['name']}' from LM Studio configuration.")
    return {"removed": True, "backup": backup}


def import_from_lmstudio() -> int:
    lm_config = read_lmstudio_config()
    source = lm_config.get("mcpServers", {})
    config = load_config()
    known_keys = {str(s.get("lmstudio_key", "")) for s in config["servers"]}
    added = 0
    for key, entry in source.items():
        if not isinstance(entry, dict) or key in known_keys:
            continue
        if entry.get("url"):
            payload = {"name": key, "transport": "http", "url": entry.get("url"), "headers": entry.get("headers", {})}
        elif entry.get("command"):
            payload = {"name": key, "transport": "stdio", "command": entry.get("command"), "args": entry.get("args", []), "env": entry.get("env", {}), "cwd": entry.get("cwd", "")}
        else:
            continue
        record = validate_server(payload)
        record["lmstudio_key"] = key
        record["lmstudio_registered"] = True
        record["last_applied_fingerprint"] = fingerprint(entry)
        known = {s.get("id") for s in config["servers"]}
        if record["id"] in known:
            record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
        known_keys.add(key)
        # Keep client-specific options for a future re-apply.
        core = {"command", "args", "env", "cwd", "url", "headers"}
        record["lmstudio_extra"] = {k: v for k, v in entry.items() if k not in core}
        config["servers"].append(record)
        added += 1
    save_config(config)
    log("INFO", f"Imported {added} server(s) from LM Studio.")
    return added


class MCPProbe:
    """Temporary stdio MCP handshake used only for the explicit Test action."""
    def __init__(self, definition: dict[str, Any]):
        self.definition = definition
        self.proc: subprocess.Popen[str] | None = None
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.stderr: deque[str] = deque(maxlen=30)

    def _stdout(self) -> None:
        assert self.proc and self.proc.stdout
        for line in iter(self.proc.stdout.readline, ""):
            raw = line.strip()
            if not raw:
                continue
            try:
                data = json.loads(raw)
                if isinstance(data, dict):
                    self.messages.put(data)
            except json.JSONDecodeError:
                log("WARNING", f"MCP test wrote non-protocol text to stdout: {raw[:200]}")

    def _stderr(self) -> None:
        assert self.proc and self.proc.stderr
        for line in iter(self.proc.stderr.readline, ""):
            clean = line.rstrip()
            if clean:
                self.stderr.append(clean)

    def _send(self, message: dict[str, Any]) -> None:
        assert self.proc and self.proc.stdin and self.proc.poll() is None
        self.proc.stdin.write(json.dumps(message, separators=(",", ":")) + "\n")
        self.proc.stdin.flush()

    def _request(self, request_id: int, method: str, params: dict[str, Any] | None = None, timeout: float = 10) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.proc is None or self.proc.poll() is not None:
                raise RuntimeError("The MCP process exited during its handshake.")
            try:
                reply = self.messages.get(timeout=min(0.2, max(0.02, deadline - time.monotonic())))
            except queue.Empty:
                continue
            if reply.get("id") != request_id:
                continue
            if "error" in reply:
                raise RuntimeError(str(reply["error"].get("message", reply["error"])))
            result = reply.get("result", {})
            return result if isinstance(result, dict) else {}
        raise TimeoutError(f"Timed out waiting for {method}.")

    def run(self) -> list[dict[str, Any]]:
        definition = self.definition
        command = str(definition.get("command", "")).strip()
        if not command:
            raise ValueError("No command is configured.")
        args = [str(x) for x in definition.get("args", [])]
        env = os.environ.copy()
        env.update({str(k): str(v) for k, v in (definition.get("env") or {}).items()})
        cwd = str(definition.get("cwd", "")).strip() or None
        executable = shutil.which(command) or command
        argv = [executable, *args]
        popen_args: Any = argv
        if os.name == "nt" and executable.lower().endswith((".cmd", ".bat")):
            popen_args = [os.environ.get("COMSPEC", "cmd.exe"), "/d", "/s", "/c", subprocess.list2cmdline(argv)]
        self.proc = subprocess.Popen(popen_args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1)
        threading.Thread(target=self._stdout, daemon=True).start()
        threading.Thread(target=self._stderr, daemon=True).start()
        try:
            self._request(1, "initialize", {
                "protocolVersion": "2024-11-05", "capabilities": {},
                "clientInfo": {"name": "mcp-manager-test", "version": APP_VERSION},
            }, timeout=12)
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})
            result = self._request(2, "tools/list", {}, timeout=12)
            tools = result.get("tools", [])
            return tools if isinstance(tools, list) else []
        finally:
            self.stop()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


def test_server(server_id: str) -> dict[str, Any]:
    server = next((s for s in load_config()["servers"] if s.get("id") == server_id), None)
    if not server:
        raise KeyError("Server not found.")
    if server.get("transport") == "http":
        headers = {str(k): str(v) for k, v in (server.get("headers") or {}).items()}
        req = Request(server["url"], headers={**headers, "User-Agent": f"{APP_NAME}/{APP_VERSION}"}, method="GET")
        try:
            with urlopen(req, timeout=8) as response:
                message = f"Endpoint responded with HTTP {response.status}. This is a reachability check, not a full MCP handshake."
        except HTTPError as exc:
            if exc.code in {401, 403, 404, 405, 406}:
                message = f"Endpoint is reachable (HTTP {exc.code}). A full MCP handshake will be performed by LM Studio."
            else:
                raise RuntimeError(f"Remote endpoint returned HTTP {exc.code}.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            raise RuntimeError(f"Could not reach the remote endpoint: {exc}") from exc
        return {"ok": True, "message": message, "tools": []}
    tools = MCPProbe(server).run()
    config = load_config()
    for item in config["servers"]:
        if item.get("id") == server_id:
            item["last_tested"] = time.strftime("%Y-%m-%d %H:%M:%S")
            item["last_test_tool_count"] = len(tools)
            break
    save_config(config)
    log("INFO", f"Tested '{server['name']}': {len(tools)} tool(s) discovered.")
    return {"ok": True, "message": f"MCP handshake succeeded. {len(tools)} tool(s) discovered.", "tools": tools}


def lmstudio_status() -> dict[str, Any]:
    path = lmstudio_config_path()
    config_exists = path.is_file()
    count = 0
    config_error = ""
    if config_exists:
        try:
            parsed = json.loads(path.read_text(encoding="utf-8"))
            count = len(parsed.get("mcpServers", {})) if isinstance(parsed, dict) and isinstance(parsed.get("mcpServers", {}), dict) else 0
        except Exception as exc:
            config_error = str(exc)
    api_url = str(load_config().get("settings", {}).get("lmstudio_api_url", "http://127.0.0.1:1234")).rstrip("/")
    api_state = "offline"
    api_message = "LM Studio API server was not detected at the configured address."
    try:
        with urlopen(Request(api_url + "/api/v1/models", headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"}), timeout=1.8) as response:
            api_state = "online"
            api_message = f"LM Studio API responded with HTTP {response.status}."
    except HTTPError as exc:
        if exc.code in {401, 403}:
            api_state = "online-auth-required"
            api_message = "LM Studio API is running and requires authentication."
        else:
            api_message = f"LM Studio API responded with HTTP {exc.code}."
    except Exception:
        pass
    return {
        "config_path": str(path), "config_exists": config_exists, "server_count": count,
        "config_error": config_error, "api_url": api_url, "api_state": api_state,
        "api_message": api_message,
    }


def plugin_context(integration: dict[str, Any], server_id: str | None) -> dict[str, Any]:
    config = load_config()
    server = next((x for x in config["servers"] if x.get("id") == server_id), None) if server_id else None
    def update_server(changes: dict[str, Any]) -> dict[str, Any]:
        if not server_id or not isinstance(changes, dict):
            raise ValueError("A server must be selected to update its configuration.")
        current = next((x for x in load_config()["servers"] if x.get("id") == server_id), None)
        if not current:
            raise KeyError("Server not found.")
        allowed = {"command", "args", "env", "cwd", "url", "headers", "enabled", "transport", "name"}
        for key, value in changes.items():
            if key in allowed:
                current[key] = value
        latest = load_config()
        latest["servers"] = [current if x.get("id") == server_id else x for x in latest["servers"]]
        save_config(latest)
        return current
    return {
        "integration": {k: v for k, v in integration.items() if k not in {"folder"}},
        "server": server,
        "server_id": server_id,
        "data_dir": str(DATA_DIR),
        "lmstudio_config_path": str(lmstudio_config_path()),
        "log": log,
        "update_server": update_server,
        "apply_to_lmstudio": lambda: apply_server_to_lmstudio(server_id) if server_id else None,
    }


def run_plugin_action(integration_id: str, action: str, payload: dict[str, Any], server_id: str | None = None) -> Any:
    integration = get_integration(integration_id)
    if not integration:
        raise KeyError("Specialized integration not found.")
    backend = integration.get("backend")
    if not backend:
        raise ValueError("This integration does not include backend code.")
    # Integration code is executable. It is loaded only after the user installs
    # the package and invokes its action from this local application.
    iid = integration["id"]
    module = PLUGIN_MODULES.get(iid)
    if module is None:
        package_name = f"mcp_manager_extension_{iid}"
        package = types.ModuleType(package_name)
        package.__path__ = [integration["folder"]]
        package.__package__ = package_name
        sys.modules[package_name] = package
        module_name = package_name + ".plugin"
        spec = importlib.util.spec_from_file_location(module_name, Path(integration["folder"]) / backend)
        if not spec or not spec.loader:
            sys.modules.pop(package_name, None)
            raise RuntimeError("Could not load this integration's backend module.")
        module = importlib.util.module_from_spec(spec)
        sys.modules[module_name] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop(module_name, None)
            sys.modules.pop(package_name, None)
            raise
        PLUGIN_MODULES[iid] = module
    handler = getattr(module, "handle_action", None)
    if not callable(handler):
        raise ValueError("Integration backend must define handle_action(action, payload, context).")
    result = handler(action, payload, plugin_context(integration, server_id))
    log("INFO", f"Specialized integration '{integration['name']}' handled action '{action}'.")
    return result


def install_extension_zip(encoded: str) -> dict[str, Any]:
    try:
        raw = base64.b64decode(encoded, validate=True)
    except Exception as exc:
        raise ValueError("The integration package upload was not valid base64.") from exc
    if len(raw) > 12 * 1024 * 1024:
        raise ValueError("Integration packages must be 12 MB or smaller.")
    temp = DATA_DIR / f"extension-install-{uuid.uuid4().hex}"
    temp.mkdir(parents=True, exist_ok=False)
    try:
        from io import BytesIO
        with zipfile.ZipFile(BytesIO(raw)) as archive:
            total = 0
            for info in archive.infolist():
                member = PurePosixPath(info.filename)
                if member.is_absolute() or ".." in member.parts or "\\" in info.filename or any(":" in part for part in member.parts):
                    raise ValueError("The integration package contains an unsafe file path.")
                total += info.file_size
                if total > 25 * 1024 * 1024:
                    raise ValueError("Uncompressed integration package is too large.")
            archive.extractall(temp)
        manifest = json.loads((temp / "manifest.json").read_text(encoding="utf-8"))
        if not isinstance(manifest, dict) or not manifest.get("id") or not manifest.get("name"):
            raise ValueError("The package needs a root manifest.json with an id and name.")
        iid = clean_id(manifest["id"])
        existing = get_integration(iid)
        if existing:
            raise ValueError(f"An integration named '{iid}' is already installed. Remove it before replacing it.")
        # Validate referenced files and fields before installation.
        dashboard_raw = str(manifest.get("dashboard", ""))
        backend_raw = str(manifest.get("backend", ""))
        dashboard_path = safe_relative_path(dashboard_raw) if dashboard_raw else None
        backend_path = safe_relative_path(backend_raw) if backend_raw else None
        if dashboard_raw and dashboard_path is None or backend_raw and backend_path is None:
            raise ValueError("The manifest contains an unsafe file path.")
        if backend_path and not str(backend_path).lower().endswith(".py"):
            raise ValueError("The backend must be a Python file.")
        if dashboard_path and not (temp / dashboard_path).is_file():
            raise ValueError("The dashboard file listed in the manifest is missing.")
        if backend_path and not (temp / backend_path).is_file():
            raise ValueError("The backend file listed in the manifest is missing.")
        declared_fields = manifest.get("fields", [])
        if not isinstance(declared_fields, list):
            raise ValueError("The integration manifest fields value must be an array.")
        if isinstance(declared_fields, list):
            for field in declared_fields:
                if isinstance(field, dict):
                    normalize_field(field)
        destination = USER_EXTENSIONS_DIR / iid
        if destination.exists():
            raise ValueError("The integration destination already exists.")
        shutil.copytree(temp, destination)
        log("WARNING", f"Installed specialized integration package '{iid}'. Its backend code should only be trusted if you trust its source.")
        return {"id": iid, "name": str(manifest["name"]), "backend": bool(backend_path)}
    finally:
        shutil.rmtree(temp, ignore_errors=True)


def public_state() -> dict[str, Any]:
    config = load_config()
    servers = []
    for server in config["servers"]:
        entry = {k: v for k, v in server.items() if k not in {"env", "headers", "lmstudio_extra"}}
        entry["has_env"] = bool(server.get("env"))
        entry["has_headers"] = bool(server.get("headers"))
        entry["registered"] = bool(server.get("lmstudio_registered"))
        entry["registration_status"] = "registered" if server.get("lmstudio_registered") else "not_registered"
        servers.append(entry)
    return {
        "servers": servers,
        "integrations": integrations_catalog(),
        "lmstudio": lmstudio_status(),
        "settings": config.get("settings", {}),
        "app": {"name": APP_NAME, "version": APP_VERSION, "data_dir": str(DATA_DIR), "config_path": str(CONFIG_PATH)},
    }


HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>MCP Manager</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#121c31;--panel2:#182540;--line:#293956;--text:#edf2ff;--muted:#9aaac5;--accent:#8c9cff;--good:#69d6bf;--bad:#f28b98;--warn:#e9bd71;--shadow:0 18px 50px #0004}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% -10%,#25365e 0,transparent 42%),var(--bg);color:var(--text);font:14px/1.5 Inter,ui-sans-serif,system-ui,"Segoe UI",sans-serif}button,input,textarea,select{font:inherit}button{cursor:pointer}.shell{display:grid;grid-template-columns:238px 1fr;min-height:100vh}.sidebar{padding:25px 17px;border-right:1px solid var(--line);background:#091020e8;display:flex;flex-direction:column;gap:25px}.brand{display:flex;align-items:center;gap:11px;padding:0 8px}.mark{width:39px;height:39px;border-radius:12px;background:linear-gradient(135deg,#8998ff,#5cd0bb);display:grid;place-items:center;color:#091020;font-weight:900;font-size:19px}.brand strong{font-size:15px}.brand small{display:block;color:var(--muted);font-size:11px}.nav-label{color:#7183a2;text-transform:uppercase;letter-spacing:.13em;font-size:10px;font-weight:800;padding:0 10px;margin-bottom:7px}.nav{display:grid;gap:5px}.nav button{border:1px solid transparent;background:none;color:#aab8d2;padding:11px 12px;text-align:left;border-radius:11px;display:flex;gap:11px;align-items:center}.nav button:hover{background:#18243d;color:white}.nav button.active{background:#253456;border-color:#40527b;color:white}.nav .ico{width:19px;text-align:center;font-size:16px}.side-bottom{margin-top:auto;color:#7485a1;font-size:11px;border-top:1px solid var(--line);padding:14px 9px}.main{padding:29px 38px 55px;max-width:1580px;width:100%;margin:auto;min-width:0}.topbar{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:28px}.eyebrow{color:#879abe;text-transform:uppercase;letter-spacing:.13em;font-size:10px;font-weight:800}.topbar h1{font-size:27px;letter-spacing:-.04em;margin:4px 0 0}.actions{display:flex;gap:9px;align-items:center}.btn{border:1px solid #394b6c;background:#1b2a47;color:#eef2ff;padding:9px 13px;border-radius:10px;font-weight:650}.btn:hover{border-color:#8495ff;background:#26395c}.btn.primary{background:linear-gradient(135deg,#8e9cff,#6f82e5);border:0;color:#0b1224}.btn.danger{border-color:#754451;background:#38212d;color:#ffc7ce}.btn.small{font-size:12px;padding:6px 9px}.pill{border:1px solid var(--line);background:#131e33;padding:7px 11px;border-radius:99px;color:#bdcae0;font-size:11px}.grid{display:grid;gap:15px}.stats{grid-template-columns:repeat(3,minmax(0,1fr));margin:18px 0}.stat,.panel,.server-card,.integration-card{background:linear-gradient(145deg,#141f35,#10192c);border:1px solid var(--line);border-radius:16px;box-shadow:var(--shadow)}.stat{padding:17px 19px}.stat label{color:var(--muted);font-size:12px}.stat strong{display:block;font-size:29px;margin-top:6px;letter-spacing:-.04em}.hero{padding:24px 25px;border-radius:18px;background:linear-gradient(110deg,#2a3962,#1b4051 68%,#182e43);border:1px solid #4a5d83;display:flex;justify-content:space-between;align-items:center;gap:17px}.hero h2{font-size:22px;margin:4px 0 6px}.hero p{margin:0;color:#c7d2e4;max-width:700px}.panel{padding:20px;margin-bottom:15px}.panel h2,.panel h3{margin:0 0 5px}.panel p{margin:0;color:var(--muted)}.section-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:24px 0 12px}.section-head h2{font-size:16px;margin:0}.section-head p{font-size:12px;margin:3px 0 0}.server-grid,.integration-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.server-card,.integration-card{padding:17px;min-width:0}.card-head{display:flex;align-items:flex-start;gap:11px}.icon{width:40px;height:40px;flex:none;border-radius:12px;background:#243451;display:grid;place-items:center;font-size:19px}.card-title{flex:1;min-width:0}.card-title strong{display:block;overflow-wrap:anywhere}.card-title small{font-size:11px;color:var(--muted)}.status{font-size:10px;font-weight:800;padding:4px 8px;border-radius:99px;background:#2a3448;color:#c3cce0;white-space:nowrap}.status.good{background:#183c3a;color:#78e0c9}.status.warn{background:#49391f;color:#f4d28d}.status.bad{background:#482630;color:#ff9eaa}.meta{display:flex;flex-wrap:wrap;gap:8px;color:#91a2c0;font-size:11px;margin:14px 0}.card-actions{display:flex;gap:7px;flex-wrap:wrap}.empty{border:1px dashed #3d4e70;border-radius:15px;padding:34px 22px;text-align:center;background:#10192b88}.empty h3{margin:0 0 5px}.empty p{color:var(--muted);max-width:500px;margin:0 auto 15px}.field{display:grid;gap:6px;margin:13px 0}.field label{font-size:12px;font-weight:700;color:#c8d3e7}.field small{font-size:11px;color:#92a3c0}.field input,.field textarea,.field select{width:100%;background:#0b1426;border:1px solid #364866;border-radius:9px;padding:10px;color:var(--text);outline:none}.field textarea{min-height:80px;resize:vertical;font:12px/1.5 ui-monospace,Consolas,monospace}.field input[type=range]{padding:0;accent-color:var(--accent)}.form-grid{display:grid;grid-template-columns:1fr 1fr;gap:0 14px}.row{display:flex;align-items:center;gap:10px}.spacer{flex:1}.notice{padding:11px 13px;background:#1b2b44;border:1px solid #354a6d;border-radius:11px;color:#bdcce2;font-size:12px;margin:13px 0}.notice.warn{background:#3b3020;border-color:#705a36;color:#f1d8a8}.notice.error{background:#3d222c;border-color:#70414f;color:#ffc3cb}.badge{font-size:10px;border:1px solid #465777;border-radius:99px;padding:3px 8px;color:#c0cde2}.modal-backdrop{display:none;position:fixed;inset:0;background:#030713cc;z-index:20;align-items:center;justify-content:center;padding:18px}.modal-backdrop.open{display:flex}.modal{background:#121d32;border:1px solid #475a7c;border-radius:17px;padding:22px;width:min(720px,100%);max-height:92vh;overflow:auto;box-shadow:0 30px 100px #0009}.modal-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:7px}.modal-head h2{margin:0;font-size:19px}.close{border:0;background:none;color:#a8b6ce;font-size:24px}.modal-foot{display:flex;justify-content:space-between;gap:10px;align-items:center;margin-top:18px}.log-list{display:grid;gap:7px;max-height:450px;overflow:auto}.log{display:grid;grid-template-columns:70px 66px 1fr;gap:9px;padding:9px 11px;background:#0d1729;border-radius:9px;font:11px ui-monospace,Consolas,monospace}.log time{color:#8092b1}.log b{color:#bdc9e2}.log span{overflow-wrap:anywhere;color:#cbd5e7}.tool-list{display:grid;gap:8px;margin-top:12px}.tool{background:#0d1729;border:1px solid #2d3f5e;border-radius:10px;padding:10px}.tool p{font-size:11px;margin:4px 0 0}.frame-wrap{height:64vh;min-height:400px;border:1px solid #344664;border-radius:12px;overflow:hidden;background:#080e19}.frame-wrap iframe{width:100%;height:100%;border:0;background:white}.hide{display:none!important}.muted{color:var(--muted)}.footer-note{font-size:11px;color:#7789a8;margin-top:22px}.toast{display:none;position:fixed;right:22px;bottom:22px;z-index:30;background:#203451;border:1px solid #52698f;padding:12px 15px;border-radius:11px;box-shadow:var(--shadow);max-width:460px}.toast.show{display:block}.toast.error{border-color:#a95767;color:#ffc1ca}.integration-nav{display:flex;gap:7px;flex-wrap:wrap;margin-bottom:16px}.integration-nav button{border:1px solid #344765;background:#111c30;color:#b3c1d9;border-radius:9px;padding:8px 12px}.integration-nav button.active{background:#263757;border-color:#6579a4;color:white}.range-row{display:flex;align-items:center;gap:14px}.range-row input{flex:1}.range-value{min-width:70px;text-align:right;color:#dce5ff;font-variant-numeric:tabular-nums}.hidden{display:none}
@media(max-width:980px){.shell{grid-template-columns:205px 1fr}.main{padding:23px}.server-grid,.integration-grid{grid-template-columns:1fr}}@media(max-width:680px){.shell{display:block}.sidebar{padding:14px;gap:12px;border-right:0;border-bottom:1px solid var(--line)}.nav{display:flex;overflow-x:auto}.nav-label,.side-bottom{display:none}.nav button{white-space:nowrap;padding:8px 10px}.main{padding:19px 13px 40px}.topbar h1{font-size:22px}.stats{grid-template-columns:1fr}.hero{align-items:flex-start;flex-direction:column}.form-grid{grid-template-columns:1fr}.pill{display:none}.log{grid-template-columns:52px 52px 1fr;font-size:10px}}
</style></head><body>
<div class="shell"><aside class="sidebar"><div class="brand"><div class="mark">M</div><div><strong>MCP Manager</strong><small>Local AI tool control</small></div></div><div><div class="nav-label">Manager</div><nav class="nav">
<button class="active" data-page="overview" onclick="navigate('overview')"><span class="ico">⌂</span>Overview</button>
<button data-page="general" onclick="navigate('general')"><span class="ico">🔌</span>General Integrations</button>
<button data-page="specialized" onclick="navigate('specialized')"><span class="ico">🧩</span>Specialized Integrations</button>
<button data-page="activity" onclick="navigate('activity')"><span class="ico">≋</span>Activity</button>
<button data-page="settings" onclick="navigate('settings')"><span class="ico">⚙</span>Settings</button>
</nav></div><div class="side-bottom"><div id="sideLmStatus">Checking LM Studio…</div><div id="sideVersion">MCP Manager v0.2.0</div></div></aside>
<main class="main"><header class="topbar"><div><div class="eyebrow" id="pageEyebrow">LOCAL AI CONTROL CENTER</div><h1 id="pageTitle">Overview</h1></div><div class="actions"><span class="pill" id="lmPill">LM Studio · Checking</span><button class="btn small" onclick="refresh()">↻ Refresh</button></div></header>
<section id="page-overview"><div class="hero"><div><div class="eyebrow">YOUR MCP CONTROL CENTER</div><h2>Give your models access to tools.</h2><p>Manage MCP servers, connect them to LM Studio, and add specialized integrations when you need more than standard configuration.</p></div><button class="btn primary" onclick="navigate('general');openServerModal()">＋ Add MCP server</button></div><div class="grid stats"><div class="stat"><label>Configured MCP servers</label><strong id="statServers">0</strong></div><div class="stat"><label>In LM Studio</label><strong id="statRegistered">0</strong></div><div class="stat"><label>Specialized integrations</label><strong id="statSpecialized">0</strong></div></div><div class="panel"><div class="row"><div><h2>LM Studio connection</h2><p id="lmStatusText">Checking local configuration and API…</p></div><span class="spacer"></span><span class="status" id="lmStatusBadge">Checking</span></div><div class="meta" id="lmMeta"></div><div class="row"><button class="btn small" onclick="importFromLM()">Import existing LM Studio servers</button><button class="btn small" onclick="navigate('settings')">Connection settings</button></div></div><div class="section-head"><div><h2>Recently configured servers</h2><p>Your general MCP server connections.</p></div><button class="btn small" onclick="navigate('general')">View all</button></div><div id="recentServers" class="grid server-grid"></div></section>
<section id="page-general" class="hide"><div class="panel"><div class="row"><div><h2>General Integrations</h2><p>Standard MCP servers. Add a local process or a remote HTTP endpoint, then apply it to LM Studio.</p></div><span class="spacer"></span><button class="btn primary" onclick="openServerModal()">＋ Add server</button></div><div class="notice">Local servers run under LM Studio after registration. “Test” starts a temporary copy only to verify the MCP handshake, then stops it. Remote tests check endpoint reachability.</div><div class="row"><button class="btn small" onclick="importFromLM()">Import from LM Studio</button><button class="btn small" onclick="document.getElementById('importFile').click()">Import JSON</button><button class="btn small" onclick="exportConfig()">Export Manager config</button><input id="importFile" type="file" accept="application/json,.json" class="hide" onchange="importConfigFile(event)"></div></div><div id="generalServers" class="grid server-grid"></div></section>
<section id="page-specialized" class="hide"><div class="panel"><div class="row"><div><h2>Specialized Integrations</h2><p>Optional extensions that add custom configuration, actions, and mini-dashboards to compatible MCP servers.</p></div><span class="spacer"></span><button class="btn primary" onclick="document.getElementById('extensionFile').click()">＋ Install integration</button><input id="extensionFile" type="file" accept=".zip,application/zip" class="hide" onchange="installExtension(event)"></div><div class="notice warn">Only install specialized integrations from sources you trust. An integration may include Python backend code that runs on this computer when you use it.</div></div><div id="specializedCards" class="grid integration-grid"></div><div id="specializedDetail" class="hide"></div></section>
<section id="page-activity" class="hide"><div class="panel"><div class="row"><div><h2>Activity log</h2><p>Recent events from MCP Manager.</p></div><span class="spacer"></span><button class="btn small" onclick="refreshLogs()">Refresh log</button></div><div class="log-list" id="logList"></div></div></section>
<section id="page-settings" class="hide"><div class="panel"><h2>LM Studio connection</h2><p>Tell MCP Manager where LM Studio stores its MCP configuration and where its local API is available.</p><div class="field"><label>LM Studio mcp.json path</label><input id="settingConfigPath" placeholder="Detected automatically"></div><div class="field"><label>LM Studio API address</label><input id="settingApiUrl" placeholder="http://127.0.0.1:1234"></div><div class="row"><button class="btn primary" onclick="saveSettings()">Save settings</button><button class="btn" onclick="detectLMStudio()">Use default locations</button></div><div class="notice">When applying or removing servers, MCP Manager creates a timestamped backup of an existing mcp.json before changing it. Unrelated servers and configuration keys are preserved.</div></div><div class="panel"><h2>Application data</h2><p id="dataPath"></p><p class="footer-note">Manager configuration and installed specialized integrations are stored outside the code repository. Your MCP source files are not moved or modified.</p></div><div class="panel"><h2>Developer: specialized integrations</h2><p>Drop-in packages contain a manifest.json and may include dashboard.html and plugin.py. The manifest declares the settings UI; plugin.py provides optional backend actions.</p><div class="field"><label>Example package manifest</label><textarea id="manifestExample" readonly></textarea></div><div class="notice">Backend contract: define handle_action(action, payload, context). Supported lifecycle action: settings_saved. Custom dashboard pages can POST to /api/specialized/{integration_id}/action with an action, payload and optional server_id.</div></div></section>
</main></div>
<div class="modal-backdrop" id="serverModal"><div class="modal"><div class="modal-head"><h2 id="modalTitle">Add MCP server</h2><button class="close" onclick="closeServerModal()">×</button></div><div class="notice warn">MCP servers may execute code and access files or network resources. Only add servers you trust. Credentials in environment variables or headers are stored locally in Manager configuration.</div><div class="field"><label>Server name</label><input id="fName" placeholder="Example: Filesystem MCP"></div><div class="field"><label>Connection type</label><select id="fTransport" onchange="toggleTransportFields()"><option value="stdio">Local process (stdio)</option><option value="http">Remote HTTP</option></select></div><div id="stdioFields"><div class="field"><label>Command</label><input id="fCommand" placeholder="npx, node, python, uvx…"></div><div class="field"><label>Arguments (JSON array)</label><textarea id="fArgs" placeholder='["-y", "@example/mcp-server"]'>[]</textarea><small>Enter a JSON array. Keep each argument as a separate item.</small></div><div class="field"><label>Environment variables (JSON object)</label><textarea id="fEnv" placeholder='{"API_KEY":"your-token"}'>{}</textarea></div><div class="field"><label>Working directory (optional)</label><input id="fCwd" placeholder="C:\\Projects\\my-mcp"></div></div><div id="httpFields" class="hide"><div class="field"><label>Server URL</label><input id="fUrl" type="url" placeholder="https://example.com/mcp"></div><div class="field"><label>HTTP headers (JSON object)</label><textarea id="fHeaders" placeholder='{"Authorization":"Bearer …"}'>{}</textarea></div></div><div class="field"><label><input id="fEnabled" type="checkbox" checked> Enable this server in MCP Manager</label><small>Disabled servers cannot be applied to LM Studio until re-enabled.</small></div><div class="field"><label>Specialized integration (optional)</label><select id="fSpecialized"><option value="">None — general MCP</option></select><small>Assign an optional extension to get its dedicated settings and mini-dashboard.</small></div><div class="modal-foot"><button class="btn danger" id="deleteServerBtn" onclick="deleteServer()" style="display:none">Remove from Manager</button><span class="spacer"></span><button class="btn" onclick="closeServerModal()">Cancel</button><button class="btn primary" onclick="saveServer()">Save server</button></div></div></div>
<div class="modal-backdrop" id="toolsModal"><div class="modal"><div class="modal-head"><h2 id="toolsTitle">Discovered tools</h2><button class="close" onclick="document.getElementById('toolsModal').classList.remove('open')">×</button></div><div id="toolsBody"></div></div></div><div class="toast" id="toast"></div>
<script>
const $=id=>document.getElementById(id);let state={servers:[],integrations:[],lmstudio:{},settings:{}};let editingId=null;let activePage='overview';let activeIntegration=null;let activeIntegrationServer='';
const titles={overview:['LOCAL AI CONTROL CENTER','Overview'],general:['MCP SERVER MANAGEMENT','General Integrations'],specialized:['EXTENSION MANAGEMENT','Specialized Integrations'],activity:['APPLICATION EVENTS','Activity'],settings:['APPLICATION CONFIGURATION','Settings']};
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toast(message,error=false){const t=$('toast');t.textContent=message;t.className='toast show'+(error?' error':'');setTimeout(()=>t.className='toast',5200)}
async function api(path,opts={}){const response=await fetch(path,{headers:{'Content-Type':'application/json',...(opts.headers||{})},...opts});const data=await response.json().catch(()=>({error:'Unexpected server response.'}));if(!response.ok)throw new Error(data.error||'Request failed.');return data}
function navigate(page){activePage=page;Object.keys(titles).forEach(p=>$('page-'+p).classList.toggle('hide',p!==page));document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.page===page));$('pageEyebrow').textContent=titles[page][0];$('pageTitle').textContent=titles[page][1];if(page==='activity')refreshLogs();if(page==='settings')fillSettings();if(page==='specialized')renderSpecializedCards()}
function statusBadge(server){return server.registered?'<span class="status good">In LM Studio</span>':'<span class="status warn">Not registered</span>'}
function serverCard(server){const kind=server.transport==='http'?'Remote HTTP':'Local stdio';const sub=server.transport==='http'?server.url:server.command;const associated=server.specialized_integration_id?state.integrations.find(i=>i.id===server.specialized_integration_id)?.name:'General';return `<article class="server-card"><div class="card-head"><div class="icon">${server.transport==='http'?'↗':'⌘'}</div><div class="card-title"><strong>${esc(server.name)}</strong><small>${esc(kind)} · ${esc(associated||'General')}</small></div>${server.enabled===false?'<span class="status warn">Disabled</span>':statusBadge(server)}</div><div class="meta"><span>${esc(sub||'')}</span><span>· ${server.registered?'Registered':'Not registered'}</span>${server.last_test_tool_count!==undefined?`<span>· Last test: ${server.last_test_tool_count} tool(s)</span>`:''}</div><div class="card-actions"><button class="btn small primary" onclick="applyServer('${esc(server.id)}')" ${server.enabled===false?'disabled':''}>${server.enabled===false?'Enable first':server.registered?'Apply changes':'Add to LM Studio'}</button><button class="btn small" onclick="testServer('${esc(server.id)}')" ${server.enabled===false?'disabled':''}>Test</button><button class="btn small" onclick="toggleServer('${esc(server.id)}',${server.enabled===false?'true':'false'})">${server.enabled===false?'Enable':'Disable'}</button><button class="btn small" onclick="editServer('${esc(server.id)}')">Configure</button>${server.registered?`<button class="btn small" onclick="removeFromLM('${esc(server.id)}')">Remove from LM Studio</button>`:''}</div></article>`}
function render(){const servers=state.servers||[];const integrations=state.integrations||[];$('statServers').textContent=servers.length;$('statRegistered').textContent=servers.filter(s=>s.registered).length;$('statSpecialized').textContent=integrations.length;$('recentServers').innerHTML=servers.length?servers.slice(0,4).map(serverCard).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No MCP servers configured</h3><p>Add a server to begin giving your models access to tools.</p><button class="btn primary" onclick="navigate(\'general\');openServerModal()">Add MCP server</button></div>';$('generalServers').innerHTML=servers.length?servers.map(serverCard).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No general MCP servers yet</h3><p>Add a local or remote MCP, or import your existing LM Studio setup.</p><button class="btn primary" onclick="openServerModal()">Add MCP server</button></div>';const lm=state.lmstudio||{};const apiOnline=lm.api_state==='online'||lm.api_state==='online-auth-required';$('lmPill').textContent='LM Studio · '+(apiOnline?'API online':lm.config_exists?'Config found':'Not detected');$('sideLmStatus').textContent=apiOnline?'● LM Studio API online':lm.config_exists?'● LM Studio config found':'○ LM Studio not detected';$('lmStatusText').textContent=lm.api_message||'LM Studio status unavailable.';$('lmStatusBadge').className='status '+(apiOnline?'good':lm.config_exists?'warn':'bad');$('lmStatusBadge').textContent=apiOnline?'API online':lm.config_exists?'Config found':'Not detected';$('lmMeta').innerHTML=`<span>Config: ${esc(lm.config_path||'')}</span><span>· ${lm.server_count||0} configured server(s)</span>`+(lm.config_error?`<span>· ${esc(lm.config_error)}</span>`:'');$('dataPath').textContent='Application data: '+(state.app?.data_dir||'');$('sideVersion').textContent='MCP Manager v'+(state.app?.version||'');fillSpecializedSelect();renderSpecializedCards()}
async function refresh(){try{state=await api('/api/state');render()}catch(e){toast(e.message,true)}}
function fillSpecializedSelect(){const options=(state.integrations||[]).map(i=>`<option value="${esc(i.id)}">${esc(i.name)}</option>`).join('');$('fSpecialized').innerHTML='<option value="">None — general MCP</option>'+options}
function openServerModal(){editingId=null;$('modalTitle').textContent='Add MCP server';$('deleteServerBtn').style.display='none';['fName','fCommand','fCwd','fUrl'].forEach(id=>$(id).value='');$('fArgs').value='[]';$('fEnv').value='{}';$('fHeaders').value='{}';$('fTransport').value='stdio';$('fSpecialized').value='';$('fEnabled').checked=true;toggleTransportFields();$('serverModal').classList.add('open')}
function closeServerModal(){$('serverModal').classList.remove('open')}
function toggleTransportFields(){const http=$('fTransport').value==='http';$('stdioFields').classList.toggle('hide',http);$('httpFields').classList.toggle('hide',!http)}
async function editServer(id){let s;try{s=await api('/api/servers/'+encodeURIComponent(id)+'/details')}catch(e){toast(e.message,true);return}if(!s)return;editingId=id;$('modalTitle').textContent='Configure MCP server';$('deleteServerBtn').style.display='inline-block';$('fName').value=s.name;$('fTransport').value=s.transport||'stdio';$('fCommand').value=s.command||'';$('fArgs').value=JSON.stringify(s.args||[],null,2);$('fEnv').value=JSON.stringify(s.env||{},null,2);$('fCwd').value=s.cwd||'';$('fUrl').value=s.url||'';$('fHeaders').value=JSON.stringify(s.headers||{},null,2);$('fSpecialized').value=s.specialized_integration_id||'';$('fEnabled').checked=s.enabled!==false;toggleTransportFields();$('serverModal').classList.add('open')}
async function saveServer(){try{const transport=$('fTransport').value;const payload={name:$('fName').value,transport,specialized_integration_id:$('fSpecialized').value};if(transport==='stdio'){payload.command=$('fCommand').value;payload.args=JSON.parse($('fArgs').value||'[]');payload.env=JSON.parse($('fEnv').value||'{}');payload.cwd=$('fCwd').value}else{payload.url=$('fUrl').value;payload.headers=JSON.parse($('fHeaders').value||'{}')}payload.enabled=$('fEnabled').checked;if(editingId)payload.id=editingId;const r=await api('/api/servers',{method:'POST',body:JSON.stringify(payload)});closeServerModal();await refresh();toast(r.server.registered?'Saved. Use Apply changes to update LM Studio.':'Server saved to Manager. Add it to LM Studio when ready.')}catch(e){toast(e.message,true)}}
async function deleteServer(){if(!editingId||!confirm('Remove this server from MCP Manager? Its software and files will not be deleted.'))return;try{await api('/api/servers/'+encodeURIComponent(editingId),{method:'DELETE',body:JSON.stringify({remove_from_lmstudio:false})});closeServerModal();await refresh();toast('Server removed from Manager. Its LM Studio configuration was left unchanged.')}catch(e){toast(e.message,true)}}
async function applyServer(id){if(!confirm('Apply this server configuration to LM Studio? An existing mcp.json will be backed up first.'))return;try{const r=await api('/api/servers/'+encodeURIComponent(id)+'/apply',{method:'POST',body:'{}'});await refresh();toast('Applied to LM Studio. Backup: '+(r.backup||'New config file created')+'. LM Studio may need its MCP list refreshed or the app restarted.')}catch(e){toast(e.message,true)}}
async function toggleServer(id,enabled){if(!confirm((enabled?'Enable':'Disable')+' this server in MCP Manager? Disabling a registered server also removes its entry from LM Studio, with a backup.'))return;try{await api('/api/servers/'+encodeURIComponent(id)+'/enabled',{method:'POST',body:JSON.stringify({enabled})});await refresh();toast(enabled?'Server enabled. Apply it to LM Studio when ready.':'Server disabled.')}catch(e){toast(e.message,true)}}
async function removeFromLM(id){if(!confirm('Remove this server entry from LM Studio? The Manager record and MCP software will remain.'))return;try{const r=await api('/api/servers/'+encodeURIComponent(id)+'/unregister',{method:'POST',body:'{}'});await refresh();toast(r.removed?'Removed from LM Studio. Backup: '+(r.backup||'none'):'No LM Studio entry removed.')}catch(e){toast(e.message,true)}}
async function testServer(id){const s=state.servers.find(x=>x.id===id);if(s?.transport==='stdio'&&!confirm('Testing starts a temporary copy of this MCP process, performs initialize and tools/list, then stops it. Continue only if you trust this server.'))return;try{toast('Testing MCP connection…');const r=await api('/api/servers/'+encodeURIComponent(id)+'/test',{method:'POST',body:'{}'});const tools=r.tools||[];$('toolsTitle').textContent=s.name+' — test results';$('toolsBody').innerHTML=`<div class="notice">${esc(r.message)}</div>`+(tools.length?`<div class="tool-list">${tools.map(t=>`<div class="tool"><strong>${esc(t.name)}</strong><p>${esc(t.description||'No description provided.')}</p></div>`).join('')}</div>`:'');$('toolsModal').classList.add('open');await refresh()}catch(e){toast(e.message,true)}}
async function importFromLM(){if(!confirm('Read the existing LM Studio mcp.json and import servers not already in MCP Manager? The file will not be changed.'))return;try{const r=await api('/api/import-lmstudio',{method:'POST',body:'{}'});await refresh();toast(`Imported ${r.imported} server(s).`)}catch(e){toast(e.message,true)}}
async function importConfigFile(event){const file=event.target.files[0];if(!file)return;try{const obj=JSON.parse(await file.text());const r=await api('/api/import-json',{method:'POST',body:JSON.stringify(obj)});await refresh();toast(`Imported ${r.imported} server(s).`)}catch(e){toast(e.message,true)}event.target.value=''}
async function exportConfig(){try{const r=await api('/api/export');downloadBlob(new Blob([JSON.stringify(r,null,2)],{type:'application/json'}),'mcp-manager-export.json')}catch(e){toast(e.message,true)}}
function downloadBlob(blob,name){const a=document.createElement('a');a.href=URL.createObjectURL(blob);a.download=name;a.click();URL.revokeObjectURL(a.href)}
function renderSpecializedCards(){const items=state.integrations||[];$('specializedCards').innerHTML=items.length?items.map(i=>{const linked=state.servers.filter(s=>s.specialized_integration_id===i.id).length;return `<article class="integration-card"><div class="card-head"><div class="icon">🧩</div><div class="card-title"><strong>${esc(i.name)}</strong><small>v${esc(i.version)} · ${esc(i.source==='local'?'Repository integration':'Installed package')}</small></div><span class="badge">Specialized</span></div><p>${esc(i.description)}</p><div class="meta"><span>${linked} linked server(s)</span>${i.trusted_code?'<span>· Backend code included</span>':''}</div><div class="card-actions"><button class="btn primary small" onclick="openSpecialized('${esc(i.id)}')">Open integration</button>${i.source==='installed'?`<button class="btn small danger" onclick="removeIntegration('${esc(i.id)}')">Remove</button>`:''}</div></article>`}).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No specialized integrations installed</h3><p>Specialized integrations are optional extensions. Install a trusted package when one is available, or add your own integration package during development.</p><button class="btn" onclick="showDeveloperGuide()">Integration developer guide</button></div>'}
function showDeveloperGuide(){alert('A specialized integration package contains a root manifest.json. Optional files: dashboard.html for a mini-dashboard and plugin.py for backend actions. Backend contract: def handle_action(action, payload, context). See the Developer section under Settings for the manifest format.')}
function fieldHtml(f,v){const id='ext_'+f.key;let control='';if(f.type==='range'){control=`<div class="range-row"><input id="${esc(id)}" type="range" min="${f.min}" max="${f.max}" step="${f.step}" value="${esc(v)}" oninput="$('value_${esc(id)}').textContent=this.value+'${esc(f.suffix||'')}'"><span class="range-value" id="value_${esc(id)}">${esc(v)}${esc(f.suffix||'')}</span></div>`}else if(f.type==='select'){control=`<select id="${esc(id)}">${(f.options||[]).map(o=>`<option value="${esc(o)}" ${String(o)===String(v)?'selected':''}>${esc(o)}</option>`).join('')}</select>`}else if(f.type==='checkbox'){control=`<input id="${esc(id)}" type="checkbox" ${v?'checked':''}>`}else if(f.type==='textarea'){control=`<textarea id="${esc(id)}">${esc(v)}</textarea>`}else{control=`<input id="${esc(id)}" type="${f.type==='password'?'password':f.type==='url'?'url':f.type==='number'?'number':'text'}" value="${esc(v)}" ${f.type==='number'?`min="${f.min}" max="${f.max}" step="${f.step}"`:''}>`}return `<div class="field"><label>${esc(f.label)}</label>${control}${f.help?`<small>${esc(f.help)}</small>`:''}</div>`}
function openSpecialized(id,serverId='',refreshPage=true){const integ=state.integrations.find(i=>i.id===id);if(!integ)return;activeIntegration=id;activeIntegrationServer=serverId||'';if(refreshPage)navigate('specialized');const matches=state.servers.filter(s=>s.specialized_integration_id===id);const choices=state.servers.map(s=>`<option value="${esc(s.id)}" ${s.id===activeIntegrationServer?'selected':''}>${esc(s.name)}${s.specialized_integration_id===id?' · linked':''}</option>`).join('');let selected=state.servers.find(s=>s.id===activeIntegrationServer)||matches[0]||null;if(!activeIntegrationServer&&selected)activeIntegrationServer=selected.id;selected=state.servers.find(s=>s.id===activeIntegrationServer)||null;const settings=selected?.settings?.[id]||{};const forms=(integ.fields||[]).map(f=>fieldHtml(f,settings[f.key]??f.default??'')).join('');const dashboard=integ.dashboard?`<div class="section-head"><div><h2>Integration dashboard</h2><p>Provided by this specialized integration.</p></div><a class="btn small" target="_blank" rel="noopener" href="/specialized/${encodeURIComponent(id)}/dashboard">Open separately ↗</a></div><div class="frame-wrap"><iframe id="extensionFrame" src="/specialized/${encodeURIComponent(id)}/dashboard?server_id=${encodeURIComponent(selected?.id||'')}" title="${esc(integ.name)} dashboard"></iframe></div>`:'';$('specializedDetail').classList.remove('hide');$('specializedDetail').innerHTML=`<div class="panel"><div class="row"><div><div class="eyebrow">SPECIALIZED INTEGRATION</div><h2>${esc(integ.name)}</h2><p>${esc(integ.description)}</p></div><span class="spacer"></span><button class="btn small" onclick="closeSpecialized()">Close</button></div><div class="field"><label>MCP server associated with this integration</label><select id="integrationServer" onchange="selectIntegrationServer('${esc(id)}',this.value)"><option value="">Select a configured MCP server</option>${choices}</select><small>Select a server to attach this integration's settings and backend behavior. The server remains available through General Integrations too.</small></div>${selected?`<div class="row"><span class="status ${selected.registered?'good':'warn'}">${selected.registered?'In LM Studio':'Not registered in LM Studio'}</span><span class="spacer"></span><button class="btn small" onclick="editServer('${esc(selected.id)}')">Server configuration</button></div>`:'<div class="notice">No server selected. Add one in General Integrations, then return here.</div>'}<div class="section-head"><div><h2>Integration settings</h2><p>Controls declared by this integration package.</p></div></div>${forms||'<p class="muted">This integration uses its own dashboard or backend actions and has no generated settings fields.</p>'}${forms?`<div class="row" style="justify-content:flex-end"><button class="btn primary" onclick="saveSpecializedSettings('${esc(id)}','${esc(selected?.id||'')}')" ${selected?'':'disabled'}>Save settings</button></div>`:''}${dashboard}${integ.trusted_code?'<div class="notice warn">This integration contains executable backend code. Only use it if you trust its source.</div>':''}</div>`}
function selectIntegrationServer(id,serverId){activeIntegrationServer=serverId;if(serverId){const server=state.servers.find(s=>s.id===serverId);if(server&&server.specialized_integration_id!==id){if(confirm('Attach this specialized integration to the selected MCP server? This changes only the Manager association.'))api('/api/servers/'+encodeURIComponent(serverId)+'/attach',{method:'POST',body:JSON.stringify({integration_id:id})}).then(refresh).then(()=>openSpecialized(id,serverId,false)).catch(e=>toast(e.message,true));else openSpecialized(id,serverId,false);return}}openSpecialized(id,serverId,false)}
async function saveSpecializedSettings(id,serverId){if(!serverId){toast('Select an MCP server first.',true);return}const integ=state.integrations.find(i=>i.id===id);const settings={};for(const f of integ.fields||[]){const el=$('ext_'+f.key);if(el)settings[f.key]=f.type==='checkbox'?el.checked:f.type==='number'||f.type==='range'?Number(el.value):el.value}try{await api('/api/specialized/'+encodeURIComponent(id)+'/settings',{method:'POST',body:JSON.stringify({server_id:serverId,settings})});await refresh();openSpecialized(id,serverId,false);toast('Specialized settings saved.')}catch(e){toast(e.message,true)}}
async function installExtension(event){const file=event.target.files[0];if(!file)return;if(!confirm('Install this specialized integration package? Packages may contain Python code that runs locally. Continue only if you trust its source.')){event.target.value='';return}try{const bytes=new Uint8Array(await file.arrayBuffer());let binary='';for(let i=0;i<bytes.length;i+=0x8000)binary+=String.fromCharCode(...bytes.subarray(i,i+0x8000));const r=await api('/api/specialized/install',{method:'POST',body:JSON.stringify({archive: btoa(binary)})});await refresh();toast('Installed '+r.name+'.')}catch(e){toast(e.message,true)}event.target.value=''}
async function removeIntegration(id){if(!confirm('Remove this specialized integration package? Linked MCP server configurations will remain, but their specialized UI will no longer be available.'))return;try{await api('/api/specialized/'+encodeURIComponent(id),{method:'DELETE'});activeIntegration=null;activeIntegrationServer='';await refresh();$('specializedDetail').classList.add('hide');toast('Specialized integration removed.')}catch(e){toast(e.message,true)}}
function closeSpecialized(){activeIntegration=null;activeIntegrationServer='';$('specializedDetail').classList.add('hide')}
async function runExtensionAction(id,action,payload={},serverId=''){try{return await api('/api/specialized/'+encodeURIComponent(id)+'/action',{method:'POST',body:JSON.stringify({action,payload,server_id:serverId})})}catch(e){toast(e.message,true);throw e}}
async function fillSettings(){const s=state.settings||{};$('settingConfigPath').value=s.lmstudio_config_path||'';$('settingApiUrl').value=s.lmstudio_api_url||'http://127.0.0.1:1234';$('manifestExample').value=JSON.stringify({id:'example-integration',name:'Example Integration',description:'A short description of what this extension manages.',version:'0.1.0',icon:'puzzle',fields:[{key:'read_limit',label:'Read limit',type:'range',min:50,max:1000,step:50,default:200,suffix:' lines',help:'A setting controlled by this integration.'}],dashboard:'dashboard.html',backend:'plugin.py'},null,2)}
async function saveSettings(){try{await api('/api/settings',{method:'POST',body:JSON.stringify({lmstudio_config_path:$('settingConfigPath').value,lmstudio_api_url:$('settingApiUrl').value})});await refresh();fillSettings();toast('Settings saved.')}catch(e){toast(e.message,true)}}
async function detectLMStudio(){try{await api('/api/settings/defaults',{method:'POST',body:'{}'});await refresh();fillSettings();toast('Default LM Studio locations restored.')}catch(e){toast(e.message,true)}}
async function refreshLogs(){try{const r=await api('/api/logs');$('logList').innerHTML=r.logs.length?r.logs.map(l=>`<div class="log"><time>${esc(l.time)}</time><b>${esc(l.level)}</b><span>${esc(l.message)}</span></div>`).join(''):'<p class="muted">No events yet.</p>'}catch(e){toast(e.message,true)}}
refresh();setInterval(refresh,10000);
</script></body></html>'''


class Handler(BaseHTTPRequestHandler):
    server_version = f"MCPManager/{APP_VERSION}"
    def log_message(self, fmt: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: Any) -> None:
        self._send(status, json.dumps(data, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0"))
        if length > 18 * 1024 * 1024:
            raise ValueError("Request is too large.")
        raw = self.rfile.read(length) if length else b"{}"
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ValueError("Request body must be a JSON object.")
        return value

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        return not origin or origin in {f"http://{HOST}:{PORT}", f"http://localhost:{PORT}"}

    def _error(self, exc: Exception) -> None:
        code = 404 if isinstance(exc, KeyError) else 400
        message = str(exc).strip("'")
        log("ERROR", message)
        self._json(code, {"error": message})

    def do_GET(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        try:
            if path in {"/", "/index.html"}:
                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._json(200, public_state())
            elif path == "/api/logs":
                with LOG_LOCK:
                    self._json(200, {"logs": list(LOGS)})
            elif path == "/api/export":
                cfg = load_config()
                self._json(200, {"mcpServers": {s.get("lmstudio_key", s["id"]): server_to_lmstudio(s) for s in cfg["servers"] if s.get("enabled", True)}})
            else:
                detail_match = re.fullmatch(r"/api/servers/([^/]+)/details", path)
                dashboard_match = re.fullmatch(r"/specialized/([a-zA-Z0-9_-]+)/dashboard", path)
                if detail_match:
                    sid = unquote(detail_match.group(1))
                    server = next((x for x in load_config()["servers"] if x.get("id") == sid), None)
                    if not server:
                        raise KeyError("MCP server not found.")
                    self._json(200, server)
                elif dashboard_match:
                    integration = get_integration(unquote(dashboard_match.group(1)))
                    if not integration or not integration.get("dashboard"):
                        self._json(404, {"error": "This integration has no dashboard file."})
                        return
                    file_path = (Path(integration["folder"]) / integration["dashboard"]).resolve()
                    if Path(integration["folder"]).resolve() not in file_path.parents:
                        self._json(400, {"error": "Invalid dashboard path."})
                        return
                    self._send(200, file_path.read_bytes(), "text/html; charset=utf-8")
                else:
                    self._json(404, {"error": "Not found."})
        except Exception as exc:
            self._error(exc)

    def do_POST(self) -> None:  # noqa: N802
        if not self._origin_ok():
            self._json(403, {"error": "Request origin rejected."})
            return
        path = urlparse(self.path).path
        try:
            payload = self._body()
            if path == "/api/servers":
                cfg = load_config()
                existing_id = clean_id(str(payload.get("id"))) if payload.get("id") else ""
                existing = next((s for s in cfg["servers"] if s.get("id") == existing_id), None) if existing_id else None
                record = validate_server(payload, existing)
                if existing and existing.get("lmstudio_registered") and not bool(payload.get("enabled", True)):
                    remove_server_from_lmstudio(existing_id)
                    record["lmstudio_registered"] = False
                    record["last_applied_fingerprint"] = ""
                    cfg = load_config()
                if existing:
                    cfg["servers"] = [record if s.get("id") == existing_id else s for s in cfg["servers"]]
                else:
                    if any(s.get("id") == record["id"] for s in cfg["servers"]):
                        record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
                        record["lmstudio_key"] = record["id"]
                    cfg["servers"].append(record)
                save_config(cfg)
                log("INFO", f"Saved MCP server definition '{record['name']}'.")
                self._json(200, {"server": {k: v for k, v in record.items() if k not in {"env", "headers", "lmstudio_extra"}}})
                return
            if path == "/api/import-lmstudio":
                self._json(200, {"imported": import_from_lmstudio()})
                return
            if path == "/api/import-json":
                source = payload.get("mcpServers", payload)
                if not isinstance(source, dict):
                    raise ValueError("Import must contain an mcpServers object.")
                cfg = load_config()
                imported = 0
                existing_keys = {s.get("lmstudio_key") for s in cfg["servers"]}
                for key, entry in source.items():
                    if not isinstance(entry, dict) or key in existing_keys:
                        continue
                    if entry.get("url"):
                        definition = {"name": key, "transport": "http", "url": entry["url"], "headers": entry.get("headers", {})}
                    elif entry.get("command"):
                        definition = {"name": key, "transport": "stdio", "command": entry["command"], "args": entry.get("args", []), "env": entry.get("env", {}), "cwd": entry.get("cwd", "")}
                    else:
                        continue
                    record = validate_server(definition)
                    record["lmstudio_key"] = key
                    record["lmstudio_registered"] = False
                    record["lmstudio_extra"] = {k: v for k, v in entry.items() if k not in {"command", "args", "env", "cwd", "url", "headers"}}
                    cfg["servers"].append(record)
                    existing_keys.add(key)
                    imported += 1
                save_config(cfg)
                self._json(200, {"imported": imported})
                return
            if path == "/api/settings":
                cfg = load_config()
                settings = cfg.setdefault("settings", {})
                config_path = str(payload.get("lmstudio_config_path", settings.get("lmstudio_config_path", ""))).strip()
                api_url = str(payload.get("lmstudio_api_url", settings.get("lmstudio_api_url", "http://127.0.0.1:1234"))).strip().rstrip("/")
                if not config_path:
                    raise ValueError("LM Studio configuration path cannot be empty.")
                parsed = urlparse(api_url)
                if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                    raise ValueError("Enter a valid LM Studio API address.")
                settings["lmstudio_config_path"] = str(Path(config_path).expanduser())
                settings["lmstudio_api_url"] = api_url
                save_config(cfg)
                self._json(200, {"settings": settings})
                return
            if path == "/api/settings/defaults":
                cfg = load_config()
                cfg["settings"]["lmstudio_config_path"] = str(DEFAULT_LMSTUDIO_CONFIG)
                cfg["settings"]["lmstudio_api_url"] = "http://127.0.0.1:1234"
                save_config(cfg)
                self._json(200, {"settings": cfg["settings"]})
                return
            match = re.fullmatch(r"/api/servers/([^/]+)/(apply|unregister|test|attach|enabled)", path)
            if match:
                sid, action = unquote(match.group(1)), match.group(2)
                if action == "apply":
                    self._json(200, apply_server_to_lmstudio(sid))
                elif action == "unregister":
                    self._json(200, remove_server_from_lmstudio(sid))
                elif action == "test":
                    self._json(200, test_server(sid))
                elif action == "enabled":
                    enabled = bool(payload.get("enabled", True))
                    cfg = load_config()
                    server = next((s for s in cfg["servers"] if s.get("id") == sid), None)
                    if not server:
                        raise KeyError("MCP server not found.")
                    if not enabled and server.get("lmstudio_registered"):
                        remove_server_from_lmstudio(sid)
                        cfg = load_config()
                        server = next(s for s in cfg["servers"] if s.get("id") == sid)
                    server["enabled"] = enabled
                    save_config(cfg)
                    self._json(200, {"enabled": enabled})
                else:
                    iid = clean_id(str(payload.get("integration_id", "")))
                    if not get_integration(iid):
                        raise KeyError("Specialized integration not found.")
                    cfg = load_config()
                    server = next((s for s in cfg["servers"] if s.get("id") == sid), None)
                    if not server:
                        raise KeyError("MCP server not found.")
                    server["specialized_integration_id"] = iid
                    save_config(cfg)
                    self._json(200, {"attached": iid})
                return
            match = re.fullmatch(r"/api/specialized/([^/]+)/settings", path)
            if match:
                iid = clean_id(unquote(match.group(1)))
                integration = get_integration(iid)
                if not integration:
                    raise KeyError("Specialized integration not found.")
                sid = str(payload.get("server_id", ""))
                cfg = load_config()
                server = next((s for s in cfg["servers"] if s.get("id") == sid), None)
                if not server:
                    raise KeyError("Select a configured MCP server first.")
                allowed = {f["key"] for f in integration["fields"]}
                settings = payload.get("settings", {})
                if not isinstance(settings, dict) or any(k not in allowed for k in settings):
                    raise ValueError("Settings contain fields not declared by this integration.")
                server.setdefault("settings", {})[iid] = settings
                save_config(cfg)
                if integration.get("backend"):
                    try:
                        run_plugin_action(iid, "settings_saved", {"settings": settings}, sid)
                    except Exception as exc:
                        log("ERROR", f"Integration settings were saved, but its settings_saved hook failed: {exc}")
                        raise RuntimeError(f"Settings were saved, but the integration backend reported: {exc}") from exc
                self._json(200, {"settings": settings})
                return
            match = re.fullmatch(r"/api/specialized/([^/]+)/action", path)
            if match:
                iid = clean_id(unquote(match.group(1)))
                result = run_plugin_action(iid, str(payload.get("action", "")), payload.get("payload", {}), payload.get("server_id") or None)
                self._json(200, {"result": result})
                return
            if path == "/api/specialized/install":
                result = install_extension_zip(str(payload.get("archive", "")))
                self._json(200, result)
                return
            self._json(404, {"error": "Not found."})
        except KeyError as exc:
            self._error(exc)
        except Exception as exc:
            self._error(exc)

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._origin_ok():
            self._json(403, {"error": "Request origin rejected."})
            return
        path = urlparse(self.path).path
        try:
            match = re.fullmatch(r"/api/servers/([^/]+)", path)
            if match:
                sid = unquote(match.group(1))
                cfg = load_config()
                before = len(cfg["servers"])
                cfg["servers"] = [s for s in cfg["servers"] if s.get("id") != sid]
                if len(cfg["servers"]) == before:
                    raise KeyError("MCP server not found.")
                save_config(cfg)
                log("INFO", f"Removed '{sid}' from MCP Manager. LM Studio configuration was not changed.")
                self._json(200, {"removed": sid})
                return
            match = re.fullmatch(r"/api/specialized/([^/]+)", path)
            if match:
                iid = clean_id(unquote(match.group(1)))
                integration = get_integration(iid)
                if not integration:
                    raise KeyError("Specialized integration not found.")
                if integration["source"] != "installed":
                    raise ValueError("Repository-provided integrations cannot be removed from this screen.")
                folder = Path(integration["folder"]).resolve()
                if USER_EXTENSIONS_DIR.resolve() not in folder.parents:
                    raise ValueError("Refusing to remove an integration outside the user integrations folder.")
                shutil.rmtree(folder)
                PLUGIN_MODULES.pop(iid, None)
                sys.modules.pop(f"mcp_manager_extension_{iid}.plugin", None)
                sys.modules.pop(f"mcp_manager_extension_{iid}", None)
                log("INFO", f"Removed specialized integration '{iid}'.")
                self._json(200, {"removed": iid})
                return
            self._json(404, {"error": "Not found."})
        except Exception as exc:
            self._error(exc)


def main() -> None:
    ensure_storage()
    httpd = ThreadingHTTPServer((HOST, PORT), Handler)
    httpd.daemon_threads = True
    log("INFO", f"{APP_NAME} {APP_VERSION} started at http://{HOST}:{PORT}")
    print(f"{APP_NAME} {APP_VERSION}")
    print(f"Dashboard: http://{HOST}:{PORT}")
    print(f"Manager data: {DATA_DIR}")
    print(f"LM Studio config: {lmstudio_config_path()}")
    print("Press Ctrl+C to stop MCP Manager.")
    try:
        threading.Timer(0.8, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\nShutting down MCP Manager...")
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    main()
