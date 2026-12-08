<#
.SYNOPSIS
    One-click MCP client registration wrapper for MCP_Solidworks_Mechdog (Windows PowerShell 5.1+).
.EXAMPLE
    .\scripts\register_mcp.ps1 -DryRun
    .\scripts\register_mcp.ps1 -Clients "workbuddy,cursor" -Discovery search -RunDoctor
#>
param(
    [string]$Clients = "",
    [ValidateSet("search", "full")]
    [string]$Discovery = "search",
    [switch]$DryRun,
    [switch]$RunDoctor,
    [switch]$Json
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
$VenvPy = Join-Path $RepoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPy)) {
    $AltPy = Join-Path $RepoRoot "adapters\claude\.venv\Scripts\python.exe"
    if (Test-Path $AltPy) {
        $VenvPy = $AltPy
    } else {
        $VenvPy = "python"
    }
}

$ScriptPath = Join-Path $PSScriptRoot "register_mcp.py"
$PyArgs = @($ScriptPath, "--discovery", $Discovery)
if ($Clients) { $PyArgs += @("--clients", $Clients) }
if ($DryRun) { $PyArgs += "--dry-run" }
if ($RunDoctor) { $PyArgs += "--run-doctor" }
if ($Json) { $PyArgs += "--json" }

& $VenvPy @PyArgs
exit $LASTEXITCODE
