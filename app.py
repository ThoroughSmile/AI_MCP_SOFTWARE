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
import math
import os
import queue
import re
import shutil
import stat
import subprocess
import sys
import threading
import time
import types
import uuid
import venv
import webbrowser
import zipfile
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path, PurePosixPath
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, unquote, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener, urlopen

APP_NAME = "UNIFIED PROJECT — Manager"
APP_VERSION = "1.0.0"
MCP_PROTOCOL_VERSION = "2025-11-25"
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
        "lmstudio_executable": "",
    },
}
CONFIG_LOCK = threading.RLock()
LOG_LOCK = threading.RLock()
LOGS: deque[dict[str, str]] = deque(maxlen=400)
PLUGIN_MODULES: dict[str, Any] = {}


MEMORY_BRIDGE_SCRIPT = r'''
import path from 'node:path';
import { pathToFileURL } from 'node:url';

async function readInput() {
  const chunks = [];
  for await (const chunk of process.stdin) chunks.push(chunk);
  const raw = Buffer.concat(chunks).toString('utf8').trim();
  return raw ? JSON.parse(raw) : {};
}

async function main() {
  const [storePath, action] = process.argv.slice(1);
  if (!storePath || !action) throw new Error('Memory bridge arguments are incomplete.');
  const payload = await readInput();
  const store = await import(pathToFileURL(path.resolve(storePath)).href);
  let result;
  switch (action) {
    case 'state': result = store.initializeAndGetState(); break;
    case 'memories': result = { fileName: payload.fileName, memories: store.listMemories(payload.fileName) }; break;
    case 'active': result = store.setActiveMemoryFile(payload.fileName); break;
    case 'create_file': result = store.createMemoryFile(payload.label); break;
    case 'save': result = store.saveMemory(payload); break;
    case 'delete': result = store.deleteMemory(payload.fileName, payload.id); break;
    case 'copy': result = store.copyMemories(payload.sourceFileName, payload.targetFileName, payload.ids); break;
    default: throw new Error('Unsupported memory operation.');
  }
  process.stdout.write(JSON.stringify({ ok: true, result }) + '\n');
}
main().catch((error) => {
  process.stdout.write(JSON.stringify({ ok: false, error: error.message || String(error) }) + '\n');
  process.exitCode = 1;
});
'''



def redact_sensitive_text(value: Any) -> str:
    """Mask common credential formats before diagnostic text reaches the dashboard."""
    message = str(value)
    patterns = (
        (r"(?i)\bBearer\s+[^\s\"',;]+", "Bearer [REDACTED]"),
        (
            r"(?i)\b(authorization|proxy-authorization|x-api-key|cookie|set-cookie|api[_-]?key|api[_-]?token|access[_-]?token|refresh[_-]?token|client[_-]?secret|token|password|passwd|secret)(\s*[:=]\s*)(?:(?:Bearer|Basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;&}]+)",
            r"\1\2[REDACTED]",
        ),
        (r"(?i)(https?://)[^/\s:@]+:[^@\s/]+@", r"\1[REDACTED]@"),
        (
            r"(?i)(--(?:api[_-]?key|api[_-]?token|auth[_-]?token|access[_-]?token|refresh[_-]?token|token|password|secret)(?:=|\s+))[^\s]+",
            r"\1[REDACTED]",
        ),
    )
    for pattern, replacement in patterns:
        message = re.sub(pattern, replacement, message)
    return message

def log(level: str, message: str) -> None:
    with LOG_LOCK:
        LOGS.appendleft({
            "time": time.strftime("%H:%M:%S"),
            "level": level.upper(),
            "message": redact_sensitive_text(message)[:1000],
        })


def build_process_args(argv: list[str]) -> list[str] | str:
    """Build a launch command, handling Windows batch wrappers without losing quotes.

    Windows .cmd/.bat files must be started through cmd.exe. With /s /c, the
    command string itself needs an outer quote pair in addition to the quotes
    list2cmdline adds around executable paths containing spaces.
    """
    if os.name != "nt" or not argv or Path(argv[0]).suffix.lower() not in {".cmd", ".bat"}:
        return argv
    comspec = os.environ.get("COMSPEC", "cmd.exe")
    command = subprocess.list2cmdline(argv)
    return f'"{comspec}" /d /s /c "{command}"'


def assert_real_directory(path: Path, label: str, *, create: bool = False) -> None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            raise
        path.mkdir(parents=True, exist_ok=True)
        info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"{label} must be a real directory, not a symbolic link or file.")


def assert_regular_file(path: Path, label: str, *, max_size: int | None = None) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise ValueError(f"{label} must be a regular file, not a symbolic link or directory.")
    if max_size is not None and info.st_size > max_size:
        raise ValueError(f"{label} exceeds the {max_size // (1024 * 1024)} MB size limit.")
    return True


def set_private_permissions(path: Path, mode: int) -> None:
    """Restrict local data permissions on POSIX; Windows uses inherited user ACLs."""
    if os.name != "nt":
        path.chmod(mode)


def ensure_storage() -> None:
    assert_real_directory(DATA_DIR, "MCP Manager data directory", create=True)
    set_private_permissions(DATA_DIR, 0o700)
    assert_real_directory(USER_EXTENSIONS_DIR, "Specialized integration install directory", create=True)
    set_private_permissions(USER_EXTENSIONS_DIR, 0o700)
    if not assert_regular_file(CONFIG_PATH, "MCP Manager configuration file", max_size=4 * 1024 * 1024):
        try:
            with CONFIG_PATH.open("x", encoding="utf-8") as config_file:
                json.dump(DEFAULT_CONFIG, config_file, indent=2)
                config_file.write("\n")
        except FileExistsError:
            assert_regular_file(CONFIG_PATH, "MCP Manager configuration file")
    set_private_permissions(CONFIG_PATH, 0o600)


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
    temporary = path.with_name(
        f".{path.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex}.tmp"
    )
    try:
        temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        if path == CONFIG_PATH:
            set_private_permissions(temporary, 0o600)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)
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
            server.setdefault("tools", [])
            server.setdefault("disabled_tools", [])
            server.setdefault("lmstudio_key", server.get("id", ""))
            server.setdefault("lmstudio_registered", False)

            # Migrate simple npm scripts such as "node server.mjs" to direct
            # Node launch on Windows. This avoids npm.cmd during MCP handshakes.
            if os.name == "nt":
                command_name = Path(str(server.get("command", ""))).name.casefold()
                args = server.get("args", [])
                cwd_value = str(server.get("cwd", "")).strip()
                if command_name in {"npm", "npm.cmd"} and isinstance(args, list) and len(args) == 2 and args[0] == "run" and cwd_value:
                    try:
                        project_dir = Path(cwd_value).expanduser()
                        package_path = project_dir / "package.json"
                        package = json.loads(package_path.read_text(encoding="utf-8")) if package_path.is_file() else {}
                        scripts = package.get("scripts", {}) if isinstance(package, dict) else {}
                        script = scripts.get(str(args[1]), "") if isinstance(scripts, dict) else ""
                        direct_node = re.fullmatch(r"""\s*node(?:\.exe)?\s+(['"]?)([^'"\s]+)\1\s*""", script.strip(), re.IGNORECASE) if isinstance(script, str) else None
                        if direct_node and (project_dir / direct_node.group(2)).is_file():
                            server["command"] = "node"
                            server["args"] = [direct_node.group(2)]
                            changed = True
                            log("INFO", f"Migrated '{server.get('name', server.get('id', 'MCP'))}' from npm to direct Node launch.")
                    except (OSError, ValueError, json.JSONDecodeError):
                        pass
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
        ensure_storage()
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
    default_value = field.get("default", "")
    if ftype in {"number", "range"}:
        if default_value not in (None, ""):
            try:
                default_value = float(default_value)
                if not math.isfinite(default_value):
                    default_value = ""
            except (TypeError, ValueError):
                default_value = ""
        else:
            default_value = ""
    else:
        default_value = "" if default_value is None else str(default_value)[:2_000]

    out = {
        "key": key,
        "label": str(field.get("label", key))[:100],
        "type": ftype,
        "default": default_value,
        "help": str(field.get("help", ""))[:500],
    }
    if ftype in {"number", "range"}:
        for name, default in (("min", 0), ("max", 100), ("step", 1)):
            try:
                numeric = float(field.get(name, default))
                out[name] = numeric if math.isfinite(numeric) else float(default)
            except (TypeError, ValueError):
                out[name] = float(default)
        if out["min"] > out["max"]:
            out["min"], out["max"] = 0.0, 100.0
        if out["step"] <= 0:
            out["step"] = 1.0
        out["suffix"] = str(field.get("suffix", ""))[:30]
    if ftype == "select":
        opts = field.get("options", [])
        out["options"] = [str(v)[:100] for v in opts[:50]] if isinstance(opts, list) else []
    return out


WINDOWS_RESERVED_PATH_NAMES = {
    "CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$", "CLOCK$",
}


def is_portable_path_component(part: str) -> bool:
    """Reject names that Windows cannot represent consistently."""
    if not part or part.endswith((".", " ")):
        return False
    if any(ord(char) < 32 or char in '<>:"|?*' for char in part):
        return False
    stem = part.split(".", 1)[0].rstrip(" .").upper()
    if stem in WINDOWS_RESERVED_PATH_NAMES or re.fullmatch(r"(?:COM|LPT)[1-9¹²³]", stem):
        return False
    try:
        component_length = len(part.encode("utf-16-le")) // 2
    except UnicodeEncodeError:
        return False
    return component_length <= 240

def safe_relative_path(value: Any) -> Path | None:
    """Normalize a portable manifest-relative path and reject traversal/absolute paths."""
    raw = str(value or "").strip().replace("\\", "/")
    if not raw:
        return None
    parsed = PurePosixPath(raw)
    if (
        parsed.is_absolute()
        or ".." in parsed.parts
        or not parsed.parts
        or any(not is_portable_path_component(part) for part in parsed.parts)
    ):
        return None
    return Path(*parsed.parts)

def extension_directories() -> list[Path]:
    return [LOCAL_EXTENSIONS_DIR, USER_EXTENSIONS_DIR]


def ensure_real_extension_root() -> None:
    assert_real_directory(DATA_DIR, "MCP Manager data directory")
    assert_real_directory(USER_EXTENSIONS_DIR, "Specialized integration install directory", create=True)


def safe_extension_file(folder: Path, relative_path: Path | None) -> Path | None:
    """Return a referenced regular file only when no package path component is a symlink."""
    if relative_path is None:
        return None
    try:
        folder_info = folder.lstat()
        if stat.S_ISLNK(folder_info.st_mode) or not stat.S_ISDIR(folder_info.st_mode):
            return None
        candidate = folder
        for index, part in enumerate(relative_path.parts):
            candidate = candidate / part
            info = candidate.lstat()
            if stat.S_ISLNK(info.st_mode):
                return None
            if index < len(relative_path.parts) - 1:
                if not stat.S_ISDIR(info.st_mode):
                    return None
            elif not stat.S_ISREG(info.st_mode):
                return None
        return candidate
    except OSError:
        return None


def integrations_catalog() -> list[dict[str, Any]]:
    found: dict[str, dict[str, Any]] = {}
    for root in extension_directories():
        try:
            root_info = root.lstat()
            if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
                continue
        except OSError:
            continue
        for folder in root.iterdir():
            try:
                folder_info = folder.lstat()
                if stat.S_ISLNK(folder_info.st_mode) or not stat.S_ISDIR(folder_info.st_mode):
                    continue
            except OSError:
                continue
            manifest_path = safe_extension_file(folder, Path("manifest.json"))
            if manifest_path is None:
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
                dashboard_file = safe_extension_file(folder, dashboard_path)
                backend_file = safe_extension_file(folder, backend_path) if backend_path and str(backend_path).lower().endswith(".py") else None
                dashboard = str(dashboard_path) if dashboard_file else ""
                backend = str(backend_path) if backend_file else ""
                found[iid] = {
                    "id": iid,
                    "name": str(manifest.get("name", iid))[:100],
                    "description": str(manifest.get("description", "Specialized MCP integration."))[:400],
                    "version": str(manifest.get("version", "0.1.0"))[:30],
                    "icon": str(manifest.get("icon", "puzzle"))[:30],
                    "fields": normalized,
                    "dashboard": dashboard,
                    "backend": backend,
                    "folder": str(folder),
                    "source": "local" if root == LOCAL_EXTENSIONS_DIR else "installed",
                    "trusted_code": bool(backend),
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
        "tools": (existing or {}).get("tools", []),
        "disabled_tools": (existing or {}).get("disabled_tools", []),
        "manager_proxy": bool((existing or {}).get("manager_proxy", False)),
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
        if parsed.scheme not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            raise ValueError("Enter a valid http:// or https:// MCP endpoint URL.")
        if parsed.username is not None or parsed.password is not None:
            raise ValueError("Do not put credentials in the MCP URL. Use the Sign-in token field instead.")
        try:
            parsed.port
        except ValueError as exc:
            raise ValueError("The MCP endpoint URL contains an invalid port.") from exc
        if (
            parsed.scheme == "http"
            and parsed.hostname.casefold() not in {"localhost", "127.0.0.1", "::1"}
            and headers
        ):
            raise ValueError("Remote MCP credentials and custom headers require HTTPS. Plain HTTP is only allowed with loopback endpoints.")
        record.update({
            "url": url,
            "headers": {str(k): str(v) for k, v in headers.items()},
        })
    if existing:
        # Preserve any LM Studio-specific properties we imported but do not edit.
        record["lmstudio_extra"] = existing.get("lmstudio_extra", {})
    return record


def public_server_record(server: dict[str, Any]) -> dict[str, Any]:
    """Return only the server metadata required by the local dashboard."""
    allowed = (
        "id", "name", "transport", "enabled", "specialized_integration_id",
        "last_test_tool_count",
    )
    result = {key: server[key] for key in allowed if key in server}
    tools = server.get("tools", [])
    result["tools"] = [
        {
            "name": str(tool.get("name", ""))[:160],
            "description": str(tool.get("description", ""))[:1000],
        }
        for tool in tools
        if isinstance(tool, dict) and str(tool.get("name", "")).strip()
    ] if isinstance(tools, list) else []
    disabled = server.get("disabled_tools", [])
    result["disabled_tools"] = [
        str(name)[:160] for name in disabled if isinstance(name, str) and name
    ] if isinstance(disabled, list) else []
    result["has_env"] = bool(server.get("env"))
    result["has_headers"] = bool(server.get("headers"))
    result["registered"] = bool(server.get("lmstudio_registered"))
    result["tool_controls"] = server.get("transport") == "stdio"
    workspace_controls = unified_workspace_controls(server)
    if workspace_controls:
        result["workspace_controls"] = workspace_controls
    return result


def server_to_lmstudio(server: dict[str, Any]) -> dict[str, Any]:
    """Build the LM Studio entry, using a tiny local proxy only when tool filters are set."""
    if server.get("transport") == "http":
        entry: dict[str, Any] = {"url": server["url"]}
        if server.get("headers"):
            entry["headers"] = server["headers"]
    elif server.get("disabled_tools") or server.get("manager_proxy"):
        # Use the local proxy for tool filtering and Windows .cmd launch compatibility.
        entry = {
            "command": sys.executable,
            "args": [str(Path(__file__).resolve()), "--mcp-proxy", str(server["id"])],
            "env": {"MCP_MANAGER_HOME": str(DATA_DIR)},
            "cwd": str(APP_DIR),
        }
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
    """Temporary stdio MCP client used by the explicit Discover tools action."""

    def __init__(self, definition: dict[str, Any]):
        self.definition = definition
        self.proc: subprocess.Popen[str] | None = None
        self.messages: queue.Queue[dict[str, Any]] = queue.Queue()
        self.stderr: deque[str] = deque(maxlen=40)
        self.stdout_noise: deque[str] = deque(maxlen=30)
        self.stdout_thread: threading.Thread | None = None
        self.stderr_thread: threading.Thread | None = None

    def _redact_diagnostic_text(self, value: str) -> str:
        sensitive_key = re.compile(
            r"(?:token|secret|password|credential|authorization|api[-_]?key|access[_-]?key|cookie|auth)",
            re.IGNORECASE,
        )
        secrets: set[str] = set()
        env = self.definition.get("env", {})
        if isinstance(env, dict):
            for key, raw_value in env.items():
                if sensitive_key.search(str(key)):
                    secret = str(raw_value)
                    if secret:
                        secrets.add(secret)
                        if secret.split():
                            secrets.add(secret.split()[-1])
        args = [str(item) for item in (self.definition.get("args") or [])]
        for index, argument in enumerate(args):
            key, separator, inline_value = argument.partition("=")
            if sensitive_key.search(key):
                secret = inline_value if separator else (args[index + 1] if index + 1 < len(args) else "")
                if secret:
                    secrets.add(secret)
                    if secret.split():
                        secrets.add(secret.split()[-1])
            header_value = re.search(
                r"(?:authorization|cookie|token|api[-_]?key)\s*[:=]\s*(?:Bearer\s+)?([^\s,;]+)",
                argument,
                re.IGNORECASE,
            )
            if header_value:
                secrets.add(header_value.group(1))
        redacted = str(value)
        for secret in sorted(secrets, key=len, reverse=True):
            redacted = redacted.replace(secret, "[redacted]")
        return redacted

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
                else:
                    self.stdout_noise.append(raw[:300])
            except json.JSONDecodeError:
                self.stdout_noise.append(raw[:300])
                log("WARNING", f"MCP test wrote non-protocol text to stdout: {self._redact_diagnostic_text(raw[:200])}")

    def _stderr(self) -> None:
        assert self.proc and self.proc.stderr
        for line in iter(self.proc.stderr.readline, ""):
            clean = line.rstrip()
            if clean:
                self.stderr.append(clean[:1000])

    def _diagnostic_tail(self) -> str:
        """Return bounded child output useful for explaining a failed probe."""
        if self.proc and self.proc.poll() is not None:
            for thread in (self.stdout_thread, self.stderr_thread):
                if thread:
                    thread.join(timeout=0.5)
        sections = []
        stderr_lines = [self._redact_diagnostic_text(line) for line in list(self.stderr)[-15:]]
        stdout_lines = [self._redact_diagnostic_text(line) for line in list(self.stdout_noise)[-10:]]
        if stderr_lines:
            sections.append("stderr:\n" + "\n".join(stderr_lines))
        if stdout_lines:
            sections.append("non-protocol stdout:\n" + "\n".join(stdout_lines))
        return "\n\n".join(sections) or "No stderr or non-protocol stdout was captured."

    def _process_exit_error(self, method: str) -> str:
        exit_code = self.proc.poll() if self.proc else "unknown"
        raw_command = str(self.definition.get("command", "")).strip()
        command = Path(raw_command).name if raw_command else "configured command"
        message = (
            f"The MCP command '{command}' exited with code {exit_code} while waiting for {method}.\n"
            f"{self._diagnostic_tail()}"
        )
        log("ERROR", message)
        return message[:5000]

    def _send(self, message: dict[str, Any]) -> None:
        if self.proc is None or self.proc.poll() is not None:
            method = str(message.get("method", "the next MCP request"))
            raise RuntimeError(self._process_exit_error(method))
        if self.proc.stdin is None:
            raise RuntimeError("The MCP process has no writable standard input.")
        try:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.proc.stdin.flush()
        except (BrokenPipeError, OSError) as exc:
            method = str(message.get("method", "the next MCP request"))
            detail = self._diagnostic_tail()
            raise RuntimeError(f"The MCP process closed its input while sending {method}.\n{detail}") from exc

    def _request(
        self,
        request_id: int,
        method: str,
        params: dict[str, Any] | None = None,
        timeout: float = 12,
    ) -> dict[str, Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        self._send(message)
        deadline = time.monotonic() + timeout

        while time.monotonic() < deadline:
            remaining = deadline - time.monotonic()
            try:
                reply = self.messages.get(timeout=min(0.2, max(0.02, remaining)))
            except queue.Empty:
                if self.proc is not None and self.proc.poll() is not None:
                    # Let the reader drain a final response already written before exit.
                    if self.stdout_thread:
                        self.stdout_thread.join(timeout=0.5)
                    try:
                        reply = self.messages.get_nowait()
                    except queue.Empty:
                        raise RuntimeError(self._process_exit_error(method))
                else:
                    continue

            if reply.get("id") != request_id:
                continue
            if reply.get("jsonrpc") != "2.0":
                raise RuntimeError(f"The MCP returned an invalid JSON-RPC response to {method}.")
            if "error" in reply:
                error = reply.get("error")
                if isinstance(error, dict):
                    detail = str(error.get("message", error))
                    code = error.get("code")
                    if code is not None:
                        detail = f"JSON-RPC error {code}: {detail}"
                else:
                    detail = str(error)
                detail = self._redact_diagnostic_text(detail)
                diagnostics = self._diagnostic_tail()
                raise RuntimeError(f"MCP request {method} failed: {detail}\n{diagnostics}")
            result = reply.get("result")
            if not isinstance(result, dict):
                raise RuntimeError(f"The MCP returned an invalid result for {method}: expected a JSON object.")
            return result

        raise TimeoutError(f"Timed out waiting for {method} after {timeout:g} seconds.\n{self._diagnostic_tail()}")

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
        popen_args = build_process_args(argv)

        try:
            self.proc = subprocess.Popen(
                popen_args,
                cwd=cwd,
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
            raise RuntimeError(f"Could not launch MCP command '{command}': {exc}") from exc

        self.stdout_thread = threading.Thread(target=self._stdout, daemon=True, name="mcp-probe-stdout")
        self.stderr_thread = threading.Thread(target=self._stderr, daemon=True, name="mcp-probe-stderr")
        self.stdout_thread.start()
        self.stderr_thread.start()

        try:
            self._request(1, "initialize", {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "mcp-manager-test", "version": APP_VERSION},
            })
            self._send({"jsonrpc": "2.0", "method": "notifications/initialized"})

            discovered: list[dict[str, Any]] = []
            cursor: str | None = None
            seen_cursors: set[str] = set()
            request_id = 2
            for _ in range(100):
                params = {"cursor": cursor} if cursor else {}
                result = self._request(request_id, "tools/list", params)
                page = result.get("tools", [])
                if not isinstance(page, list):
                    raise RuntimeError("The MCP returned an invalid tools/list response: 'tools' must be an array.")
                discovered.extend(tool for tool in page if isinstance(tool, dict))
                next_cursor = result.get("nextCursor")
                if not next_cursor:
                    return discovered
                cursor = str(next_cursor)
                if cursor in seen_cursors:
                    raise RuntimeError("The MCP repeated a tools/list cursor; discovery was stopped to prevent an infinite loop.")
                seen_cursors.add(cursor)
                request_id += 1

            raise RuntimeError("The MCP returned too many tools/list pages; discovery was stopped after 100 pages.")
        finally:
            self.stop()

    def stop(self) -> None:
        process = self.proc
        if process is None:
            return
        try:
            if process.poll() is None:
                try:
                    if process.stdin:
                        process.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/exit"}) + "\n")
                        process.stdin.flush()
                        process.stdin.close()
                except (BrokenPipeError, OSError):
                    pass
                try:
                    process.wait(timeout=1.5)
                except subprocess.TimeoutExpired:
                    process.terminate()
                    try:
                        process.wait(timeout=1.5)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait(timeout=1.5)
        finally:
            for thread in (self.stdout_thread, self.stderr_thread):
                if thread and thread.is_alive():
                    thread.join(timeout=1.0)
            for stream in (process.stdin, process.stdout, process.stderr):
                try:
                    if stream and not stream.closed:
                        stream.close()
                except OSError:
                    pass
            self.proc = None



class RejectRemoteRedirects(HTTPRedirectHandler):
    """Refuse redirects so configured MCP credentials are never forwarded elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


class MCPHTTPProbe:
    """Temporary Streamable HTTP MCP client used to verify and discover remote tools."""

    MAX_RESPONSE_BYTES = 2 * 1024 * 1024

    def __init__(self, definition: dict[str, Any]):
        self.definition = definition
        self.url = str(definition.get("url", "")).strip()
        self.headers = {
            str(key): str(value)
            for key, value in (definition.get("headers") or {}).items()
        }
        self.session_id: str | None = None
        self.protocol_version = MCP_PROTOCOL_VERSION

    def _redact_secrets(self, value: str) -> str:
        redacted = str(value)
        secrets = [str(secret) for secret in self.headers.values() if str(secret)]
        sensitive_key = re.compile(
            r"(?:token|secret|password|credential|authorization|api[-_]?key|access[_-]?key|cookie|auth)",
            re.IGNORECASE,
        )
        for key, values in parse_qs(urlparse(self.url).query, keep_blank_values=True).items():
            if sensitive_key.search(key):
                secrets.extend(secret for secret in values if secret)
        expanded: set[str] = set()
        for secret in secrets:
            expanded.add(secret)
            parts = secret.split()
            if len(parts) > 1:
                expanded.add(parts[-1])
            for segment in re.split(r"[;,\s]+", secret):
                if segment:
                    expanded.add(segment)
                    if "=" in segment:
                        expanded.add(segment.split("=", 1)[1])
        for secret in sorted(expanded, key=len, reverse=True):
            if secret:
                redacted = redacted.replace(secret, "[redacted]")
        return redacted

    def _decode_messages(
        self,
        body: bytes,
        content_type: str,
        request_id: int,
    ) -> dict[str, Any]:
        try:
            text_body = body.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RuntimeError("The remote MCP returned a response that was not valid UTF-8.") from exc

        candidates: list[Any] = []
        if "text/event-stream" in content_type.casefold():
            event_data: list[str] = []
            for line in text_body.splitlines() + [""]:
                if line.startswith("data:"):
                    event_data.append(line[5:].lstrip())
                elif not line and event_data:
                    payload = "\n".join(event_data)
                    event_data.clear()
                    if payload and payload != "[DONE]":
                        try:
                            candidates.append(json.loads(payload))
                        except json.JSONDecodeError as exc:
                            raise RuntimeError("The remote MCP sent invalid JSON in its event stream.") from exc
        else:
            try:
                candidates.append(json.loads(text_body))
            except json.JSONDecodeError as exc:
                raise RuntimeError(
                    "The remote endpoint did not return a JSON-RPC response. "
                    "Check that the address is a Streamable HTTP MCP endpoint."
                ) from exc

        for candidate in candidates:
            items = candidate if isinstance(candidate, list) else [candidate]
            for item in items:
                if isinstance(item, dict) and item.get("id") == request_id:
                    if item.get("jsonrpc") != "2.0":
                        raise RuntimeError("The remote MCP returned an invalid JSON-RPC response.")
                    if "error" in item:
                        error = item.get("error")
                        if isinstance(error, dict):
                            code = error.get("code")
                            message = str(error.get("message", "Unknown MCP error"))
                            detail = f"JSON-RPC error {code}: {message}" if code is not None else message
                        else:
                            detail = str(error)
                        raise RuntimeError(f"Remote MCP request failed: {self._redact_secrets(detail)}")
                    result = item.get("result")
                    if not isinstance(result, dict):
                        raise RuntimeError("The remote MCP returned an invalid result object.")
                    return result

        raise RuntimeError(
            f"The remote MCP response did not contain the expected JSON-RPC response (id {request_id})."
        )

    def _post(
        self,
        message: dict[str, Any],
        request_id: int | None,
        *,
        initialize: bool = False,
    ) -> tuple[dict[str, Any] | None, Any]:
        headers = dict(self.headers)
        headers.update({
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        })
        if not initialize:
            headers["MCP-Protocol-Version"] = self.protocol_version
            if self.session_id:
                headers["MCP-Session-Id"] = self.session_id

        request = Request(
            self.url,
            data=json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with build_opener(RejectRemoteRedirects).open(request, timeout=12) as response:
                status = response.status
                body = response.read(self.MAX_RESPONSE_BYTES + 1)
                response_headers = response.headers
        except HTTPError as exc:
            # Never include a remote response body in diagnostics: servers may echo
            # Authorization, Cookie, or API-key values from the request.
            raise RuntimeError(f"Remote MCP returned HTTP {exc.code}.") from exc
        except (URLError, TimeoutError, OSError) as exc:
            # URL query strings may themselves contain credentials; don't echo the
            # underlying exception text, which can include the full request URL.
            raise RuntimeError(
                f"Could not complete an MCP request to the remote endpoint ({type(exc).__name__})."
            ) from exc

        if len(body) > self.MAX_RESPONSE_BYTES:
            raise RuntimeError("The remote MCP response exceeded the 2 MB safety limit.")
        if status < 200 or status >= 300:
            raise RuntimeError(f"Remote MCP returned unexpected HTTP status {status}.")

        if request_id is None:
            if body.strip():
                # A notification should not produce a JSON-RPC response.
                raise RuntimeError("The remote MCP returned a body for notifications/initialized.")
            return None, response_headers

        content_type = response_headers.get("Content-Type", "")
        result = self._decode_messages(body, content_type, request_id)
        return result, response_headers

    def _request(self, request_id: int, method: str, params: dict[str, Any] | None = None) -> tuple[dict[str, Any], Any]:
        message: dict[str, Any] = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        result, headers = self._post(message, request_id, initialize=(method == "initialize"))
        assert isinstance(result, dict)
        return result, headers

    def run(self) -> list[dict[str, Any]]:
        if not self.url:
            raise ValueError("No remote MCP URL is configured.")

        discovered: list[dict[str, Any]] = []
        try:
            initialized, response_headers = self._request(1, "initialize", {
                "protocolVersion": MCP_PROTOCOL_VERSION,
                "capabilities": {},
                "clientInfo": {"name": "mcp-manager-test", "version": APP_VERSION},
            })
            negotiated = str(initialized.get("protocolVersion", "")).strip()
            if not negotiated:
                raise RuntimeError("The remote MCP initialize response did not include a protocolVersion.")
            self.protocol_version = negotiated
            self.session_id = response_headers.get("Mcp-Session-Id")

            self._post(
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                None,
            )

            cursor: str | None = None
            seen_cursors: set[str] = set()
            for request_id in range(2, 102):
                params = {"cursor": cursor} if cursor else {}
                result, _ = self._request(request_id, "tools/list", params)
                page = result.get("tools", [])
                if not isinstance(page, list):
                    raise RuntimeError("The remote MCP returned an invalid tools/list response: 'tools' must be an array.")
                discovered.extend(tool for tool in page if isinstance(tool, dict))
                next_cursor = result.get("nextCursor")
                if not next_cursor:
                    return discovered
                cursor = str(next_cursor)
                if cursor in seen_cursors:
                    raise RuntimeError("The remote MCP repeated a tools/list cursor; discovery stopped to prevent an infinite loop.")
                seen_cursors.add(cursor)

            raise RuntimeError("The remote MCP returned too many tools/list pages; discovery stopped after 100 pages.")
        finally:
            self._close_session()

    def _close_session(self) -> None:
        if not self.session_id:
            return
        headers = dict(self.headers)
        headers.update({
            "MCP-Protocol-Version": self.protocol_version,
            "MCP-Session-Id": self.session_id,
            "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        })
        request = Request(self.url, headers=headers, method="DELETE")
        try:
            with build_opener(RejectRemoteRedirects).open(request, timeout=2):
                pass
        except (HTTPError, URLError, TimeoutError, OSError):
            # Session termination is best-effort; some MCP servers do not support DELETE.
            pass


def test_server(server_id: str) -> dict[str, Any]:
    config = load_config()
    server = next((s for s in config["servers"] if s.get("id") == server_id), None)
    if not server:
        raise KeyError("MCP server not found.")
    remote = server.get("transport") == "http"
    remote_probe = MCPHTTPProbe(server) if remote else None
    local_probe = MCPProbe(server) if not remote else None
    active_probe = remote_probe or local_probe
    raw_tools = active_probe.run()
    tools = []
    for tool in raw_tools:
        if isinstance(tool, dict) and str(tool.get("name", "")).strip():
            name = str(tool["name"])
            description = str(tool.get("description", ""))
            if remote_probe:
                name = remote_probe._redact_secrets(name)
                description = remote_probe._redact_secrets(description)
            elif local_probe:
                name = local_probe._redact_diagnostic_text(name)
                description = local_probe._redact_diagnostic_text(description)
            tools.append({"name": name[:160], "description": description[:1000]})
    config = load_config()
    for item in config["servers"]:
        if item.get("id") == server_id:
            item["last_tested"] = time.strftime("%Y-%m-%d %H:%M:%S")
            item["last_test_tool_count"] = len(tools)
            item["tools"] = tools
            if not remote:
                # Keep disabled entries only for tools that still exist.
                known = {tool["name"] for tool in tools}
                item["disabled_tools"] = [name for name in item.get("disabled_tools", []) if name in known]
            break
    save_config(config)
    log("INFO", f"Discovered {len(tools)} tool(s) for '{server['name']}'.")
    if remote:
        return {"ok": True, "message": f"Verified remote MCP and found {len(tools)} available tool(s). LM Studio still manages remote tool selection.", "tools": tools, "tool_controls": False}
    return {"ok": True, "message": f"Found {len(tools)} available tool(s).", "tools": tools, "tool_controls": True}


def _lmstudio_install_candidates() -> list[Path]:
    """Find common LM Studio app locations without requiring the API server to be running."""
    candidates: list[Path] = []
    if os.name == "nt":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        program_files = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        program_files_x86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        candidates.extend([
            local / "Programs" / "LM Studio" / "LM Studio.exe",
            local / "LM Studio" / "LM Studio.exe",
            local / "Programs" / "LM Studio" / "LMStudio.exe",
            program_files / "LM Studio" / "LM Studio.exe",
            program_files_x86 / "LM Studio" / "LM Studio.exe",
        ])
        # Some installers record the actual location in Windows' uninstall registry.
        try:
            import winreg  # type: ignore
            registry_roots = [
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            ]
            for hive, key_path in registry_roots:
                try:
                    with winreg.OpenKey(hive, key_path) as root:
                        count = winreg.QueryInfoKey(root)[0]
                        for index in range(count):
                            try:
                                sub_name = winreg.EnumKey(root, index)
                                with winreg.OpenKey(root, sub_name) as sub:
                                    display = str(winreg.QueryValueEx(sub, "DisplayName")[0])
                                    if "lm studio" not in display.casefold():
                                        continue
                                    for value_name in ("InstallLocation", "DisplayIcon"):
                                        try:
                                            raw = str(winreg.QueryValueEx(sub, value_name)[0]).strip().strip('"')
                                            raw = raw.split(",", 1)[0].strip().strip('"')
                                            if raw:
                                                candidate = Path(raw)
                                                if candidate.is_dir():
                                                    candidates.extend([candidate / "LM Studio.exe", candidate / "LMStudio.exe"])
                                                else:
                                                    candidates.append(candidate)
                                        except OSError:
                                            pass
                            except OSError:
                                continue
                except OSError:
                    continue
        except Exception:
            pass
    elif sys.platform == "darwin":
        candidates.append(Path("/Applications/LM Studio.app/Contents/MacOS/LM Studio"))
        candidates.append(Path.home() / "Applications/LM Studio.app/Contents/MacOS/LM Studio")
    else:
        found = shutil.which("lm-studio") or shutil.which("lmstudio")
        if found:
            candidates.append(Path(found))
    unique: list[Path] = []
    seen: set[str] = set()
    for candidate in candidates:
        try:
            normalized = str(candidate.expanduser())
            key = normalized.casefold() if os.name == "nt" else normalized
            if key not in seen:
                seen.add(key)
                unique.append(Path(normalized))
        except Exception:
            continue
    return unique


def detect_lmstudio_app() -> dict[str, Any]:
    config = load_config()
    saved = str(config.get("settings", {}).get("lmstudio_executable", "")).strip()
    saved_path = Path(saved).expanduser() if saved else None
    executable = saved_path if saved_path and saved_path.is_file() else next((p for p in _lmstudio_install_candidates() if p.is_file()), None)
    running = False
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"], capture_output=True, text=True, timeout=3,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            running = result.returncode == 0 and any(
                name in result.stdout.casefold() for name in ('"lm studio.exe"', '"lmstudio.exe"')
            )
        else:
            result = subprocess.run(["ps", "-A", "-o", "comm="], capture_output=True, text=True, timeout=3)
            running = result.returncode == 0 and any(
                "lm studio" in line.casefold() or "lm-studio" in line.casefold() for line in result.stdout.splitlines()
            )
    except Exception:
        pass
    return {"installed": executable is not None, "running": running, "executable": str(executable) if executable else ""}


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
    app = detect_lmstudio_app()
    api_url = str(load_config().get("settings", {}).get("lmstudio_api_url", "http://127.0.0.1:1234")).rstrip("/")
    api_state = "offline"
    api_message = "The LM Studio API server is not running."
    try:
        with urlopen(Request(api_url + "/api/v1/models", headers={"User-Agent": f"{APP_NAME}/{APP_VERSION}"}), timeout=1.2) as response:
            api_state = "online"
            api_message = "LM Studio's API is ready."
    except HTTPError as exc:
        if exc.code in {401, 403}:
            api_state = "online-auth-required"
            api_message = "LM Studio's API is running."
        else:
            api_message = f"LM Studio API responded with HTTP {exc.code}."
    except Exception:
        pass
    detected = bool(app["installed"] or app["running"] or config_exists or api_state.startswith("online"))
    return {
        "detected": detected,
        "app_installed": app["installed"],
        "app_running": app["running"],
        "executable": app["executable"],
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
    backend_file = safe_extension_file(Path(integration["folder"]), Path(backend))
    if backend_file is None:
        raise ValueError("The integration backend must remain a regular file inside its package.")
    module = PLUGIN_MODULES.get(iid)
    if module is None:
        package_name = f"mcp_manager_extension_{iid}"
        package = types.ModuleType(package_name)
        package.__path__ = [integration["folder"]]
        package.__package__ = package_name
        sys.modules[package_name] = package
        module_name = package_name + ".plugin"
        spec = importlib.util.spec_from_file_location(module_name, backend_file)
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
    ensure_real_extension_root()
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
            entries = archive.infolist()
            if len(entries) > 2_000:
                raise ValueError("Integration packages may contain no more than 2,000 files and folders.")
            total = 0
            seen_paths: set[str] = set()
            for info in entries:
                member = PurePosixPath(info.filename)
                normalized_name = member.as_posix().rstrip("/")
                if (
                    not normalized_name
                    or member.is_absolute()
                    or ".." in member.parts
                    or "\\" in info.filename
                    or "\x00" in info.filename
                    or any(not is_portable_path_component(part) for part in member.parts)
                ):
                    raise ValueError("The integration package contains an unsafe file path or a non-portable name.")
                collision_key = normalized_name.casefold()
                if collision_key in seen_paths:
                    raise ValueError("The integration package contains duplicate or case-colliding file paths.")
                seen_paths.add(collision_key)
                file_type = stat.S_IFMT(info.external_attr >> 16)
                allowed_types = {0, stat.S_IFREG, stat.S_IFDIR}
                if file_type == stat.S_IFLNK or file_type not in allowed_types:
                    raise ValueError("The integration package contains a symbolic link or unsupported file type.")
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
        log("INFO", f"Installed specialized integration package '{iid}'.")
        return {"id": iid, "name": str(manifest["name"]), "backend": bool(backend_path)}
    finally:
        shutil.rmtree(temp, ignore_errors=True)



def choose_mcp_folder(title: str = "Choose the folder containing your MCP") -> str:
    # Reuse one native folder picker for MCP installation and workspace selection.
    picker_script = r'''
import sys
import tkinter as tk
from tkinter import filedialog
root = tk.Tk()
root.withdraw()
try:
    root.attributes("-topmost", True)
except Exception:
    pass
folder = filedialog.askdirectory(title=sys.argv[1])
print(folder or "")
root.destroy()
'''
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        result = subprocess.run(
            [sys.executable, "-c", picker_script, title],
            capture_output=True, text=True, timeout=180, creationflags=flags,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("The folder picker did not finish. Please try again.") from exc
    except Exception as exc:
        raise RuntimeError(f"Could not open the folder picker: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError("The folder picker could not open." + (f" {detail[-300:]}" if detail else ""))
    return result.stdout.strip()



def choose_lmstudio_folder() -> str:
    """Ask the user for the folder that contains the LM Studio application."""
    picker_script = "\n".join([
        "import tkinter as tk",
        "from tkinter import filedialog",
        "root = tk.Tk(); root.withdraw()",
        "selected = filedialog.askdirectory(title='Select the folder containing LM Studio')",
        "print(selected or '')",
        "root.destroy()",
    ])
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    result = subprocess.run([sys.executable, "-c", picker_script], capture_output=True, text=True, timeout=180, creationflags=flags)
    if result.returncode != 0:
        raise RuntimeError("The folder picker could not open.")
    folder = result.stdout.strip()
    if not folder:
        return ""
    root = Path(folder)
    names = ("LM Studio.exe", "LMStudio.exe") if os.name == "nt" else ("LM Studio", "LMStudio")
    executable = next((root / name for name in names if (root / name).is_file()), None)
    if executable is None and sys.platform == "darwin":
        candidates = [root / "LM Studio.app" / "Contents" / "MacOS" / "LM Studio", root / "Contents" / "MacOS" / "LM Studio"]
        executable = next((item for item in candidates if item.is_file()), None)
    if executable is None:
        raise ValueError("Select the folder that directly contains LM Studio.exe (or the LM Studio application on Mac).")
    config = load_config()
    config.setdefault("settings", {})["lmstudio_executable"] = str(executable)
    save_config(config)
    log("INFO", "Connected MCP Manager to the selected LM Studio installation.")
    return str(executable)



def choose_mcp_entry(folder_value: str) -> str:
    folder = Path(folder_value).resolve()
    picker_script = "\n".join([
        "import sys, tkinter as tk",
        "from tkinter import filedialog",
        "root = tk.Tk(); root.withdraw()",
        "selected = filedialog.askopenfilename(title='Choose the file that starts this MCP', initialdir=sys.argv[1], filetypes=[('MCP startup files', '*.py *.js *.mjs *.cjs *.exe *.cmd *.bat *.ps1 *.sh'), ('All files', '*.*')])",
        "print(selected or '')",
        "root.destroy()",
    ])
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    try:
        result = subprocess.run([sys.executable, "-c", picker_script, str(folder)], capture_output=True, text=True, timeout=180, creationflags=flags)
    except Exception as exc:
        raise RuntimeError(f"Could not open the file picker: {exc}") from exc
    if result.returncode != 0:
        detail = (result.stderr or "").strip()
        raise RuntimeError("The file picker could not open." + (f" {detail[-250:]}" if detail else ""))
    return result.stdout.strip()


def inspect_mcp_entry(folder_value: str, entry_value: str) -> dict[str, Any]:
    folder = Path(folder_value).expanduser().resolve()
    entry = Path(entry_value).expanduser().resolve()
    if not folder.is_dir() or folder not in entry.parents or not entry.is_file():
        raise ValueError("Choose a startup file inside the MCP folder you selected.")
    suffix = entry.suffix.lower()
    relative = str(entry.relative_to(folder))
    if suffix == ".py":
        command, args, kind = sys.executable, [relative], "Python MCP"
    elif suffix in {".js", ".mjs", ".cjs"}:
        command, args, kind = "node", [relative], "Node.js MCP"
    elif suffix in {".cmd", ".bat"} and os.name == "nt":
        command, args, kind = os.environ.get("COMSPEC", "cmd.exe"), ["/c", relative], "Local MCP"
    elif suffix == ".ps1" and os.name == "nt":
        command, args, kind = "powershell.exe", ["-NoProfile", "-ExecutionPolicy", "Bypass", "-File", relative], "Local MCP"
    elif suffix == ".sh" and os.name != "nt":
        command, args, kind = "bash", [relative], "Local MCP"
    elif suffix == ".exe":
        command, args, kind = str(entry), [], "Local MCP"
    else:
        raise ValueError("Choose a Python, Node.js, or executable startup file.")
    return {"folder": str(folder), "entry_file": str(entry), "name": folder.name, "transport": "stdio", "command": command, "args": args, "env": {}, "cwd": str(folder), "kind": kind, "launch_label": f"{Path(command).name} {relative}", "detected": True, "setup_hint": ""}

def inspect_mcp_folder(folder_value: str) -> dict[str, Any]:
    # Detect common Node and Python project layouts without asking for JSON.
    folder = Path(folder_value).expanduser().resolve()
    if not folder.is_dir():
        raise ValueError("Choose a folder that exists and contains the MCP files.")

    manifest_path = folder / ".mcp-manager.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            if not isinstance(manifest, dict) or not str(manifest.get("command", "")).strip():
                raise ValueError
            args = manifest.get("args", [])
            env = manifest.get("env", {})
            if not isinstance(args, list) or not isinstance(env, dict):
                raise ValueError
            name = str(manifest.get("name") or folder.name)
            return {
                "folder": str(folder), "name": name, "transport": "stdio",
                "command": str(manifest["command"]), "args": [str(x) for x in args],
                "env": {str(k): str(v) for k, v in env.items()}, "cwd": str(folder),
                "kind": "Local MCP", "launch_label": str(manifest["command"]) + " " + " ".join(str(x) for x in args), "detected": True,
                "setup_hint": "",
            }
        except Exception as exc:
            raise ValueError("This folder has a .mcp-manager.json file, but its setup details are invalid.") from exc

    package_json = folder / "package.json"
    if package_json.is_file():
        try:
            package = json.loads(package_json.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ValueError("The package.json file in this folder could not be read.") from exc
        if not isinstance(package, dict):
            raise ValueError("The package.json file does not contain a valid project description.")
        name = str(package.get("name") or folder.name)
        scripts = package.get("scripts", {}) if isinstance(package.get("scripts", {}), dict) else {}
        start_script_name = "start" if scripts.get("start") else "mcp" if scripts.get("mcp") else ""
        start_script = scripts.get(start_script_name, "") if start_script_name else ""
        main_file = str(package.get("main") or "")
        if isinstance(start_script, str) and start_script.strip():
            deps_missing = not (folder / "node_modules").is_dir() and bool(package.get("dependencies") or package.get("devDependencies"))
            # Launch a simple "node <file>" npm script directly. This avoids the
            # npm.cmd shell-wrapper layer on Windows for common local MCPs.
            direct_node = re.fullmatch(r"""\s*node(?:\.exe)?\s+(['"]?)([^'"\s]+)\1\s*""", start_script.strip(), re.IGNORECASE)
            if direct_node and (folder / direct_node.group(2)).is_file():
                entry_file = direct_node.group(2)
                return {
                    "folder": str(folder), "name": name, "transport": "stdio", "command": "node",
                    "args": [entry_file], "env": {}, "cwd": str(folder), "kind": "Node.js MCP",
                    "launch_label": f"node {entry_file}", "detected": True,
                    "setup_hint": "This MCP may need its Node.js packages installed." if deps_missing else "",
                }
            args = ["run", start_script_name]
            return {
                "folder": str(folder), "name": name, "transport": "stdio", "command": "npm",
                "args": args, "env": {}, "cwd": str(folder), "kind": "Node.js MCP",
                "launch_label": "npm " + " ".join(args), "detected": True,
                "setup_hint": "This MCP may need its Node.js packages installed." if deps_missing else "",
            }
        if main_file and (folder / main_file).is_file():
            return {
                "folder": str(folder), "name": name, "transport": "stdio", "command": "node",
                "args": [main_file], "env": {}, "cwd": str(folder), "kind": "Node.js MCP",
                "launch_label": f"node {main_file}", "detected": True,
                "setup_hint": "This folder may need its Node.js packages installed." if not (folder / "node_modules").is_dir() else "",
            }

    node_candidates = [
        "build/index.js", "dist/index.js", "build/index.mjs", "dist/index.mjs",
        "src/index.js", "src/index.mjs", "server.js", "server.mjs", "index.js", "index.mjs",
    ]
    for relative in node_candidates:
        if (folder / relative).is_file():
            return {
                "folder": str(folder), "name": folder.name, "transport": "stdio", "command": "node",
                "args": [relative], "env": {}, "cwd": str(folder), "kind": "Node.js MCP",
                "launch_label": f"node {relative}", "detected": True,
                "setup_hint": "This folder may need its Node.js packages installed." if not (folder / "node_modules").is_dir() else "",
            }

    python_candidates = ["server.py", "main.py", "src/server.py", "src/main.py", "app.py"]
    for relative in python_candidates:
        if (folder / relative).is_file():
            venv_python = folder / ".venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            command = str(venv_python) if venv_python.is_file() else sys.executable
            has_requirements = (folder / "requirements.txt").is_file()
            return {
                "folder": str(folder), "name": folder.name, "transport": "stdio", "command": command,
                "args": [relative], "env": {}, "cwd": str(folder), "kind": "Python MCP",
                "launch_label": f"{Path(command).name} {relative}", "detected": True,
                "setup_hint": "This folder includes a requirements.txt file. Its Python packages may need installing." if has_requirements and not venv_python.is_file() else "",
            }

    raise ValueError("I couldn't identify how to start an MCP in that folder. Choose the folder that contains its package.json or main server file.")



def _run_setup_command(command: list[str], folder: Path, label: str) -> None:
    try:
        result = subprocess.run(build_process_args(command), cwd=str(folder), capture_output=True, text=True, timeout=600)
    except FileNotFoundError as exc:
        raise RuntimeError(f"{label} is required to prepare this MCP. Install it, then try again.") from exc
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("Setting up this MCP took too long. The folder has been left in place; you can try again.") from exc
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "").strip()
        raise RuntimeError(f"Could not finish setting up this MCP. {detail[-700:]}")


def prepare_mcp_dependencies(info: dict[str, Any]) -> dict[str, Any]:
    """Install common project dependencies once, then return a runnable command."""
    folder = Path(info["folder"])
    if info.get("kind") == "Node.js MCP":
        package_path = folder / "package.json"
        package = json.loads(package_path.read_text(encoding="utf-8")) if package_path.is_file() else {}
        has_dependencies = bool(package.get("dependencies") or package.get("devDependencies"))
        if has_dependencies and not (folder / "node_modules").is_dir():
            npm = shutil.which("npm")
            if not npm:
                raise RuntimeError("Node.js is needed to set up this MCP. Install Node.js, then try again.")
            install_command = [npm, "ci"] if (folder / "package-lock.json").is_file() else [npm, "install"]
            log("INFO", f"Setting up Node.js packages for '{info['name']}'.")
            _run_setup_command(install_command, folder, "npm")
        scripts = package.get("scripts", {}) if isinstance(package.get("scripts", {}), dict) else {}
        start_script = scripts.get("start", "")
        if isinstance(start_script, str) and any(part in start_script for part in ("build/", "dist/")):
            build_script = scripts.get("build")
            if build_script and not (folder / "build").exists() and not (folder / "dist").exists():
                npm = shutil.which("npm")
                if npm:
                    log("INFO", f"Building '{info['name']}'.")
                    _run_setup_command([npm, "run", "build"], folder, "npm")
    elif info.get("kind") == "Python MCP":
        requirements = folder / "requirements.txt"
        if requirements.is_file():
            venv_dir = folder / ".venv"
            python_path = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
            if not python_path.is_file():
                log("INFO", f"Preparing Python environment for '{info['name']}'.")
                try:
                    venv.EnvBuilder(with_pip=True).create(str(venv_dir))
                except Exception as exc:
                    raise RuntimeError(f"Could not prepare a Python environment for this MCP: {exc}") from exc
            log("INFO", f"Installing Python packages for '{info['name']}'.")
            _run_setup_command([str(python_path), "-m", "pip", "install", "-r", str(requirements)], folder, "Python")
            info["command"] = str(python_path)
            info["launch_label"] = f"{python_path.name} {info['args'][0]}"
    info["setup_hint"] = ""
    return info

def add_folder_mcp(folder_value: str, entry_value: str = "") -> dict[str, Any]:
    try:
        info = inspect_mcp_folder(folder_value)
    except ValueError:
        if not entry_value:
            raise
        info = inspect_mcp_entry(folder_value, entry_value)
    info = prepare_mcp_dependencies(info)
    payload = {k: info[k] for k in ("name", "transport", "command", "args", "env", "cwd")}
    record = validate_server(payload)
    config = load_config()
    existing_names = {str(x.get("name", "")).casefold() for x in config["servers"]}
    if record["name"].casefold() in existing_names:
        record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
        record["lmstudio_key"] = record["id"]
    config["servers"].append(record)
    save_config(config)
    registered = False
    registration_message = ""
    try:
        apply_server_to_lmstudio(record["id"])
        registered = True
    except Exception as exc:
        registration_message = str(exc)
        log("WARNING", f"'{record['name']}' was added but not yet linked to LM Studio: {exc}")
    log("INFO", f"Added MCP folder '{info['name']}'.")
    safe_record = public_server_record(record)
    return {
        "server": safe_record, "registered": registered,
        "message": "Added to LM Studio." if registered else "Added to MCP Manager. LM Studio connection needs attention.",
        "registration_message": registration_message, "setup_hint": info.get("setup_hint", ""),
    }


def add_npm_package_mcp(payload: dict[str, Any]) -> dict[str, Any]:
    """Register an npm-hosted MCP through npx without a manual JSON entry."""
    package_spec = str(payload.get("package", "")).strip()
    package_pattern = r"(?:@[A-Za-z0-9._-]+/)?[A-Za-z0-9._-]+(?:@[A-Za-z0-9._-]+)?"
    if not package_spec or not re.fullmatch(package_pattern, package_spec) or ".." in package_spec:
        raise ValueError("Enter a valid npm package name, optionally followed by @version.")
    raw_args = payload.get("args", [])
    if isinstance(raw_args, str):
        raw_args = raw_args.splitlines()
    if not isinstance(raw_args, list) or len(raw_args) > 64:
        raise ValueError("Optional package arguments must be a list of at most 64 entries.")
    package_args = []
    for value in raw_args:
        argument = str(value)
        if "\x00" in argument or len(argument) > 1000:
            raise ValueError("A package argument is invalid or too long.")
        if argument:
            package_args.append(argument)
    default_name = package_spec.split("/")[-1].split("@")[0].replace("-", " ").title()
    name = str(payload.get("name") or default_name).strip()[:100]
    if not name:
        raise ValueError("Give this MCP server a name.")
    if package_spec == "@modelcontextprotocol/server-filesystem":
        node_command = shutil.which("node")
        if not node_command:
            raise ValueError("The official Filesystem MCP requires Node.js 24 or later, but Node.js was not found on PATH.")
        try:
            node_version = subprocess.run(
                [node_command, "--version"], capture_output=True, text=True, timeout=8,
            )
        except Exception as exc:
            raise ValueError(f"Could not check the Node.js version required by the official Filesystem MCP: {exc}") from exc
        version_match = re.search(r"v?(\d+)\.", node_version.stdout.strip())
        if node_version.returncode != 0 or not version_match or int(version_match.group(1)) < 24:
            installed = node_version.stdout.strip() or "unknown"
            raise ValueError(f"The official Filesystem MCP requires Node.js 24 or later. Detected {installed}. Update Node.js before adding this server.")

    npx = shutil.which("npx") or shutil.which("npx.cmd") or "npx"
    record = validate_server({
        "name": name, "transport": "stdio", "command": npx,
        "args": ["--yes", package_spec, *package_args], "env": {}, "cwd": "",
    })
    record["manager_proxy"] = True
    config = load_config()
    if any(str(item.get("name", "")).casefold() == name.casefold() for item in config["servers"]):
        record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
        record["lmstudio_key"] = record["id"]
    config["servers"].append(record)
    save_config(config)
    registered = False
    registration_message = ""
    try:
        apply_server_to_lmstudio(record["id"])
        registered = True
    except Exception as exc:
        registration_message = str(exc)
        log("WARNING", f"npm MCP '{name}' was saved but not linked to LM Studio: {exc}")
    log("INFO", f"Added npm MCP '{name}' using package {package_spec}.")
    safe_record = public_server_record(record)
    return {
        "server": safe_record, "registered": registered,
        "message": "Added to LM Studio. npx downloads the package when the MCP starts." if registered else "Added to MCP Manager. LM Studio connection needs attention.",
        "registration_message": registration_message,
    }


UNIFIED_MCP_PACKAGE_NAME = "unified-local-ai-mcp"


def unified_workspace_location(server: dict[str, Any]) -> tuple[Path, Path, dict[str, str]] | None:
    """Find Unified MCP from cwd or its actual server.mjs launch argument."""
    if server.get("transport") != "stdio":
        return None
    raw_env = server.get("env", {})
    env = {str(key): str(value) for key, value in raw_env.items()} if isinstance(raw_env, dict) else {}
    cwd_value = str(server.get("cwd", "")).strip()
    working_dir = Path(cwd_value).expanduser() if cwd_value else None
    if working_dir and not working_dir.is_absolute():
        working_dir = Path.cwd() / working_dir

    candidates: list[Path] = []
    if working_dir:
        candidates.append(working_dir)
    launch_values = [str(x) for x in (server.get("args", []) or [])]
    launch_values.append(str(server.get("command", "")))
    for value in launch_values:
        if Path(value).name.casefold() != "server.mjs":
            continue
        script_path = Path(value).expanduser()
        if not script_path.is_absolute():
            script_path = (working_dir or Path.cwd()) / script_path
        candidates.append(script_path.parent)

    project_dir = None
    for candidate in candidates:
        try:
            possible = candidate.resolve()
            if not possible.is_dir():
                continue
            package = json.loads((possible / "package.json").read_text(encoding="utf-8"))
            if isinstance(package, dict) and package.get("name") == UNIFIED_MCP_PACKAGE_NAME and (possible / "server.mjs").is_file():
                project_dir = possible
                break
        except (OSError, json.JSONDecodeError):
            continue
    if project_dir is None:
        return None

    def resolve_from_project(value: str) -> Path:
        candidate = Path(value).expanduser()
        if not candidate.is_absolute():
            candidate = project_dir / candidate
        return Path(os.path.abspath(candidate))

    settings_override = env.get("WORKSPACE_SETTINGS_PATH", "").strip()
    data_override = env.get("UNIFIED_MCP_DATA_DIR", "").strip()
    if settings_override:
        settings_path = resolve_from_project(settings_override)
    elif data_override:
        settings_path = resolve_from_project(data_override) / "workspace-settings.json"
    else:
        settings_path = project_dir / "data" / "workspace-settings.json"
    return project_dir, settings_path, env


def assert_unified_workspace_settings_path(settings_path: Path, *, create_directory: bool = False) -> bool:
    """Validate the settings directory and file without following symbolic links."""
    try:
        directory_info = settings_path.parent.lstat()
    except FileNotFoundError:
        if not create_directory:
            return False
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        directory_info = settings_path.parent.lstat()
    if stat.S_ISLNK(directory_info.st_mode) or not stat.S_ISDIR(directory_info.st_mode):
        raise ValueError("Unified MCP workspace settings directory must be a real directory, not a symbolic link.")
    try:
        settings_info = settings_path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISLNK(settings_info.st_mode) or not stat.S_ISREG(settings_info.st_mode):
        raise ValueError("Unified MCP workspace settings must be a regular file, not a symbolic link.")
    if settings_info.st_size > 64 * 1024:
        raise ValueError("Unified MCP workspace settings exceed the 64 KB size limit.")
    return True


def read_unified_workspace_settings(server: dict[str, Any]) -> dict[str, Any] | None:
    """Read and validate the Unified MCP settings without changing the file."""
    location = unified_workspace_location(server)
    if not location:
        return None
    project_dir, settings_path, env = location

    fallback_value = env.get("WORKSPACE_ROOT", "").strip() or str(project_dir)
    fallback_root = Path(fallback_value).expanduser()
    if not fallback_root.is_absolute():
        fallback_root = project_dir / fallback_root
    fallback_root = Path(os.path.abspath(fallback_root))

    exists = assert_unified_workspace_settings_path(settings_path)
    if exists:
        raw = json.loads(settings_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("Unified MCP workspace settings must contain a JSON object.")
        settings = dict(raw)
    else:
        settings = {}

    access_value = settings.get("accessMode")
    permission_value = settings.get("permissionMode")
    access_mode = "restricted" if access_value is None else access_value
    permission_mode = "safe" if permission_value is None else permission_value
    if not isinstance(access_mode, str) or access_mode not in {"restricted", "unrestricted"}:
        raise ValueError("Unified MCP has an invalid accessMode setting.")
    if not isinstance(permission_mode, str) or permission_mode not in {"safe", "operator"}:
        raise ValueError("Unified MCP has an invalid permissionMode setting.")

    settings.setdefault("schemaVersion", 2)
    settings.setdefault("accessMode", access_mode)
    settings.setdefault("permissionMode", permission_mode)
    settings.setdefault("maxReadLines", 500)
    settings.setdefault("maxReadChars", 32000)

    for key, default, minimum, maximum in (
        ("maxReadLines", 500, 100, 2000),
        ("maxReadChars", 32000, 4000, 120000),
    ):
        raw_value = settings.get(key)
        try:
            numeric = float(default if raw_value is None else raw_value)
        except (TypeError, ValueError):
            raise ValueError(f"Unified MCP has an invalid {key} setting.")
        if not numeric.is_integer() or not minimum <= numeric <= maximum:
            raise ValueError(f"Unified MCP {key} must be between {minimum:,} and {maximum:,}.")
        settings[key] = int(numeric)

    raw_workspace_root = settings.get("workspaceRoot")
    if raw_workspace_root is None:
        raw_workspace_root = settings.get("allowedRoot") if access_mode == "restricted" else fallback_root
    workspace_root = Path(str(raw_workspace_root or fallback_root)).expanduser()
    if not workspace_root.is_absolute():
        workspace_root = project_dir / workspace_root
    workspace_root = Path(os.path.abspath(workspace_root))
    if not workspace_root.is_dir():
        raise ValueError("The configured default workspace folder does not exist or is not a directory.")
    settings["workspaceRoot"] = str(workspace_root)

    allowed_root_display = None
    if access_mode == "restricted":
        raw_allowed_root = settings.get("allowedRoot")
        allowed_value = str(fallback_root if raw_allowed_root is None else raw_allowed_root).strip()
        if not allowed_value:
            raise ValueError("Restricted access requires an allowed workspace folder.")
        allowed_root = Path(allowed_value).expanduser()
        if not allowed_root.is_absolute():
            allowed_root = project_dir / allowed_root
        allowed_root = Path(os.path.abspath(allowed_root))
        if not allowed_root.is_dir():
            raise ValueError("The configured restricted workspace folder does not exist or is not a directory.")
        settings["allowedRoot"] = allowed_value
        allowed_root_display = str(allowed_root.resolve())
    else:
        settings["allowedRoot"] = None

    workspace_root_display = allowed_root_display or str(workspace_root.resolve())
    return {
        "settings_path": settings_path,
        "settings": settings,
        "exists": exists,
        "permission_mode": permission_mode,
        "access_mode": access_mode,
        "allowed_root": allowed_root_display,
        "workspace_root": workspace_root_display,
    }


def unified_workspace_controls(server: dict[str, Any]) -> dict[str, Any] | None:
    """Build workspace controls and safe repair defaults for a recognized Unified MCP."""
    location = unified_workspace_location(server)
    if not location:
        return None
    project_dir, _settings_path, env = location
    fallback_root = env.get("WORKSPACE_ROOT", "").strip() or str(project_dir)
    try:
        current = read_unified_workspace_settings(server)
        if not current:
            return None
        return {
            "valid": True,
            "permission_mode": current["permission_mode"],
            "access_mode": current["access_mode"],
            "allowed_root": current["allowed_root"],
            "workspace_root": current["workspace_root"],
            "max_read_lines": current["settings"]["maxReadLines"],
        }
    except Exception as exc:
        return {
            "valid": False,
            "error": str(exc)[:500],
            "permission_mode": "safe",
            "access_mode": "restricted",
            "allowed_root": fallback_root,
            "workspace_root": fallback_root,
            "max_read_lines": 500,
        }


def set_unified_workspace_permission(server: dict[str, Any], permission_mode: str) -> dict[str, Any]:
    """Change only permissionMode; preserve workspace scope and all other settings."""
    if permission_mode not in {"safe", "operator"}:
        raise ValueError("Permission mode must be Safe Mode or Operator Mode.")
    current = read_unified_workspace_settings(server)
    if not current:
        raise ValueError("This is not a supported local Unified MCP server.")
    exists_now = assert_unified_workspace_settings_path(current["settings_path"], create_directory=True)
    if exists_now != current["exists"]:
        raise ValueError("Unified MCP workspace settings changed while the control update was being prepared. Refresh and try again.")
    settings = dict(current["settings"])
    settings["permissionMode"] = permission_mode
    backup = atomic_json_write(
        current["settings_path"],
        settings,
        make_backup=bool(current["exists"]),
    )
    return {
        "permission_mode": permission_mode,
        "backup_created": bool(backup),
        "access_mode": current["access_mode"],
        "allowed_root": current["allowed_root"],
    }



def set_unified_workspace_settings(server: dict[str, Any], payload: dict[str, Any]) -> dict[str, Any]:
    """Save workspace boundary and read-size settings for the Unified MCP."""
    location = unified_workspace_location(server)
    if not location:
        raise ValueError("This is not a supported local Unified MCP server.")
    project_dir, settings_path, env = location
    fallback_root = env.get("WORKSPACE_ROOT", "").strip() or str(project_dir)
    current = read_unified_workspace_settings(server)
    if not current:
        raise ValueError("This is not a supported local Unified MCP server.")
    exists_now = assert_unified_workspace_settings_path(settings_path, create_directory=True)
    if exists_now != current["exists"]:
        raise ValueError("Unified MCP workspace settings changed while the control update was being prepared. Refresh and try again.")

    access_mode = str(payload.get("access_mode", current["settings"].get("accessMode", "restricted"))).strip().lower()
    permission_mode = str(payload.get("permission_mode", current["settings"].get("permissionMode", "safe"))).strip().lower()
    if access_mode not in {"restricted", "unrestricted"}:
        raise ValueError("Access must be Restricted or Unrestricted.")
    if permission_mode not in {"safe", "operator"}:
        raise ValueError("Permission mode must be Safe Mode or Operator Mode.")

    root_value = str(payload.get("workspace_root") or current.get("workspace_root") or fallback_root).strip()
    if not root_value:
        raise ValueError("Choose a workspace folder.")
    try:
        root_path = Path(root_value).expanduser().resolve(strict=True)
    except OSError as exc:
        raise ValueError("The selected workspace folder does not exist or cannot be opened.") from exc
    if not root_path.is_dir():
        raise ValueError("The selected workspace path is not a folder.")

    try:
        read_lines_number = float(payload.get("max_read_lines", current["settings"].get("maxReadLines", 500)))
    except (TypeError, ValueError) as exc:
        raise ValueError("Maximum lines per read must be a whole number.") from exc
    if not read_lines_number.is_integer() or not 100 <= read_lines_number <= 2000:
        raise ValueError("Maximum lines per read must be between 100 and 2,000.")

    settings = dict(current["settings"])
    settings["schemaVersion"] = 2
    settings["accessMode"] = access_mode
    settings["workspaceRoot"] = str(root_path)
    settings["allowedRoot"] = str(root_path) if access_mode == "restricted" else None
    settings["permissionMode"] = permission_mode
    settings["maxReadLines"] = int(read_lines_number)
    backup = atomic_json_write(settings_path, settings, make_backup=bool(current["exists"]))

    server_env = server.get("env", {})
    if not isinstance(server_env, dict):
        server_env = {}
    server_env = {str(key): str(value) for key, value in server_env.items()}
    server_env["WORKSPACE_ROOT"] = str(root_path)
    server["env"] = server_env
    return {
        "access_mode": access_mode,
        "permission_mode": permission_mode,
        "workspace_root": str(root_path),
        "allowed_root": str(root_path) if access_mode == "restricted" else None,
        "max_read_lines": int(read_lines_number),
        "backup_created": bool(backup),
    }


def unified_memory_location(server: dict[str, Any]) -> tuple[Path, Path, dict[str, str]] | None:
    """Return the memory store for a recognized local Unified MCP installation."""
    location = unified_workspace_location(server)
    if not location:
        return None
    project_dir, _settings_path, env = location
    store_path = project_dir / "memory-store.mjs"
    try:
        store_info = store_path.lstat()
    except OSError:
        return None
    if stat.S_ISLNK(store_info.st_mode) or not stat.S_ISREG(store_info.st_mode):
        return None
    return project_dir, store_path, env


def run_unified_memory(server_id: str, action: str, payload: dict[str, Any] | None = None) -> Any:
    """Call Unified MCP's existing memory-store module; do not duplicate its SQLite logic."""
    allowed_actions = {"state", "memories", "active", "create_file", "save", "delete", "copy"}
    if action not in allowed_actions:
        raise ValueError("Unsupported memory operation.")
    config = load_config()
    server = next((item for item in config["servers"] if item.get("id") == server_id), None)
    if not server:
        raise KeyError("MCP server not found.")
    location = unified_memory_location(server)
    if not location:
        raise ValueError("This server is not a supported local Unified MCP installation.")
    project_dir, store_path, server_env = location

    bridge_env = os.environ.copy()
    bridge_env.update(server_env)
    configured_command = str(server.get("command", "")).strip().strip('"')
    configured_path = Path(configured_command).expanduser() if configured_command else None
    node_command = ""
    if configured_path and configured_path.is_file() and configured_path.name.casefold() in {"node", "node.exe"}:
        node_command = str(configured_path)
    if not node_command and Path(configured_command).name.casefold() in {"node", "node.exe"}:
        node_command = shutil.which(configured_command, path=bridge_env.get("PATH", ""))
    if not node_command:
        node_command = shutil.which("node", path=bridge_env.get("PATH", "")) or shutil.which("node.exe", path=bridge_env.get("PATH", ""))
    if not node_command:
        raise RuntimeError("Node.js could not be found. Unified MCP requires Node.js to manage its memory store.")

    try:
        process = subprocess.run(
            [node_command, "--input-type=module", "-e", MEMORY_BRIDGE_SCRIPT, str(store_path), action],
            input=json.dumps(payload or {}, ensure_ascii=False),
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            cwd=str(project_dir), env=bridge_env, timeout=30, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("The memory operation timed out. The memory database may be busy; refresh and try again.") from exc

    response = None
    output = process.stdout.strip()
    if output:
        try:
            response = json.loads(output.splitlines()[-1])
        except json.JSONDecodeError:
            response = None
    if not isinstance(response, dict) or not response.get("ok") or process.returncode != 0:
        message = response.get("error") if isinstance(response, dict) else ""
        if not message:
            message = process.stderr.strip() or "The Unified MCP memory operation failed."
        raise RuntimeError(message[:1000])
    return response.get("result")


def public_state() -> dict[str, Any]:
    config = load_config()
    servers = []
    for server in config["servers"]:
        servers.append(public_server_record(server))
    memory_servers = []
    for server in config["servers"]:
        if unified_memory_location(server):
            memory_servers.append({"id": server.get("id", ""), "name": server.get("name", "Unified MCP")})
    return {
        "servers": servers,
        "memory_servers": memory_servers,
        "integrations": [
            {key: value for key, value in integration.items() if key != "folder"}
            for integration in integrations_catalog()
        ],
        "lmstudio": lmstudio_status(),
        "app": {"name": APP_NAME, "version": APP_VERSION},
    }


HTML = r'''<!doctype html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>UNIFIED PROJECT — Manager</title>
<style>
:root{color-scheme:dark;--bg:#0b1020;--panel:#121c31;--panel2:#182540;--line:#293956;--text:#edf2ff;--muted:#9aaac5;--accent:#8c9cff;--good:#69d6bf;--bad:#f28b98;--warn:#e9bd71}*{box-sizing:border-box}body{margin:0;background:radial-gradient(ellipse at 70% -10%,#25365e 0,transparent 42%),var(--bg);color:var(--text);font:14px/1.5 Inter,ui-sans-serif,system-ui,"Segoe UI",sans-serif}button,input,select{font:inherit}button{cursor:pointer}.shell{display:grid;grid-template-columns:230px 1fr;min-height:100vh}.sidebar{padding:24px 16px;border-right:1px solid var(--line);background:#091020e8;display:flex;flex-direction:column;gap:24px}.brand{display:flex;align-items:center;gap:11px;padding:0 8px}.mark{width:39px;height:39px;border-radius:12px;background:linear-gradient(135deg,#8998ff,#5cd0bb);display:grid;place-items:center;color:#091020;font-weight:900;font-size:19px}.brand strong{font-size:15px}.brand small{display:block;color:var(--muted);font-size:11px}.nav-label{color:#7183a2;text-transform:uppercase;letter-spacing:.13em;font-size:10px;font-weight:800;padding:0 10px;margin-bottom:7px}.nav{display:grid;gap:5px}.nav button{border:1px solid transparent;background:none;color:#aab8d2;padding:11px 12px;text-align:left;border-radius:11px;display:flex;gap:11px;align-items:center}.nav button:hover,.nav button.active{background:#253456;border-color:#40527b;color:white}.ico{width:19px;text-align:center}.side-bottom{margin-top:auto;color:#7485a1;font-size:11px;border-top:1px solid var(--line);padding:14px 9px}.main{padding:29px 38px 55px;max-width:1500px;width:100%;margin:auto;min-width:0}.topbar{display:flex;justify-content:space-between;align-items:center;gap:14px;margin-bottom:25px}.eyebrow{color:#879abe;text-transform:uppercase;letter-spacing:.13em;font-size:10px;font-weight:800}.topbar h1{font-size:27px;letter-spacing:-.04em;margin:4px 0 0}.actions{display:flex;gap:9px;align-items:center}.btn{border:1px solid #394b6c;background:#1b2a47;color:#eef2ff;padding:9px 13px;border-radius:10px;font-weight:650}.btn:hover{border-color:#8495ff;background:#26395c}.btn.primary{background:linear-gradient(135deg,#8e9cff,#6f82e5);border:0;color:#0b1224}.btn.danger{border-color:#754451;background:#38212d;color:#ffc7ce}.btn.small{font-size:12px;padding:6px 9px}.btn:disabled{opacity:.5;cursor:not-allowed}.pill{border:1px solid var(--line);background:#131e33;padding:7px 11px;border-radius:99px;color:#bdcae0;font-size:11px}.grid{display:grid;gap:15px}.stats{grid-template-columns:repeat(3,minmax(0,1fr));margin:18px 0}.stat,.panel,.server-card,.integration-card{background:linear-gradient(145deg,#141f35,#10192c);border:1px solid var(--line);border-radius:16px}.stat{padding:17px 19px}.stat label{color:var(--muted);font-size:12px}.stat strong{display:block;font-size:29px;margin-top:6px}.hero{padding:24px 25px;border-radius:18px;background:linear-gradient(110deg,#2a3962,#1b4051 68%,#182e43);border:1px solid #4a5d83;display:flex;justify-content:space-between;align-items:center;gap:17px}.hero h2{font-size:22px;margin:4px 0 6px}.hero p{margin:0;color:#c7d2e4;max-width:700px}.panel{padding:20px;margin-bottom:15px}.panel h2,.panel h3{margin:0 0 5px}.panel p{margin:0;color:var(--muted)}.section-head{display:flex;align-items:center;justify-content:space-between;gap:12px;margin:22px 0 12px}.section-head h2{font-size:16px;margin:0}.section-head p{font-size:12px;margin:3px 0 0}.server-grid,.integration-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.server-card,.integration-card{padding:17px;min-width:0}.card-head{display:flex;align-items:flex-start;gap:11px}.icon{width:40px;height:40px;flex:none;border-radius:12px;background:#243451;display:grid;place-items:center;font-size:19px}.card-title{flex:1;min-width:0}.card-title strong{display:block;overflow-wrap:anywhere}.card-title small{font-size:11px;color:var(--muted)}.status{font-size:10px;font-weight:800;padding:4px 8px;border-radius:99px;background:#2a3448;color:#c3cce0;white-space:nowrap}.status.good{background:#183c3a;color:#78e0c9}.status.warn{background:#49391f;color:#f4d28d}.status.bad{background:#482630;color:#ff9eaa}.meta{display:flex;flex-wrap:wrap;gap:8px;color:#91a2c0;font-size:11px;margin:13px 0}.card-actions{display:flex;gap:7px;flex-wrap:wrap}.empty{border:1px dashed #3d4e70;border-radius:15px;padding:34px 22px;text-align:center;background:#10192b88}.empty h3{margin:0 0 5px}.empty p{color:var(--muted);max-width:520px;margin:0 auto 15px}.row{display:flex;align-items:center;gap:10px}.spacer{flex:1}.notice{padding:11px 13px;background:#1b2b44;border:1px solid #354a6d;border-radius:11px;color:#bdcce2;font-size:12px;margin:13px 0}.notice.warn{background:#3b3020;border-color:#705a36;color:#f1d8a8}.field{display:grid;gap:6px;margin:13px 0}.field label{font-size:12px;font-weight:700;color:#c8d3e7}.field small{font-size:11px;color:#92a3c0}.field input,.field select{width:100%;background:#0b1426;border:1px solid #364866;border-radius:9px;padding:10px;color:var(--text)}.modal-backdrop{display:none;position:fixed;inset:0;background:#030713cc;z-index:20;align-items:center;justify-content:center;padding:18px}.modal-backdrop.open{display:flex}.modal{background:#121d32;border:1px solid #475a7c;border-radius:17px;padding:22px;width:min(600px,100%);max-height:92vh;overflow:auto}.modal-head{display:flex;justify-content:space-between;align-items:center;margin-bottom:9px}.modal-head h2{margin:0;font-size:19px}.close{border:0;background:none;color:#a8b6ce;font-size:24px}.modal-foot{display:flex;justify-content:space-between;gap:10px;align-items:center;margin-top:18px}.tool-list{display:grid;gap:8px;margin-top:12px}.tool{display:flex;align-items:center;gap:12px;background:#0d1729;border:1px solid #2d3f5e;border-radius:10px;padding:12px}.tool-info{flex:1;min-width:0}.tool-info strong{display:block;overflow-wrap:anywhere}.tool-info p{font-size:11px;color:var(--muted);margin:3px 0 0}.switch{position:relative;display:inline-flex;align-items:center;gap:9px;cursor:pointer}.switch input{position:absolute;opacity:0;width:1px;height:1px}.switch-ui{width:42px;height:24px;background:#3a4962;border-radius:99px;position:relative;transition:.15s}.switch-ui:after{content:"";position:absolute;width:18px;height:18px;left:3px;top:3px;border-radius:50%;background:white;transition:.15s}.switch input:checked+.switch-ui{background:#348c7c}.switch input:checked+.switch-ui:after{transform:translateX(18px)}.switch input:focus-visible+.switch-ui{outline:2px solid var(--accent);outline-offset:3px}.frame-wrap{height:62vh;min-height:380px;border:1px solid #344664;border-radius:12px;overflow:hidden;background:#080e19}.frame-wrap iframe{width:100%;height:100%;border:0;background:white}

.memory-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:15px;align-items:start}.memory-profile-list{display:grid;gap:6px;margin:12px 0 20px}.memory-profile{display:flex;align-items:center;gap:10px;width:100%;padding:10px 11px;border:1px solid #2d3f5e;border-radius:10px;background:#0d1729;color:var(--text);text-align:left}.memory-profile:hover,.memory-profile.selected{border-color:#7789e8;background:#1d2c4b}.memory-profile span:first-child{flex:1;min-width:0}.memory-profile small{display:block;color:var(--muted);font-size:10px}.memory-profile .active-dot{width:8px;height:8px;flex:none;border-radius:50%;background:#43516b}.memory-profile.active .active-dot{background:var(--good)}.memory-tools{display:grid;grid-template-columns:minmax(0,1fr) 135px;gap:8px;margin:12px 0}.memory-tools input,.memory-tools select,.memory-new-file input{min-width:0;background:#0b1426;border:1px solid #364866;border-radius:9px;padding:9px;color:var(--text)}.memory-new-file{display:grid;grid-template-columns:minmax(0,1fr) auto;gap:7px;margin-top:10px}.memory-list{display:grid;gap:7px;max-height:560px;overflow:auto;margin-top:10px}.memory-row{display:flex;align-items:flex-start;gap:10px;padding:11px;background:#0d1729;border:1px solid #2d3f5e;border-radius:10px;cursor:pointer}.memory-row.selected{border-color:#7789e8;background:#1c2b49}.memory-row input{margin-top:4px}.memory-row-main{flex:1;min-width:0}.memory-row-main strong{display:block;overflow-wrap:anywhere}.memory-row-main small{display:block;color:var(--muted);font-size:10px;margin-top:3px}.memory-date{color:var(--muted);font-size:10px;white-space:nowrap}.memory-category{display:inline-block;margin-right:7px;padding:2px 6px;border-radius:99px;background:#253451;color:#c6d3ed;font-size:9px;text-transform:uppercase;letter-spacing:.04em}.memory-editor textarea{width:100%;min-height:220px;resize:vertical;background:#0b1426;border:1px solid #364866;border-radius:9px;padding:10px;color:var(--text);font:inherit}.memory-editor .field{margin:10px 0}.memory-selection{display:flex;align-items:center;gap:9px;flex-wrap:wrap;color:var(--muted);font-size:11px}.memory-selection .spacer{flex:1}.memory-paste{display:flex;align-items:center;justify-content:space-between;gap:10px}.memory-muted{color:var(--muted);font-size:11px;overflow-wrap:anywhere}
@media(max-width:1050px){.memory-layout{grid-template-columns:1fr}}@media(max-width:680px){.memory-tools{grid-template-columns:1fr}.memory-new-file{grid-template-columns:1fr}}
.field textarea{width:100%;background:#0b1426;border:1px solid #364866;border-radius:9px;padding:10px;color:var(--text);font:inherit;resize:vertical}.hide{display:none!important}.muted{color:var(--muted)}.toast{display:none;position:fixed;right:22px;bottom:22px;z-index:30;background:#203451;border:1px solid #52698f;padding:12px 15px;border-radius:11px;max-width:460px}.toast.show{display:block}.toast.error{border-color:#a95767;color:#ffc1ca}.range-row{display:flex;align-items:center;gap:14px}.range-row input{flex:1}.range-value{min-width:70px;text-align:right;color:#dce5ff;font-variant-numeric:tabular-nums}
@media(max-width:980px){.shell{grid-template-columns:205px 1fr}.main{padding:23px}.server-grid,.integration-grid{grid-template-columns:1fr}}@media(max-width:680px){.shell{display:block}.sidebar{padding:14px;gap:12px;border-right:0;border-bottom:1px solid var(--line)}.nav{display:flex;overflow-x:auto}.nav-label,.side-bottom{display:none}.nav button{white-space:nowrap;padding:8px 10px}.main{padding:19px 13px 40px}.topbar h1{font-size:22px}.stats{grid-template-columns:1fr}.hero{align-items:flex-start;flex-direction:column}.pill{display:none}}
</style></head><body>
<div class="shell"><aside class="sidebar"><div class="brand"><div class="mark">M</div><div><strong>UNIFIED PROJECT</strong><small>MCP Manager</small></div></div><div><div class="nav-label">Manager</div><nav class="nav">
<button class="active" data-page="overview" onclick="navigate('overview')"><span class="ico">⌂</span>Overview</button>
<button data-page="general" onclick="navigate('general')"><span class="ico">🔌</span>General Integrations</button>
<button data-page="memory" onclick="navigate('memory')"><span class="ico">▤</span>Memory</button>
<button data-page="specialized" onclick="navigate('specialized')"><span class="ico">🧩</span>Specialized Integrations</button>
</nav></div><div class="side-bottom"><div id="sideLmStatus">Checking LM Studio…</div><div id="sideVersion">MCP Manager</div></div></aside>
<main class="main"><header class="topbar"><div><div class="eyebrow" id="pageEyebrow">LOCAL AI TOOL CONTROL</div><h1 id="pageTitle">Overview</h1></div><div class="actions"><span class="pill" id="lmPill">LM Studio · Checking</span><button class="btn small" onclick="refresh()">↻ Refresh</button></div></header>
<section id="page-overview"><div class="hero"><div><div class="eyebrow">YOUR MCP CONTROL CENTER</div><h2>Give your models access to tools.</h2><p>Add an MCP and manage the tools it makes available to your models.</p></div><button class="btn primary" onclick="goGeneralAdd()">＋ Add MCP</button></div>
<div class="grid stats"><div class="stat"><label>MCP servers</label><strong id="statServers">0</strong></div><div class="stat"><label>Connected to LM Studio</label><strong id="statRegistered">0</strong></div><div class="stat"><label>Specialized integrations</label><strong id="statSpecialized">0</strong></div></div>
<div class="panel" id="lmPanel"><div class="row"><div><h2>LM Studio</h2><p id="lmStatusText">Checking for LM Studio…</p></div><span class="spacer"></span><span class="status" id="lmStatusBadge">Checking</span></div><div class="meta" id="lmMeta"></div><div class="row" id="lmActions"></div><div id="lmConnectHint" class="notice hide">Select the folder that contains the LM Studio application.</div></div>
<div class="section-head"><div><h2>Your MCP servers</h2><p>Open a server to manage its tools.</p></div><button class="btn small" onclick="navigate('general')">View all</button></div><div id="recentServers" class="grid server-grid"></div></section>
<section id="page-general" class="hide"><div id="generalList"><div class="panel"><div class="row"><div><h2>General Integrations</h2><p>Add an MCP folder or connect a remote server.</p></div><span class="spacer"></span><button class="btn primary" onclick="chooseMcpFolder()">＋ Add MCP folder</button><button class="btn" onclick="openNpmPackageModal()">Add npm package</button><button class="btn" onclick="openFilesystemMcpSetup()">Install Filesystem MCP</button><button class="btn" onclick="openRemoteModal()">Add remote MCP</button></div><div class="row" style="margin-top:12px"><button class="btn small" onclick="importFromLM()">Import existing LM Studio MCPs</button></div></div><div class="notice warning"><strong>Local MCP execution</strong><p>Local stdio MCP commands and npm-installed MCP packages run with the current user's operating-system permissions. MCP Manager's per-tool filters control which tools are exposed; they do not sandbox the process. Only add local servers from sources you trust.</p></div><div id="generalServers" class="grid server-grid"></div></div><div id="serverDetail" class="hide"></div></section>

<section id="page-memory" class="hide">
  <div class="panel">
    <div class="row" style="flex-wrap:wrap">
      <div><h2>Memory</h2><p>Manage the same memory files used by Unified MCP and your local models.</p></div>
      <span class="spacer"></span>
      <label class="field" style="min-width:220px;margin:0"><span class="muted">Unified MCP</span><select id="memoryServerSelect"></select></label>
      <button class="btn small" id="memoryRefreshButton">↻ Refresh</button>
    </div>
    <div class="memory-muted" id="memoryServerMeta" style="margin-top:8px"></div>
    <div id="memoryActiveBanner" class="notice" style="margin-top:12px"><strong>Active for model:</strong> Loading… <button class="btn small" id="memoryUseActiveButton" disabled>Use this file for model</button></div>
  </div>
  <div id="memoryUnavailable" class="empty hide"><h3>No Unified MCP memory store found</h3><p>Add a local Unified MCP server under General Integrations. Its existing memory store will appear here automatically.</p><button class="btn primary" onclick="navigate('general')">Open General Integrations</button></div>
  <div id="memoryWorkspace" class="memory-layout hide">
    <section class="panel">
      <div class="section-head" style="margin-top:0"><div><h2>Memory files</h2><p id="memoryHomePath" class="memory-muted"></p></div></div>
      <div id="memoryProfileList" class="memory-profile-list"></div>
      <div class="memory-new-file"><input id="memoryNewFileName" maxlength="70" placeholder="New memory file name" aria-label="New memory file name"><button class="btn small" id="memoryCreateFileButton">＋ Create</button></div>
      <div class="section-head"><div><h2>Saved memories</h2><p id="memoryCount" class="memory-muted">Loading…</p></div></div>
      <div class="memory-tools"><input id="memorySearch" type="search" placeholder="Search memories…" autocomplete="off"><select id="memoryCategoryFilter" aria-label="Filter category"><option value="all">All types</option><option value="general">General</option><option value="project">Project</option><option value="progress">Progress</option></select></div>
      <div class="memory-selection"><label><input type="checkbox" id="memorySelectAll"> Select all</label><span class="spacer"></span><span id="memorySelectedCount">0 selected</span><button class="btn small" id="memoryCopyButton" disabled>Copy</button></div>
      <div id="memoryList" class="memory-list"><div class="empty">Loading memories…</div></div>
      <div id="memoryPasteBar" class="notice memory-paste hide"><span id="memoryClipboardLabel">No memories copied</span><button class="btn primary small" id="memoryPasteButton" disabled>Paste here</button></div>
    </section>
    <section class="panel memory-editor">
      <div class="section-head" style="margin-top:0"><div><h2 id="memoryEditorHeading">New memory</h2><p id="memoryEditorSubheading" class="memory-muted">Create an entry in the selected memory file.</p></div><span class="status" id="memoryEditState">NEW</span></div>
      <div class="field"><label for="memoryTitle">Title</label><input id="memoryTitle" maxlength="120" placeholder="Memory title"></div>
      <div class="row" style="gap:12px;align-items:flex-start">
        <div class="field" style="flex:1"><label for="memoryCategory">Category</label><select id="memoryCategory"><option value="general">General</option><option value="project">Project</option><option value="progress">Progress</option></select></div>
        <div class="field" style="flex:1"><label for="memoryScope">Scope (optional)</label><input id="memoryScope" maxlength="120" placeholder="e.g. AdventureBot"></div>
      </div>
      <div class="field"><label for="memoryContent">Content</label><textarea id="memoryContent" maxlength="6000" placeholder="Write the information this memory should preserve…"></textarea><small id="memoryContentLength">0 / 6,000</small></div>
      <div class="row" style="justify-content:space-between;margin-top:15px;flex-wrap:wrap"><div class="row"><button class="btn small danger" id="memoryDeleteButton" disabled>Delete</button><button class="btn small" id="memoryClearButton">Clear</button></div><button class="btn primary" id="memorySaveButton">Save memory</button></div>
      <div class="notice" style="margin-top:18px">Memory files remain separate. Copy duplicates selected entries into another file; the originals stay in place. The active file is the one Unified MCP uses for model recall and memory saving.</div>
    </section>
  </div>
</section>

<section id="page-specialized" class="hide"><div class="panel"><div class="row"><div><h2>Specialized Integrations</h2><p>Add-on dashboards for MCPs that need extra settings or custom controls.</p></div><span class="spacer"></span><button class="btn primary" onclick="openExtensionChooser()">＋ Install integration</button><input id="extensionFile" type="file" accept=".zip,application/zip" class="hide" onchange="installExtension(event)"></div><p class="muted" style="font-size:12px;margin-top:10px">Select a ZIP package for a specialized integration. To add an MCP server folder, use General Integrations instead.</p></div><div id="specializedCards" class="grid integration-grid"></div><div id="specializedDetail" class="hide"></div></section>
</main></div>
<div class="modal-backdrop" id="folderPreviewModal"><div class="modal"><div class="modal-head"><h2 id="folderPreviewTitle">MCP found</h2><button class="close" onclick="closeFolderPreview()">×</button></div><div id="folderPreviewBody"></div><div class="modal-foot"><button class="btn" onclick="closeFolderPreview()">Cancel</button><button class="btn primary" id="addFolderButton" onclick="addSelectedFolder()">Add to LM Studio</button></div></div></div>
<div class="modal-backdrop" id="npmPackageModal"><div class="modal"><div class="modal-head"><h2>Add MCP from npm</h2><button class="close" onclick="$('npmPackageModal').classList.remove('open')">×</button></div><div class="field"><label>Name in MCP Manager</label><input id="npmMcpName" placeholder="Filesystem MCP"></div><div class="field"><label>npm package</label><input id="npmMcpPackage" placeholder="@modelcontextprotocol/server-filesystem"></div><div class="field"><div class="row" style="justify-content:space-between"><label>Package arguments (optional, one per line)</label><button class="btn small" type="button" onclick="pickNpmArgumentFolder()">Browse folder</button></div><textarea id="npmMcpArgs" rows="3" placeholder="D:\AI\model_playground"></textarea><small>Each line is passed as one argument. The package runs with your Windows account permissions.</small></div><div class="notice warn">Only install packages from publishers you trust. npx downloads the package the first time the MCP starts. The official Filesystem MCP currently requires Node.js 24 or later.</div><div class="modal-foot"><button class="btn" onclick="$('npmPackageModal').classList.remove('open')">Cancel</button><button class="btn primary" onclick="addNpmPackageMcp()">Add package</button></div></div></div>
<div class="modal-backdrop" id="remoteModal"><div class="modal"><div class="modal-head"><h2>Add remote MCP</h2><button class="close" onclick="$('remoteModal').classList.remove('open')">×</button></div><div class="field"><label>Name</label><input id="remoteName" placeholder="Example MCP"></div><div class="field"><label>Server address</label><input id="remoteUrl" type="url" placeholder="https://example.com/mcp"></div><details><summary>Sign-in token (optional)</summary><div class="field"><label>Access token</label><input id="remoteToken" type="password" placeholder="Paste token"></div></details><div class="modal-foot"><button class="btn" onclick="$('remoteModal').classList.remove('open')">Cancel</button><button class="btn primary" onclick="addRemoteMcp()">Connect</button></div></div></div>

<div class="toast" id="toast"></div>
<script>
const $=id=>document.getElementById(id);let state={servers:[],integrations:[],lmstudio:{}};let activePage='overview',activeServer=null,activeIntegration=null,activeIntegrationServer='',pendingFolder=null;
const titles={overview:['LOCAL AI TOOL CONTROL','Overview'],general:['YOUR MCP SERVERS','General Integrations'],memory:['UNIFIED MCP MEMORY','Memory'],specialized:['CUSTOM MCP DASHBOARDS','Specialized Integrations']};
function esc(v){return String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]))}
function toast(message,error=false){const t=$('toast');t.textContent=message;t.className='toast show'+(error?' error':'');setTimeout(()=>t.className='toast',5000)}
async function api(path,opts={}){const response=await fetch(path,{headers:{'Content-Type':'application/json',...(opts.headers||{})},...opts});const data=await response.json().catch(()=>({error:'Unexpected server response.'}));if(!response.ok)throw new Error(data.error||'Request failed.');return data}
function goGeneralAdd(){navigate('general');chooseMcpFolder()}
function navigate(page){activePage=page;Object.keys(titles).forEach(p=>$('page-'+p).classList.toggle('hide',p!==page));document.querySelectorAll('.nav button').forEach(b=>b.classList.toggle('active',b.dataset.page===page));$('pageEyebrow').textContent=titles[page][0];$('pageTitle').textContent=titles[page][1];if(page==='specialized')renderSpecializedCards();if(page==='general'){if(activeServer)renderServerDetail();else renderGeneralServers()}if(page==='memory'){renderMemoryShell();if(!memoryUi.loaded)loadMemoryState().catch(e=>toast(e.message,true))}}

const memoryUi={serverId:'',files:[],activeFile:'',viewFile:'',memories:[],selectedIds:new Set(),clipboardIds:[],clipboardSource:'',editingId:null,loaded:false};
function renderMemoryShell(){
 const servers=state.memory_servers||[];
 const nextServer=servers.some(s=>s.id===memoryUi.serverId)?memoryUi.serverId:(servers[0]?.id||'');
 if(nextServer!==memoryUi.serverId){
  memoryUi.serverId=nextServer;memoryUi.loaded=false;memoryUi.viewFile='';memoryUi.files=[];memoryUi.memories=[];
  memoryUi.selectedIds.clear();memoryUi.clipboardIds=[];memoryUi.clipboardSource='';memoryUi.editingId=null;
 }
 $('memoryServerSelect').innerHTML=servers.map(s=>`<option value="${esc(s.id)}">${esc(s.name)}</option>`).join('');
 $('memoryServerSelect').value=memoryUi.serverId;$('memoryServerSelect').disabled=servers.length<2;
 $('memoryUnavailable').classList.toggle('hide',servers.length>0);$('memoryWorkspace').classList.toggle('hide',servers.length===0);
 $('memoryServerMeta').textContent=servers.length===1?'One Unified MCP memory store':servers.length>1?`${servers.length} Unified MCP memory stores available`:'';
 if(!servers.length)memoryUi.loaded=false;
}
async function loadMemoryState(preferredFile=null){
 renderMemoryShell();if(!memoryUi.serverId){memoryUi.loaded=false;return}
 const result=await api('/api/memory/state?server_id='+encodeURIComponent(memoryUi.serverId));
 memoryUi.files=result.files||[];memoryUi.activeFile=result.activeMemoryFile||'';
 if(!memoryUi.files.some(f=>f.fileName===memoryUi.viewFile))memoryUi.viewFile=preferredFile&&memoryUi.files.some(f=>f.fileName===preferredFile)?preferredFile:memoryUi.activeFile;
 if(!memoryUi.viewFile&&memoryUi.files.length)memoryUi.viewFile=memoryUi.files[0].fileName;
 $('memoryHomePath').textContent=result.memoryFilesDir||'';memoryUi.loaded=true;renderMemoryProfiles();await loadMemoryEntries();
}
async function loadMemoryEntries(){
 if(!memoryUi.viewFile){memoryUi.memories=[];renderMemoryList();return}
 const url='/api/memory/memories?server_id='+encodeURIComponent(memoryUi.serverId)+'&fileName='+encodeURIComponent(memoryUi.viewFile);
 const result=await api(url);memoryUi.memories=result.memories||[];memoryUi.selectedIds.clear();
 if(memoryUi.editingId&&!memoryUi.memories.some(m=>Number(m.id)===Number(memoryUi.editingId)))clearMemoryEditor(false);
 renderMemoryProfiles();renderMemoryList();renderMemorySelection();
}
function renderMemoryProfiles(){
 $('memoryProfileList').innerHTML=memoryUi.files.map(f=>`<button type="button" class="memory-profile ${f.fileName===memoryUi.viewFile?'selected':''} ${f.fileName===memoryUi.activeFile?'active':''}" data-memory-file="${esc(f.fileName)}"><span>${esc(f.label||f.fileName)}<small>${Number(f.memoryCount)||0} ${(Number(f.memoryCount)||0)===1?'memory':'memories'}</small></span><span class="active-dot" title="${f.fileName===memoryUi.activeFile?'Active for model':'Not active'}"></span></button>`).join('');
 $('memoryProfileList').querySelectorAll('[data-memory-file]').forEach(button=>button.addEventListener('click',()=>selectMemoryFile(button.dataset.memoryFile)));renderMemoryActive();
}
function renderMemoryActive(){
 const active=memoryUi.files.find(f=>f.fileName===memoryUi.activeFile);
 $('memoryActiveBanner').innerHTML=`<strong>Active for model:</strong> ${esc(active?.label||memoryUi.activeFile||'None')} <span class="muted">· Selected file: ${esc(memoryUi.files.find(f=>f.fileName===memoryUi.viewFile)?.label||'None')}</span> <button class="btn small" id="memoryUseActiveButton" ${!memoryUi.viewFile||memoryUi.viewFile===memoryUi.activeFile?'disabled':''}>${memoryUi.viewFile===memoryUi.activeFile?'Active for model':'Use this file for model'}</button>`;
 $('memoryUseActiveButton').onclick=setMemoryActiveFile;
}
async function selectMemoryFile(fileName){memoryUi.viewFile=fileName;memoryUi.editingId=null;memoryUi.selectedIds.clear();clearMemoryEditor(false);await loadMemoryEntries()}
function visibleMemoryEntries(){
 const query=$('memorySearch').value.trim().toLocaleLowerCase(),category=$('memoryCategoryFilter').value;
 return memoryUi.memories.filter(m=>{const searchable=`${m.title} ${m.scope} ${m.content} ${m.category}`.toLocaleLowerCase();return (!query||searchable.includes(query))&&(category==='all'||m.category===category)});
}
function formatMemoryDate(value){if(!value)return '';const date=new Date(value);return Number.isNaN(date.valueOf())?'':date.toLocaleDateString(undefined,{month:'short',day:'numeric'})}
function renderMemoryList(){
 const visible=visibleMemoryEntries();$('memoryCount').textContent=`${visible.length} of ${memoryUi.memories.length} ${memoryUi.memories.length===1?'entry':'entries'}`;
 $('memoryList').innerHTML=visible.length?visible.map(m=>`<div class="memory-row ${Number(m.id)===Number(memoryUi.editingId)?'selected':''}" data-memory-id="${Number(m.id)}"><input type="checkbox" data-memory-check="${Number(m.id)}" ${memoryUi.selectedIds.has(Number(m.id))?'checked':''} aria-label="Select ${esc(m.title)}"><div class="memory-row-main"><strong>${esc(m.title)}</strong><small><span class="memory-category">${esc(m.category)}</span>${esc(m.scope||'General scope')}</small></div><span class="memory-date">${formatMemoryDate(m.updated_at)}</span></div>`).join(''):'<div class="empty"><h3>'+(memoryUi.memories.length?'No matching memories':'This memory file is empty')+'</h3><p>'+(memoryUi.memories.length?'Try a different search or category.':'Create a memory or copy one from another file.')+'</p></div>';
 $('memoryList').querySelectorAll('.memory-row').forEach(row=>row.addEventListener('click',event=>{if(event.target.matches('[data-memory-check]'))return;openMemoryEntry(Number(row.dataset.memoryId))}));
 $('memoryList').querySelectorAll('[data-memory-check]').forEach(box=>box.addEventListener('change',()=>{const id=Number(box.dataset.memoryCheck);if(box.checked)memoryUi.selectedIds.add(id);else memoryUi.selectedIds.delete(id);renderMemorySelection()}));renderMemorySelection();
}
function renderMemorySelection(){
 $('memorySelectedCount').textContent=`${memoryUi.selectedIds.size} selected`;$('memoryCopyButton').disabled=memoryUi.selectedIds.size===0;
 const boxes=[...$('memoryList').querySelectorAll('[data-memory-check]')];$('memorySelectAll').checked=boxes.length>0&&boxes.every(b=>b.checked);$('memorySelectAll').indeterminate=boxes.some(b=>b.checked)&&!boxes.every(b=>b.checked);
 $('memoryPasteBar').classList.toggle('hide',memoryUi.clipboardIds.length===0);$('memoryClipboardLabel').textContent=`${memoryUi.clipboardIds.length} copied from ${memoryUi.clipboardSource||''}`;
 $('memoryPasteButton').disabled=!memoryUi.viewFile||memoryUi.viewFile===memoryUi.clipboardSource;$('memoryPasteButton').textContent=memoryUi.viewFile===memoryUi.clipboardSource?'Choose another file':'Paste here';
}
function openMemoryEntry(id){
 const m=memoryUi.memories.find(x=>Number(x.id)===Number(id));if(!m)return;memoryUi.editingId=Number(id);
 $('memoryTitle').value=m.title;$('memoryCategory').value=m.category;$('memoryScope').value=m.scope||'';$('memoryContent').value=m.content;
 $('memoryEditorHeading').textContent='Edit memory';$('memoryEditorSubheading').textContent=`Memory #${id} · Updated ${new Date(m.updated_at).toLocaleString()}`;
 $('memoryEditState').textContent='EDITING';$('memoryEditState').className='status warn';$('memoryDeleteButton').disabled=false;$('memorySaveButton').textContent='Save changes';updateMemoryContentLength();renderMemoryList();
}
function clearMemoryEditor(render=true){
 memoryUi.editingId=null;$('memoryTitle').value='';$('memoryCategory').value='general';$('memoryScope').value='';$('memoryContent').value='';
 $('memoryEditorHeading').textContent='New memory';$('memoryEditorSubheading').textContent='Create an entry in the selected memory file.';
 $('memoryEditState').textContent='NEW';$('memoryEditState').className='status';$('memoryDeleteButton').disabled=true;$('memorySaveButton').textContent='Save memory';updateMemoryContentLength();if(render)renderMemoryList();
}
function updateMemoryContentLength(){$('memoryContentLength').textContent=`${$('memoryContent').value.length.toLocaleString()} / 6,000`}
async function setMemoryActiveFile(){
 if(!memoryUi.viewFile)return;
 try{await api('/api/memory/active',{method:'POST',body:JSON.stringify({server_id:memoryUi.serverId,fileName:memoryUi.viewFile})});await loadMemoryState(memoryUi.viewFile);toast('Memory file is now active for the model.')}catch(e){toast(e.message,true)}
}
async function createMemoryFile(){
 const label=$('memoryNewFileName').value.trim();if(!label){toast('Enter a name for the memory file.',true);return}
 try{const result=await api('/api/memory/files',{method:'POST',body:JSON.stringify({server_id:memoryUi.serverId,label})});$('memoryNewFileName').value='';memoryUi.viewFile=result.fileName;clearMemoryEditor(false);await loadMemoryState(result.fileName);toast('Memory file created. It is not active for the model until selected.')}catch(e){toast(e.message,true)}
}
async function saveMemoryEntry(){
 if(!memoryUi.viewFile){toast('Select a memory file first.',true);return}
 const payload={server_id:memoryUi.serverId,fileName:memoryUi.viewFile,id:memoryUi.editingId,title:$('memoryTitle').value,category:$('memoryCategory').value,scope:$('memoryScope').value,content:$('memoryContent').value};
 try{const result=await api('/api/memory/memories',{method:'POST',body:JSON.stringify(payload)});await loadMemoryState(memoryUi.viewFile);openMemoryEntry(Number(result.id));toast(result.saved==='created'?'Memory created.':'Memory updated.')}catch(e){toast(e.message,true)}
}
async function deleteMemoryEntry(){
 if(!memoryUi.editingId)return;if(!confirm(`Delete "${$('memoryTitle').value}" from ${memoryUi.viewFile}? This cannot be undone.`))return;
 try{await api('/api/memory/memories/delete',{method:'POST',body:JSON.stringify({server_id:memoryUi.serverId,fileName:memoryUi.viewFile,id:memoryUi.editingId})});clearMemoryEditor(false);await loadMemoryState(memoryUi.viewFile);toast('Memory deleted.')}catch(e){toast(e.message,true)}
}
function copySelectedMemories(){
 if(!memoryUi.selectedIds.size)return;memoryUi.clipboardIds=[...memoryUi.selectedIds];memoryUi.clipboardSource=memoryUi.viewFile;renderMemorySelection();toast(`${memoryUi.clipboardIds.length} memories copied. Select another file and paste.`);
}
async function pasteCopiedMemories(){
 if(!memoryUi.clipboardIds.length||!memoryUi.viewFile||memoryUi.viewFile===memoryUi.clipboardSource)return;
 try{const result=await api('/api/memory/copy',{method:'POST',body:JSON.stringify({server_id:memoryUi.serverId,sourceFileName:memoryUi.clipboardSource,targetFileName:memoryUi.viewFile,ids:memoryUi.clipboardIds})});await loadMemoryState(memoryUi.viewFile);toast(`Copied ${result.copied}; skipped ${result.skipped} existing entries.`)}catch(e){toast(e.message,true)}
}
function wireMemoryUi(){
 $('memoryServerSelect').addEventListener('change',()=>{memoryUi.serverId=$('memoryServerSelect').value;memoryUi.loaded=false;memoryUi.viewFile='';memoryUi.files=[];memoryUi.memories=[];memoryUi.clipboardIds=[];memoryUi.editingId=null;loadMemoryState().catch(e=>toast(e.message,true))});
 $('memoryRefreshButton').addEventListener('click',()=>loadMemoryState(memoryUi.viewFile).then(()=>toast('Memory list refreshed.')).catch(e=>toast(e.message,true)));
 $('memoryCreateFileButton').addEventListener('click',createMemoryFile);
 $('memoryNewFileName').addEventListener('keydown',event=>{if(event.key==='Enter'){event.preventDefault();createMemoryFile()}});
 $('memorySearch').addEventListener('input',renderMemoryList);$('memoryCategoryFilter').addEventListener('change',renderMemoryList);
 $('memorySelectAll').addEventListener('change',()=>{$('memoryList').querySelectorAll('[data-memory-check]').forEach(box=>{box.checked=$('memorySelectAll').checked;const id=Number(box.dataset.memoryCheck);if(box.checked)memoryUi.selectedIds.add(id);else memoryUi.selectedIds.delete(id)});renderMemorySelection()});
 $('memoryCopyButton').addEventListener('click',copySelectedMemories);$('memoryPasteButton').addEventListener('click',pasteCopiedMemories);
 $('memorySaveButton').addEventListener('click',saveMemoryEntry);$('memoryDeleteButton').addEventListener('click',deleteMemoryEntry);
 $('memoryClearButton').addEventListener('click',()=>clearMemoryEditor());$('memoryContent').addEventListener('input',updateMemoryContentLength);
}

function serverStatus(s){return s.enabled===false?'<span class="status warn">Paused</span>':s.registered?'<span class="status good">Connected</span>':'<span class="status warn">Not connected</span>'}
function serverCard(s){const count=s.tools?.length||s.last_test_tool_count||0;return `<article class="server-card"><div class="card-head"><div class="icon">${s.transport==='http'?'↗':'⌘'}</div><div class="card-title"><strong>${esc(s.name)}</strong><small>${s.transport==='http'?'Remote MCP':'Local MCP'}</small></div>${serverStatus(s)}</div><div class="meta"><span>${count?count+' tools found':'Tools not checked yet'}</span>${s.disabled_tools?.length?`<span>· ${s.disabled_tools.length} hidden</span>`:''}</div><div class="card-actions"><button class="btn primary small" onclick="openServer('${esc(s.id)}')">Manage</button></div></article>`}
function renderGeneralServers(){const servers=state.servers||[];$('generalServers').innerHTML=servers.length?servers.map(serverCard).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No MCPs added yet</h3><p>Choose the folder containing an MCP server, or add a remote server.</p><button class="btn primary" onclick="chooseMcpFolder()">Choose MCP folder</button></div>'}
function render(){const servers=state.servers||[],integrations=state.integrations||[],lm=state.lmstudio||{};$('statServers').textContent=servers.length;$('statRegistered').textContent=servers.filter(s=>s.registered).length;$('statSpecialized').textContent=integrations.length;$('recentServers').innerHTML=servers.length?servers.slice(0,4).map(serverCard).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No MCPs added yet</h3><p>Add a server to give your model access to tools.</p><button class="btn primary" onclick="goGeneralAdd()">Add an MCP</button></div>';
const found=!!lm.app_installed;$('lmPill').textContent='LM Studio · '+(found?(lm.app_running?'Running':'Found'):'Not connected');$('sideLmStatus').textContent=found?(lm.app_running?'LM Studio running':'LM Studio found'):'LM Studio not connected';$('sideVersion').textContent='MCP Manager v'+(state.app?.version||'');$('lmStatusBadge').className='status '+(found?'good':'warn');$('lmStatusBadge').textContent=found?(lm.app_running?'Running':'Found'):'Not connected';$('lmStatusText').textContent=found?(lm.app_running?'LM Studio is running. Your MCP settings are ready.':'LM Studio is installed. Open it to use your tools.'):'Connect LM Studio so MCP Manager can add tools to it.';$('lmMeta').textContent=found?(lm.server_count||0)+' MCP server(s) in its configuration':'';
$('lmActions').innerHTML=found?(!lm.app_running?'<button class="btn small" onclick="openLmStudio()">Open LM Studio</button>':'<span class="muted">LM Studio is ready.</span>'):'<button class="btn primary" onclick="connectLmStudio()">Connect LM Studio</button>';$('lmConnectHint').classList.toggle('hide',found);renderGeneralServers();renderSpecializedCards();if(activePage==='memory'){renderMemoryShell();if(!memoryUi.loaded&&memoryUi.serverId)loadMemoryState().catch(e=>toast(e.message,true))}if(activeServer&&activePage==='general')renderServerDetail()}
async function refresh(){try{state=await api('/api/state');render()}catch(e){toast(e.message,true)}}
async function connectLmStudio(){try{const r=await api('/api/lmstudio/connect',{method:'POST',body:'{}'});if(!r.cancelled){await refresh();toast('LM Studio connected.')}}catch(e){toast(e.message,true)}}
async function openLmStudio(){try{await api('/api/lmstudio/open',{method:'POST',body:'{}'});toast('LM Studio opened.')}catch(e){toast(e.message,true)}}
async function chooseMcpFolder(){try{const result=await api('/api/pick-mcp-folder',{method:'POST',body:'{}'});if(result.cancelled)return;pendingFolder=result;showFolderPreview()}catch(e){toast(e.message,true)}}
function showFolderPreview(){const x=pendingFolder;if(!x)return;$('folderPreviewTitle').textContent=x.name||'MCP folder';$('folderPreviewBody').innerHTML=x.detected?`<div class="row" style="margin:10px 0"><span class="status good">${esc(x.kind||'MCP')}</span></div><p class="muted">${esc(x.name||'This MCP')} is ready to be added.</p>`:`<p class="muted">I couldn't identify the startup file automatically. Choose the file that starts this MCP.</p><button class="btn" onclick="pickMcpEntry()">Choose startup file</button>`;$('addFolderButton').disabled=!x.detected;$('folderPreviewModal').classList.add('open')}
function closeFolderPreview(){$('folderPreviewModal').classList.remove('open');pendingFolder=null}
async function pickMcpEntry(){try{const picked=await api('/api/pick-mcp-entry',{method:'POST',body:JSON.stringify({folder:pendingFolder.folder})});if(picked.cancelled)return;pendingFolder=picked;showFolderPreview()}catch(e){toast(e.message,true)}}
async function addSelectedFolder(){if(!pendingFolder)return;const b=$('addFolderButton');b.disabled=true;b.textContent='Setting up…';try{const r=await api('/api/add-from-folder',{method:'POST',body:JSON.stringify({folder:pendingFolder.folder,entry_file:pendingFolder.entry_file||''})});closeFolderPreview();await refresh();if(r.server?.id)openServer(r.server.id);toast(r.registered?'Added to LM Studio.':'Added, but LM Studio needs attention.',!r.registered)}catch(e){toast(e.message,true)}finally{b.disabled=!pendingFolder?.detected;b.textContent='Add to LM Studio'}}
function openNpmPackageModal(){
 $('npmMcpName').value='';$('npmMcpPackage').value='';$('npmMcpArgs').value='';
 $('npmPackageModal').classList.add('open')
}
async function openFilesystemMcpSetup(){
 try{
  const picked=await api('/api/pick-workspace-folder',{method:'POST',body:JSON.stringify({title:'Choose the folder the Filesystem MCP can access'})});
  if(picked.cancelled)return;
  $('npmMcpName').value='Filesystem';
  $('npmMcpPackage').value='@modelcontextprotocol/server-filesystem';
  $('npmMcpArgs').value=picked.folder;
  $('npmPackageModal').classList.add('open');
 }catch(e){toast(e.message,true)}
}
async function pickNpmArgumentFolder(){
 try{
  const picked=await api('/api/pick-workspace-folder',{method:'POST',body:JSON.stringify({title:'Choose a folder to pass to this MCP'})});
  if(!picked.cancelled){
   const current=$('npmMcpArgs').value.trim();
   $('npmMcpArgs').value=current?current+'\n'+picked.folder:picked.folder;
  }
 }catch(e){toast(e.message,true)}
}
async function addNpmPackageMcp(){
 const name=$('npmMcpName').value.trim(),pkg=$('npmMcpPackage').value.trim();
 const args=$('npmMcpArgs').value.split(/\r?\n/).map(x=>x.trim()).filter(Boolean);
 if(!pkg){toast('Enter an npm package name.',true);return}
 try{
  const r=await api('/api/add-npm-package',{method:'POST',body:JSON.stringify({name,package:pkg,args})});
  $('npmPackageModal').classList.remove('open');await refresh();
  if(r.server?.id)openServer(r.server.id);
  toast(r.message||'npm MCP added.',!r.registered);
 }catch(e){toast(e.message,true)}
}
function openRemoteModal(){$('remoteName').value='';$('remoteUrl').value='';$('remoteToken').value='';$('remoteModal').classList.add('open')}
async function addRemoteMcp(){const name=$('remoteName').value.trim(),url=$('remoteUrl').value.trim(),token=$('remoteToken').value.trim();if(!name||!url){toast('Enter a name and server address.',true);return}try{const r=await api('/api/add-remote',{method:'POST',body:JSON.stringify({name,url,token})});$('remoteModal').classList.remove('open');await refresh();if(r.server?.id)openServer(r.server.id);toast(r.registered?'Connected to LM Studio.':'Added, but could not connect to LM Studio.',!r.registered)}catch(e){toast(e.message,true)}}
function openServer(id){activeServer=id;activePage='general';navigate('general');renderServerDetail()}
function backToServers(){activeServer=null;$('serverDetail').classList.add('hide');$('generalList').classList.remove('hide');$('pageTitle').textContent='General Integrations';$('pageEyebrow').textContent=titles.general[0]}
function workspaceControlsHtml(s){
 const ws=s.workspace_controls;if(!ws)return '';
 const root=ws.workspace_root||ws.allowed_root||'';
 const lines=Math.max(100,Math.min(2000,Number(ws.max_read_lines)||500));
 const safeSelected=ws.permission_mode==='safe'?'selected':'';
 const operatorSelected=ws.permission_mode==='operator'?'selected':'';
 const restrictedSelected=ws.access_mode==='restricted'?'selected':'';
 const unrestrictedSelected=ws.access_mode==='unrestricted'?'selected':'';
 const error=ws.valid===false?'<div class="notice warn">Workspace settings need attention: '+esc(ws.error||'Invalid settings')+'. Review the settings file and its parent folder before saving; unsafe paths are not overwritten automatically.</div>':'';
 const status=ws.access_mode==='restricted'?'Restricted to the selected folder. Absolute paths outside it are rejected.':'Unrestricted access is enabled. The model can address other folders available to this account.';
 return `<div class="panel"><div class="section-head" style="margin-top:0"><div><h2>Workspace and read settings</h2><p>Choose exactly which folder the model can access and how much source one read call can return.</p></div><span class="status ${ws.access_mode==='restricted'?'good':'warn'}">${ws.access_mode==='restricted'?'Restricted':'Unrestricted'}</span></div>${error}
 <div class="field"><label>Workspace folder</label><div class="row"><input id="workspaceRoot_${esc(s.id)}" style="flex:1;min-width:0" value="${esc(root)}" placeholder="Choose the project folder"><button class="btn small" onclick="pickWorkspaceFolder('${esc(s.id)}')">Browse</button></div><small>This is the actual allowed root, not the MCP installation folder.</small></div>
 <div class="row" style="align-items:flex-start;gap:16px;flex-wrap:wrap">
  <div class="field" style="flex:1;min-width:220px"><label>Access boundary</label><select id="workspaceAccess_${esc(s.id)}"><option value="restricted" ${restrictedSelected}>Restricted — selected folder only</option><option value="unrestricted" ${unrestrictedSelected}>Unrestricted — any accessible folder</option></select></div>
  <div class="field" style="flex:1;min-width:220px"><label>Permission mode</label><select id="workspacePermission_${esc(s.id)}"><option value="safe" ${safeSelected}>Safe — read and search only</option><option value="operator" ${operatorSelected}>Operator — allow file changes</option></select></div>
 </div>
 <div class="field"><label>Maximum lines per read: <strong id="workspaceLinesValue_${esc(s.id)}">${lines}</strong></label><input id="workspaceLines_${esc(s.id)}" type="range" min="100" max="2000" step="25" value="${lines}" oninput="$('workspaceLinesValue_${esc(s.id)}').textContent=this.value"><small>Smaller limits reduce context per call; larger limits let the model retrieve more source in fewer calls. This sets the Unified MCP's per-read line ceiling.</small></div>
 <div class="row" style="justify-content:flex-end"><button class="btn primary" onclick="saveWorkspaceSettings('${esc(s.id)}',this)">Save workspace settings</button></div>
 <div class="notice ${ws.access_mode==='unrestricted'?'warn':''}" style="margin-top:12px">${status} ${ws.permission_mode==='operator'?'Operator Mode enables create, overwrite, move, rename, and delete within the access scope.':'Safe Mode disables file editing.'} Changes are reloaded by the running MCP. Reconnect in LM Studio if its tool list does not refresh.</div></div>`;
}
function renderServerDetail(){
 const s=state.servers.find(x=>x.id===activeServer);
 if(!s){backToServers();return}
 $('generalList').classList.add('hide');$('serverDetail').classList.remove('hide');
 $('pageTitle').textContent=s.name;$('pageEyebrow').textContent='MCP SERVER';
 const workspaceHtml=workspaceControlsHtml(s);
 const tools=s.tools||[],disabled=new Set(s.disabled_tools||[]);
 let toolsHtml='';
 if(s.transport==='http'){
  toolsHtml=tools.length
   ?`<div class="notice">Remote tools are listed here for inspection. LM Studio manages which remote tools are enabled.</div><div class="tool-list">${tools.map(t=>`<div class="tool"><div class="tool-info"><strong>${esc(t.name)}</strong><p>${esc(t.description||'No description provided.')}</p></div></div>`).join('')}</div>`
   :`<div class="empty"><h3>Check this remote MCP</h3><p>MCP Manager can initialize the remote MCP connection and list its available tools. It will not execute any tools.</p><button class="btn primary" onclick="discoverTools('${esc(s.id)}')">Check remote MCP</button></div>`;
 }else if(!tools.length){
  toolsHtml=`<div class="empty"><h3>Find this MCP’s tools</h3><p>MCP Manager can check which tools this server provides.</p><button class="btn primary" onclick="discoverTools('${esc(s.id)}')">Discover tools</button></div>`;
 }else{
  toolsHtml=`<div class="tool-list">${tools.map(t=>`<div class="tool"><div class="tool-info"><strong>${esc(t.name)}</strong><p>${esc(t.description||'No description provided.')}</p></div><label class="switch" title="Show or hide this tool in LM Studio"><input type="checkbox" ${disabled.has(t.name)?'':'checked'} onchange="toggleTool('${esc(s.id)}','${esc(t.name)}',this.checked,this)" aria-label="Enable ${esc(t.name)}"><span class="switch-ui"></span></label></div>`).join('')}</div>`;
 }
 $('serverDetail').innerHTML=`<div class="panel"><div class="row"><button class="btn small" onclick="backToServers()">← All MCPs</button><span class="spacer"></span>${serverStatus(s)}</div><div class="section-head"><div><h2>${esc(s.name)}</h2><p>${s.transport==='http'?'Remote MCP':'Local MCP'}</p></div><label class="switch"><span>Available in LM Studio</span><input type="checkbox" ${s.enabled!==false?'checked':''} onchange="toggleServer('${esc(s.id)}',this.checked,this)"><span class="switch-ui"></span></label></div><div class="row"><span class="muted" style="font-size:12px">${s.registered?'Connected to LM Studio':'Not connected to LM Studio'}</span><span class="spacer"></span><button class="btn small" onclick="discoverTools('${esc(s.id)}')">Refresh tools</button><button class="btn small danger" onclick="deleteServerById('${esc(s.id)}')">Remove MCP</button></div></div>${workspaceHtml}<div class="panel"><div class="section-head" style="margin-top:0"><div><h2>Available tools</h2><p>${s.transport==='http'?'Inspect the remote tool list; LM Studio manages selection.':'Switch off any tool you do not want this MCP to provide.'}</p></div></div>${toolsHtml}</div><div class="panel"><h2>Tool approvals</h2><p>LM Studio manages tool approvals. When it asks, choose <b>Allow once</b> or <b>Always allow</b>. Saved choices are managed in LM Studio under <b>App Settings → Tools &amp; Integrations</b>.</p><div class="row" style="margin-top:12px"><button class="btn small" onclick="openLmStudio()">Open LM Studio</button></div></div>`;
}
async function pickWorkspaceFolder(id){
 try{const result=await api('/api/pick-workspace-folder',{method:'POST',body:'{}'});if(!result.cancelled)$('workspaceRoot_'+id).value=result.folder}catch(e){toast(e.message,true)}
}
async function saveWorkspaceSettings(id,button){
 const root=$('workspaceRoot_'+id).value.trim();
 const access=$('workspaceAccess_'+id).value;
 const permission=$('workspacePermission_'+id).value;
 const lines=Number($('workspaceLines_'+id).value);
 if(!root){toast('Choose a workspace folder first.',true);return}
 if(access==='unrestricted'&&!confirm('Unrestricted access lets the model read or change files anywhere your account can access, depending on Permission Mode. Continue?'))return;
 if(permission==='operator'&&!confirm('Operator Mode allows the model to create, overwrite, move, rename, and delete files within the selected scope. Continue?'))return;
 if(button)button.disabled=true;
 try{
  const result=await api('/api/servers/'+encodeURIComponent(id)+'/workspace-settings',{method:'POST',body:JSON.stringify({workspace_root:root,access_mode:access,permission_mode:permission,max_read_lines:lines})});
  await refresh();if(activeServer===id)renderServerDetail();
  let message='Workspace saved. Root: '+result.workspace_root+'. Maximum read: '+result.max_read_lines+' lines.';
  if(result.lmstudio_warning)message+=' LM Studio entry was not updated: '+result.lmstudio_warning;
  else if(result.lmstudio_updated)message+=' LM Studio configuration was updated.';
  toast(message,!!result.lmstudio_warning);
 }catch(e){toast(e.message,true)}finally{if(button)button.disabled=false}
}
async function setWorkspaceMode(id,mode,control){
 if(mode==='operator'&&!confirm('Enable Operator Mode? This makes the edit tool available to the model. It can create, overwrite, move, rename, and delete files within the configured workspace scope. Continue?')){
  if(activeServer===id)renderServerDetail();
  return;
 }
 if(control)control.disabled=true;
 try{
  await api('/api/servers/'+encodeURIComponent(id)+'/workspace-mode',{method:'POST',body:JSON.stringify({permission_mode:mode})});
  let probe=null,probeError='';
  try{probe=await api('/api/servers/'+encodeURIComponent(id)+'/test',{method:'POST',body:'{}'});}
  catch(e){probeError=e.message;}
  await refresh();
  if(activeServer===id)renderServerDetail();
  let message='Workspace permission set to '+(mode==='operator'?'Operator Mode':'Safe Mode')+'.';
  if(probe)message+=' '+(probe.message||'Tool discovery refreshed.');
  if(probeError)message+=' Settings were saved, but tool discovery failed: '+probeError;
  message+=' Reconnect this MCP in LM Studio if the live tool list does not update.';
  toast(message,!!probeError);
 }catch(e){
  toast(e.message,true);
  if(activeServer===id)renderServerDetail();
 }
}
async function discoverTools(id){try{toast('Checking available tools…');const r=await api('/api/servers/'+encodeURIComponent(id)+'/test',{method:'POST',body:'{}'});await refresh();if(activeServer===id)renderServerDetail();toast(r.message||'Tool list refreshed.')}catch(e){toast(e.message,true)}}
async function toggleTool(id,name,enabled,control){if(control)control.disabled=true;try{await api('/api/servers/'+encodeURIComponent(id)+'/tool',{method:'POST',body:JSON.stringify({name,enabled})});await refresh();renderServerDetail();toast(enabled?'Tool enabled.':'Tool disabled.')}catch(e){toast(e.message,true);if(control)control.checked=!enabled; if(control)control.disabled=false}}
async function toggleServer(id,enabled,control){if(control)control.disabled=true;try{await api('/api/servers/'+encodeURIComponent(id)+'/enabled',{method:'POST',body:JSON.stringify({enabled})});await refresh();renderServerDetail();toast(enabled?'MCP enabled.':'MCP paused.')}catch(e){toast(e.message,true);if(control)control.checked=!enabled;if(control)control.disabled=false}}
async function deleteServerById(id){if(!confirm('Remove this MCP from MCP Manager and LM Studio? Its original files will stay on your computer.'))return;try{const s=state.servers.find(x=>x.id===id);if(s?.registered)await api('/api/servers/'+encodeURIComponent(id)+'/unregister',{method:'POST',body:'{}'});await api('/api/servers/'+encodeURIComponent(id),{method:'DELETE',body:'{}'});activeServer=null;await refresh();backToServers();toast('MCP removed.')}catch(e){toast(e.message,true)}}
async function importFromLM(){try{const r=await api('/api/import-lmstudio',{method:'POST',body:'{}'});await refresh();toast(r.imported?`Imported ${r.imported} MCP(s).`:'No new MCPs found.')}catch(e){toast(e.message,true)}}
function openExtensionChooser(){$('extensionFile').click()}
function renderSpecializedCards(){const items=state.integrations||[];$('specializedCards').innerHTML=items.length?items.map(i=>{const linked=state.servers.filter(s=>s.specialized_integration_id===i.id).length;return `<article class="integration-card"><div class="card-head"><div class="icon">🧩</div><div class="card-title"><strong>${esc(i.name)}</strong><small>v${esc(i.version)} · ${i.source==='local'?'Included':'Installed'}</small></div></div><p class="muted" style="margin-top:9px">${esc(i.description)}</p><div class="meta">${linked} connected MCP(s)</div><div class="card-actions"><button class="btn primary small" onclick="openSpecialized('${esc(i.id)}')">Open</button>${i.source==='installed'?`<button class="btn small danger" onclick="removeIntegration('${esc(i.id)}')">Remove</button>`:''}</div></article>`}).join(''):'<div class="empty" style="grid-column:1/-1"><h3>No specialized integrations yet</h3><p>Select a ZIP package supplied for a specialized integration. If you are adding an MCP server itself, go to General Integrations and choose its folder.</p><button class="btn primary" onclick="openExtensionChooser()">Choose integration ZIP</button></div>'}
function fieldHtml(f,v){const id='ext_'+f.key;let control='';if(f.type==='range'){control=`<div class="range-row"><input id="${esc(id)}" type="range" min="${f.min}" max="${f.max}" step="${f.step}" value="${esc(v)}" oninput="$('value_${esc(id)}').textContent=this.value+'${esc(f.suffix||'')}'"><span class="range-value" id="value_${esc(id)}">${esc(v)}${esc(f.suffix||'')}</span></div>`}else if(f.type==='select'){control=`<select id="${esc(id)}">${(f.options||[]).map(o=>`<option value="${esc(o)}" ${String(o)===String(v)?'selected':''}>${esc(o)}</option>`).join('')}</select>`}else if(f.type==='checkbox'){control=`<input id="${esc(id)}" type="checkbox" ${v?'checked':''}>`}else if(f.type==='textarea'){control=`<textarea id="${esc(id)}">${esc(v)}</textarea>`}else{control=`<input id="${esc(id)}" type="${f.type==='password'?'password':f.type==='url'?'url':f.type==='number'?'number':'text'}" value="${esc(v)}">`}return `<div class="field"><label>${esc(f.label)}</label>${control}${f.help?`<small>${esc(f.help)}</small>`:''}</div>`}
function openSpecialized(id,serverId=''){const integ=state.integrations.find(i=>i.id===id);if(!integ)return;activeIntegration=id;activeIntegrationServer=serverId||'';const choices=state.servers.map(s=>`<option value="${esc(s.id)}" ${s.id===activeIntegrationServer?'selected':''}>${esc(s.name)}</option>`).join('');let selected=state.servers.find(s=>s.id===activeIntegrationServer)||state.servers.find(s=>s.specialized_integration_id===id)||null;if(!activeIntegrationServer&&selected)activeIntegrationServer=selected.id;const settings=selected?.settings?.[id]||{};const forms=(integ.fields||[]).map(f=>fieldHtml(f,settings[f.key]??f.default??'')).join('');const trustNotice=(integ.trusted_code||integ.dashboard)?`<div class="notice warning"><strong>Executable integration content</strong><p>This integration includes a Python backend and/or an interactive dashboard served on MCP Manager's origin. Python backend code runs with the same operating-system permissions as MCP Manager, and dashboard scripts can use its local API. Neither is isolated in a sandbox. Only use packages from sources you trust.</p></div>`:'';const dashboard=integ.dashboard?`<div class="section-head"><div><h2>${esc(integ.name)} dashboard</h2></div></div><div class="frame-wrap"><iframe src="/specialized/${encodeURIComponent(id)}/dashboard?server_id=${encodeURIComponent(selected?.id||'')}" title="${esc(integ.name)} dashboard"></iframe></div>`:'';$('specializedDetail').classList.remove('hide');$('specializedDetail').innerHTML=`<div class="panel"><div class="row"><div><div class="eyebrow">SPECIALIZED INTEGRATION</div><h2>${esc(integ.name)}</h2><p>${esc(integ.description)}</p></div><span class="spacer"></span><button class="btn small" onclick="closeSpecialized()">Close</button></div>${trustNotice}<div class="field"><label>Choose the MCP this dashboard belongs to</label><select id="integrationServer" onchange="selectIntegrationServer('${esc(id)}',this.value)"><option value="">Choose an MCP</option>${choices}</select></div>${selected?`<span class="status ${selected.registered?'good':'warn'}">${selected.registered?'Connected':'Not connected'}</span>`:'<div class="notice">Add the MCP in General Integrations first, then come back here.</div>'}${forms?`<div class="section-head"><div><h2>Settings</h2></div></div>${forms}<div class="row" style="justify-content:flex-end"><button class="btn primary" onclick="saveSpecializedSettings('${esc(id)}','${esc(selected?.id||'')}')" ${selected?'':'disabled'}>Save settings</button></div>`:''}${dashboard}</div>`;}
function selectIntegrationServer(id,serverId){activeIntegrationServer=serverId;if(serverId){const server=state.servers.find(s=>s.id===serverId);if(server&&server.specialized_integration_id!==id)api('/api/servers/'+encodeURIComponent(serverId)+'/attach',{method:'POST',body:JSON.stringify({integration_id:id})}).then(refresh).then(()=>openSpecialized(id,serverId)).catch(e=>toast(e.message,true));else openSpecialized(id,serverId)}else openSpecialized(id,'')}
async function saveSpecializedSettings(id,serverId){if(!serverId){toast('Choose an MCP first.',true);return}const integ=state.integrations.find(i=>i.id===id),settings={};for(const f of integ.fields||[]){const el=$('ext_'+f.key);if(el)settings[f.key]=f.type==='checkbox'?el.checked:['number','range'].includes(f.type)?Number(el.value):el.value}try{await api('/api/specialized/'+encodeURIComponent(id)+'/settings',{method:'POST',body:JSON.stringify({server_id:serverId,settings})});await refresh();openSpecialized(id,serverId);toast('Settings saved.')}catch(e){toast(e.message,true)}}
async function installExtension(event){const file=event.target.files[0];if(!file)return;try{const bytes=new Uint8Array(await file.arrayBuffer());let binary='';for(let i=0;i<bytes.length;i+=0x8000)binary+=String.fromCharCode(...bytes.subarray(i,i+0x8000));const r=await api('/api/specialized/install',{method:'POST',body:JSON.stringify({archive:btoa(binary)})});await refresh();toast('Added '+r.name+'.')}catch(e){toast(e.message,true)}event.target.value=''}
async function removeIntegration(id){if(!confirm('Remove this specialized integration? Its MCP server will remain in General Integrations.'))return;try{await api('/api/specialized/'+encodeURIComponent(id),{method:'DELETE'});activeIntegration=null;await refresh();$('specializedDetail').classList.add('hide');toast('Integration removed.')}catch(e){toast(e.message,true)}}
function closeSpecialized(){activeIntegration=null;activeIntegrationServer='';$('specializedDetail').classList.add('hide')}
wireMemoryUi();refresh();setInterval(refresh,15000);
</script></body></html>'''

def local_http_request_allowed(host_header: str, origin: str | None = None, port: int = PORT) -> bool:
    """Reject non-loopback Host headers and cross-origin browser requests."""
    allowed_hosts = {"localhost", "127.0.0.1", "::1"}
    try:
        host = urlparse(f"http://{host_header}")
        if host.username or host.password or (host.hostname or "").casefold() not in allowed_hosts:
            return False
        if host.port != port or host.path or host.params or host.query or host.fragment:
            return False
        if not origin:
            # Non-browser local clients often omit Origin; the Host check still applies.
            return True
        parsed_origin = urlparse(origin)
        if parsed_origin.scheme != "http" or parsed_origin.username or parsed_origin.password:
            return False
        if (parsed_origin.hostname or "").casefold() not in allowed_hosts:
            return False
        if parsed_origin.port != port or parsed_origin.path not in {"", "/"}:
            return False
        if parsed_origin.params or parsed_origin.query or parsed_origin.fragment:
            return False
        return True
    except (TypeError, ValueError):
        return False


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
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Security-Policy", "frame-ancestors 'self'")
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
        return local_http_request_allowed(
            self.headers.get("Host", ""),
            self.headers.get("Origin"),
        )

    def _error(self, exc: Exception) -> None:
        code = 404 if isinstance(exc, KeyError) else 400
        message = redact_sensitive_text(str(exc).strip("'"))
        log("ERROR", message)
        self._json(code, {"error": message})

    def do_GET(self) -> None:  # noqa: N802
        if not self._origin_ok():
            self._json(403, {"error": "Local request host/origin rejected."})
            return
        path = urlparse(self.path).path
        try:
            if path in {"/", "/index.html"}:
                self._send(200, HTML.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/state":
                self._json(200, public_state())

            elif path == "/api/memory/state":
                server_id = parse_qs(urlparse(self.path).query).get("server_id", [""])[0]
                self._json(200, run_unified_memory(server_id, "state"))
            elif path == "/api/memory/memories":
                query = parse_qs(urlparse(self.path).query)
                server_id = query.get("server_id", [""])[0]
                file_name = query.get("fileName", [""])[0]
                if not file_name:
                    raise ValueError("Select a memory file first.")
                self._json(200, run_unified_memory(server_id, "memories", {"fileName": file_name}))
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
                    self._json(200, public_server_record(server))
                elif dashboard_match:
                    integration = get_integration(unquote(dashboard_match.group(1)))
                    if not integration or not integration.get("dashboard"):
                        self._json(404, {"error": "This integration has no dashboard file."})
                        return
                    file_path = safe_extension_file(
                        Path(integration["folder"]),
                        safe_relative_path(integration["dashboard"]),
                    )
                    if file_path is None:
                        self._json(400, {"error": "Invalid dashboard path."})
                        return
                    self._send(200, file_path.read_bytes(), "text/html; charset=utf-8")
                else:
                    self._json(404, {"error": "Not found."})
        except Exception as exc:
            self._error(exc)

    def do_POST(self) -> None:  # noqa: N802
        if not self._origin_ok():
            self._json(403, {"error": "Local request host/origin rejected."})
            return
        path = urlparse(self.path).path
        try:
            payload = self._body()

            if path == "/api/memory/active":
                self._json(200, run_unified_memory(str(payload.get("server_id", "")), "active", payload))
                return
            if path == "/api/memory/files":
                self._json(201, run_unified_memory(str(payload.get("server_id", "")), "create_file", payload))
                return
            if path == "/api/memory/memories":
                self._json(200, run_unified_memory(str(payload.get("server_id", "")), "save", payload))
                return
            if path == "/api/memory/memories/delete":
                self._json(200, run_unified_memory(str(payload.get("server_id", "")), "delete", payload))
                return
            if path == "/api/memory/copy":
                self._json(200, run_unified_memory(str(payload.get("server_id", "")), "copy", payload))
                return
            if path == "/api/lmstudio/connect":
                selected = choose_lmstudio_folder()
                if not selected:
                    self._json(200, {"cancelled": True})
                    return
                self._json(200, {"connected": True, "executable": selected})
                return
            if path == "/api/lmstudio/open":
                status = lmstudio_status()
                executable = str(status.get("executable", ""))
                if not executable or not Path(executable).is_file():
                    raise RuntimeError("LM Studio could not be located on this computer.")
                if not status.get("app_running"):
                    if os.name == "nt":
                        subprocess.Popen([executable], cwd=str(Path(executable).parent), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    elif sys.platform == "darwin":
                        subprocess.Popen(["open", "-a", "LM Studio"])
                    else:
                        subprocess.Popen([executable], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                self._json(200, {"opened": True})
                return
            if path == "/api/pick-workspace-folder":
                title = str(payload.get("title") or "Choose the folder the model is allowed to access").strip()[:160]
                selected = choose_mcp_folder(title or "Choose a folder")
                if not selected:
                    self._json(200, {"cancelled": True})
                    return
                folder = Path(selected).expanduser().resolve()
                if not folder.is_dir():
                    raise ValueError("Choose an existing folder.")
                self._json(200, {"folder": str(folder)})
                return
            if path == "/api/pick-mcp-folder":
                selected = choose_mcp_folder()
                if not selected:
                    self._json(200, {"cancelled": True})
                    return
                try:
                    self._json(200, inspect_mcp_folder(selected))
                except ValueError as exc:
                    self._json(200, {"folder": selected, "name": Path(selected).name, "detected": False, "inspect_error": str(exc)})
                return
            if path == "/api/pick-mcp-entry":
                selected = choose_mcp_entry(str(payload.get("folder", "")))
                if not selected:
                    self._json(200, {"cancelled": True})
                    return
                self._json(200, inspect_mcp_entry(str(payload.get("folder", "")), selected))
                return
            if path == "/api/add-from-folder":
                self._json(200, add_folder_mcp(str(payload.get("folder", "")), str(payload.get("entry_file", ""))))
                return
            if path == "/api/add-npm-package":
                result = add_npm_package_mcp(payload)
                self._json(201, result)
                return
            if path == "/api/add-remote":
                name = str(payload.get("name", "")).strip()
                url = str(payload.get("url", "")).strip()
                token = str(payload.get("token", "")).strip()
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                record = validate_server({"name": name, "transport": "http", "url": url, "headers": headers})
                cfg = load_config()
                if any(str(x.get("name", "")).casefold() == name.casefold() for x in cfg["servers"]):
                    record["id"] = f"{record['id']}-{uuid.uuid4().hex[:4]}"
                    record["lmstudio_key"] = record["id"]
                cfg["servers"].append(record)
                save_config(cfg)
                registered = False
                try:
                    apply_server_to_lmstudio(record["id"])
                    registered = True
                except Exception as exc:
                    log("WARNING", f"Remote MCP '{name}' was saved but not linked to LM Studio: {exc}")
                self._json(200, {
                    "server": {
                        "id": record["id"],
                        "name": record["name"],
                        "transport": record["transport"],
                    },
                    "registered": registered,
                })
                return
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
                self._json(200, {"server": public_server_record(record)})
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
            workspace_settings_match = re.fullmatch(r"/api/servers/([^/]+)/workspace-settings", path)
            if workspace_settings_match:
                sid = unquote(workspace_settings_match.group(1))
                cfg = load_config()
                server = next((item for item in cfg["servers"] if item.get("id") == sid), None)
                if not server:
                    raise KeyError("MCP server not found.")
                result = set_unified_workspace_settings(server, payload)
                save_config(cfg)
                if server.get("lmstudio_registered"):
                    try:
                        apply_server_to_lmstudio(sid)
                        result["lmstudio_updated"] = True
                    except Exception as exc:
                        result["lmstudio_updated"] = False
                        result["lmstudio_warning"] = str(exc)[:400]
                log("INFO", f"Updated Unified MCP '{server.get('name', sid)}' workspace settings.")
                self._json(200, result)
                return
            workspace_mode_match = re.fullmatch(r"/api/servers/([^/]+)/workspace-mode", path)
            if workspace_mode_match:
                sid = unquote(workspace_mode_match.group(1))
                cfg = load_config()
                server = next((item for item in cfg["servers"] if item.get("id") == sid), None)
                if not server:
                    raise KeyError("MCP server not found.")
                permission_mode = str(payload.get("permission_mode", "")).strip().lower()
                result = set_unified_workspace_permission(server, permission_mode)
                log("INFO", f"Set Unified MCP '{server.get('name', sid)}' to {permission_mode} mode.")
                self._json(200, result)
                return
            tool_match = re.fullmatch(r"/api/servers/([^/]+)/tool", path)
            if tool_match:
                sid = unquote(tool_match.group(1))
                tool_name = str(payload.get("name", ""))
                enabled = bool(payload.get("enabled", True))
                cfg = load_config()
                server = next((item for item in cfg["servers"] if item.get("id") == sid), None)
                if not server:
                    raise KeyError("MCP server not found.")
                if server.get("transport") != "stdio":
                    raise ValueError("Individual tool switches are currently available for local MCP servers.")
                known = {str(tool.get("name", "")) for tool in server.get("tools", []) if isinstance(tool, dict)}
                if tool_name not in known:
                    raise ValueError("Refresh the tool list before changing this tool.")
                previous = list(server.get("disabled_tools", []))
                disabled = set(previous)
                if enabled:
                    disabled.discard(tool_name)
                else:
                    disabled.add(tool_name)
                server["disabled_tools"] = sorted(disabled)
                save_config(cfg)
                try:
                    if server.get("lmstudio_registered"):
                        apply_server_to_lmstudio(sid)
                except Exception:
                    rollback = load_config()
                    item = next((x for x in rollback["servers"] if x.get("id") == sid), None)
                    if item:
                        item["disabled_tools"] = previous
                        save_config(rollback)
                    raise
                self._json(200, {"name": tool_name, "enabled": enabled, "disabled_tools": server["disabled_tools"]})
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
                    if enabled:
                        apply_server_to_lmstudio(sid)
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



def run_stdio_proxy(server_id: str) -> int:
    """Run a local MCP and enforce Manager's per-tool availability switches."""
    try:
        config = load_config()
        server = next((item for item in config["servers"] if item.get("id") == server_id), None)
        if not server or server.get("transport") != "stdio":
            raise RuntimeError("The configured local MCP could not be found.")
        command = str(server.get("command", "")).strip()
        if not command:
            raise RuntimeError("The MCP has no startup command.")
        args = [str(value) for value in server.get("args", [])]
        env = os.environ.copy()
        env.update({str(key): str(value) for key, value in (server.get("env") or {}).items()})
        env["MCP_MANAGER_HOME"] = str(DATA_DIR)
        cwd = str(server.get("cwd", "")).strip() or None
        executable = shutil.which(command) or command
        argv = [executable, *args]
        popen_args = build_process_args(argv)
        child = subprocess.Popen(
            popen_args, cwd=cwd, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
    except Exception as exc:
        print(f"MCP Manager could not start this MCP: {exc}", file=sys.stderr, flush=True)
        return 1

    pending_methods: dict[str, str] = {}
    pending_lock = threading.Lock()
    output_lock = threading.Lock()
    input_queue: queue.Queue[str | None] = queue.Queue()

    def emit(message: dict[str, Any]) -> None:
        with output_lock:
            try:
                sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
                sys.stdout.flush()
            except Exception:
                pass

    def current_disabled_tools() -> set[str]:
        latest = load_config()
        entry = next((item for item in latest["servers"] if item.get("id") == server_id), None)
        if not entry or entry.get("transport") != "stdio":
            raise RuntimeError("The MCP is missing or is no longer a local stdio server in the current Manager configuration.")
        enabled = entry.get("enabled", True)
        if not isinstance(enabled, bool) or not enabled:
            raise RuntimeError("The MCP is disabled or has an invalid enabled flag in the current Manager configuration.")
        disabled = entry.get("disabled_tools", [])
        if not isinstance(disabled, list) or any(not isinstance(name, str) or not name for name in disabled):
            raise RuntimeError("The MCP tool permission list is invalid.")
        return set(disabled)

    def child_stdout() -> None:
        assert child.stdout
        for raw in child.stdout:
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
                if not isinstance(message, dict):
                    continue
            except json.JSONDecodeError:
                print("MCP Manager ignored non-protocol output from the MCP process.", file=sys.stderr, flush=True)
                continue
            if "id" in message:
                request_key = json.dumps(message.get("id"), sort_keys=True)
                with pending_lock:
                    method = pending_methods.pop(request_key, "")
                if method == "tools/list" and isinstance(message.get("result"), dict):
                    try:
                        disabled = current_disabled_tools()
                    except Exception as exc:
                        log("ERROR", f"Blocked MCP tool discovery because Manager permissions could not be verified: {exc}")
                        message = {
                            "jsonrpc": "2.0",
                            "id": message.get("id"),
                            "error": {
                                "code": -32603,
                                "message": "MCP Manager could not verify tool permissions; tool discovery is blocked.",
                            },
                        }
                    else:
                        tool_items = message["result"].get("tools", [])
                        if isinstance(tool_items, list) and disabled:
                            message["result"]["tools"] = [
                                tool for tool in tool_items
                                if not isinstance(tool, dict) or str(tool.get("name", "")) not in disabled
                            ]
            emit(message)

    def child_stderr() -> None:
        assert child.stderr
        for raw in child.stderr:
            text = raw.rstrip()
            if text:
                print(text, file=sys.stderr, flush=True)

    def parent_stdin() -> None:
        try:
            for raw in sys.stdin:
                input_queue.put(raw)
        finally:
            input_queue.put(None)

    threading.Thread(target=child_stdout, daemon=True, name="mcp-proxy-stdout").start()
    threading.Thread(target=child_stderr, daemon=True, name="mcp-proxy-stderr").start()
    threading.Thread(target=parent_stdin, daemon=True, name="mcp-proxy-stdin").start()
    try:
        while child.poll() is None:
            try:
                raw = input_queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if raw is None:
                try:
                    if child.stdin:
                        child.stdin.close()
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
                except Exception:
                    pass
                break
            line = raw.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(message, dict):
                continue
            method = str(message.get("method", ""))
            params = message.get("params", {})
            if method == "tools/call" and isinstance(params, dict):
                name = str(params.get("name", ""))
                try:
                    disabled = current_disabled_tools()
                except Exception as exc:
                    log("ERROR", f"Blocked MCP tool call because Manager permissions could not be verified: {exc}")
                    emit({
                        "jsonrpc": "2.0", "id": message.get("id"),
                        "error": {
                            "code": -32603,
                            "message": "MCP Manager could not verify tool permissions; the call is blocked.",
                        },
                    })
                    continue
                if name and name in disabled:
                    emit({
                        "jsonrpc": "2.0", "id": message.get("id"),
                        "error": {"code": -32602, "message": f"The '{name}' tool is disabled in MCP Manager."},
                    })
                    continue
            if "id" in message and method:
                with pending_lock:
                    pending_methods[json.dumps(message.get("id"), sort_keys=True)] = method
            if child.stdin is None:
                break
            try:
                child.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
                child.stdin.flush()
            except (BrokenPipeError, OSError):
                break
    finally:
        try:
            if child.stdin:
                child.stdin.close()
        except Exception:
            pass
        if child.poll() is None:
            try:
                child.terminate()
                child.wait(timeout=2)
            except Exception:
                try:
                    child.kill()
                except Exception:
                    pass
    return child.returncode or 0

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
        if os.environ.get("MCP_MANAGER_NO_BROWSER") != "1":
            threading.Timer(0.8, lambda: webbrowser.open(f"http://{HOST}:{PORT}")).start()
        httpd.serve_forever(poll_interval=0.4)
    except KeyboardInterrupt:
        print("\nShutting down MCP Manager...")
    finally:
        httpd.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    if len(sys.argv) >= 3 and sys.argv[1] == "--mcp-proxy":
        raise SystemExit(run_stdio_proxy(sys.argv[2]))
    main()
