<#
.SYNOPSIS
    Unified local & CI build script for PII Redactor Windows x64 offline installer.
.DESCRIPTION
    1. Reads version from pyproject.toml and strictly verifies 5 offline models via --check-models.
    2. Builds dist\pii-redactor\ using PyInstaller (onedir + MERGE dual EXE).
    3. Runs Frozen Smoke Test 1: dist\pii-redactor\pii-redactor-cli.exe --check-models (strict GUI probe).
    4. Runs Frozen Smoke Test 2: dist\pii-redactor\pii-redactor-cli.exe drop on a temporary blank PNG.
    5. Compiles PII-Redactor-Setup-<version>-x64.exe via Inno Setup 6 (ISCC.exe) and generates SHA256SUMS.txt.
#>
[CmdletBinding()]
param(
    [switch]$SkipInno,
    [string]$ModelsDir = ""
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Push-Location $RepoRoot
try {
    $PyProjectPath = Join-Path $RepoRoot "pyproject.toml"
    $PyProjectText = Get-Content -Path $PyProjectPath -Raw -Encoding UTF8
    if ($PyProjectText -match '(?m)^version\s*=\s*"([^"]+)"') {
        $AppVersion = $Matches[1]
    } else {
        throw "Failed to parse version from $PyProjectPath"
    }
    Write-Host "[build] PII Redactor version: $AppVersion"

    $VenvPython = Join-Path $RepoRoot ".venv\Scripts\python.exe"
    if (Test-Path $VenvPython) {
        $PythonExe = $VenvPython
    } else {
        $PythonExe = (Get-Command python -ErrorAction Stop).Source
    }
    Write-Host "[build] Using Python: $PythonExe"

    if ($ModelsDir -and (Test-Path $ModelsDir)) {
        Write-Host "[build] Copying model files from $ModelsDir (preserving repo models/manifest.json)..."
        $TargetModels = Join-Path $RepoRoot "models"
        Get-ChildItem -Path $ModelsDir -File | Where-Object { $_.Name -ne "manifest.json" } | ForEach-Object {
            Copy-Item -Path $_.FullName -Destination (Join-Path $TargetModels $_.Name) -Force
        }
    }

    Write-Host "[build] Step 1/5: Strict model & runtime verification..."
    & $PythonExe -m pii_redactor --check-models
    if ($LASTEXITCODE -ne 0) {
        throw "Pre-build --check-models failed with exit code $LASTEXITCODE"
    }

    Write-Host "[build] Step 2/5: Building PyInstaller onedir bundle (MERGE dual EXE)..."
    & $PythonExe -m PyInstaller --noconfirm --clean (Join-Path $RepoRoot "packaging\pii_redactor.spec")
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller build failed with exit code $LASTEXITCODE"
    }

    $DistDir = Join-Path $RepoRoot "dist\pii-redactor"
    $FrozenCli = Join-Path $DistDir "pii-redactor-cli.exe"
    $FrozenGui = Join-Path $DistDir "pii-redactor.exe"
    if (-not (Test-Path $FrozenCli) -or -not (Test-Path $FrozenGui)) {
        throw "Expected frozen executables not found in $DistDir"
    }

    Write-Host "[build] Step 3/5: Frozen Smoke Test 1 (pii-redactor-cli.exe --check-models)..."
    & $FrozenCli --check-models
    if ($LASTEXITCODE -ne 0) {
        throw "Frozen --check-models failed with exit code $LASTEXITCODE"
    }

    Write-Host "[build] Step 4/5: Frozen Smoke Test 2 (blank PNG drop via ProcessPool/freeze_support)..."
    $SmokeDir = Join-Path ([System.IO.Path]::GetTempPath()) ("pii_smoke_" + [System.Guid]::NewGuid().ToString("N").Substring(0, 8))
    $SmokeRoot = Join-Path $SmokeDir "rt"
    $SmokeImg = Join-Path $SmokeDir "blank_test.png"
    New-Item -ItemType Directory -Path $SmokeRoot -Force | Out-Null
    $OrigLocalAppData = $env:LOCALAPPDATA
    try {
        # Isolate LOCALAPPDATA so smoke test never touches the developer's real vault.dpapi/settings.json
        $env:LOCALAPPDATA = $SmokeDir
        # Copy models reference into smoke root so --root stays isolated from real %LOCALAPPDATA%
        Copy-Item -Path (Join-Path $DistDir "models") -Destination (Join-Path $SmokeRoot "models") -Recurse -Force
        & $PythonExe -c "from PIL import Image; Image.new('RGB', (200, 120), (255, 255, 255)).save(r'$SmokeImg', 'PNG')"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to generate blank smoke test PNG"
        }
        & $FrozenCli drop --root $SmokeRoot --no-pause $SmokeImg
        if ($LASTEXITCODE -ne 0) {
            throw "Frozen drop smoke test failed with exit code $LASTEXITCODE"
        }
        $Produced = @(Get-ChildItem -Path (Join-Path $SmokeRoot "output") -Recurse -File -Filter "*_TM.png")
        if ($Produced.Count -lt 1) {
            throw "Frozen drop smoke test did not produce an output *_TM.png file"
        }
        Write-Host "[build] Frozen drop smoke test passed ($($Produced.Count) output file)."

        Write-Host "[build] Step 4b/5: Frozen GUI ProcessPool Smoke Test (offscreen ElasticWorkerPool)..."
        $GuiSmokeLocalAppData = Join-Path $SmokeDir "gui_localappdata"
        $env:LOCALAPPDATA = $GuiSmokeLocalAppData
        $OrigQtPlatform = $env:QT_QPA_PLATFORM
        $OrigUsername = $env:USERNAME
        $env:QT_QPA_PLATFORM = "offscreen"
        $env:USERNAME = "pii_smoke_" + [guid]::NewGuid().ToString("N").Substring(0, 8)
        try {
            $GuiProc = Start-Process -FilePath $FrozenCli -ArgumentList @("gui", $SmokeImg) -PassThru -NoNewWindow
            $Deadline = (Get-Date).AddSeconds(25)
            $GuiProduced = @()
            while ((Get-Date) -lt $Deadline) {
                $OutDir = Join-Path $GuiSmokeLocalAppData "pii-redactor\output"
                if (Test-Path $OutDir) {
                    $GuiProduced = @(Get-ChildItem -Path $OutDir -Recurse -File -Filter "*_TM.png")
                    if ($GuiProduced.Count -ge 1) {
                        break
                    }
                }
                Start-Sleep -Milliseconds 400
            }
            if (-not $GuiProc.HasExited) {
                Stop-Process -Id $GuiProc.Id -Force -ErrorAction SilentlyContinue
            }
            if ($GuiProduced.Count -lt 1) {
                throw "Frozen GUI ProcessPool smoke test did not produce an output *_TM.png within 25s"
            }
            Write-Host "[build] Frozen GUI ProcessPool smoke test passed ($($GuiProduced.Count) output file)."
        } finally {
            if ($null -eq $OrigQtPlatform) {
                Remove-Item Env:QT_QPA_PLATFORM -ErrorAction SilentlyContinue
            } else {
                $env:QT_QPA_PLATFORM = $OrigQtPlatform
            }
            if ($null -eq $OrigUsername) {
                Remove-Item Env:USERNAME -ErrorAction SilentlyContinue
            } else {
                $env:USERNAME = $OrigUsername
            }
        }
    } finally {
        $env:LOCALAPPDATA = $OrigLocalAppData
        Remove-Item -Path $SmokeDir -Recurse -Force -ErrorAction SilentlyContinue
    }

    if ($SkipInno) {
        Write-Host "[build] -SkipInno specified; skipping Inno Setup compilation."
        return
    }

    Write-Host "[build] Step 5/5: Compiling Inno Setup 6 installer & SHA256SUMS.txt..."
    $IsccExe = $null
    $IsccCmd = Get-Command iscc -ErrorAction SilentlyContinue
    if ($IsccCmd) {
        $IsccExe = $IsccCmd.Source
    }
    if (-not $IsccExe) {
        $Candidates = @(
            "C:\Program Files (x86)\Inno Setup 6\ISCC.exe",
            (Join-Path $env:LOCALAPPDATA "Programs\Inno Setup 6\ISCC.exe")
        )
        foreach ($Cand in $Candidates) {
            if (Test-Path $Cand) {
                $IsccExe = $Cand
                break
            }
        }
    }
    if (-not $IsccExe) {
        throw "Inno Setup 6 (ISCC.exe) not found in PATH or standard install locations. Install Inno Setup 6 or run with -SkipInno."
    }

    Write-Host "[build] Using ISCC: $IsccExe"
    & $IsccExe "/DMyAppVersion=$AppVersion" (Join-Path $RepoRoot "packaging\installer.iss")
    if ($LASTEXITCODE -ne 0) {
        throw "ISCC compilation failed with exit code $LASTEXITCODE"
    }

    $InstallerDir = Join-Path $RepoRoot "dist\installer"
    $SetupExe = Join-Path $InstallerDir "PII-Redactor-Setup-$AppVersion-x64.exe"
    if (-not (Test-Path $SetupExe)) {
        throw "Expected installer not found: $SetupExe"
    }

    $Hash = (Get-FileHash -Path $SetupExe -Algorithm SHA256).Hash.ToLowerInvariant()
    $SumsPath = Join-Path $InstallerDir "SHA256SUMS.txt"
    "$Hash  $(Split-Path -Leaf $SetupExe)" | Set-Content -Path $SumsPath -Encoding ASCII
    Write-Host "[build] Success: $SetupExe"
    Write-Host "[build] SHA-256: $Hash"
} finally {
    Pop-Location
}
