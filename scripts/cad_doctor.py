"""Read-only environment diagnostics for MCP_Solidworks_Mechdog (v0.1.6+).

Checks the 7 real-world failure modes on Windows/SolidWorks hosts without
modifying any files, registry keys, or running processes:
  D1. Python version, repo venv, and MCP SDK 2.x / pydantic / httpx packages
  D2. Release executable + 8 required NuGet DLLs in bin/Release/
  D3. Stale SolidWorks.Interop.*.dll check in bin/Release/ (blocks dynamic resolver on SW2026)
  D4. Port 5001 TCP probe and http://localhost:5001/health (Host header aware)
  D5. SolidWorks installation discovery (SOLIDWORKS_INSTALL_DIR + Windows registry)
  D6. Running SLDWORKS.exe instances and headless/zombie MainWindowHandle check
  D7. UAC elevation consistency between current shell and running SLDWORKS.exe

Exit codes:
  0 = PASS (all checks OK)
  1 = FAIL (one or more blocking errors)
  2 = WARN (no blocking errors, one or more warnings)
"""
from __future__ import annotations

import argparse
import ctypes
import importlib.metadata
import json
import os
import platform
import socket
import subprocess
import sys
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Optional

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_RELEASE_DIR = os.path.join(
    REPO_ROOT, "execution", "solidworks", "SolidworksExecution", "bin", "Release"
)
REQUIRED_RELEASE_FILES = (
    "MCP_Solidworks_Mechdog.exe",
    "Microsoft.Owin.dll",
    "Microsoft.Owin.Host.HttpListener.dll",
    "Microsoft.Owin.Hosting.dll",
    "Newtonsoft.Json.dll",
    "Owin.dll",
    "System.Net.Http.Formatting.dll",
    "System.Web.Http.dll",
    "System.Web.Http.Owin.dll",
)
REQUIRED_PYTHON_PACKAGES = ("mcp", "pydantic", "httpx")
OPTIONAL_CAPABILITY_PACKAGES: dict[str, str] = {
    "ezdxf": "analyze_drawing (DXF)",
    "quiddity": "step_to_sldprt (STEP B-Rep recognition)",
    "crosscad-ir": "CrossCAD-IR L0/L1/L3 interop",
}
STATUS_OK = "OK"
STATUS_WARN = "WARN"
STATUS_FAIL = "FAIL"


@dataclass
class CheckResult:
    id: str
    name: str
    status: str  # OK | WARN | FAIL
    summary: str
    details: dict[str, Any] = field(default_factory=dict)
    remediation: Optional[str] = None


def find_repo_python(repo_root: str = REPO_ROOT) -> Optional[str]:
    """Locate the preferred repo venv Python (root .venv first, then adapters/claude/.venv)."""
    candidates = [
        os.path.join(repo_root, ".venv", "Scripts", "python.exe"),
        os.path.join(repo_root, "adapters", "claude", ".venv", "Scripts", "python.exe"),
        os.path.join(repo_root, ".venv", "bin", "python"),
        os.path.join(repo_root, "adapters", "claude", ".venv", "bin", "python"),
    ]
    for path in candidates:
        if os.path.isfile(path):
            return os.path.normpath(path)
    return None


def _probe_python_packages(python_exe: str) -> dict[str, Any]:
    """Inspect Python version, core required packages, and optional capability packages inside *python_exe*."""
    if os.path.normcase(os.path.abspath(python_exe)) == os.path.normcase(os.path.abspath(sys.executable)):
        versions: dict[str, Optional[str]] = {}
        for pkg in REQUIRED_PYTHON_PACKAGES:
            try:
                versions[pkg] = importlib.metadata.version(pkg)
            except importlib.metadata.PackageNotFoundError:
                versions[pkg] = None
        optional_versions: dict[str, Optional[str]] = {}
        for pkg in OPTIONAL_CAPABILITY_PACKAGES:
            try:
                optional_versions[pkg] = importlib.metadata.version(pkg)
            except importlib.metadata.PackageNotFoundError:
                optional_versions[pkg] = None
        return {
            "python_exe": python_exe,
            "python_version": platform.python_version(),
            "version_tuple": list(sys.version_info[:3]),
            "packages": versions,
            "optional_packages": optional_versions,
        }

    probe_code = (
        "import importlib.metadata, json, platform, sys; "
        f"pkgs = {list(REQUIRED_PYTHON_PACKAGES)!r}; "
        f"opt_pkgs = {list(OPTIONAL_CAPABILITY_PACKAGES.keys())!r}; "
        "out = {'python_exe': sys.executable, 'python_version': platform.python_version(), "
        "'version_tuple': list(sys.version_info[:3]), 'packages': {}, 'optional_packages': {}}; "
        "\nfor p in pkgs:\n"
        "  try: out['packages'][p] = importlib.metadata.version(p)\n"
        "  except Exception: out['packages'][p] = None\n"
        "for p in opt_pkgs:\n"
        "  try: out['optional_packages'][p] = importlib.metadata.version(p)\n"
        "  except Exception: out['optional_packages'][p] = None\n"
        "print(json.dumps(out))"
    )
    proc = subprocess.run(
        [python_exe, "-c", probe_code],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=15,
        check=False,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        return {
            "python_exe": python_exe,
            "error": (proc.stderr or proc.stdout or f"exit={proc.returncode}").strip(),
        }
    return json.loads(proc.stdout.strip().splitlines()[-1])


def check_python_venv(
    repo_root: str = REPO_ROOT,
    *,
    _probe_fn: Callable[[str], dict[str, Any]] = _probe_python_packages,
) -> CheckResult:
    """D1: Verify Python >= 3.10, repo venv presence, and MCP SDK 2.x + core deps."""
    venv_py = find_repo_python(repo_root)
    target_py = venv_py or sys.executable
    try:
        info = _probe_fn(target_py)
    except Exception as ex:  # noqa: BLE001
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_FAIL,
            summary=f"Failed to probe Python interpreter {target_py}: {ex}",
            details={"python_exe": target_py, "venv_found": bool(venv_py)},
            remediation="Create the repo venv: `python -m venv .venv` and run `.venv\\Scripts\\pip install -r requirements.txt`.",
        )

    if "error" in info:
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_FAIL,
            summary=f"Python probe failed: {info['error']}",
            details={**info, "venv_found": bool(venv_py)},
            remediation="Recreate `.venv` and install `requirements.txt`.",
        )

    ver_tuple = tuple(info.get("version_tuple") or (0, 0, 0))
    packages = info.get("packages") or {}
    missing = [p for p in REQUIRED_PYTHON_PACKAGES if not packages.get(p)]
    mcp_ver = packages.get("mcp") or ""
    mcp_major_ok = bool(mcp_ver) and mcp_ver.split(".")[0].isdigit() and int(mcp_ver.split(".")[0]) >= 2

    details = {
        "venv_found": bool(venv_py),
        "python_exe": info.get("python_exe", target_py),
        "python_version": info.get("python_version"),
        "packages": packages,
    }
    has_optional_probe = "optional_packages" in info
    optional_packages = info.get("optional_packages") or {}
    missing_optional = (
        [p for p in OPTIONAL_CAPABILITY_PACKAGES if not optional_packages.get(p)]
        if has_optional_probe
        else []
    )
    if has_optional_probe:
        details["optional_packages"] = optional_packages
        details["missing_optional"] = missing_optional

    if ver_tuple < (3, 10):
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_FAIL,
            summary=f"Python {info.get('python_version')} is below required 3.10+",
            details=details,
            remediation="Install Python 3.10+ and recreate `.venv`.",
        )
    if missing:
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_FAIL,
            summary=f"Missing required Python packages: {', '.join(missing)}",
            details=details,
            remediation=f"Run `{target_py} -m pip install -r requirements.txt`.",
        )
    if not mcp_major_ok:
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_FAIL,
            summary=f"Incompatible `mcp` package version: {mcp_ver} (requires >= 2.0)",
            details=details,
            remediation=f"Run `{target_py} -m pip install -U -r requirements.txt`.",
        )
    if not venv_py:
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_WARN,
            summary=f"No repo `.venv` found; current Python {info.get('python_version')} has required packages",
            details=details,
            remediation="Recommended: create `.venv` at repo root so MCP clients use an isolated interpreter.",
        )
    if missing_optional:
        impact = "; ".join(f"{p} ({OPTIONAL_CAPABILITY_PACKAGES[p]})" for p in missing_optional)
        return CheckResult(
            id="D1",
            name="Python & Virtual Environment",
            status=STATUS_WARN,
            summary=f"Core deps OK, but missing capability package(s): {impact}",
            details=details,
            remediation=f'Run `"{target_py}" -m pip install -r requirements.txt`.',
        )
    opt_suffix = ""
    if has_optional_probe:
        opt_suffix = ", " + ", ".join(f"{p}=={optional_packages.get(p)}" for p in OPTIONAL_CAPABILITY_PACKAGES)
    return CheckResult(
        id="D1",
        name="Python & Virtual Environment",
        status=STATUS_OK,
        summary=f"Python {info.get('python_version')} (.venv), mcp=={mcp_ver}, pydantic=={packages.get('pydantic')}{opt_suffix}",
        details=details,
    )


def check_release_artifacts(release_dir: str = DEFAULT_RELEASE_DIR) -> CheckResult:
    """D2: Verify Release EXE and all 8 required NuGet runtime DLLs exist."""
    if not os.path.isdir(release_dir):
        return CheckResult(
            id="D2",
            name="Release Execution Artifacts",
            status=STATUS_FAIL,
            summary=f"Release directory not found: {release_dir}",
            details={"release_dir": release_dir, "missing": list(REQUIRED_RELEASE_FILES)},
            remediation="Download the self-contained Release ZIP from GitHub Releases or build SolidworksExecution in Release mode.",
        )
    missing = [f for f in REQUIRED_RELEASE_FILES if not os.path.isfile(os.path.join(release_dir, f))]
    if missing:
        return CheckResult(
            id="D2",
            name="Release Execution Artifacts",
            status=STATUS_FAIL,
            summary=f"Missing {len(missing)} required Release file(s): {', '.join(missing)}",
            details={"release_dir": release_dir, "missing": missing},
            remediation="Extract all files from the self-contained Release ZIP into `bin/Release/` (EXE + 8 NuGet DLLs).",
        )
    exe_path = os.path.join(release_dir, "MCP_Solidworks_Mechdog.exe")
    return CheckResult(
        id="D2",
        name="Release Execution Artifacts",
        status=STATUS_OK,
        summary=f"Release EXE ({os.path.getsize(exe_path):,} bytes) + all 8 NuGet DLLs present",
        details={"release_dir": release_dir, "exe_bytes": os.path.getsize(exe_path)},
    )


def check_stale_interop_dlls(release_dir: str = DEFAULT_RELEASE_DIR) -> CheckResult:
    """D3: Fail if any SolidWorks.Interop.*.dll sits next to the Release EXE."""
    if not os.path.isdir(release_dir):
        return CheckResult(
            id="D3",
            name="Stale SolidWorks Interop DLL Check",
            status=STATUS_WARN,
            summary="Skipped (Release directory does not exist yet)",
            details={"release_dir": release_dir, "stale_dlls": []},
        )
    stale = sorted(
        f for f in os.listdir(release_dir)
        if f.lower().startswith("solidworks.interop.") and f.lower().endswith(".dll")
    )
    if stale:
        return CheckResult(
            id="D3",
            name="Stale SolidWorks Interop DLL Check",
            status=STATUS_FAIL,
            summary=f"Found {len(stale)} stale Interop DLL(s) in bin/Release/: {', '.join(stale)}",
            details={"release_dir": release_dir, "stale_dlls": stale},
            remediation=(
                "Delete all `SolidWorks.Interop.*.dll` files from `bin/Release/`. "
                "They shadow SolidWorksInteropResolver and cause HRESULT 0x80131040 on SolidWorks 2026."
            ),
        )
    return CheckResult(
        id="D3",
        name="Stale SolidWorks Interop DLL Check",
        status=STATUS_OK,
        summary="Zero stale SolidWorks.Interop.*.dll in bin/Release/ (dynamic resolver unblocked)",
        details={"release_dir": release_dir, "stale_dlls": []},
    )


def _probe_port_and_health(host: str, port: int, timeout_s: float = 2.0) -> dict[str, Any]:
    """Check TCP listening status and GET http://<host>:<port>/health (Host header preserved)."""
    listening = False
    try:
        with socket.create_connection((host, port), timeout=timeout_s):
            listening = True
    except OSError:
        listening = False

    if not listening:
        return {"listening": False, "health": None, "error": None}

    url = f"http://{host}:{port}/health"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                body = json.loads(raw)
            except json.JSONDecodeError:
                body = {"raw": raw}
            return {"listening": True, "http_status": resp.status, "health": body, "error": None}
    except urllib.error.HTTPError as ex:
        return {"listening": True, "http_status": ex.code, "health": None, "error": str(ex)}
    except Exception as ex:  # noqa: BLE001
        return {"listening": True, "http_status": None, "health": None, "error": str(ex)}


def check_port_and_health(
    base_url: Optional[str] = None,
    *,
    _probe_fn: Callable[[str, int, float], dict[str, Any]] = _probe_port_and_health,
) -> CheckResult:
    """D4: Probe localhost:5001 and /health response."""
    raw_url = (base_url or os.getenv("EXECUTION_BASE_URL") or "http://localhost:5001").rstrip("/")
    host = "localhost"
    port = 5001
    try:
        without_scheme = raw_url.split("://", 1)[-1].split("/", 1)[0]
        if ":" in without_scheme:
            host, port_s = without_scheme.rsplit(":", 1)
            port = int(port_s)
        elif without_scheme:
            host = without_scheme
    except ValueError:
        pass

    res = _probe_fn(host, port, 2.0)
    if not res.get("listening"):
        return CheckResult(
            id="D4",
            name="Execution Server Port & Health",
            status=STATUS_WARN,
            summary=f"{host}:{port} is not listening (server will auto-start on first `ensure_ready`)",
            details={"base_url": raw_url, **res},
            remediation="Normal when idle. Call `ensure_ready` or launch `MCP_Solidworks_Mechdog.exe` to start it.",
        )

    health = res.get("health")
    if res.get("http_status") == 200 and isinstance(health, dict) and "comAttached" in health:
        attached = health.get("comAttached")
        sw_ver = health.get("solidworksVersion") or health.get("swVersion")
        is_busy = health.get("busy") is True
        status = STATUS_WARN if (is_busy or not attached) else STATUS_OK
        ver_note = f"solidworksVersion={sw_ver}" if sw_ver else (
            "solidworksVersion=omitted-by-health (use ensure_ready)" if attached else "solidworksVersion=not-attached"
        )
        busy_note = ""
        if is_busy:
            busy_note = (
                f", busy=true tool={health.get('busy_tool') or '?'} "
                f"elapsed={health.get('busy_elapsed_s', '?')}s queue={health.get('queue_depth', 0)}"
            )
        summary = f"{raw_url}/health OK (comAttached={attached}, {ver_note}{busy_note})"
        remediation = None
        if is_busy:
            remediation = "Execution server STA thread is currently busy; wait for the active CAD operation to complete."
        elif not attached:
            remediation = "Execution server is up but not attached to SolidWorks yet; call `ensure_ready`."
        return CheckResult(
            id="D4",
            name="Execution Server Port & Health",
            status=status,
            summary=summary,
            details={"base_url": raw_url, **res},
            remediation=remediation,
        )

    return CheckResult(
        id="D4",
        name="Execution Server Port & Health",
        status=STATUS_FAIL,
        summary=f"Port {port} is occupied by a non-Mechdog process or returned HTTP {res.get('http_status')}",
        details={"base_url": raw_url, **res},
        remediation=f"Check what is listening on port {port} (`netstat -ano | findstr :{port}`) or set `EXECUTION_BASE_URL`.",
    )


def _discover_solidworks_installs() -> list[dict[str, str]]:
    """Find SolidWorks installations via env var, Windows registry, and standard paths."""
    found: list[dict[str, str]] = []
    seen: set[str] = set()

    def _add(source: str, path: str, version: str = "") -> None:
        norm = os.path.normpath(path)
        key = os.path.normcase(norm)
        if key not in seen and os.path.isdir(norm):
            seen.add(key)
            found.append({"source": source, "path": norm, "version": version})

    env_dir = os.getenv("SOLIDWORKS_INSTALL_DIR")
    if env_dir:
        _add("env:SOLIDWORKS_INSTALL_DIR", env_dir)

    if sys.platform == "win32":
        try:
            import winreg  # type: ignore

            for root_name, root in (("HKLM", winreg.HKEY_LOCAL_MACHINE), ("HKCU", winreg.HKEY_CURRENT_USER)):
                for base_key in (r"SOFTWARE\SolidWorks\Applications", r"SOFTWARE\SolidWorks"):
                    try:
                        with winreg.OpenKey(root, base_key) as k:
                            idx = 0
                            while True:
                                try:
                                    sub = winreg.EnumKey(k, idx)
                                    idx += 1
                                except OSError:
                                    break
                                if "solidworks" not in sub.lower():
                                    continue
                                try:
                                    with winreg.OpenKey(k, sub) as sk:
                                        for val_name in ("InstallDir", "InstallationPath", "SolidWorks Folder"):
                                            try:
                                                val, _ = winreg.QueryValueEx(sk, val_name)
                                                if isinstance(val, str) and val:
                                                    _add(f"registry:{root_name}\\{base_key}\\{sub}", val, sub)
                                            except OSError:
                                                pass
                                except OSError:
                                    pass
                    except OSError:
                        pass
        except ImportError:
            pass

        for candidate in (
            r"C:\Program Files\SOLIDWORKS Corp\SOLIDWORKS",
            r"D:\Program Files\SOLIDWORKS Corp\SOLIDWORKS",
        ):
            if os.path.isfile(os.path.join(candidate, "SLDWORKS.exe")):
                _add("default_path", candidate)

    return found


def check_solidworks_install(
    *,
    _discover_fn: Callable[[], list[dict[str, str]]] = _discover_solidworks_installs,
) -> CheckResult:
    """D5: Confirm at least one SolidWorks installation is discoverable."""
    installs = _discover_fn()
    if not installs:
        return CheckResult(
            id="D5",
            name="SolidWorks Installation",
            status=STATUS_FAIL,
            summary="No SolidWorks installation detected via SOLIDWORKS_INSTALL_DIR, registry, or standard paths",
            details={"installations": []},
            remediation="Install SolidWorks or set `SOLIDWORKS_INSTALL_DIR` to the folder containing `SLDWORKS.exe`.",
        )
    primary = installs[0]
    has_interop = os.path.isfile(
        os.path.join(primary["path"], "api", "redist", "SolidWorks.Interop.sldworks.dll")
    ) or os.path.isfile(os.path.join(primary["path"], "SolidWorks.Interop.sldworks.dll"))
    return CheckResult(
        id="D5",
        name="SolidWorks Installation",
        status=STATUS_OK,
        summary=f"Found {len(installs)} installation(s): {primary['path']}",
        details={"installations": installs, "interop_found_in_primary": has_interop},
    )


def _is_current_process_elevated() -> Optional[bool]:
    if sys.platform != "win32":
        return None
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:  # noqa: BLE001
        return None


def _inspect_sldworks_processes() -> list[dict[str, Any]]:
    """Query running SLDWORKS.exe processes (PID, MainWindowHandle, elevation)."""
    if sys.platform != "win32":
        return []
    ps_script = (
        "$ErrorActionPreference='SilentlyContinue'; "
        "$procs = Get-Process -Name SLDWORKS; "
        "$out = @(); "
        "foreach ($p in $procs) { "
        "  $elev = $null; "
        "  try { $null = $p.MainModule; $elev = 'accessible' } catch { $elev = 'inaccessible_or_higher_uac' }; "
        "  $out += [pscustomobject]@{ pid = $p.Id; hwnd = [int64]$p.MainWindowHandle; title = $p.MainWindowTitle; access = $elev } "
        "}; "
        "ConvertTo-Json -InputObject $out -Compress"
    )
    proc = subprocess.run(
        ["powershell", "-NoProfile", "-Command", ps_script],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=10,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    if not raw or raw == "null":
        return []
    parsed = json.loads(raw)
    if isinstance(parsed, dict):
        return [parsed]
    return parsed if isinstance(parsed, list) else []


def _probe_sldworks_rot() -> Optional[bool]:
    """Read-only probe of whether SldWorks.Application is reachable via COM ROT."""
    if sys.platform != "win32":
        return None
    ps_script = (
        "$ErrorActionPreference='Stop'; "
        "try { $null = [Runtime.InteropServices.Marshal]::GetActiveObject('SldWorks.Application'); 'OK' } "
        "catch { 'UNAVAILABLE' }"
    )
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_script],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=6,
            check=False,
        )
        out = (proc.stdout or "").strip().splitlines()
        return bool(out and out[-1].strip() == "OK")
    except Exception:  # noqa: BLE001
        return None


def check_sldworks_processes_and_uac(
    *,
    _procs_fn: Callable[[], list[dict[str, Any]]] = _inspect_sldworks_processes,
    _elevated_fn: Callable[[], Optional[bool]] = _is_current_process_elevated,
    _rot_probe_fn: Optional[Callable[[], Optional[bool]]] = None,
) -> tuple[CheckResult, CheckResult]:
    """D6 (process / zombie / ROT check) and D7 (UAC privilege parity check)."""
    procs = _procs_fn()
    shell_elevated = _elevated_fn()

    if not procs:
        d6 = CheckResult(
            id="D6",
            name="SLDWORKS.exe Process Health",
            status=STATUS_OK,
            summary="No SLDWORKS.exe currently running (clean state; `ensure_ready` can launch it)",
            details={"count": 0, "processes": []},
        )
        d7 = CheckResult(
            id="D7",
            name="UAC Elevation Consistency",
            status=STATUS_OK,
            summary=f"Current shell elevated={shell_elevated}; no running SLDWORKS.exe to conflict with",
            details={"shell_elevated": shell_elevated, "sldworks_count": 0},
        )
        return d6, d7

    rot_ok = _rot_probe_fn() if _rot_probe_fn is not None else (_probe_sldworks_rot() if _procs_fn is _inspect_sldworks_processes else True)
    zombies = [p for p in procs if int(p.get("hwnd") or 0) == 0]
    if zombies:
        d6 = CheckResult(
            id="D6",
            name="SLDWORKS.exe Process Health",
            status=STATUS_WARN,
            summary=f"Detected {len(zombies)} headless/zombie SLDWORKS.exe (MainWindowHandle=0) out of {len(procs)} total",
            details={"count": len(procs), "zombies": zombies, "processes": procs, "rot_available": rot_ok},
            remediation="Close SolidWorks cleanly or terminate zombie PID(s) so COM ROT / journal file is not locked.",
        )
    elif len(procs) > 1:
        d6 = CheckResult(
            id="D6",
            name="SLDWORKS.exe Process Health",
            status=STATUS_WARN,
            summary=f"Multiple ({len(procs)}) SLDWORKS.exe instances running; COM attaches to the first ROT entry",
            details={"count": len(procs), "processes": procs, "rot_available": rot_ok},
            remediation="Keep a single SolidWorks window open for deterministic COM attachment.",
        )
    elif rot_ok is False:
        d6 = CheckResult(
            id="D6",
            name="SLDWORKS.exe Process Health",
            status=STATUS_WARN,
            summary=(
                f"Single SLDWORKS.exe running (PID={procs[0].get('pid')}) but COM ROT is unavailable "
                "(MK_E_UNAVAILABLE — cold-start deadlock or UAC mismatch)"
            ),
            details={"count": 1, "processes": procs, "rot_available": False},
            remediation="Close this SLDWORKS.exe instance and launch SolidWorks at the same elevation as your MCP host.",
        )
    else:
        d6 = CheckResult(
            id="D6",
            name="SLDWORKS.exe Process Health",
            status=STATUS_OK,
            summary=f"Single healthy SLDWORKS.exe running (PID={procs[0].get('pid')})",
            details={"count": 1, "processes": procs, "rot_available": rot_ok},
        )

    inaccessible = [p for p in procs if p.get("access") == "inaccessible_or_higher_uac"]
    if inaccessible and shell_elevated is False:
        d7 = CheckResult(
            id="D7",
            name="UAC Elevation Consistency",
            status=STATUS_FAIL,
            summary=(
                "UAC mismatch: SLDWORKS.exe appears elevated (Administrator) while this shell is non-elevated "
                "(causes MK_E_UNAVAILABLE / 0x800401E3)"
            ),
            details={"shell_elevated": shell_elevated, "inaccessible_pids": [p.get("pid") for p in inaccessible]},
            remediation="Run your terminal / AI host and SolidWorks at the SAME privilege level (both standard or both Administrator).",
        )
    else:
        d7 = CheckResult(
            id="D7",
            name="UAC Elevation Consistency",
            status=STATUS_OK,
            summary=f"Shell elevated={shell_elevated}; running SLDWORKS.exe is accessible at matching privilege level",
            details={"shell_elevated": shell_elevated, "processes": procs},
        )
    return d6, d7


def _default_mcp_client_configs() -> list[tuple[str, str]]:
    home = os.path.expanduser("~")
    appdata = os.environ.get("APPDATA") or os.path.join(home, "AppData", "Roaming")
    return [
        ("workbuddy", os.path.join(home, ".workbuddy", "mcp.json")),
        ("cursor", os.path.join(home, ".cursor", "mcp.json")),
        ("claude", os.path.join(home, ".claude.json")),
        ("claude-desktop", os.path.join(appdata, "Claude", "claude_desktop_config.json")),
        ("codex", os.path.join(home, ".codex", "config.toml")),
    ]


def _load_toml(text: str) -> dict[str, Any]:
    """Parse TOML with Python 3.11+ tomllib, optional tomli, or a minimal built-in fallback
    covering [table.path] sections and key = value pairs (including inline tables) for Py 3.9/3.10."""
    try:
        import tomllib  # type: ignore[import-not-found]
        return tomllib.loads(text)
    except ModuleNotFoundError:
        pass
    try:
        import tomli  # type: ignore[import-not-found]
        return tomli.loads(text)
    except ModuleNotFoundError:
        pass
    return _load_toml_fallback(text)


def _load_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal pure-Python TOML parser for [section.path] + key = value + inline tables."""
    import ast

    def _strip_comment(line: str) -> str:
        in_s = False
        in_d = False
        esc = False
        for idx, ch in enumerate(line):
            if esc:
                esc = False
                continue
            if ch == "\\" and in_d:
                esc = True
                continue
            if ch == "'" and not in_d:
                in_s = not in_s
            elif ch == '"' and not in_s:
                in_d = not in_d
            elif ch == "#" and not in_s and not in_d:
                return line[:idx]
        return line

    def _parse_val(raw: str) -> Any:
        raw = raw.strip()
        if not raw:
            return ""
        if raw.startswith("{") and raw.endswith("}"):
            out: dict[str, Any] = {}
            inner = raw[1:-1].strip()
            if inner:
                parts, buf, in_s, in_d, esc = [], [], False, False, False
                for ch in inner:
                    if esc:
                        buf.append(ch); esc = False; continue
                    if ch == "\\" and in_d:
                        buf.append(ch); esc = True; continue
                    if ch == "'" and not in_d:
                        in_s = not in_s
                    elif ch == '"' and not in_s:
                        in_d = not in_d
                    elif ch == "," and not in_s and not in_d:
                        parts.append("".join(buf)); buf = []; continue
                    buf.append(ch)
                if buf:
                    parts.append("".join(buf))
                for item in parts:
                    if "=" in item:
                        k, v = item.split("=", 1)
                        out[k.strip().strip('"').strip("'")] = _parse_val(v)
            return out
        if raw.lower() == "true":
            return True
        if raw.lower() == "false":
            return False
        if (raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")):
            if raw.startswith("'"):
                return raw[1:-1]
            try:
                return ast.literal_eval(raw)
            except Exception:
                return raw[1:-1]
        try:
            return int(raw)
        except ValueError:
            pass
        try:
            return float(raw)
        except ValueError:
            return raw

    root: dict[str, Any] = {}
    cur = root
    for raw_line in text.splitlines():
        line = _strip_comment(raw_line).strip()
        if not line:
            continue
        if line.startswith("[") and line.endswith("]") and not line.startswith("[["):
            section = line[1:-1].strip()
            keys = [k.strip().strip('"').strip("'") for k in section.split(".") if k.strip()]
            cur = root
            for k in keys:
                nxt = cur.get(k)
                if not isinstance(nxt, dict):
                    nxt = {}
                    cur[k] = nxt
                cur = nxt
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            k = k.strip().strip('"').strip("'")
            if k:
                cur[k] = _parse_val(v)
    return root


def check_client_exe_overrides(
    release_dir: str,
    *,
    config_paths: Optional[list[tuple[str, str]]] = None,
) -> CheckResult:
    """D8: Detect client mcp.json / config.toml EXECUTION_EXE_PATH / EXECUTION_BASE_URL overrides or parse errors."""
    expected_exe = os.path.normcase(
        os.path.abspath(os.path.join(release_dir, "MCP_Solidworks_Mechdog.exe"))
    )
    configs = config_paths if config_paths is not None else _default_mcp_client_configs()
    mismatches: list[dict[str, Any]] = []
    parse_errors: list[dict[str, Any]] = []
    inspected: list[dict[str, Any]] = []

    for client_name, cfg_path in configs:
        if not os.path.isfile(cfg_path):
            continue
        is_toml = cfg_path.lower().endswith(".toml")
        try:
            with open(cfg_path, "r", encoding="utf-8-sig") as fh:
                if is_toml:
                    data = _load_toml(fh.read())
                else:
                    data = json.load(fh)
        except Exception as ex:  # noqa: BLE001
            parse_errors.append({"client": client_name, "config_path": cfg_path, "error": str(ex)})
            continue
        servers = (
            (data.get("mcp_servers") or data.get("mcpServers"))
            if isinstance(data, dict) else None
        )
        entry = servers.get("MCP_Solidworks_Mechdog") if isinstance(servers, dict) else None
        if not isinstance(entry, dict):
            continue
        env = entry.get("env") if isinstance(entry.get("env"), dict) else {}
        override = (env.get("EXECUTION_EXE_PATH") or "").strip()
        base_url = (env.get("EXECUTION_BASE_URL") or "").strip()
        rec: dict[str, Any] = {
            "client": client_name,
            "config_path": cfg_path,
            "execution_exe_path": override or None,
            "execution_base_url": base_url or None,
            "discovery": env.get("MECHDOG_MCP_DISCOVERY") or "full(default)",
        }
        inspected.append(rec)
        if override:
            norm_override = os.path.normcase(os.path.abspath(override))
            if norm_override != expected_exe:
                rec["exists"] = os.path.isfile(override)
                rec["size_bytes"] = os.path.getsize(override) if rec["exists"] else None
                rec["reason"] = "EXECUTION_EXE_PATH_MISMATCH"
                mismatches.append(rec)
        if base_url and base_url.rstrip("/").lower() not in ("http://localhost:5001", "http://127.0.0.1:5001"):
            mismatches.append({
                **rec,
                "reason": "EXECUTION_BASE_URL_OVERRIDE",
            })

    if mismatches or parse_errors:
        parts = []
        if mismatches:
            first = mismatches[0]
            parts.append(
                f"{len(mismatches)} client config override(s) detected "
                f"(e.g. {first['client']}: {first.get('reason')})"
            )
        if parse_errors:
            parts.append(f"{len(parse_errors)} unreadable/malformed client config(s)")
        return CheckResult(
            id="D8",
            name="Client MCP EXE Override Parity",
            status=STATUS_WARN,
            summary="; ".join(parts),
            details={
                "expected_release_exe": expected_exe,
                "mismatches": mismatches,
                "parse_errors": parse_errors,
                "inspected": inspected,
            },
            remediation="Fix malformed mcp.json or remove stale EXECUTION_EXE_PATH / EXECUTION_BASE_URL overrides and re-run `scripts/register_mcp.ps1`.",
        )

    return CheckResult(
        id="D8",
        name="Client MCP EXE Override Parity",
        status=STATUS_OK,
        summary=(
            f"Inspected {len(inspected)} client config(s); no stale EXECUTION_EXE_PATH overrides detected"
            if inspected else "No client mcp.json overrides pointing away from bin/Release"
        ),
        details={"expected_release_exe": expected_exe, "inspected": inspected},
    )


def run_all_checks(
    *,
    repo_root: str = REPO_ROOT,
    release_dir: Optional[str] = None,
    base_url: Optional[str] = None,
) -> dict[str, Any]:
    """Execute D1..D8 and return a structured report dict."""
    rel_dir = release_dir or os.path.join(
        repo_root, "execution", "solidworks", "SolidworksExecution", "bin", "Release"
    )
    results: list[CheckResult] = [
        check_python_venv(repo_root),
        check_release_artifacts(rel_dir),
        check_stale_interop_dlls(rel_dir),
        check_port_and_health(base_url),
        check_solidworks_install(),
    ]
    d6, d7 = check_sldworks_processes_and_uac()
    results.extend([d6, d7, check_client_exe_overrides(rel_dir)])

    statuses = {r.status for r in results}
    if STATUS_FAIL in statuses:
        overall = STATUS_FAIL
        exit_code = 1
    elif STATUS_WARN in statuses:
        overall = STATUS_WARN
        exit_code = 2
    else:
        overall = STATUS_OK
        exit_code = 0

    return {
        "overall": overall,
        "exit_code": exit_code,
        "repo_root": repo_root,
        "platform": platform.platform(),
        "checks": [asdict(r) for r in results],
    }


def format_report_text(report: dict[str, Any]) -> str:
    """Render a concise human-readable report."""
    lines = [
        f"MCP_Solidworks_Mechdog CAD Doctor | overall={report['overall']} | repo={report['repo_root']}",
        "-" * 78,
    ]
    for chk in report["checks"]:
        lines.append(f"[{chk['status']:4s}] {chk['id']} {chk['name']}: {chk['summary']}")
        if chk.get("remediation"):
            lines.append(f"       -> Fix: {chk['remediation']}")
    lines.append("-" * 78)
    return "\n".join(lines)


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only environment doctor for MCP_Solidworks_Mechdog.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit structured JSON report.")
    parser.add_argument("--repo-root", default=REPO_ROOT, help="Override repository root path.")
    parser.add_argument("--release-dir", default=None, help="Override Release binary directory.")
    parser.add_argument("--base-url", default=None, help="Override execution server base URL.")
    args = parser.parse_args(argv)

    report = run_all_checks(
        repo_root=args.repo_root,
        release_dir=args.release_dir,
        base_url=args.base_url,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_report_text(report))
    return int(report["exit_code"])


if __name__ == "__main__":
    sys.exit(main())
