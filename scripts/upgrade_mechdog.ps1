<#
.SYNOPSIS
    One-click safe upgrade for MCP_Solidworks_Mechdog (Windows PowerShell 5.1+).

.DESCRIPTION
    1. Stops any running MCP_Solidworks_Mechdog.exe process.
    2. Optionally runs `git pull --ff-only` in the repository root (unless -SkipGitPull).
    3. Downloads the requested (or latest) GitHub Release execution ZIP and SHA256SUMS.txt
       from wudahua/MCP_Solidworks_Mechdog (using `gh` if available, else GitHub REST API).
    4. Verifies the downloaded ZIP SHA-256 against SHA256SUMS.txt (fail-closed on mismatch).
    5. Removes any stale SolidWorks.Interop.*.dll in bin\Release and extracts execution/*
       into execution\solidworks\SolidworksExecution\bin\Release\.
    6. Verifies the extracted MCP_Solidworks_Mechdog.exe SHA-256 against SHA256SUMS.txt.
    7. Runs scripts\cad_doctor.py to confirm the environment is healthy.

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\upgrade_mechdog.ps1

.EXAMPLE
    powershell -ExecutionPolicy Bypass -File scripts\upgrade_mechdog.ps1 -Version v0.5.5 -SkipGitPull
#>

[CmdletBinding()]
param(
    [string]$Version = "latest",
    [string]$Repo = "wudahua/MCP_Solidworks_Mechdog",
    [switch]$SkipGitPull,
    [switch]$SkipPipSync,
    [switch]$SkipDoctor,
    [switch]$AllowVersionMismatch
)

$ErrorActionPreference = "Stop"

# Ensure TLS 1.2 for GitHub API on Windows PowerShell 5.1
try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
} catch {
    # Ignore if already configured by OS policy
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
$ReleaseDir = Join-Path $RepoRoot "execution\solidworks\SolidworksExecution\bin\Release"

function Write-Step([string]$Msg) {
    Write-Host ""
    Write-Host "==> $Msg" -ForegroundColor Cyan
}

function Parse-Sha256Sums([string]$FilePath) {
    $map = @{}
    foreach ($line in Get-Content -Path $FilePath -Encoding UTF8) {
        $trimmed = $line.Trim()
        if (-not $trimmed) { continue }
        if ($trimmed -match '^([0-9a-fA-F]{64})\s+\*?(.+)$') {
            $hash = $matches[1].ToLowerInvariant()
            $name = $matches[2].Trim()
            $map[$name] = $hash
        }
    }
    return $map
}

function Resolve-TargetTag([string]$RequestedVersion, [string]$TargetRepo) {
    if ($RequestedVersion -and $RequestedVersion -ne "latest") {
        if ($RequestedVersion -notmatch '^v') {
            return "v$RequestedVersion"
        }
        return $RequestedVersion
    }

    $ghCmd = Get-Command gh -ErrorAction SilentlyContinue
    if ($ghCmd) {
        $tag = (& gh release view -R $TargetRepo --json tagName --jq ".tagName" 2>$null)
        if ($LASTEXITCODE -eq 0 -and $tag) {
            return $tag.Trim()
        }
    }

    $headers = @{ "User-Agent" = "MCP_Solidworks_Mechdog-Upgrader" }
    $apiUrl = "https://api.github.com/repos/$TargetRepo/releases/latest"
    $rel = Invoke-RestMethod -Uri $apiUrl -Headers $headers -UseBasicParsing
    if (-not $rel.tag_name) {
        throw "Could not resolve latest release tag from $apiUrl"
    }
    return [string]$rel.tag_name
}

Write-Step "1/6 Stopping running MCP_Solidworks_Mechdog.exe (if any)"
$running = Get-Process -Name "MCP_Solidworks_Mechdog" -ErrorAction SilentlyContinue
if ($running) {
    $running | Stop-Process -Force
    Start-Sleep -Milliseconds 600
    Write-Host "Stopped MCP_Solidworks_Mechdog.exe."
} else {
    Write-Host "No running MCP_Solidworks_Mechdog.exe found."
}

if (-not $SkipGitPull) {
    Write-Step "2/6 Updating repository source (git pull --ff-only)"
    $gitCmd = Get-Command git -ErrorAction SilentlyContinue
    if ($gitCmd -and (Test-Path (Join-Path $RepoRoot ".git"))) {
        Push-Location $RepoRoot
        try {
            & git pull --ff-only
            if ($LASTEXITCODE -ne 0) {
                throw "git pull --ff-only failed (exit code $LASTEXITCODE). Re-run with -SkipGitPull to upgrade binaries only."
            }
        } finally {
            Pop-Location
        }
    } else {
        Write-Host "Skipping git pull (git not found or not a git checkout)."
    }
} else {
    Write-Step "2/6 Skipping git pull (-SkipGitPull)"
}

if (-not $SkipPipSync) {
    Write-Step "2.5/6 Syncing Python dependencies (requirements.txt)"
    $VenvPythonSync = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    $PythonSyncExe = if (Test-Path $VenvPythonSync) { $VenvPythonSync } else { "python" }
    $ReqFile = Join-Path $RepoRoot "requirements.txt"
    if (Test-Path $ReqFile) {
        try {
            & $PythonSyncExe -m pip install -r $ReqFile
            if ($LASTEXITCODE -ne 0) {
                Write-Warning "pip install -r requirements.txt exited with code $LASTEXITCODE. If offline, re-run manually: $PythonSyncExe -m pip install -r `"$ReqFile`""
            }
        } catch {
            Write-Warning "Failed to sync Python dependencies: $($_.Exception.Message). Re-run manually: $PythonSyncExe -m pip install -r `"$ReqFile`""
        }
    } else {
        Write-Host "requirements.txt not found; skipping Python dependency sync."
    }
} else {
    Write-Step "2.5/6 Skipping Python dependency sync (-SkipPipSync)"
}

Write-Step "3/6 Resolving release tag & downloading assets from $Repo"
$Tag = Resolve-TargetTag -RequestedVersion $Version -TargetRepo $Repo
$CandidateZipNames = @(
    "MCP_Solidworks_Mechdog-$Tag-win-x64.zip",
    "MCP_Solidworks_Mechdog-$Tag-execution-win-x64.zip",
    "MCP_Solidworks_Mechdog-$Tag-execution.zip"
)

$headers = @{ "User-Agent" = "MCP_Solidworks_Mechdog-Upgrader" }
$rel = Invoke-RestMethod -Uri "https://api.github.com/repos/$Repo/releases/tags/$Tag" -Headers $headers -UseBasicParsing
$zipAsset = $null
foreach ($cand in $CandidateZipNames) {
    $zipAsset = $rel.assets | Where-Object { $_.name -eq $cand } | Select-Object -First 1
    if ($zipAsset) { break }
}
if (-not $zipAsset) {
    $zipAsset = $rel.assets | Where-Object { $_.name -like "MCP_Solidworks_Mechdog-$Tag*.zip" } | Select-Object -First 1
}
$sumsAsset = $rel.assets | Where-Object { $_.name -eq "SHA256SUMS.txt" } | Select-Object -First 1
if (-not $zipAsset -or -not $sumsAsset) {
    $avail = ($rel.assets | ForEach-Object { $_.name }) -join ", "
    throw "Release $Tag is missing execution ZIP or SHA256SUMS.txt (available assets: $avail)."
}
$ZipName = $zipAsset.name
Write-Host "Target release: $Tag ($ZipName)"

$TmpDir = Join-Path ([IO.Path]::GetTempPath()) ("mechdog-upgrade-" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpDir -Force | Out-Null

try {
    $ZipPath = Join-Path $TmpDir $ZipName
    $SumsPath = Join-Path $TmpDir "SHA256SUMS.txt"

    $ghCmd = Get-Command gh -ErrorAction SilentlyContinue
    $downloadedWithGh = $false
    if ($ghCmd) {
        & gh release download $Tag -R $Repo -p $ZipName -p "SHA256SUMS.txt" -D $TmpDir
        if ($LASTEXITCODE -eq 0 -and (Test-Path $ZipPath) -and (Test-Path $SumsPath)) {
            $downloadedWithGh = $true
        }
    }

    if (-not $downloadedWithGh) {
        $assetHeaders = @{
            "User-Agent" = "MCP_Solidworks_Mechdog-Upgrader"
            "Accept"     = "application/octet-stream"
        }
        Invoke-WebRequest -Uri $zipAsset.url -Headers $assetHeaders -OutFile $ZipPath -UseBasicParsing
        Invoke-WebRequest -Uri $sumsAsset.url -Headers $assetHeaders -OutFile $SumsPath -UseBasicParsing
    }

    Write-Step "4/6 Verifying ZIP SHA-256 & source version consistency (pre-overwrite gate)"
    $sums = Parse-Sha256Sums -FilePath $SumsPath
    if (-not $sums.ContainsKey($ZipName)) {
        throw "SHA256SUMS.txt does not contain an entry for $ZipName"
    }
    $actualZipHash = (Get-FileHash -Path $ZipPath -Algorithm SHA256).Hash.ToLowerInvariant()
    $expectedZipHash = $sums[$ZipName]
    if ($actualZipHash -ne $expectedZipHash) {
        throw "ZIP SHA-256 mismatch! expected=$expectedZipHash actual=$actualZipHash"
    }
    Write-Host "ZIP SHA-256 OK: $actualZipHash" -ForegroundColor Green

    # v0.5.10: Run VERSION consistency gate BEFORE touching bin\Release so a mismatch
    # never leaves mixed-version binaries on disk.
    $VersionFile = Join-Path $RepoRoot "VERSION"
    $TargetVer = $Tag.TrimStart("v")
    if (Test-Path $VersionFile) {
        $LocalVer = (Get-Content -Path $VersionFile -Encoding UTF8 | Select-Object -First 1).Trim()
        if ($LocalVer -ne $TargetVer) {
            $mismatchMsg = (
                "VERSION MISMATCH (pre-overwrite gate): Target release is $Tag, but local Python source " +
                "(VERSION=$LocalVer) is NOT synchronized. bin\Release was NOT modified. " +
                "Sync adapters/claude/, compiler/solidworks/pycompiler/, cad-planner/contracts/, and " +
                "execution/solidworks/contracts/ (via git pull/merge or source tarball) first."
            )
            Write-Warning $mismatchMsg
            if (-not $AllowVersionMismatch) {
                throw "$mismatchMsg Re-run with -AllowVersionMismatch ONLY if you intentionally want to replace execution binaries while keeping local Python sources."
            }
        } else {
            Write-Host "Pre-overwrite version consistency OK: VERSION=$LocalVer matches $Tag" -ForegroundColor Green
        }
    }

    Write-Step "5/6 Cleaning stale Interop DLLs & extracting execution layer to bin\Release"
    if (-not (Test-Path $ReleaseDir)) {
        New-Item -ItemType Directory -Path $ReleaseDir -Force | Out-Null
    }
    $staleInterop = Get-ChildItem -Path $ReleaseDir -Filter "SolidWorks.Interop.*.dll" -ErrorAction SilentlyContinue
    foreach ($f in $staleInterop) {
        Remove-Item -Path $f.FullName -Force
        Write-Host "Removed stale interop: $($f.Name)"
    }

    $ExtractDir = Join-Path $TmpDir "extracted"
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force
    $ExecSrcDir = Join-Path $ExtractDir "execution"
    if (-not (Test-Path $ExecSrcDir)) {
        $ExecSrcDir = $ExtractDir
    }
    # v0.18.2: Strictly whitelist the 10 runtime files so release extraction never copies
    # stray *.xml / *.pdb or clobbers the user's local execution.log.
    $RuntimeWhitelist = @(
        "MCP_Solidworks_Mechdog.exe",
        "MCP_Solidworks_Mechdog.exe.config",
        "Microsoft.Owin.dll",
        "Microsoft.Owin.Host.HttpListener.dll",
        "Microsoft.Owin.Hosting.dll",
        "Newtonsoft.Json.dll",
        "Owin.dll",
        "System.Net.Http.Formatting.dll",
        "System.Web.Http.dll",
        "System.Web.Http.Owin.dll"
    )
    foreach ($rf in $RuntimeWhitelist) {
        $srcFile = Join-Path $ExecSrcDir $rf
        if (-not (Test-Path $srcFile)) {
            throw "Required runtime file '$rf' missing from release archive ($ExecSrcDir)."
        }
        Copy-Item -Path $srcFile -Destination (Join-Path $ReleaseDir $rf) -Force
    }

    $ExePath = Join-Path $ReleaseDir "MCP_Solidworks_Mechdog.exe"
    if (-not (Test-Path $ExePath)) {
        throw "Extracted MCP_Solidworks_Mechdog.exe not found at $ExePath"
    }
    $exeKey = $null
    foreach ($candKey in @("MCP_Solidworks_Mechdog.exe", "execution/MCP_Solidworks_Mechdog.exe")) {
        if ($sums.ContainsKey($candKey)) {
            $exeKey = $candKey
            break
        }
    }
    if (-not $exeKey) {
        throw "SHA256SUMS.txt is missing an EXE hash entry (expected 'MCP_Solidworks_Mechdog.exe' or 'execution/MCP_Solidworks_Mechdog.exe'); refusing to skip EXE integrity check (fail-closed)."
    }
    $actualExeHash = (Get-FileHash -Path $ExePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $expectedExeHash = $sums[$exeKey]
    if ($actualExeHash -ne $expectedExeHash) {
        throw "Extracted EXE SHA-256 mismatch! expected=$expectedExeHash actual=$actualExeHash"
    }
    Write-Host "EXE SHA-256 OK ($exeKey): $actualExeHash" -ForegroundColor Green

    if (-not $SkipDoctor) {
        Write-Step "6/6 Running scripts\cad_doctor.py"
        $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
        $PythonExe = if (Test-Path $VenvPython) { $VenvPython } else { "python" }
        $DoctorScript = Join-Path $RepoRoot "scripts\cad_doctor.py"
        if (Test-Path $DoctorScript) {
            & $PythonExe $DoctorScript
        } else {
            Write-Host "scripts\cad_doctor.py not found; skipping."
        }
    } else {
        Write-Step "6/6 Skipping cad_doctor.py (-SkipDoctor)"
    }

    Write-Host ""
    Write-Host "Upgrade to $Tag complete!" -ForegroundColor Green
} finally {
    if (Test-Path $TmpDir) {
        Remove-Item -Path $TmpDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}
