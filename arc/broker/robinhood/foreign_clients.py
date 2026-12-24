"""Find other AI clients on this Mac set up for Robinhood's MCP (E29.5b, PLAN D142).

A second local client could trade the account without Arc's gate, or race Arc's
single-use refresh token. Robinhood has no tool that lists connected agents, so this
reads the agent config files on disk and looks for the host ``agent.robinhood.com``
in their MCP server entries. Read-only, and it returns client name + file path only:
no file content, server name, token, env value or parser message leaves this module.

Paths, each from the tool's own docs (read 2026-12-24) or its installed source:

* Claude Code: ``~/.claude.json`` (user and per-project servers), ``<project>/.mcp.json``,
  ``managed-mcp.json`` / ``managed-settings.json`` under
  ``/Library/Application Support/ClaudeCode``, installed plugins under
  ``~/.claude/plugins/{cache,synced}`` and ``~/.claude/skills``
  (code.claude.com/docs/en/mcp, /managed-mcp, /plugins/loading).
* Claude Desktop: ``~/Library/Application Support/Claude/claude_desktop_config.json``
  (modelcontextprotocol.io/docs/develop/connect-local-servers).
* Codex: ``~/.codex/config.toml``, ``~/.codex/<profile>.config.toml``,
  ``<project>/.codex/config.toml``, ``/etc/codex/config.toml``
  (developers.openai.com/codex/config-file/config-basic, /config-advanced).
* Cursor: ``~/.cursor/mcp.json``, ``<project>/.cursor/mcp.json``
  (cursor.com/docs/context/mcp).
* Hermes: ``config.yaml`` and ``plugins/*/mcp.json`` of the default home and of every
  ``~/.hermes/profiles/<name>`` (``tools/mcp_tool_config.py``, ``agent_plugins.py``).

Projects are the ones Claude Code (``projects`` in ``~/.claude.json``) or Codex
(``[projects."<path>"]``) recorded. Not visible here: cloud connectors, a config home
moved by ``CLAUDE_CONFIG_DIR`` / ``CODEX_HOME``, servers passed on a command line,
packaged ``.mcpb`` bundles, and other machines (docs/OPS.md § Live runbook).
"""

from __future__ import annotations

import json
import os
import tomllib
from pathlib import Path
from typing import Any, Literal

import structlog
import yaml
from pydantic import BaseModel, ConfigDict

__all__ = ["ROBINHOOD_MCP_HOST", "ForeignClient", "scan_local_agent_configs"]

log = structlog.get_logger(__name__)

ROBINHOOD_MCP_HOST = "agent.robinhood.com"

#: Keys that hold MCP server definitions. Only text under them counts in a mixed config
#: (``~/.claude.json`` also keeps prompts and history, which may mention the host).
_SERVER_KEYS = frozenset({"mcpServers", "managedMcpServers", "mcp_servers"})
#: Plugin trees are shallow: ``cache/<marketplace>/<plugin>/<version>/.claude-plugin``.
_MAX_DEPTH = 5


class ForeignClient(BaseModel):
    """One agent config with a Robinhood MCP entry, or one that could not be checked."""

    model_config = ConfigDict(frozen=True)

    client: str
    path: str  # ``~`` for the home directory
    status: Literal["found", "unproven"]


def _mentions_host(node: Any) -> bool:
    if isinstance(node, str):
        return ROBINHOOD_MCP_HOST in node.lower()
    if isinstance(node, dict):
        return any(_mentions_host(v) for v in node.values())
    if isinstance(node, list):
        return any(_mentions_host(v) for v in node)
    return False


def _server_entry(node: Any) -> bool:
    """The host appears under an MCP server key, at any depth."""
    if isinstance(node, dict):
        return any(
            _mentions_host(v) if k in _SERVER_KEYS else _server_entry(v) for k, v in node.items()
        )
    if isinstance(node, list):
        return any(_server_entry(v) for v in node)
    return False


def _parse(path: Path, raw: bytes) -> Any:
    text = raw.decode("utf-8-sig")
    if path.suffix == ".toml":
        return tomllib.loads(text)
    if path.suffix in {".yaml", ".yml"}:
        loader = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
        return yaml.load(text, Loader=loader)  # noqa: S506 - a safe loader either way
    return json.loads(text)


class _Scan:
    def __init__(self, home: Path) -> None:
        self.home = home
        self.found: dict[str, ForeignClient] = {}
        self.seen: set[Path] = set()

    def report(self, client: str, path: Path, status: Literal["found", "unproven"]) -> None:
        shown = str(path)
        if path.is_relative_to(self.home):
            shown = str(Path("~") / path.relative_to(self.home))
        self.found.setdefault(shown, ForeignClient(client=client, path=shown, status=status))

    def file(self, client: str, path: Path, *, whole: bool = False) -> Any:
        """Check one config; its parsed content (``None`` when missing or unproven).

        *whole*: the file holds only MCP servers, so any mention of the host counts.
        """
        if path in self.seen:
            return None
        try:
            raw = path.read_bytes()
        except (FileNotFoundError, NotADirectoryError):
            return None
        except OSError:
            self.report(client, path, "unproven")
            return None
        self.seen.add(path)
        try:
            node = _parse(path, raw)
            hit = _mentions_host(node) if whole else _server_entry(node)
        except Exception:  # noqa: BLE001 - parser text can quote the file: never keep it
            self.report(client, path, "unproven")
            return None
        if hit:
            self.report(client, path, "found")
        return node

    def children(self, client: str, folder: Path) -> list[Path]:
        try:
            return sorted(folder.iterdir())
        except (FileNotFoundError, NotADirectoryError):
            return []
        except OSError:
            self.report(client, folder, "unproven")
            return []

    def tree(self, client: str, root: Path, names: frozenset[str]) -> None:
        """Check every file called one of *names* under *root* (bounded depth)."""

        def unreadable(exc: OSError) -> None:
            if not isinstance(exc, FileNotFoundError | NotADirectoryError):
                self.report(client, Path(exc.filename or root), "unproven")

        for at, dirs, files in os.walk(root, onerror=unreadable, followlinks=True):
            here = Path(at)
            # Claude Code marks a replaced or uninstalled plugin version this way.
            if ".orphaned_at" in files or len(here.relative_to(root).parts) >= _MAX_DEPTH:
                dirs.clear()
            if ".orphaned_at" in files:
                continue
            for name in sorted(names.intersection(files)):
                self.file(client, here / name, whole=name != "plugin.json")


def _projects(*configs: Any) -> list[Path]:
    """Project folders recorded by Claude Code or Codex (both use a ``projects`` map)."""
    out: set[Path] = set()
    for cfg in configs:
        projects = cfg.get("projects") if isinstance(cfg, dict) else None
        if isinstance(projects, dict):
            out |= {Path(p) for p in projects if isinstance(p, str) and Path(p).is_absolute()}
    return sorted(out)


def scan_local_agent_configs(
    home: Path | None = None, *, system_root: Path = Path("/")
) -> list[ForeignClient]:
    """Every local agent config with a Robinhood MCP entry, or that cannot be checked.

    A missing file is not a finding. A file or folder that exists but cannot be read or
    parsed is ``unproven``. Arc's own ``~/.arc/robinhood/`` is never looked at.
    """
    home = home or Path.home()
    s = _Scan(home)

    claude = s.file("Claude Code", home / ".claude.json")
    managed = system_root / "Library/Application Support/ClaudeCode"
    s.file("Claude Code", managed / "managed-mcp.json", whole=True)
    s.file("Claude Code", managed / "managed-settings.json")
    plugin_files = frozenset({".mcp.json", "plugin.json"})
    for sub in ("plugins/cache", "plugins/synced", "skills"):
        s.tree("Claude Code", home / ".claude" / sub, plugin_files)

    s.file(
        "Claude Desktop",
        home / "Library/Application Support/Claude/claude_desktop_config.json",
    )

    codex = s.file("Codex", home / ".codex/config.toml")
    for p in s.children("Codex", home / ".codex"):
        if p.name.endswith(".config.toml"):
            s.file("Codex", p)
    s.file("Codex", system_root / "etc/codex/config.toml")

    s.file("Cursor", home / ".cursor/mcp.json", whole=True)

    for project in _projects(claude, codex):
        s.file("Claude Code", project / ".mcp.json", whole=True)
        s.file("Codex", project / ".codex/config.toml")
        s.file("Cursor", project / ".cursor/mcp.json", whole=True)

    hermes = home / ".hermes"
    for profile in (hermes, *s.children("Hermes", hermes / "profiles")):
        s.file("Hermes", profile / "config.yaml")
        for plugin in s.children("Hermes", profile / "plugins"):
            s.file("Hermes", plugin / "mcp.json", whole=True)

    out = sorted(s.found.values(), key=lambda f: (f.client, f.path))
    log.info(
        "live.foreign_client_scan",
        files_checked=len(s.seen),
        found=sum(f.status == "found" for f in out),
        unproven=sum(f.status == "unproven" for f in out),
    )
    return out
