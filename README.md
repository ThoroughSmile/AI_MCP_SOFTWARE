# UNIFIED PROJECT — Manager v1.0.0

UNIFIED PROJECT — Manager is a local-first interface for configuring MCP servers and managing the tools exposed to LM Studio.

## Start

Run `app.py` with Python 3.10 or newer. MCP Manager uses the Python standard library and stores its settings under `~/.mcp-manager` (on Windows, in the user profile). The existing double-click `app.py` workflow is supported.

## Add MCP servers

General Integrations supports existing local MCP folders, remote HTTP MCP endpoints, imported LM Studio configurations, and npm packages.

For an npm package, select **Add npm package**, enter its package name, and provide optional command-line arguments one per line. The **Install Filesystem MCP** shortcut pre-fills the official package and asks you to choose its allowed folder. MCP Manager uses `npx` and its local stdio proxy so Windows `.cmd` launchers are handled consistently. The first start may download the package. Only install packages from publishers you trust: package code runs with the same operating-system permissions as the account running the MCP.

Package runtime requirements vary. Check the package documentation before connecting it. For example, the current official Model Context Protocol Filesystem MCP package requires Node.js 24 or later.

## Unified MCP workspace controls

When a configured local Unified MCP is selected, its settings panel lets you choose:

- The exact folder the model can access.
- Restricted access to that folder, or Unrestricted access.
- Safe Mode (read/search only) or Operator Mode (file changes enabled).
- Maximum lines returned by one read call, from 100 to 2,000.

The folder picker sets the selected folder directly in the Unified MCP's existing `workspace-settings.json`. Restricted mode checks resolved paths against that folder, including absolute paths. Settings changes are picked up by the running Unified MCP; MCP Manager also updates the saved launch environment for the next start. Existing settings are backed up before replacement. Both applications reject symlinked/non-regular workspace settings directories and files; workspace settings files larger than 64 KB are rejected, and MCP Manager refuses to overwrite invalid settings automatically.

## Memory

The Memory page manages the same storage used by Unified MCP; it does not create a second memory database. The three built-in profiles are Save File 1, Save File 2, and Save File 3. Existing Personal, Projects, and Reference databases are renamed in place on upgrade, and the previously active profile is carried across.

## Data and permissions

MCP Manager does not copy project files or memory databases into its own configuration folder. It stores server definitions and connection settings locally. The Manager data directory, config file, and specialized-integration install root must be real directories/files rather than symbolic links; those checks are repeated before configuration writes. `config.json` is limited to 4 MB. On POSIX systems, Manager restricts its data/install directories to mode `0700` and its private config to `0600`; Windows relies on the current user profile's inherited ACLs. The dashboard receives an allowlisted server summary, not saved commands, arguments, working-directory paths, remote URLs, environment values, or HTTP headers. Remote MCP bearer tokens are stored locally and omitted from add-server API responses. Remote servers and npm packages should only be added when their publishers and requested permissions are understood.


## Security notes

MCP Manager binds its dashboard to loopback only and validates the HTTP Host header and browser Origin on requests. Remote MCP discovery refuses HTTP redirects and rejects credentials embedded in endpoint URLs, preventing bearer tokens from being forwarded to a redirected destination. Remote probe diagnostics and stored tool metadata redact configured HTTP header values and sensitive URL query parameters. Local stdio probe diagnostics and stored tool metadata redact environment values and command-line arguments associated with sensitive keys; raw argument lists are not included in process-exit errors. Remote endpoints that use custom headers or credentials must use HTTPS; plain HTTP is limited to loopback development endpoints. Local stdio MCP commands and npm-installed MCPs run as child processes with the current user's operating-system permissions. Per-tool filters limit which tools are exposed through the Manager proxy; they are not an OS sandbox. If Manager cannot reload or validate a server's current enabled/filter settings, the proxy blocks tool discovery and calls rather than failing open. Specialized integration packages can include executable Python backends and interactive HTML/JavaScript dashboards. Backends are loaded only when the corresponding integration action is invoked, but they run inside MCP Manager with the same operating-system permissions as the Manager process. Dashboards are embedded on Manager's origin and can call its local API. These execution paths are **not sandboxed**; install local servers and integrations only from sources you trust. Separate restricted workers and an isolated dashboard origin/capability bridge are future hardening requirements.

Integration ZIP uploads are limited by compressed and uncompressed size, entry count, path safety, duplicate paths, and unsupported/symbolic-link file types. The integration catalog also ignores symlinked package directories, manifests, and referenced backend/dashboard files. Numeric extension-field defaults and limits are normalized so non-finite or invalid bounds cannot produce malformed API state.
