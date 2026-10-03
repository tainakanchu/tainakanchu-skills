<#
.SYNOPSIS
  Compact WSL2 / Docker Desktop virtual disks (ext4.vhdx, docker_data.vhdx) with diskpart.

.DESCRIPTION
  RUN THIS FROM AN ELEVATED (ADMINISTRATOR) WINDOWS POWERSHELL - NEVER FROM INSIDE WSL.
  It runs `wsl --shutdown`, which kills every WSL process, including a Claude Code session
  running in WSL. The script refuses to run when it detects wsl.exe among its parent processes.

  Steps:
    1. List vhdx files (registry HKCU:\...\Lxss BasePath + Docker Desktop paths) with sizes.
    2. Let you pick targets (or use -Distro / -VhdxPath / -All).
    3. Confirm, then `wsl --shutdown` (skippable with -NoShutdown if WSL is already stopped).
    4. For each target: diskpart `select vdisk` / `attach vdisk readonly` / `compact vdisk` / `detach vdisk`.
    5. Print size before / after and C: free space.

  Works on Windows 11 Home (no Hyper-V module / Optimize-VHD needed).
  Recommended beforehand (inside WSL): `sudo fstrim -av`. Optional backup: `wsl --export <distro> <file.tar>`.

.EXAMPLE
  # Preview only: list disks and print the diskpart script without running anything
  .\compact-vhdx.ps1 -DryRun

.EXAMPLE
  .\compact-vhdx.ps1 -Distro Ubuntu
#>
[CmdletBinding()]
param(
  # Distribution names to compact (as shown by `wsl -l -v`).
  [string[]]$Distro,
  # Explicit vhdx paths to compact.
  [string[]]$VhdxPath,
  # Include Docker Desktop's docker_data.vhdx in the candidate list.
  [switch]$IncludeDocker,
  # Compact every listed disk without the selection prompt (still asks for confirmation).
  [switch]$All,
  # Print what would be done (diskpart script) and exit. Does not require admin.
  [switch]$DryRun,
  # Do not call `wsl --shutdown` (use when WSL is already stopped).
  [switch]$NoShutdown,
  # Skip the confirmation prompt.
  [switch]$Force
)

$ErrorActionPreference = 'Stop'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }
$env:WSL_UTF8 = '1'

function Write-Step([string]$m) { Write-Host "==> $m" -ForegroundColor Cyan }
function GB([double]$b) { '{0:N2} GB' -f ($b / 1GB) }

# ---------------------------------------------------------------- guard: not from WSL
function Test-LaunchedFromWsl {
  try {
    $p = Get-CimInstance Win32_Process -Filter "ProcessId=$PID"
    for ($i = 0; $i -lt 8 -and $p; $i++) {
      if ($i -gt 0 -and $p.Name -match '^(wsl|wslhost|wslrelay)\.exe$') { return $true }
      $p = Get-CimInstance Win32_Process -Filter ("ProcessId={0}" -f $p.ParentProcessId)
    }
  } catch { }
  if ($PWD.Path -match '^(Microsoft\.PowerShell\.Core\\FileSystem::)?\\\\wsl(\.localhost|\$)\\') { return $true }
  return $false
}
if (Test-LaunchedFromWsl) {
  Write-Host 'This script was started from inside WSL (wsl.exe is a parent process, or the current directory is a \\wsl$ path).' -ForegroundColor Red
  Write-Host 'Running `wsl --shutdown` from there would kill the calling WSL session (e.g. Claude Code).' -ForegroundColor Red
  Write-Host 'Copy this script to a Windows folder and run it from an elevated Windows PowerShell instead.' -ForegroundColor Red
  if (-not $DryRun) { exit 2 }
}

# ---------------------------------------------------------------- enumerate disks
$disks = New-Object System.Collections.Generic.List[object]
$lxss = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
if (Test-Path $lxss) {
  foreach ($k in Get-ChildItem $lxss) {
    $p = Get-ItemProperty $k.PSPath
    if (-not $p.BasePath) { continue }
    $base = $p.BasePath -replace '^\\\\\?\\', ''
    $name = if ($p.VhdFileName) { $p.VhdFileName } else { 'ext4.vhdx' }
    $f = Join-Path $base $name
    if (Test-Path -LiteralPath $f) {
      $disks.Add([pscustomobject]@{ Label = $p.DistributionName; Kind = 'wsl'; Path = $f; Bytes = (Get-Item -LiteralPath $f -Force).Length })
    }
  }
}
if ($IncludeDocker) {
  foreach ($f in @("$env:LOCALAPPDATA\Docker\wsl\disk\docker_data.vhdx", "$env:LOCALAPPDATA\Docker\wsl\data\ext4.vhdx")) {
    if (Test-Path -LiteralPath $f) {
      $disks.Add([pscustomobject]@{ Label = 'Docker Desktop'; Kind = 'docker'; Path = $f; Bytes = (Get-Item -LiteralPath $f -Force).Length })
    }
  }
}
foreach ($f in $VhdxPath) {
  if (-not (Test-Path -LiteralPath $f)) { throw "Not found: $f" }
  $disks.Add([pscustomobject]@{ Label = '(explicit)'; Kind = 'file'; Path = (Resolve-Path -LiteralPath $f).Path; Bytes = (Get-Item -LiteralPath $f -Force).Length })
}
if ($disks.Count -eq 0) { Write-Host 'No vhdx found.'; exit 1 }

Write-Step 'Virtual disks'
for ($i = 0; $i -lt $disks.Count; $i++) {
  $d = $disks[$i]
  Write-Host ('  [{0}] {1,-16} {2,10}  {3}' -f $i, $d.Label, (GB $d.Bytes), $d.Path)
}
try { Write-Host ''; wsl.exe -l -v } catch { }

# ---------------------------------------------------------------- select
$targets = @()
if ($VhdxPath) { $targets += @($disks | Where-Object { $_.Kind -eq 'file' }) }
if ($Distro) { $targets += @($disks | Where-Object { $Distro -contains $_.Label }) }
if ($All) { $targets = @($disks) }
if ($targets.Count -eq 0) {
  if ($DryRun) { $targets = @($disks) }
  else {
    $ans = Read-Host 'Numbers to compact (comma separated, empty = cancel)'
    if (-not $ans) { Write-Host 'Cancelled.'; exit 0 }
    $targets = @($ans -split ',' | ForEach-Object { $disks[[int]$_.Trim()] })
  }
}
$targets = @($targets | Sort-Object Path -Unique)

function New-DiskpartScript([string]$vhd) {
  @(
    "select vdisk file=`"$vhd`""
    'attach vdisk readonly'
    'compact vdisk'
    'detach vdisk'
    'exit'
  ) -join "`r`n"
}

if ($DryRun) {
  Write-Step 'Dry run: diskpart scripts that would be executed (as administrator, after wsl --shutdown)'
  foreach ($t in $targets) { Write-Host "--- $($t.Label)"; Write-Host (New-DiskpartScript $t.Path) }
  exit 0
}

# ---------------------------------------------------------------- pre-checks
$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) { Write-Host 'diskpart needs an elevated PowerShell (Run as administrator).' -ForegroundColor Red; exit 1 }

$docker = Get-Process -Name 'Docker Desktop', 'com.docker.backend' -ErrorAction SilentlyContinue
if ($docker) { Write-Host 'Docker Desktop is running. Quit it from the tray icon first (it restarts the WSL VM).' -ForegroundColor Yellow }

$drive = New-Object IO.DriveInfo($env:SystemDrive)
$freeBefore = $drive.AvailableFreeSpace
Write-Host ''
Write-Host ('C: free now: {0}' -f (GB $freeBefore))
Write-Host 'Targets:'; $targets | ForEach-Object { Write-Host ('  {0}  {1}  {2}' -f $_.Label, (GB $_.Bytes), $_.Path) }
Write-Host ''
Write-Host 'This will run `wsl --shutdown` (all WSL sessions, editors attached to WSL, Docker are stopped).' -ForegroundColor Yellow
Write-Host 'Make sure nothing important is running in WSL. A backup (wsl --export) is recommended.' -ForegroundColor Yellow
if (-not $Force) {
  $ok = Read-Host 'Type YES to continue'
  if ($ok -ne 'YES') { Write-Host 'Cancelled.'; exit 0 }
}

if (-not $NoShutdown) {
  Write-Step 'wsl --shutdown'
  wsl.exe --shutdown
  Start-Sleep -Seconds 8
}

# ---------------------------------------------------------------- compact
$results = @()
foreach ($t in $targets) {
  Write-Step "Compacting $($t.Label): $($t.Path)"
  try {
    $fs = [IO.File]::Open($t.Path, 'Open', 'Read', 'None'); $fs.Close()
  } catch {
    Write-Host "  The file is in use (WSL / Docker still running?). Skipped." -ForegroundColor Red
    $results += [pscustomobject]@{ Label = $t.Label; Before = $t.Bytes; After = $t.Bytes; Status = 'locked' }
    continue
  }
  $tmp = Join-Path $env:TEMP ("compact-vhdx-{0}.txt" -f ([guid]::NewGuid().ToString('N')))
  [IO.File]::WriteAllText($tmp, (New-DiskpartScript $t.Path), [Text.Encoding]::ASCII)
  $sw = [Diagnostics.Stopwatch]::StartNew()
  & diskpart.exe /s $tmp | ForEach-Object { Write-Host "  $_" }
  $code = $LASTEXITCODE
  Remove-Item -LiteralPath $tmp -ErrorAction SilentlyContinue
  $after = (Get-Item -LiteralPath $t.Path -Force).Length
  $status = if ($code -eq 0) { 'ok' } else { "diskpart exit $code" }
  Write-Host ('  {0} -> {1} ({2:N0} s, {3})' -f (GB $t.Bytes), (GB $after), $sw.Elapsed.TotalSeconds, $status)
  $results += [pscustomobject]@{ Label = $t.Label; Before = $t.Bytes; After = $after; Status = $status }
}

$drive = New-Object IO.DriveInfo($env:SystemDrive)
Write-Step 'Result'
$results | ForEach-Object { Write-Host ('  {0,-16} {1,10} -> {2,10}  {3}' -f $_.Label, (GB $_.Before), (GB $_.After), $_.Status) }
Write-Host ('C: free: {0} -> {1}' -f (GB $freeBefore), (GB $drive.AvailableFreeSpace))
Write-Host 'Start WSL again with `wsl` (or open your terminal). If compact returned little, run `sudo fstrim -av` inside WSL and retry.'
