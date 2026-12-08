"""One-click MCP client registration for MCP_Solidworks_Mechdog (v0.1.6+).

Safely merges the `MCP_Solidworks_Mechdog` server entry into supported AI clients
without disturbing any existing MCP servers:
  - workbuddy      (%USERPROFILE%/.workbuddy/mcp.json)
  - claude-code    (%USERPROFILE%/.claude.json)
  - claude-desktop (%APPDATA%/Claude/claude_desktop_config.json)
  - cursor         (%USERPROFILE%/.cursor/mcp.json)
  - codex          (%USERPROFILE%/.codex/config.toml)

Safety guarantees:
  1. `--dry-run` prints planned changes without touching disk.
  2. Existing config files are backed up to `<path>.bak-YYYYMMDD-HHMMSS` before write.
  3. Writes use `adapters/claude/atomic_io.py` (`atomic_write_text`).
  4. Malformed JSON configs are refused rather than overwritten.
  5. Default `--discovery` written to client config is `search` (IR-pinned 5-tool mode).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
from datetime import datetime
from typing import Any, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ADAPTER_DIR = os.path.join(REPO_ROOT, "adapters", "claude")
if ADAPTER_DIR not in sys.path:
    sys.path.insert(0, ADAPTER_DIR)

from atomic_io import atomic_write_text  # noqa: E402

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import cad_doctor  # noqa: E402

SERVER_KEY = "MCP_Solidworks_Mechdog"
SUPPORTED_CLIENTS = ("workbuddy", "claude-code", "claude-desktop", "cursor", "codex")


def default_client_paths(
    *,
    home_dir: Optional[str] = None,
    appdata_dir: Optional[str] = None,
) -> dict[str, str]:
    """Return canonical config paths for all supported MCP clients."""
    home = home_dir or os.path.expanduser("~")
    appdata = appdata_dir or os.getenv("APPDATA") or os.path.join(home, "AppData", "Roaming")
    return {
        "workbuddy": os.path.join(home, ".workbuddy", "mcp.json"),
        "claude-code": os.path.join(home, ".claude.json"),
        "claude-desktop": os.path.join(appdata, "Claude", "claude_desktop_config.json"),
        "cursor": os.path.join(home, ".cursor", "mcp.json"),
        "codex": os.path.join(home, ".codex", "config.toml"),
    }


def detect_installed_clients(paths: dict[str, str]) -> list[str]:
    """Return clients whose config file or parent config directory already exists."""
    detected: list[str] = []
    for name in SUPPORTED_CLIENTS:
        cfg_path = paths[name]
        if os.path.isfile(cfg_path):
            detected.append(name)
        elif name != "claude-code" and os.path.isdir(os.path.dirname(cfg_path)):
            detected.append(name)
    return detected


def build_server_entry(
    *,
    repo_root: str = REPO_ROOT,
    discovery: str = "search",
    python_exe: Optional[str] = None,
) -> dict[str, Any]:
    """Build the canonical MCP server entry for JSON clients."""
    if discovery not in ("full", "search"):
        raise ValueError(f"Unsupported discovery mode: {discovery!r} (expected 'full' or 'search')")
    py = python_exe or cad_doctor.find_repo_python(repo_root) or sys.executable
    server_py = os.path.normpath(os.path.join(repo_root, "adapters", "claude", "server.py"))
    return {
        "command": os.path.normpath(py),
        "args": [server_py],
        "env": {
            "MECHDOG_MCP_DISCOVERY": discovery,
        },
    }


def _backup_file(path: str, *, timestamp: Optional[str] = None) -> str:
    ts = timestamp or datetime.now().strftime("%Y%m%d-%H%M%S")
    bak_path = f"{path}.bak-{ts}"
    shutil.copy2(path, bak_path)
    return bak_path


def _merge_json_config(existing_text: Optional[str], entry: dict[str, Any]) -> tuple[str, str]:
    """Merge SERVER_KEY into a JSON MCP config. Returns (new_text, action)."""
    if existing_text is None or not existing_text.strip():
        data: dict[str, Any] = {"mcpServers": {SERVER_KEY: entry}}
        return json.dumps(data, ensure_ascii=False, indent=2) + "\n", "created"

    try:
        data = json.loads(existing_text)
    except json.JSONDecodeError as ex:
        raise ValueError(f"Refusing to overwrite malformed JSON config: {ex}") from ex

    if not isinstance(data, dict):
        raise ValueError("Refusing to overwrite JSON config whose root is not an object")

    servers = data.get("mcpServers")
    if servers is None:
        servers = {}
        data["mcpServers"] = servers
    elif not isinstance(servers, dict):
        raise ValueError("Refusing to overwrite JSON config where `mcpServers` is not an object")

    prev = servers.get(SERVER_KEY)
    if prev == entry:
        return existing_text, "unchanged"

    action = "updated" if prev is not None else "added"
    servers[SERVER_KEY] = entry
    return json.dumps(data, ensure_ascii=False, indent=2) + "\n", action


def _toml_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _render_codex_block(entry: dict[str, Any]) -> str:
    cmd = _toml_escape(entry["command"])
    args = ", ".join(f'"{_toml_escape(a)}"' for a in entry["args"])
    discovery = _toml_escape(entry["env"]["MECHDOG_MCP_DISCOVERY"])
    return (
        f"[mcp_servers.{SERVER_KEY}]\n"
        f'command = "{cmd}"\n'
        f"args = [{args}]\n"
        f"\n"
        f"[mcp_servers.{SERVER_KEY}.env]\n"
        f'MECHDOG_MCP_DISCOVERY = "{discovery}"\n'
    )


def _merge_codex_toml(existing_text: Optional[str], entry: dict[str, Any]) -> tuple[str, str]:
    """Safely insert or replace `[mcp_servers.MCP_Solidworks_Mechdog]` in Codex config.toml."""
    block = _render_codex_block(entry)
    if existing_text is None or not existing_text.strip():
        return block, "created"

    # Match existing [mcp_servers.MCP_Solidworks_Mechdog] and optional .env subsection.
    section_re = re.compile(
        rf"(?ms)^\[mcp_servers\.{re.escape(SERVER_KEY)}(?:\.env)?\]\r?\n.*?(?=^\[|\Z)"
    )
    matches = list(section_re.finditer(existing_text))
    if not matches:
        sep = "" if existing_text.endswith("\n\n") else ("\n" if existing_text.endswith("\n") else "\n\n")
        return existing_text + sep + block, "added"

    cleaned = section_re.sub("", existing_text).rstrip()
    new_text = (cleaned + "\n\n" + block) if cleaned else block
    if new_text.replace("\r\n", "\n") == existing_text.replace("\r\n", "\n"):
        return existing_text, "unchanged"
    return new_text, "updated"


def register_client(
    client: str,
    config_path: str,
    entry: dict[str, Any],
    *,
    dry_run: bool = False,
    timestamp: Optional[str] = None,
) -> dict[str, Any]:
    """Register SERVER_KEY into a single client config file."""
    existed = os.path.isfile(config_path)
    existing_text: Optional[str] = None
    if existed:
        with open(config_path, "r", encoding="utf-8") as fh:
            existing_text = fh.read()

    if client == "codex":
        new_text, action = _merge_codex_toml(existing_text, entry)
    else:
        new_text, action = _merge_json_config(existing_text, entry)

    backup_path: Optional[str] = None
    if not dry_run and action != "unchanged":
        if existed:
            backup_path = _backup_file(config_path, timestamp=timestamp)
        atomic_write_text(config_path, new_text)

    return {
        "client": client,
        "path": config_path,
        "action": action,
        "dry_run": dry_run,
        "backup": backup_path,
        "entry": entry,
    }


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Register MCP_Solidworks_Mechdog into AI MCP clients.")
    parser.add_argument(
        "--clients",
        default=None,
        help=f"Comma-separated clients to update ({', '.join(SUPPORTED_CLIENTS)}). Default: auto-detect.",
    )
    parser.add_argument(
        "--discovery",
        choices=("search", "full"),
        default="search",
        help="MECHDOG_MCP_DISCOVERY mode written to client config (default: search).",
    )
    parser.add_argument("--dry-run", action="store_true", help="Preview changes without modifying files.")
    parser.add_argument("--run-doctor", action="store_true", help="Run cad_doctor.py before registering.")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Override repository root path.")
    parser.add_argument("--python-exe", default=None, help="Override Python executable path.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit JSON summary.")
    args = parser.parse_args(argv)

    if args.run_doctor:
        doc_report = cad_doctor.run_all_checks(repo_root=args.repo_root)
        if not args.as_json:
            print(cad_doctor.format_report_text(doc_report))
        if doc_report["overall"] == cad_doctor.STATUS_FAIL:
            print("Doctor reported blocking FAIL(s); fix them or re-run without --run-doctor.", file=sys.stderr)
            return 1

    paths = default_client_paths()
    if args.clients:
        targets = [c.strip().lower() for c in args.clients.split(",") if c.strip()]
        invalid = [c for c in targets if c not in SUPPORTED_CLIENTS]
        if invalid:
            print(f"Unsupported client(s): {', '.join(invalid)}", file=sys.stderr)
            return 2
    else:
        targets = detect_installed_clients(paths)
        if not targets:
            print(
                "No existing MCP client config directories detected. "
                f"Pass `--clients` explicitly (e.g. --clients workbuddy,cursor). Supported: {', '.join(SUPPORTED_CLIENTS)}",
                file=sys.stderr,
            )
            return 2

    entry = build_server_entry(
        repo_root=args.repo_root,
        discovery=args.discovery,
        python_exe=args.python_exe,
    )

    results = []
    errors = []
    for client in targets:
        try:
            res = register_client(client, paths[client], entry, dry_run=args.dry_run)
            results.append(res)
        except Exception as ex:  # noqa: BLE001
            errors.append({"client": client, "path": paths[client], "error": str(ex)})

    if args.as_json:
        print(json.dumps({"results": results, "errors": errors}, ensure_ascii=False, indent=2))
    else:
        prefix = "[DRY-RUN] " if args.dry_run else ""
        for r in results:
            bak_info = f" (backup: {r['backup']})" if r["backup"] else ""
            print(f"{prefix}{r['client']:14s} -> {r['action']:9s} | {r['path']}{bak_info}")
        for e in errors:
            print(f"[ERROR] {e['client']:14s} -> {e['error']} | {e['path']}", file=sys.stderr)

    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
