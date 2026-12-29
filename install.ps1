# Splitch Universal Installer & Updater for Windows (PowerShell)
#
# Install or update in one command (handles all prerequisites automatically):
#   irm https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/main/install.ps1 | iex
#
# Local checkout install:
#   .\install.ps1 -Local
#
# Headless GPU agent install (skips Node.js & UI build):
#   .\install.ps1 -AgentOnly
#
# Interactive uninstall (choose keep models+data, keep models only, or purge everything):
#   .\install.ps1 -Uninstall

[CmdletBinding()]
param(
    [switch]$Local,
    [switch]$AgentOnly,
    [switch]$NoUiBuild,
    [switch]$Uninstall,
    [switch]$KeepAll,
    [switch]$KeepModels,
    [switch]$Purge,
    [switch]$UninstallPrereqs,
    [string]$Dir = "",
    [string]$Repo = "",
    [string]$Branch = "",
    [string]$Python = "3.12",
    [string]$Engine = "",
    [Alias("EngineBackend")]
    [string]$Backend = "",
    [switch]$WithMedia,
    [string]$Join = "",
    [string]$JoinToken = "",
    [string]$CaSha256 = "",
    [string]$NodeId = "",
    [string]$NodeName = "",
    [string]$Role = "",
    [int]$AgentPort = 8090,
    [int]$EnginePort = 8081,
    [switch]$InstallService,
    [switch]$YieldOnGaming,
    [string]$YieldGpus = "",
    [switch]$EnableTools,
    [switch]$NoDesktop,
    [switch]$Yes,
    [string]$ModelsDir = "",
    [string]$BinDir = ""
)

$ErrorActionPreference = "Stop"
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"
try { [Console]::OutputEncoding = [System.Text.Encoding]::UTF8 } catch {}

# Hydrate prior install breadcrumb (%APPDATA%\splitch\install.json) when flags/env are omitted (parity with install.sh)
$BcBase = if ($env:APPDATA) { $env:APPDATA } else { Join-Path $HOME "AppData\Roaming" }
$BcFile = Join-Path $BcBase "splitch\install.json"
$Breadcrumb = @{}
if (Test-Path $BcFile) {
    try {
        $BcObj = Get-Content -Path $BcFile -Raw -Encoding UTF8 | ConvertFrom-Json
        if ($BcObj) {
            foreach ($Prop in $BcObj.PSObject.Properties) { $Breadcrumb[$Prop.Name] = $Prop.Value }
        }
    } catch {}
}

$DataRoot = if ($env:SPLITCH_DATA_ROOT) { $env:SPLITCH_DATA_ROOT } elseif ($Breadcrumb["data_root"]) { [string]$Breadcrumb["data_root"] } else { Join-Path $env:LOCALAPPDATA "splitch" }
$StoragePath = if ($ModelsDir) { $ModelsDir } elseif ($env:SPLITCH_STORAGE_PATH) { $env:SPLITCH_STORAGE_PATH } elseif ($Breadcrumb["storage_path"]) { [string]$Breadcrumb["storage_path"] } else { "" }
$AppDir = if ($Dir) { $Dir } elseif ($env:SPLITCH_HOME) { $env:SPLITCH_HOME } elseif ($Breadcrumb["install_dir"]) { [string]$Breadcrumb["install_dir"] } else { Join-Path $DataRoot "app" }
$BinDir = if ($BinDir) { $BinDir } elseif ($Breadcrumb["bin_dir"]) { [string]$Breadcrumb["bin_dir"] } else { Join-Path $DataRoot "bin" }
$RepoUrl = if ($Repo) { $Repo } elseif ($env:SPLITCH_REPO) { $env:SPLITCH_REPO } elseif ($Breadcrumb["repo_url"]) { [string]$Breadcrumb["repo_url"] } else { "https://github.com/RaveAgainstTheMachine/splitch.git" }
$TargetBranch = if ($Branch) { $Branch } elseif ($env:SPLITCH_BRANCH) { $env:SPLITCH_BRANCH } elseif ($Breadcrumb["branch"]) { [string]$Breadcrumb["branch"] } else { "main" }
$TargetEngine = if ($Engine) { $Engine } elseif ($env:SPLITCH_ENGINE) { $env:SPLITCH_ENGINE } else { "auto" }
$TargetBackend = if ($Backend) { $Backend } elseif ($env:SPLITCH_ENGINE_BACKEND) { $env:SPLITCH_ENGINE_BACKEND } else { "auto" }
$UvVersion = if ($env:SPLITCH_UV_VERSION) { $env:SPLITCH_UV_VERSION } else { "0.13.5" }
$NodeVersion = if ($env:SPLITCH_NODE_VERSION) { $env:SPLITCH_NODE_VERSION } else { "22.24.0" }
if ($env:SPLITCH_AGENT_ONLY -eq "1" -or ($Breadcrumb["agent_only"] -eq $true -and -not $PSBoundParameters.ContainsKey("AgentOnly"))) { $AgentOnly = $true }
if ($env:SPLITCH_NO_UI_BUILD -eq "1") { $NoUiBuild = $true }
if ($env:SPLITCH_WITH_MEDIA -eq "1") { $WithMedia = $true }
if ($env:SPLITCH_NO_DESKTOP -eq "1") { $NoDesktop = $true }
if ($env:SPLITCH_LOCAL -eq "1") { $Local = $true }
if ($env:SPLITCH_YES -eq "1") { $Yes = $true }

$UninstallRegPath = "HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall\Splitch"

$Esc = [char]27
$IsTty = -not [Console]::IsOutputRedirected
function Set-OscProgress([int]$State, [int]$Pct = 0) {
    if ($IsTty) { [Console]::Write("$Esc]9;4;$State;$Pct$Esc\") }
}
function Show-StepBar([int]$Cur, [int]$Total, [string]$Label) {
    $Pct = [int](($Cur * 100) / $Total)
    $Width = 20
    $Fill = [int](($Cur * $Width) / $Total)
    $Empty = $Width - $Fill
    Set-OscProgress 1 $Pct
    Write-Progress -Activity "Splitch Installer" -Status "[$Cur/$Total] $Label" -PercentComplete $Pct
    Write-Host ""
    Write-Host ("[{0}/{1}] " -f $Cur, $Total) -ForegroundColor Magenta -NoNewline
    Write-Host ([string][char]0x2501 * $Fill) -ForegroundColor Magenta -NoNewline
    Write-Host ([string][char]0x2500 * $Empty) -ForegroundColor DarkGray -NoNewline
    Write-Host (" {0,3}%  {1}" -f $Pct, $Label)
}
function Download-WithProgress([string]$Url, [string]$OutFile, [string]$Label) {
    try {
        Add-Type -AssemblyName System.Net.Http -ErrorAction SilentlyContinue
        $Client = [System.Net.Http.HttpClient]::new()
        $Client.Timeout = [TimeSpan]::FromMinutes(10)
        $Resp = $Client.GetAsync($Url, [System.Net.Http.HttpCompletionOption]::ResponseHeadersRead).GetAwaiter().GetResult()
        $Resp.EnsureSuccessStatusCode() | Out-Null
        $Total = $Resp.Content.Headers.ContentLength
        $InStream = $Resp.Content.ReadAsStreamAsync().GetAwaiter().GetResult()
        $OutStream = [System.IO.File]::Create($OutFile)
        $Buf = New-Object byte[] 65536
        $ReadTotal = [long]0
        $Sw = [System.Diagnostics.Stopwatch]::StartNew()
        $LastDraw = 0.0
        try {
            while (($N = $InStream.Read($Buf, 0, $Buf.Length)) -gt 0) {
                $OutStream.Write($Buf, 0, $N)
                $ReadTotal += $N
                $Now = $Sw.Elapsed.TotalSeconds
                if ($IsTty -and (($Now - $LastDraw) -ge 0.08 -or ($Total -and $ReadTotal -ge $Total))) {
                    $LastDraw = $Now
                    $MbDone = $ReadTotal / 1MB
                    $Speed = if ($Now -gt 0.01) { $MbDone / $Now } else { 0.0 }
                    if ($Total -and $Total -gt 0) {
                        $Pct = [int][Math]::Min(100, ($ReadTotal * 100) / $Total)
                        $MbTot = $Total / 1MB
                        $Fill = [int][Math]::Round(($Pct * 22) / 100)
                        $Bar = ([string][char]0x2501 * $Fill) + ([string][char]0x2500 * (22 - $Fill))
                        Set-OscProgress 1 $Pct
                        Write-Progress -Activity "Downloading $Label" -Status ("{0:N1}/{1:N1} MB ({2:N1} MB/s)" -f $MbDone, $MbTot, $Speed) -PercentComplete $Pct
                        [Console]::Write("`r$Esc[2K  $Label  $Bar {0,3}%  {1:N1}/{2:N1} MB  {3:N1} MB/s" -f $Pct, $MbDone, $MbTot, $Speed)
                    } else {
                        Set-OscProgress 3 0
                        [Console]::Write("`r$Esc[2K  $Label  {0:N1} MB  {1:N1} MB/s" -f $MbDone, $Speed)
                    }
                }
            }
            if ($IsTty) { [Console]::WriteLine("") }
        } finally {
            $OutStream.Dispose()
            $InStream.Dispose()
            $Resp.Dispose()
            $Client.Dispose()
        }
    } catch {
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
    }
}

function Write-Step($Msg) { Write-Host "[splitch] $Msg" -ForegroundColor Magenta }
function Write-Ok($Msg)   { Write-Host "  [ok] $Msg" -ForegroundColor Green }
function Write-Warn($Msg) { Write-Host "  [!] $Msg" -ForegroundColor Yellow }

function Test-AndMitigateExecutionPolicy {
    $Policy = try { (Get-ExecutionPolicy).ToString() } catch { "Unknown" }
    if ($Policy -in @("Restricted", "AllSigned", "Undefined")) {
        Write-Warn "PowerShell ExecutionPolicy is '$Policy' (blocks .ps1 shims like npm.ps1) - using npm.cmd & process-scoped bypass"
        try {
            Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass -Force -ErrorAction Stop
            Write-Ok "Applied temporary process-scoped ExecutionPolicy Bypass (system policy unchanged)"
        } catch {
            Write-Warn "Process ExecutionPolicy locked by system/Group Policy - continuing with npm.cmd directly"
        }
        return $true
    }
    return $false
}

function Resolve-NpmCommand {
    $NodeCmd = Get-Command node -ErrorAction SilentlyContinue
    if ($NodeCmd -and $NodeCmd.Source) {
        $SiblingNpmCmd = Join-Path (Split-Path -Parent $NodeCmd.Source) "npm.cmd"
        if (Test-Path $SiblingNpmCmd) { return $SiblingNpmCmd }
    }
    $NpmCmdObj = Get-Command npm.cmd -ErrorAction SilentlyContinue
    if ($NpmCmdObj -and $NpmCmdObj.Source) { return $NpmCmdObj.Source }
    $ManagedNpmCmd = Join-Path (Join-Path $DataRoot "node") "npm.cmd"
    if (Test-Path $ManagedNpmCmd) { return $ManagedNpmCmd }
    $NpmFallback = Get-Command npm -ErrorAction SilentlyContinue
    if ($NpmFallback -and $NpmFallback.Source) {
        if (-not $NpmFallback.Source.ToLowerInvariant().EndsWith(".ps1")) {
            return $NpmFallback.Source
        }
        $EffPolicy = try { (Get-ExecutionPolicy).ToString() } catch { "Restricted" }
        if ($EffPolicy -notin @("Restricted", "AllSigned", "Undefined")) {
            return $NpmFallback.Source
        }
    }
    throw "npm.cmd not found on PATH alongside Node.js. Reinstall Node.js or re-run with -NoUiBuild."
}

function Refresh-SessionPath {
    $MachPath = [Environment]::GetEnvironmentVariable("Path", "Machine")
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    $Extra = @(
        $BinDir,
        "$env:ProgramFiles\Git\cmd",
        "${env:ProgramFiles(x86)}\Git\cmd",
        "$env:LOCALAPPDATA\Programs\Git\cmd",
        "$env:USERPROFILE\.local\bin",
        "$env:USERPROFILE\.cargo\bin"
    ) | Where-Object { $_ -and (Test-Path $_) }
    $Parts = @()
    foreach ($P in ($Extra + ($UserPath -split ";") + ($MachPath -split ";"))) {
        if ($P -and ($Parts -notcontains $P)) { $Parts += $P }
    }
    $env:PATH = ($Parts -join ";")
}

function Remove-UserPathEntry([string]$Entry) {
    $UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
    if (-not $UserPath) { return }
    $NormTarget = $Entry.TrimEnd("\").ToLowerInvariant()
    $Kept = @($UserPath.Split(";") | Where-Object {
        $_ -and ($_.Trim().TrimEnd("\").ToLowerInvariant() -ne $NormTarget)
    })
    $NewPath = $Kept -join ";"
    if ($NewPath -ne $UserPath) {
        [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
        Write-Ok "Removed $Entry from User PATH"
    }
}

function Stop-SplitchProcesses([string]$RootDir) {
    $NormPrefix = $RootDir.TrimEnd("\").ToLowerInvariant() + "\"
    try {
        Get-Process -ErrorAction SilentlyContinue | Where-Object {
            $_.ProcessName -in @("splitch", "splitchw", "llama-server", "sd-server", "sd-cli", "python", "pythonw", "uv", "node")
        } | ForEach-Object {
            $PPath = ""
            try { $PPath = $_.Path } catch {}
            if ($PPath -and $PPath.ToLowerInvariant().StartsWith($NormPrefix)) {
                try {
                    Stop-Process -Id $_.Id -Force -ErrorAction SilentlyContinue
                } catch {}
            }
        }
    } catch {}
}

function Read-InstallMeta([string]$MetaFile) {
    if (-not (Test-Path $MetaFile)) { return @{} }
    try {
        $Obj = Get-Content -Path $MetaFile -Raw -Encoding UTF8 | ConvertFrom-Json
        $Out = @{}
        if ($Obj) {
            foreach ($Prop in $Obj.PSObject.Properties) {
                $Out[$Prop.Name] = $Prop.Value
            }
        }
        return $Out
    } catch {
        return @{}
    }
}

if ($Uninstall) {
    Write-Step "Splitch Uninstaller"
    $MetaPath = Join-Path $DataRoot "install_meta.json"
    $ExistingMeta = Read-InstallMeta $MetaPath
    $InstalledComponents = @()
    if ($ExistingMeta.ContainsKey("installed_components") -and $ExistingMeta["installed_components"]) {
        $InstalledComponents = @($ExistingMeta["installed_components"])
    }
    $CustomModelsDir = ""
    if ($ExistingMeta.ContainsKey("storage_path") -and $ExistingMeta["storage_path"]) {
        $CustomModelsDir = [string]$ExistingMeta["storage_path"]
    } elseif ($StoragePath) {
        $CustomModelsDir = $StoragePath
    }

    # Resolve uninstall mode: keep_all | keep_models | purge
    $Mode = ""
    if ($Purge) {
        $Mode = "purge"
    } elseif ($KeepModels) {
        $Mode = "keep_models"
    } elseif ($KeepAll) {
        $Mode = "keep_all"
    } elseif ($IsTty) {
        Write-Host ""
        Write-Host "Choose what to remove:" -ForegroundColor Cyan
        Write-Host "  [1] Keep models & user data (configs, chats, skills) [default]"
        Write-Host "  [2] Keep models only (erase configs, chats & app data)"
        Write-Host "  [3] Purge EVERYTHING (erase app, data, models & Splitch-installed runtimes)"
        Write-Host ""
        $Choice = (Read-Host "Select option [1/2/3]").Trim()
        if ($Choice -eq "3") {
            $Mode = "purge"
        } elseif ($Choice -eq "2") {
            $Mode = "keep_models"
        } else {
            $Mode = "keep_all"
        }
    } else {
        $Mode = "keep_all"
    }

    Write-Step "Uninstalling Splitch (mode=$Mode)..."
    $Shim = Join-Path $BinDir "splitch.cmd"
    if (Test-Path $Shim) {
        try { & $Shim stop 2>$null | Out-Null } catch {}
        try { & $Shim desktop uninstall 2>$null | Out-Null } catch {}
    }
    Stop-SplitchProcesses $DataRoot

    # Remove shims and managed binaries
    foreach ($S in @("splitch.cmd", "llama-server.cmd", "sd-server.cmd", "sd-cli.cmd")) {
        $P = Join-Path $BinDir $S
        if (Test-Path $P) { Remove-Item -Force $P -ErrorAction SilentlyContinue; Write-Ok "Removed $P" }
    }
    if (($InstalledComponents -contains "uv_managed") -or ($Mode -eq "purge")) {
        foreach ($U in @("uv.exe", "uvx.exe", "uvw.exe")) {
            $UP = Join-Path $BinDir $U
            if (Test-Path $UP) { Remove-Item -Force $UP -ErrorAction SilentlyContinue; Write-Ok "Removed $UP" }
        }
    }

    # Remove managed app, engines, and managed Node.js
    foreach ($Sub in @("app", "engines", "node", "bin-bundle")) {
        $SubPath = Join-Path $DataRoot $Sub
        if (Test-Path $SubPath) {
            Remove-Item -Recurse -Force $SubPath -ErrorAction SilentlyContinue
            Write-Ok "Removed $SubPath"
        }
    }
    foreach ($F in @("install_meta.json", "engine_meta.json", "sd_engine_meta.json", "desktop.json", "uninstall-impl.ps1")) {
        $FP = Join-Path $DataRoot $F
        if (Test-Path $FP) { Remove-Item -Force $FP -ErrorAction SilentlyContinue }
    }

    # Remove PATH entry & Windows Installed Apps registration
    Remove-UserPathEntry $BinDir
    if (Test-Path $UninstallRegPath) {
        Remove-Item -Path $UninstallRegPath -Recurse -Force -ErrorAction SilentlyContinue
        Write-Ok "Removed Windows Installed Apps entry"
    }

    if ($Mode -eq "keep_models") {
        # Erase user data (DB, configs, secrets, logs, bin) while preserving models/
        if (Test-Path $DataRoot) {
            Get-ChildItem -Path $DataRoot -Force -ErrorAction SilentlyContinue | ForEach-Object {
                if ($_.Name -ne "models") {
                    Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue
                }
            }
        }
        Write-Ok "Erased app & user data; preserved models in $(Join-Path $DataRoot 'models')"
        if ($CustomModelsDir -and (Test-Path $CustomModelsDir)) {
            Write-Ok "Preserved custom models directory: $CustomModelsDir"
        }
    } elseif ($Mode -eq "purge") {
        if ($CustomModelsDir -and (Test-Path $CustomModelsDir)) {
            Remove-Item -Recurse -Force $CustomModelsDir -ErrorAction SilentlyContinue
            Write-Ok "Purged custom models directory: $CustomModelsDir"
        }
        if ($InstalledComponents -contains "uv_managed") {
            foreach ($UvDir in @((Join-Path $env:LOCALAPPDATA "uv"), (Join-Path $env:APPDATA "uv"))) {
                if (Test-Path $UvDir) {
                    Remove-Item -Recurse -Force $UvDir -ErrorAction SilentlyContinue
                    Write-Ok "Purged Splitch-managed uv cache/Python: $UvDir"
                }
            }
        }
        # Offer or execute uninstall of system prerequisites that Splitch itself installed
        $WingetPrereqs = @()
        if ($InstalledComponents -contains "git_winget") { $WingetPrereqs += @{ Id = "Git.Git"; Label = "Git for Windows" } }
        if ($InstalledComponents -contains "vcredist_winget") { $WingetPrereqs += @{ Id = "Microsoft.VCRedist.2015+.x64"; Label = "Visual C++ Redistributable" } }
        if ($WingetPrereqs.Count -gt 0 -and (Get-Command winget -ErrorAction SilentlyContinue)) {
            $DoPrereqs = [bool]$UninstallPrereqs
            if (-not $DoPrereqs -and $IsTty) {
                $Names = ($WingetPrereqs | ForEach-Object { $_.Label }) -join ", "
                $Ans = (Read-Host "Also uninstall prerequisites installed by Splitch ($Names)? [y/N]").Trim().ToLowerInvariant()
                if ($Ans -eq "y" -or $Ans -eq "yes") { $DoPrereqs = $true }
            }
            if ($DoPrereqs) {
                foreach ($Pkg in $WingetPrereqs) {
                    Write-Step "Uninstalling $($Pkg.Label) ($($Pkg.Id))..."
                    try {
                        & winget uninstall --id $Pkg.Id -e --silent --accept-source-agreements 2>$null | Out-Null
                        Write-Ok "Uninstalled $($Pkg.Label)"
                    } catch {
                        Write-Warn "Could not uninstall $($Pkg.Label) automatically (remove via Windows Installed Apps)"
                    }
                }
            }
        }
        if (Test-Path $DataRoot) {
            Get-ChildItem -Path $DataRoot -Force -ErrorAction SilentlyContinue | ForEach-Object {
                if ($_.Name -ne "uninstall.ps1") {
                    Remove-Item -Recurse -Force $_.FullName -ErrorAction SilentlyContinue
                }
            }
            try {
                Remove-Item -Recurse -Force $DataRoot -ErrorAction SilentlyContinue
            } catch {}
            if (Test-Path $DataRoot) {
                # Self-delete remaining wrapper folder after PowerShell exits (from TEMP so CWD does not lock DataRoot)
                Start-Process -FilePath "cmd.exe" -WorkingDirectory $env:TEMP -ArgumentList "/c ping 127.0.0.1 -n 2 >nul & rmdir /s /q `"$DataRoot`"" -WindowStyle Hidden
            }
            Write-Ok "Purged all Splitch data and models in $DataRoot"
        }
    } else {
        $UninstWrap = Join-Path $DataRoot "uninstall.ps1"
        if (Test-Path $UninstWrap) { Remove-Item -Force $UninstWrap -ErrorAction SilentlyContinue }
        Write-Ok "Preserved models and user data in $DataRoot (pass -KeepModels or -Purge to erase)"
    }
    exit 0
}

$TotalSteps = 8
$MetaPath = Join-Path $DataRoot "install_meta.json"
$ExistingMeta = Read-InstallMeta $MetaPath
$InstalledComponents = New-Object System.Collections.Generic.List[string]
if ($ExistingMeta.ContainsKey("installed_components") -and $ExistingMeta["installed_components"]) {
    foreach ($C in @($ExistingMeta["installed_components"])) {
        if ($C -and -not $InstalledComponents.Contains([string]$C)) { $InstalledComponents.Add([string]$C) }
    }
}
function Save-PartialInstallMeta {
    try {
        New-Item -ItemType Directory -Force -Path $DataRoot | Out-Null
        $NowTs = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
        $Partial = @{}
        foreach ($K in $ExistingMeta.Keys) { $Partial[$K] = $ExistingMeta[$K] }
        $Partial["install_dir"] = $AppDir
        $Partial["status"] = "in_progress"
        $Partial["updated_at"] = $NowTs
        $Partial["installed_components"] = @($InstalledComponents)
        if ($StoragePath) { $Partial["storage_path"] = $StoragePath }
        $Json = ($Partial | ConvertTo-Json -Depth 4) + "`r`n"
        [System.IO.File]::WriteAllText($MetaPath, $Json, [System.Text.UTF8Encoding]::new($false))
    } catch {}
}
function Record-Component([string]$Name) {
    if (-not $InstalledComponents.Contains($Name)) {
        $InstalledComponents.Add($Name)
        Save-PartialInstallMeta
    }
}
function Test-GitRepoHealthy([string]$RepoPath) {
    if (-not (Test-Path (Join-Path $RepoPath ".git"))) { return $false }
    if (-not (Test-Path (Join-Path $RepoPath "pyproject.toml"))) { return $false }
    $Inside = (& git -C $RepoPath rev-parse --is-inside-work-tree 2>$null)
    if ($LASTEXITCODE -ne 0 -or "$Inside".Trim() -ne "true") { return $false }
    $HeadSha = (& git -C $RepoPath rev-parse --verify HEAD 2>$null)
    if ($LASTEXITCODE -ne 0 -or -not "$HeadSha".Trim()) { return $false }
    return $true
}

try {

# 1. Detect GPU & OS Architecture
$OsArch = try { [System.Runtime.InteropServices.RuntimeInformation]::OSArchitecture.ToString() } catch { "X64" }
$HwSummary = "CPU"
if (Get-Command nvidia-smi -ErrorAction SilentlyContinue) {
    $Gpu = (& nvidia-smi --query-gpu=name --format=csv,noheader 2>$null | Select-Object -First 1)
    if ($Gpu) { $HwSummary = "NVIDIA CUDA ($($Gpu.Trim()))" }
} else {
    try {
        $WinGpu = Get-CimInstance Win32_VideoController -ErrorAction SilentlyContinue |
            Where-Object { $_.Name -and $_.Name -notmatch "Microsoft Basic|Virtual" } |
            Select-Object -First 1
        if ($WinGpu -and $WinGpu.Name) {
            $HwSummary = "Vulkan ($($WinGpu.Name.Trim()))"
        }
    } catch {}
}
Write-Step "Installing / Updating Splitch on Windows ($OsArch) - $HwSummary"

function Assert-Sha256Match([string]$FilePath, [string]$ExpectedHash, [string]$Label) {
    if (-not $ExpectedHash) {
        throw "Missing expected SHA-256 checksum for $Label"
    }
    $Actual = (Get-FileHash -Path $FilePath -Algorithm SHA256).Hash.ToLowerInvariant()
    $Expected = $ExpectedHash.Trim().ToLowerInvariant()
    if ($Actual -ne $Expected) {
        throw "SHA-256 verification failed for $Label (expected $Expected, got $Actual)"
    }
    Write-Ok "SHA-256 verified: $Label"
}

# Verified upstream SHA-256 digests pinned in-script (independent of download origin)
$PinnedUvSha256 = @{
    "0.13.5:uv-x86_64-pc-windows-msvc.zip"  = "a38b8d1902b7cfbc76b423ba1bb456f623f42064cdc72628b6075b89afd1019a"
    "0.13.5:uv-aarch64-pc-windows-msvc.zip" = "09f47edf90726084a70f9426f6e3ca4f46e9bf7cbf23b1716ec64d60b055fae3"
}
$PinnedNodeSha256 = @{
    "22.24.0:node-v22.24.0-win-x64.zip"   = "4263b6f719b291ceec663d4416100e745429f3981e76eb97d362409e635e3366"
    "22.24.0:node-v22.24.0-win-arm64.zip" = "05f458a6f16a9f035b1ee8e007416892b081fc3e3ce89f8f60feba99a8efae61"
}

$script:InstallJournal = [System.Collections.Generic.List[string]]::new()
$script:InstallCompleted = $false

function Add-InstallJournalPath([string]$PathToTrack) {
    if ($PathToTrack -and -not (Test-Path $PathToTrack)) {
        [void]$script:InstallJournal.Add($PathToTrack)
    }
}

function Invoke-InstallRollback {
    if ($script:InstallCompleted) { return }
    if ($script:InstallJournal.Count -eq 0) { return }
    Write-Warn "Rolling back artifacts created during this interrupted/failed install (preserving existing models/data)..."
    for ($i = $script:InstallJournal.Count - 1; $i -ge 0; $i--) {
        $Target = $script:InstallJournal[$i]
        if (-not $Target) { continue }
        $Lower = $Target.ToLowerInvariant()
        $ModelsPrefix = (Join-Path $DataRoot "models").TrimEnd("\").ToLowerInvariant()
        $DataPrefix = (Join-Path $DataRoot "data").TrimEnd("\").ToLowerInvariant()
        if ($Lower -eq $ModelsPrefix -or $Lower.StartsWith("$ModelsPrefix\") -or $Lower -eq $DataPrefix -or $Lower.StartsWith("$DataPrefix\")) { continue }
        try {
            if (Test-Path $Target) {
                Remove-Item -Path $Target -Recurse -Force -ErrorAction SilentlyContinue
            }
        } catch {}
    }
}

function Show-InstallPlanAndConfirm {
    $ReqMb = 0
    $UvAction = if ((Get-Command uv -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $BinDir "uv.exe"))) { "Reuse" } else { "Download" }
    $UvMb = if ($UvAction -eq "Download") { 35 } else { 0 }
    $ReqMb += $UvMb

    $PyMb = 90
    $ReqMb += $PyMb

    $VcDll1Check = Join-Path $env:SystemRoot "System32\vcruntime140_1.dll"
    $VcDll2Check = Join-Path $env:SystemRoot "System32\msvcp140.dll"
    $VcAction = if ((Test-Path $VcDll1Check) -and (Test-Path $VcDll2Check)) { "Reuse" } else { "Download" }
    $VcMb = if ($VcAction -eq "Download") { 25 } else { 0 }
    $ReqMb += $VcMb

    $NodeAction = "Skip"
    $NodeMb = 0
    $UiMb = 0
    if (-not $AgentOnly -and -not $NoUiBuild) {
        if ((Get-Command node -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path (Join-Path $DataRoot "node") "node.exe"))) {
            $NodeAction = "Reuse"
        } else {
            $NodeAction = "Download"
            $NodeMb = 110
            $ReqMb += $NodeMb
        }
        $UiMb = 220
        $ReqMb += $UiMb
    }

    $EngAction = "Skip"
    $EngMb = 0
    if ($TargetEngine -ne "none") {
        if ((Get-Command llama-server -ErrorAction SilentlyContinue) -or (Test-Path (Join-Path $DataRoot "engines\llama.cpp\llama-server.exe"))) {
            $EngAction = "Reuse"
        } else {
            $EngAction = "Download"
            $EngMb = 120
            $ReqMb += $EngMb
        }
    }

    $MediaAction = "Skip"
    $MediaMb = 0
    if ($WithMedia) {
        $MediaAction = "Download"
        $MediaMb = 80
        $ReqMb += $MediaMb
    }

    $MarginMb = 500
    $TotalNeedMb = $ReqMb + $MarginMb

    $RootQual = [System.IO.Path]::GetPathRoot($DataRoot)
    $DriveName = if ($RootQual) { $RootQual.TrimEnd("\").TrimEnd(":") } else { "C" }
    $FreeMb = $null
    try {
        $PsDrive = Get-PSDrive -Name $DriveName -ErrorAction Stop
        if ($PsDrive.Free -ne $null) { $FreeMb = [int][Math]::Floor($PsDrive.Free / 1MB) }
    } catch {}

    Write-Host ""
    Write-Step "Pre-Install Space & External Dependency Plan"
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3}" -f "Component", "Source", "Action", "Est. Size")
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3}" -f "------------------------", "----------------------", "------------", "---------")
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "VC++ Redistributable", "Microsoft / winget", $VcAction, $VcMb)
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "uv ($UvVersion)", "astral.sh / GitHub", $UvAction, $UvMb)
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "Python $Python + deps", "uv / PyPI", "Download/Sync", $PyMb)
    if (-not $AgentOnly -and -not $NoUiBuild) {
        Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "Node.js $NodeVersion", "nodejs.org", $NodeAction, $NodeMb)
        Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "dashboard node_modules", "registry.npmjs.org", "Install", $UiMb)
    }
    Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "Inference ($TargetEngine)", "llama.cpp GitHub", $EngAction, $EngMb)
    if ($TargetEngine -ne "none") {
        Write-Host ("  {0,-24} {1,-22} {2,-12} {3}" -f "  -> backend", "auto-detected", $TargetBackend, "(override: -EngineBackend)")
    }
    if ($WithMedia) {
        Write-Host ("  {0,-24} {1,-22} {2,-12} {3} MB" -f "Media (sd.cpp)", "sd.cpp GitHub", $MediaAction, $MediaMb)
    }
    Write-Host ""
    Write-Host "  Target directory : $DataRoot"
    Write-Host "  Estimated install: ~$ReqMb MB (+ $MarginMb MB safety margin = $TotalNeedMb MB required)"
    if ($FreeMb -ne $null) {
        Write-Host "  Available space  : $FreeMb MB (drive ${DriveName}:)"
        if ($FreeMb -lt $TotalNeedMb) {
            throw "Insufficient disk space on drive ${DriveName}: ($FreeMb MB available, $TotalNeedMb MB required incl. $MarginMb MB margin)."
        }
    }
    Write-Host "  Optional flags   : -Engine none | -EngineBackend <auto|cuda|vulkan|sycl|cpu> | -NoUiBuild | -AgentOnly | -Yes"

    if ($Yes) {
        Write-Ok "Auto-approved via -Yes / SPLITCH_YES=1"
        return
    }
    $Ans = Read-Host "  Proceed with installation? [y/N]"
    if ($Ans -notin @("y", "Y", "yes", "YES")) {
        Write-Step "Installation cancelled by user (0 files modified)."
        exit 0
    }
    Write-Ok "Installation approved."
}

Show-InstallPlanAndConfirm
Write-Progress -Activity "Splitch Installer" -Completed
Add-InstallJournalPath $AppDir
Add-InstallJournalPath (Join-Path $BinDir "splitch.cmd")

# Step 1: Ensure System Prerequisites (ExecutionPolicy, VC++ Redistributable + Git)
Show-StepBar 1 $TotalSteps "Checking Windows prerequisites (policy, VC++ runtime & Git)"
Write-Progress -Activity "Splitch Installer" -Completed
Test-AndMitigateExecutionPolicy | Out-Null
$VcDll1 = Join-Path $env:SystemRoot "System32\vcruntime140_1.dll"
$VcDll2 = Join-Path $env:SystemRoot "System32\msvcp140.dll"
if (-not (Test-Path $VcDll1) -or -not (Test-Path $VcDll2)) {
    $VcPkgId = if ($OsArch -eq "Arm64") { "Microsoft.VCRedist.2015+.arm64" } else { "Microsoft.VCRedist.2015+.x64" }
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Step "Visual C++ Redistributable missing - installing $VcPkgId via winget..."
        try {
            & winget install --id $VcPkgId -e --source winget --accept-source-agreements --accept-package-agreements --silent | Out-Null
            if ((Test-Path $VcDll1) -and (Test-Path $VcDll2)) {
                Record-Component "vcredist_winget"
                Write-Ok "Installed Visual C++ Redistributable ($VcPkgId)"
            } else {
                Write-Warn "VC++ Redistributable install finished; if llama-server fails to start, install from https://aka.ms/vs/17/release/vc_redist.x64.exe"
            }
        } catch {
            Write-Warn "Auto-install of VC++ Redistributable failed; install manually if needed: https://aka.ms/vs/17/release/vc_redist.x64.exe"
        }
    } else {
        Write-Warn "Visual C++ Redistributable missing and winget unavailable. Download if needed: https://aka.ms/vs/17/release/vc_redist.x64.exe"
    }
} else {
    Write-Ok "Visual C++ Redistributable ready"
}

function Resolve-GitExe {
    $Cmd = Get-Command git -ErrorAction SilentlyContinue
    if ($Cmd -and $Cmd.Source) { return $Cmd.Source }
    $Candidates = @(
        (Join-Path $env:ProgramFiles "Git\cmd\git.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Git\cmd\git.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Git\cmd\git.exe")
    )
    foreach ($Cand in $Candidates) {
        if ($Cand -and (Test-Path $Cand)) {
            $Dir = Split-Path -Parent $Cand
            if ($env:PATH -notlike "*$Dir*") {
                $env:PATH = "$Dir;$env:PATH"
            }
            return $Cand
        }
    }
    return $null
}

$GitExe = Resolve-GitExe
$HasGit = $null -ne $GitExe
if (-not $Local -and -not $HasGit) {
    Refresh-SessionPath
    $GitExe = Resolve-GitExe
    $HasGit = $null -ne $GitExe
}
if (-not $Local -and -not $HasGit -and (Get-Command winget -ErrorAction SilentlyContinue)) {
    Write-Step "Git not found - installing Git for Windows via winget..."
    try {
        & winget install --id Git.Git -e --source winget --accept-source-agreements --accept-package-agreements --silent | Out-Null
        Refresh-SessionPath
        $GitExe = Resolve-GitExe
        $HasGit = $null -ne $GitExe
        if ($HasGit) {
            Record-Component "git_winget"
            Write-Ok "Installed Git for Windows: $(& $GitExe --version)"
        }
    } catch {
        Write-Warn "winget Git install failed; will use direct GitHub archive fallback"
    }
} elseif ($HasGit) {
    Write-Ok "Git ready: $(& $GitExe --version)"
}

# Step 2: Bootstrap pinned uv with SHA-256 verification (no piped remote script)
Show-StepBar 2 $TotalSteps "Checking uv runtime"
Refresh-SessionPath
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    Write-Step "Downloading pinned uv v$UvVersion with SHA-256 verification..."
    $UvArch = if ($OsArch -eq "Arm64") { "aarch64" } elseif ([Environment]::Is64BitOperatingSystem) { "x86_64" } else { "i686" }
    $UvZipName = "uv-$UvArch-pc-windows-msvc.zip"
    $UvBase = "https://github.com/astral-sh/uv/releases/download/$UvVersion"
    $UvPinKey = "${UvVersion}:${UvZipName}"
    $UvExpected = if ($PinnedUvSha256.ContainsKey($UvPinKey)) {
        $PinnedUvSha256[$UvPinKey]
    } else {
        ((Invoke-WebRequest -Uri "$UvBase/$UvZipName.sha256" -UseBasicParsing).Content.Trim() -split "\s+")[0]
    }
    $TmpUvZip = Join-Path $env:TEMP $UvZipName
    $TmpUvDir = Join-Path $env:TEMP "splitch-uv-extract"
    Download-WithProgress -Url "$UvBase/$UvZipName" -OutFile $TmpUvZip -Label $UvZipName
    Assert-Sha256Match -FilePath $TmpUvZip -ExpectedHash $UvExpected -Label $UvZipName
    if (Test-Path $TmpUvDir) { Remove-Item -Recurse -Force $TmpUvDir }
    Expand-Archive -Path $TmpUvZip -DestinationPath $TmpUvDir -Force
    New-Item -ItemType Directory -Force -Path $BinDir | Out-Null
    Get-ChildItem -Path $TmpUvDir -Recurse -Filter "uv*.exe" | ForEach-Object {
        Copy-Item -Force $_.FullName (Join-Path $BinDir $_.Name)
    }
    Remove-Item -Force $TmpUvZip
    Remove-Item -Recurse -Force $TmpUvDir
    Record-Component "uv_managed"
    $env:PATH = "$BinDir;$env:USERPROFILE\.local\bin;$env:USERPROFILE\.cargo\bin;$env:PATH"
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv installation failed or is not on PATH."
}
Write-Ok "uv ready: $(& uv --version)"

# Step 3: Acquire or Update Source (git or zero-git GitHub archive fallback)
Show-StepBar 3 $TotalSteps "Preparing Splitch source"
$InstallMode = "managed"
if ($Local) {
    if (-not (Test-Path ".\pyproject.toml")) {
        throw "-Local must be executed from inside a Splitch repository checkout."
    }
    $AppDir = (Get-Location).Path
    $InstallMode = "local"
    Write-Ok "Using local checkout: $AppDir"
} elseif ($HasGit) {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $AppDir) | Out-Null
    $RepoHealthy = Test-GitRepoHealthy $AppDir
    if ((Test-Path (Join-Path $AppDir ".git")) -and (-not $RepoHealthy)) {
        Write-Warn "Incomplete or corrupted git checkout detected in $AppDir - removing and re-cloning cleanly..."
        Stop-SplitchProcesses $AppDir
        Start-Sleep -Seconds 1
        Remove-Item -Recurse -Force $AppDir
    }
    if ($RepoHealthy) {
        Write-Step "Existing installation found - updating ($TargetBranch)..."
        $CurOrigin = (& git -C $AppDir remote get-url origin 2>$null)
        if (-not $CurOrigin) {
            & git -C $AppDir remote add origin $RepoUrl
        } elseif ($CurOrigin -in @("https://github.com/splitch-ai/splitch.git", "https://github.com/splitch/splitch.git") -or $Repo) {
            & git -C $AppDir remote set-url origin $RepoUrl
        }
        $OldSha = (& git -C $AppDir rev-parse --short HEAD)
        & git -C $AppDir fetch --quiet origin $TargetBranch
        if ($LASTEXITCODE -ne 0) { throw "git fetch failed for $TargetBranch (exit code $LASTEXITCODE)" }
        & git -C $AppDir pull --ff-only origin $TargetBranch
        if ($LASTEXITCODE -ne 0) { throw "git pull --ff-only failed for $TargetBranch (exit code $LASTEXITCODE)" }
        $NewSha = (& git -C $AppDir rev-parse --short HEAD)
        if ($OldSha -eq $NewSha) {
            Write-Ok "Already up to date at $TargetBranch@$NewSha"
        } else {
            Write-Ok "Updated source: $OldSha -> $NewSha"
        }
    } else {
        if (Test-Path $AppDir) {
            Write-Step "Upgrading prior archive installation in $AppDir to git clone..."
            Stop-SplitchProcesses $AppDir
            Start-Sleep -Seconds 1
            Remove-Item -Recurse -Force $AppDir
        }
        Write-Step "Cloning Splitch ($TargetBranch) into $AppDir..."
        & git clone --depth 1 --branch $TargetBranch $RepoUrl $AppDir
        if ($LASTEXITCODE -ne 0) { throw "git clone failed for $RepoUrl ($TargetBranch) (exit code $LASTEXITCODE)" }
        Write-Ok "Cloned into $AppDir"
    }
} else {
    # Zero-git fallback: download GitHub archive zip directly
    $RepoSlugUrl = $RepoUrl -replace "\.git$", ""
    $RefKind = if ($TargetBranch -match "^v[0-9]+\.[0-9]+\.[0-9]+") { "tags" } else { "heads" }
    $ArchiveUrl = "$RepoSlugUrl/archive/refs/$RefKind/$TargetBranch.zip"
    $TmpSrcZip = Join-Path $env:TEMP "splitch-src-$TargetBranch.zip"
    $TmpSrcDir = Join-Path $env:TEMP "splitch-src-extract"
    Write-Step "Downloading Splitch source archive ($TargetBranch) without Git..."
    Download-WithProgress -Url $ArchiveUrl -OutFile $TmpSrcZip -Label "splitch-$TargetBranch.zip"
    if (Test-Path $TmpSrcDir) { Remove-Item -Recurse -Force $TmpSrcDir }
    Expand-Archive -Path $TmpSrcZip -DestinationPath $TmpSrcDir -Force
    $ExtractedRoot = Get-ChildItem -Path $TmpSrcDir -Directory | Select-Object -First 1
    if (-not $ExtractedRoot) { throw "Downloaded source archive was empty." }
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $AppDir) | Out-Null
    if (Test-Path $AppDir) {
        Stop-SplitchProcesses $AppDir
        Start-Sleep -Seconds 1
        Remove-Item -Recurse -Force $AppDir
    }
    Move-Item -Path $ExtractedRoot.FullName -Destination $AppDir
    Remove-Item -Force $TmpSrcZip
    Remove-Item -Recurse -Force $TmpSrcDir
    $InstallMode = "archive"
    Write-Ok "Extracted Splitch ($TargetBranch) into $AppDir"
}

function Resolve-ConcreteUvPython([string]$UvExe, [string]$PyVer) {
    $Found = (& $UvExe python find $PyVer 2>$null | Select-Object -First 1)
    if ($Found) {
        $Found = [string]$Found.Trim()
        if (Test-Path $Found) {
            $IsReparse = $false
            try {
                $Cur = Get-Item -LiteralPath $Found -Force -ErrorAction Stop
                while ($Cur) {
                    if ($Cur.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                        $IsReparse = $true
                        break
                    }
                    $Cur = $Cur.Parent
                }
            } catch {}
            if (-not $IsReparse) {
                return [string](Resolve-Path -LiteralPath $Found).Path
            }
        }
    }
    $UvPyRoots = @()
    if ($env:APPDATA) { $UvPyRoots += (Join-Path $env:APPDATA "uv\python") }
    if ($env:LOCALAPPDATA) { $UvPyRoots += (Join-Path $env:LOCALAPPDATA "uv\python") }
    foreach ($Root in $UvPyRoots) {
        if (-not (Test-Path $Root)) { continue }
        $Candidates = Get-ChildItem -LiteralPath $Root -Directory -ErrorAction SilentlyContinue |
            Where-Object {
                ($_.Name -like "cpython-$PyVer.*" -or $_.Name -like "cpython-$PyVer-*") -and
                -not ($_.Attributes -band [System.IO.FileAttributes]::ReparsePoint)
            } |
            Sort-Object Name -Descending
        foreach ($Cand in $Candidates) {
            $Exe = Join-Path $Cand.FullName "python.exe"
            if (Test-Path $Exe) { return $Exe }
        }
    }
    return ""
}

function Invoke-StdlibVenvFallback([string]$UvExe, [string]$AppPath, [string]$PyVer, [bool]$IncludeDesktop) {
    $ConcretePy = Resolve-ConcreteUvPython -UvExe $UvExe -PyVer $PyVer
    if (-not $ConcretePy) {
        throw "Could not locate a concrete (non-reparse-point) Python $PyVer executable for stdlib venv fallback."
    }
    $VenvDir = Join-Path $AppPath ".venv"
    Stop-SplitchProcesses $AppPath
    Start-Sleep -Seconds 1
    if (Test-Path $VenvDir) {
        Remove-Item -Recurse -Force $VenvDir
    }
    & $ConcretePy -m venv $VenvDir
    if ($LASTEXITCODE -ne 0) {
        throw "Stdlib venv creation failed using $ConcretePy (exit code $LASTEXITCODE)"
    }
    $VenvPy = Join-Path $VenvDir "Scripts\python.exe"
    $PkgSpec = if ($IncludeDesktop) { "${AppPath}[desktop]" } else { $AppPath }
    & $UvExe pip install --python $VenvPy -e $PkgSpec
    if ($LASTEXITCODE -ne 0) {
        throw "uv pip install fallback failed (exit code $LASTEXITCODE)"
    }
}

# Step 4: Sync Python Environment via uv (prefer --frozen to keep uv.lock clean)
Show-StepBar 4 $TotalSteps "Syncing Python environment"
$IncludeDesktopExtra = (-not $NoDesktop -and ((-not $AgentOnly) -or (Test-Path (Join-Path $DataRoot "desktop.json"))))
$UvExePath = (Get-Command uv -ErrorAction SilentlyContinue).Source
if (-not $UvExePath) { $UvExePath = Join-Path $BinDir "uv.exe" }
Push-Location $AppDir
try {
    $UvArgs = @("sync", "--frozen", "--python", $Python, "--no-dev")
    $UvFallbackArgs = @("sync", "--python", $Python, "--no-dev")
    if ($IncludeDesktopExtra) {
        $UvArgs += @("--extra", "desktop")
        $UvFallbackArgs += @("--extra", "desktop")
    }
    & $UvExePath @UvArgs
    if ($LASTEXITCODE -ne 0) {
        & $UvExePath @UvFallbackArgs
        if ((Test-Path (Join-Path $AppDir ".git")) -and (Get-Command git -ErrorAction SilentlyContinue)) {
            & git checkout -- uv.lock 2>$null | Out-Null
        }
    }
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "uv sync failed (exit code $LASTEXITCODE) - falling back to concrete Python stdlib venv + uv pip install..."
        Invoke-StdlibVenvFallback -UvExe $UvExePath -AppPath $AppDir -PyVer $Python -IncludeDesktop $IncludeDesktopExtra
    }
} finally {
    Pop-Location
}
if (-not (Test-Path (Join-Path $AppDir ".venv\Scripts\python.exe"))) {
    throw "Python virtual environment was not created at $(Join-Path $AppDir '.venv\Scripts\python.exe')."
}
Write-Ok "Python backend dependencies ready"

# Step 5: Ensure Node.js 20+ & Build Dashboard
Show-StepBar 5 $TotalSteps "Dashboard build"
function Ensure-Node {
    $NeedNode = $true
    if (Get-Command node -ErrorAction SilentlyContinue) {
        $Major = [int]((& node -p "process.versions.node.split('.')[0]") 2>$null)
        if ($Major -ge 20) {
            Write-Ok "Node.js ready: $(& node --version)"
            $NeedNode = $false
        }
    }
    if (-not $NeedNode) { return }

    $ManagedNode = Join-Path $DataRoot "node"
    $ManagedExe = Join-Path $ManagedNode "node.exe"
    if (-not (Test-Path $ManagedExe)) {
        $Arch = if ($OsArch -eq "Arm64") { "arm64" } elseif ([Environment]::Is64BitOperatingSystem) { "x64" } else { "x86" }
        $ZipName = "node-v$NodeVersion-win-$Arch"
        $ZipFile = "$ZipName.zip"
        $Url = "https://nodejs.org/dist/v$NodeVersion/$ZipFile"
        $NodePinKey = "${NodeVersion}:${ZipFile}"
        $ExpectedSha = if ($PinnedNodeSha256.ContainsKey($NodePinKey)) {
            $PinnedNodeSha256[$NodePinKey]
        } else {
            $ShaText = (Invoke-WebRequest -Uri "https://nodejs.org/dist/v$NodeVersion/SHASUMS256.txt" -UseBasicParsing).Content
            $ShaLine = ($ShaText -split "`n" | Where-Object { $_ -match "\s+$([regex]::Escape($ZipFile))\s*$" } | Select-Object -First 1)
            if ($ShaLine) { ($ShaLine.Trim() -split "\s+")[0] } else { "" }
        }
        $TmpZip = Join-Path $env:TEMP $ZipFile
        $TmpExtract = Join-Path $env:TEMP "$ZipName-extract"
        Download-WithProgress -Url $Url -OutFile $TmpZip -Label $ZipFile
        Assert-Sha256Match -FilePath $TmpZip -ExpectedHash $ExpectedSha -Label $ZipFile
        if (Test-Path $TmpExtract) { Remove-Item -Recurse -Force $TmpExtract }
        Expand-Archive -Path $TmpZip -DestinationPath $TmpExtract -Force
        if (Test-Path $ManagedNode) { Remove-Item -Recurse -Force $ManagedNode }
        Move-Item -Path (Join-Path $TmpExtract $ZipName) -Destination $ManagedNode
        Remove-Item -Force $TmpZip
        Remove-Item -Recurse -Force $TmpExtract
        Record-Component "node_managed"
    }
    $env:PATH = "$ManagedNode;$env:PATH"
    Write-Ok "Using managed Node.js: $(& node --version)"
}

$DashDir = Join-Path $AppDir "dashboard"
if ($AgentOnly) {
    Write-Ok "Agent-only mode: skipped Node.js & dashboard UI build"
} elseif ($NoUiBuild) {
    Write-Ok "Skipped dashboard UI build (-NoUiBuild)"
} elseif (Test-Path (Join-Path $DashDir "package.json")) {
    Ensure-Node
    $NpmCmd = Resolve-NpmCommand
    Write-Step "Building Splitch dashboard UI (using $(Split-Path -Leaf $NpmCmd))..."
    Push-Location $DashDir
    try {
        if (Test-Path "package-lock.json") {
            & $NpmCmd ci --no-audit --no-fund
        } else {
            & $NpmCmd install --no-audit --no-fund
        }
        if ($LASTEXITCODE -ne 0) {
            throw "Dashboard npm dependency install failed (exit code $LASTEXITCODE)"
        }
        & $NpmCmd run build
        if ($LASTEXITCODE -ne 0) {
            throw "Dashboard UI build failed (exit code $LASTEXITCODE)"
        }
    } finally {
        Pop-Location
    }
    Write-Ok "Dashboard UI built cleanly"
}

function Test-SmartAppControlEnabled {
    try {
        $reg = Get-ItemProperty -Path "HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy" -Name "VerifiedAndReputablePolicyState" -ErrorAction SilentlyContinue
        return ($null -ne $reg -and [int]$reg.VerifiedAndReputablePolicyState -eq 1)
    } catch {
        return $false
    }
}

# Step 6: Install Global `splitch.cmd` Shim, Uninstaller & Update User PATH
Show-StepBar 6 $TotalSteps "Installing CLI shim & uninstaller"
New-Item -ItemType Directory -Force -Path $BinDir, $DataRoot | Out-Null
if ($StoragePath) {
    New-Item -ItemType Directory -Force -Path $StoragePath | Out-Null
    $env:SPLITCH_STORAGE_PATH = $StoragePath
}
$VenvPython = Join-Path $AppDir ".venv\Scripts\python.exe"
$ShimPath = Join-Path $BinDir "splitch.cmd"
if ($StoragePath) {
    "@echo off`r`nif not defined SPLITCH_STORAGE_PATH set `"SPLITCH_STORAGE_PATH=$StoragePath`"`r`n`"$VenvPython`" -m backend.cli %*`r`n" | Set-Content -Path $ShimPath -Encoding ASCII
} else {
    "@echo off`r`n`"$VenvPython`" -m backend.cli %*`r`n" | Set-Content -Path $ShimPath -Encoding ASCII
}
Write-Ok "Installed CLI shim: $ShimPath"

$UserPath = [Environment]::GetEnvironmentVariable("Path", "User")
if (-not $UserPath) { $UserPath = "" }
$NormBinDir = $BinDir.TrimEnd("\").ToLowerInvariant()
$HasBinDir = @($UserPath.Split(";") | Where-Object {
    $_ -and ($_.Trim().TrimEnd("\").ToLowerInvariant() -eq $NormBinDir)
}).Count -gt 0
if (-not $HasBinDir) {
    $NewPath = if ($UserPath) { "$BinDir;$UserPath" } else { $BinDir }
    [Environment]::SetEnvironmentVariable("Path", $NewPath, "User")
    $env:PATH = "$BinDir;$env:PATH"
    Record-Component "path_entry"
    Write-Ok "Added $BinDir to User PATH"
}

# Install offline local uninstaller + Windows Installed Apps registration
$SrcPs1 = Join-Path $AppDir "install.ps1"
$UninstImpl = Join-Path $DataRoot "uninstall-impl.ps1"
$UninstWrapper = Join-Path $DataRoot "uninstall.ps1"
if (Test-Path $SrcPs1) {
    Copy-Item -Force $SrcPs1 $UninstImpl
    $WrapContent = "& `"$UninstImpl`" -Uninstall @args`r`n"
    Set-Content -Path $UninstWrapper -Value $WrapContent -Encoding ASCII
    try {
        $DisplayVer = (& $VenvPython -c "from backend.version import __version__; print(__version__)" 2>$null).Trim()
        if (-not $DisplayVer) { $DisplayVer = "0.0.0" }
        New-Item -Path $UninstallRegPath -Force | Out-Null
        Set-ItemProperty -Path $UninstallRegPath -Name "DisplayName" -Value "Splitch AI Orchestrator"
        Set-ItemProperty -Path $UninstallRegPath -Name "DisplayVersion" -Value $DisplayVer
        Set-ItemProperty -Path $UninstallRegPath -Name "Publisher" -Value "Splitch"
        Set-ItemProperty -Path $UninstallRegPath -Name "InstallLocation" -Value $DataRoot
        Set-ItemProperty -Path $UninstallRegPath -Name "URLInfoAbout" -Value "https://github.com/RaveAgainstTheMachine/splitch"
        Set-ItemProperty -Path $UninstallRegPath -Name "UninstallString" -Value "powershell.exe -NoProfile -ExecutionPolicy Bypass -File `"$UninstWrapper`""
        Set-ItemProperty -Path $UninstallRegPath -Name "NoModify" -Value 1 -Type DWord
        Set-ItemProperty -Path $UninstallRegPath -Name "NoRepair" -Value 1 -Type DWord
        Write-Ok "Registered Splitch uninstaller in Windows Installed Apps"
    } catch {
        Write-Warn "Skipped Windows Installed Apps registry entry (run $UninstWrapper directly to uninstall)"
    }
}

# Step 7: Install / Update Inference Engine Backend
Show-StepBar 7 $TotalSteps "Inference & media engines"
$EngMetaPath = Join-Path $DataRoot "engine_meta.json"
$env:SPLITCH_DATA_ROOT = $DataRoot
$SacEnabled = Test-SmartAppControlEnabled
if ($TargetEngine -eq "none") {
    Write-Ok "Skipped inference engine install (-Engine none)"
} elseif ($TargetEngine -in @("llama.cpp", "ollama", "strata")) {
    Write-Step "Installing / updating inference engine ($TargetEngine, backend=$TargetBackend)..."
    & $VenvPython -m backend.cli engine install $TargetEngine --backend $TargetBackend --bin-dir $BinDir
    if ($TargetEngine -eq "llama.cpp") { Record-Component "llama_managed" }
} else {
    if (Test-Path $EngMetaPath) {
        Write-Step "Checking managed inference engine for updates..."
        & $VenvPython -m backend.cli engine update --backend $TargetBackend --bin-dir $BinDir
    } elseif (-not (Get-Command llama-server -ErrorAction SilentlyContinue) -and -not (Get-Command ollama -ErrorAction SilentlyContinue)) {
        if ($SacEnabled) {
            Write-Warn "Windows 11 Smart App Control is enabled - skipping unsigned upstream llama-server.exe download."
            Write-Warn "Install Authenticode-signed Ollama:  winget install Ollama.Ollama"
            Write-Warn "Or run Splitch inside WSL2 (full NVIDIA CUDA, bypasses Smart App Control):  curl -fsSL https://raw.githubusercontent.com/RaveAgainstTheMachine/splitch/main/install.sh | sh"
        } else {
            Write-Step "No local inference engine found - installing managed llama.cpp (backend=$TargetBackend)..."
            & $VenvPython -m backend.cli engine install llama.cpp --backend $TargetBackend --bin-dir $BinDir
            Record-Component "llama_managed"
        }
    } else {
        Write-Ok "Existing local inference engine detected (pass -Engine llama.cpp to install Splitch-managed llama.cpp)"
    }
}

$SdMetaPath = Join-Path $DataRoot "sd_engine_meta.json"
if ($WithMedia -or (Test-Path $SdMetaPath)) {
    if ($SacEnabled) {
        Write-Warn "Windows 11 Smart App Control is enabled - skipping unsigned upstream sd-server.exe download."
    } else {
        Write-Step "Installing / updating managed media engine (sd.cpp, backend=$TargetBackend)..."
        & $VenvPython -m backend.cli engine install sd.cpp --backend $TargetBackend --bin-dir $BinDir
        if ($LASTEXITCODE -eq 0) { Record-Component "sd_managed" } else { Write-Warn "sd.cpp install exited $LASTEXITCODE" }
    }
}

Show-StepBar 8 $TotalSteps "Complete"
if (-not $AgentOnly) {
    try {
        & $VenvPython -m backend.cli secret init-keys | Out-Null
        Write-Ok "Initialized router API key & Ed25519 agent keypair"
    } catch {
        Write-Warn "Skipped key init (keys will auto-generate on first 'splitch up')"
    }
    try {
        & $VenvPython -m backend.cli tls init | Out-Null
        Write-Ok "Initialized Cluster Root CA & HTTPS TLS certificate"
    } catch {
        Write-Warn "Skipped TLS init (certificates will auto-generate on first 'splitch up')"
    }
}
if (-not $AgentOnly -and -not $NoDesktop) {
    try {
        & $VenvPython -m backend.cli desktop install | Out-Null
        Record-Component "desktop_shortcuts"
        Write-Ok "Installed Start Menu & Desktop shortcuts"
    } catch {
        Write-Warn "Skipped desktop shortcut install (run 'splitch desktop install' later)"
    }
}

# Persist install_meta.json with tracked installed_components for clean uninstallation
$NowTs = [DateTimeOffset]::UtcNow.ToUnixTimeSeconds()
$InstalledAt = if ($ExistingMeta.ContainsKey("installed_at") -and $ExistingMeta["installed_at"]) { $ExistingMeta["installed_at"] } else { $NowTs }
$Meta = @{
    install_dir          = $AppDir
    bin_path             = $ShimPath
    mode                 = $InstallMode
    status               = "installed"
    repo_url             = $RepoUrl
    branch               = $TargetBranch
    python               = $Python
    agent_only           = [bool]$AgentOnly
    installed_at         = $InstalledAt
    updated_at           = $NowTs
    installed_components = @($InstalledComponents)
}
if ($StoragePath) {
    $Meta["storage_path"] = $StoragePath
}
$MetaJson = ($Meta | ConvertTo-Json -Depth 4) + "`r`n"
[System.IO.File]::WriteAllText($MetaPath, $MetaJson, [System.Text.UTF8Encoding]::new($false))

# Mirror into fixed per-user breadcrumb (%APPDATA%\splitch\install.json)
try {
    $BcBase = if ($env:APPDATA) { $env:APPDATA } else { Join-Path $HOME "AppData\Roaming" }
    $BcDir = Join-Path $BcBase "splitch"
    New-Item -ItemType Directory -Force -Path $BcDir | Out-Null
    $BcPath = Join-Path $BcDir "install.json"
    $Bc = @{
        schema_version = 1
        data_root      = $DataRoot
        install_dir    = $AppDir
        bin_dir        = $BinDir
        mode           = $InstallMode
        repo_url       = $RepoUrl
        branch         = $TargetBranch
        agent_only     = [bool]$AgentOnly
        updated_at     = $NowTs
    }
    if ($StoragePath) { $Bc["storage_path"] = $StoragePath }
    $BcJson = ($Bc | ConvertTo-Json -Depth 4) + "`r`n"
    [System.IO.File]::WriteAllText($BcPath, $BcJson, [System.Text.UTF8Encoding]::new($false))
} catch {}

if ($Join) {
    Write-Step "Registering and starting splitch-agent -> $Join..."
    $BaseAgentArgs = @("-m", "backend.cli", "agent", "--host", "0.0.0.0", "--port", "$AgentPort", "--engine-url", "http://127.0.0.1:$EnginePort")
    if ($NodeId) { $BaseAgentArgs += @("--id", $NodeId) }
    if ($NodeName) { $BaseAgentArgs += @("--name", $NodeName) }
    if ($Role) { $BaseAgentArgs += @("--role", $Role) }
    if ($YieldOnGaming) { $BaseAgentArgs += "--yield-on-gaming" }
    if ($YieldGpus) { $BaseAgentArgs += @("--yield-gpus", $YieldGpus) }
    if ($EnableTools) { $BaseAgentArgs += "--enable-tools" }
    if ($StoragePath) { $BaseAgentArgs += @("--storage-path", $StoragePath) }

    $PrevJoinTok = $env:SPLITCH_JOIN_TOKEN
    $PrevCaSha = $env:SPLITCH_CA_SHA256
    $EffCaSha = if ($CaSha256) { $CaSha256 } else { $env:SPLITCH_CA_SHA256 }
    try {
        if ($JoinToken) { $env:SPLITCH_JOIN_TOKEN = $JoinToken }
        if ($EffCaSha) { $env:SPLITCH_CA_SHA256 = $EffCaSha }
        & $VenvPython @($BaseAgentArgs + @("--join", $Join, "--join-only"))
        if ($LASTEXITCODE -ne 0) {
            throw "splitch-agent registration against $Join failed (exit $LASTEXITCODE)"
        }
    } finally {
        $env:SPLITCH_JOIN_TOKEN = $PrevJoinTok
        $env:SPLITCH_CA_SHA256 = $PrevCaSha
    }

    # Stop stale agent PID before starting fresh worker
    $OldAgentPidFile = Join-Path $DataRoot "agent.pid"
    if (Test-Path $OldAgentPidFile) {
        try {
            $OldPid = [int]((Get-Content $OldAgentPidFile -Raw).Trim())
            if ($OldPid -gt 0 -and (Get-Process -Id $OldPid -ErrorAction SilentlyContinue)) {
                Stop-Process -Id $OldPid -Force -ErrorAction SilentlyContinue
                Start-Sleep -Milliseconds 400
            }
        } catch {}
    }

    $LogsDir = Join-Path $DataRoot "logs"
    New-Item -ItemType Directory -Force -Path $LogsDir | Out-Null
    $AgentLog = Join-Path $LogsDir "agent.log"
    $AgentErrLog = Join-Path $LogsDir "agent.err.log"
    $VenvPyw = Join-Path $AppDir ".venv\Scripts\pythonw.exe"
    $AgentExe = if (Test-Path $VenvPyw) { $VenvPyw } else { $VenvPython }
    Start-Process -FilePath $AgentExe -ArgumentList $BaseAgentArgs -WindowStyle Hidden
    Write-Ok "Registered node and launched headless splitch-agent on 0.0.0.0:$AgentPort (log: $AgentLog)"

    # Auto-create Windows Defender Firewall inbound rules when elevated; warn otherwise
    $IsAdmin = $false
    try {
        $IsAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
    } catch {}
    try {
        foreach ($Port in @($AgentPort)) {
            $Rule = Get-NetFirewallPortFilter -Protocol TCP -ErrorAction SilentlyContinue | Where-Object { $_.LocalPort -eq "$Port" } | Get-NetFirewallRule -ErrorAction SilentlyContinue | Where-Object { $_.Direction -eq "Inbound" -and $_.Enabled -eq "True" -and $_.Action -eq "Allow" }
            if (-not $Rule) {
                if ($IsAdmin) {
                    New-NetFirewallRule -DisplayName "Splitch TCP $Port" -Direction Inbound -Protocol TCP -LocalPort $Port -Profile Private -Action Allow -ErrorAction SilentlyContinue | Out-Null
                    Write-Ok "Added Windows Firewall inbound Private Allow rule for TCP $Port"
                } else {
                    Write-Warn "No inbound Windows Firewall Allow rule detected for TCP $Port. Run as Admin: New-NetFirewallRule -DisplayName 'Splitch TCP $Port' -Direction Inbound -Protocol TCP -LocalPort $Port -Profile Private -Action Allow"
                }
            }
        }
    } catch {}

    if ($InstallService) {
        try {
            $TaskName = "SplitchAgent"
            $TaskArgs = ($BaseAgentArgs -join " ")
            $TaskRegistered = $false
            try {
                $Action = New-ScheduledTaskAction -Execute $AgentExe -Argument $TaskArgs -WorkingDirectory $AppDir
                $Trigger = New-ScheduledTaskTrigger -AtLogOn
                $Settings = New-ScheduledTaskSettingsSet -Hidden -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -StartWhenAvailable
                Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Trigger -Settings $Settings -Force | Out-Null
                $TaskRegistered = $true
            } catch {
                $TaskCmd = "`"$AgentExe`" $TaskArgs"
                $null = schtasks /Create /TN $TaskName /TR $TaskCmd /SC ONLOGON /F 2>&1
                if ($LASTEXITCODE -eq 0) { $TaskRegistered = $true }
            }
            if ($TaskRegistered) {
                Write-Ok "Registered headless Windows logon Scheduled Task '$TaskName' for splitch-agent persistence (ONLOGON + RestartCount=3 + unlimited runtime)"
            } else {
                # Non-admin fallback: user-level Startup folder shortcut (zero elevation required)
                $StartupDir = [Environment]::GetFolderPath("Startup")
                $LnkPath = Join-Path $StartupDir "$TaskName.lnk"
                $Wsh = New-Object -ComObject WScript.Shell
                $Sc = $Wsh.CreateShortcut($LnkPath)
                $Sc.TargetPath = $AgentExe
                $Sc.Arguments = ($BaseAgentArgs -join " ")
                $Sc.WorkingDirectory = $AppDir
                $Sc.WindowStyle = 7
                $Sc.Save()
                Write-Ok "Installed user-level Startup shortcut for '$TaskName' persistence ($LnkPath)"
            }
        } catch {
            Write-Warn "Could not register Scheduled Task or Startup shortcut for splitch-agent: $($_.Exception.Message)"
        }
        if ($Engine -ne "none") {
            try {
                & $VenvPython -m backend.cli engine install-service --host 127.0.0.1 --port "$EnginePort"
                if ($LASTEXITCODE -eq 0) {
                    Write-Ok "Registered & started headless llama-server service on 127.0.0.1:$EnginePort"
                }
            } catch {
                Write-Warn "Could not install llama-server service: $($_.Exception.Message)"
            }
        }
    }
} else {
    try {
        $null = & $VenvPython -c "from backend.shared.updater import reconcile_os_services; reconcile_os_services()" 2>$null
        $Restarted = (& $VenvPython -c "from backend.shared.updater import _restart_active_services; print(', '.join(_restart_active_services()))" 2>$null).Trim()
        if ($Restarted) { Write-Ok "Restarted active services: $Restarted" }
    } catch {}
}

# Smoke-test splitch.cmd trampoline; rebuild .venv via concrete stdlib venv + uv pip install if broken (os error 2 / 448)
if (Test-Path $ShimPath) {
    $null = & $ShimPath version 2>&1
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "splitch.cmd trampoline failed - rebuilding .venv with concrete Python stdlib venv..."
        try {
            Invoke-StdlibVenvFallback -UvExe $UvExePath -AppPath $AppDir -PyVer $Python -IncludeDesktop $IncludeDesktopExtra
            $null = & $ShimPath version 2>&1
            if ($LASTEXITCODE -eq 0) {
                Write-Ok "Rebuilt .venv cleanly and verified splitch.cmd"
            } else {
                Write-Warn "splitch.cmd still failed after .venv rebuild"
            }
        } catch {
            Write-Warn "Could not rebuild .venv automatically: $($_.Exception.Message)"
        }
    }
}

# Auto-start Splitch tray after standalone desktop install
if (-not $AgentOnly -and -not $NoDesktop -and -not $Join) {
    $TrayPidFile = Join-Path $DataRoot "tray.pid"
    $TrayAlive = $false
    if (Test-Path $TrayPidFile) {
        try {
            $TrayPid = [int]((Get-Content $TrayPidFile -Raw).Trim())
            if ($TrayPid -gt 0 -and (Get-Process -Id $TrayPid -ErrorAction SilentlyContinue)) {
                $TrayAlive = $true
            }
        } catch {}
    }
    if (-not $TrayAlive) {
        try {
            $VenvPyw = Join-Path $AppDir ".venv\Scripts\pythonw.exe"
            $TrayExe = if (Test-Path $VenvPyw) { $VenvPyw } else { $VenvPython }
            Start-Process -FilePath $TrayExe -ArgumentList @("-m", "backend.cli", "tray") -WindowStyle Hidden
            Write-Ok "Launched Splitch tray"
        } catch {
            Write-Warn "Could not auto-start Splitch tray (run 'splitch tray' manually)"
        }
    }
}
$script:InstallCompleted = $true
Write-Host ""
Write-Step "Splitch is ready!"
if ($AgentOnly -and $Join) {
    Write-Host "  Worker agent joined and running against $Join."
    Write-Host "  Check status anytime: splitch service status"
} elseif ($AgentOnly) {
    Write-Host "  Next step: splitch agent --yield-on-gaming --join https://<ROUTER_IP>:8080"
} else {
    Write-Host "  Next steps:"
    Write-Host "    splitch secret show-key          # print your auto-generated router API key"
    Write-Host "    splitch doctor --check-updates   # verify GPU, engines, and upstream updates"
    Write-Host "    splitch up                       # start local agent + router + UI on https://127.0.0.1:8080"
    Write-Host "    splitch update --with-engine     # update Splitch + inference engine anytime"
    Write-Host "    powershell -ExecutionPolicy Bypass -File `"$UninstWrapper`"  # interactive uninstaller (keep models/data or purge)"
}
} finally {
    Invoke-InstallRollback
    Set-OscProgress 0 0
    Write-Progress -Activity "Splitch Installer" -Completed
}
