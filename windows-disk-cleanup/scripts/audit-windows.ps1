<#
.SYNOPSIS
  Read-only disk usage audit for Windows (C: drive). Never deletes or modifies anything.

.DESCRIPTION
  Collects the checkpoints used by the windows-disk-cleanup skill:
    Drive     - capacity / free space of the system drive
    System    - hiberfil.sys, pagefile.sys, Windows.old, update caches, dumps, recycle bin
    Wsl       - WSL distros (registry Lxss), ext4.vhdx / docker_data.vhdx sizes, sparse flag, .wslconfig
    DevCache  - yarn / pnpm / npm / playwright / pip / uv / nuget / gradle / cargo / go caches
    AppCache  - iTunes firmware & temp files, MobileSync backups, DJ software caches (Traktor, rekordbox)
    Browser   - Edge / Chrome / Brave / Firefox cache folders
    OneDrive  - local vs cloud-only vs pinned bytes (file attribute bits), per folder and per year
    Downloads - subfolders, extensions, installers, archive+extracted-folder pairs, largest files,
                optional duplicate detection (partial MD5, opt-in with -HashDuplicates)
    TopDirs   - size of each folder under the given roots (depth 1-2) and the largest files

  Cloud-only (online-only) OneDrive files are never opened, so the audit does not trigger downloads.
  Sizes are logical sizes in GiB (shown as "GB", same as Explorer).

.EXAMPLE
  # From WSL (Claude Code):
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File "$(wslpath -w ./audit-windows.ps1)" -Sections Drive,System,Wsl

.EXAMPLE
  powershell.exe -NoProfile -ExecutionPolicy Bypass -File .\audit-windows.ps1 -Format Json -OutFile C:\temp\audit.json
#>
[CmdletBinding()]
param(
  [ValidateSet('Markdown', 'Json')]
  [string]$Format = 'Markdown',

  # Write the report to this file (UTF-8, no BOM) instead of stdout.
  [string]$OutFile,

  # Comma separated (also works with -File, which passes "a,b" as one string).
  [string[]]$Sections = @('Drive', 'System', 'Wsl', 'DevCache', 'AppCache', 'Browser', 'OneDrive', 'Downloads', 'TopDirs'),

  # Roots for the TopDirs section. Separate several with ';' when called via -File.
  [string[]]$Roots = @($env:USERPROFILE),

  # Folder depth to report in TopDirs (1 or 2 recommended).
  [ValidateRange(1, 4)]
  [int]$Depth = 1,

  # Folder depth to report in the OneDrive section.
  [ValidateRange(1, 4)]
  [int]$OneDriveDepth = 2,

  # Number of rows per table.
  [int]$Top = 20,

  # Files >= this size are listed as "largest files" in TopDirs.
  [int]$BigFileMB = 1024,

  # Downloads folder override (default: shell:Downloads known folder, else %USERPROFILE%\Downloads).
  [string]$DownloadsPath,

  # Opt-in: detect duplicate files in Downloads (head/middle/tail partial MD5). Reads file contents, slower.
  [switch]$HashDuplicates,

  # Minimum size for duplicate detection.
  [int]$DupMinMB = 20,

  # Extra folders for duplicate detection (in addition to Downloads). Separate with ';'.
  [string[]]$DupRoots = @()
)

$ErrorActionPreference = 'Continue'
try { [Console]::OutputEncoding = [Text.Encoding]::UTF8 } catch { }

# `powershell.exe -File` passes "A,B" as a single string, so split here.
$valid = @('Drive', 'System', 'Wsl', 'DevCache', 'AppCache', 'Browser', 'OneDrive', 'Downloads', 'TopDirs')
$Sections = @($Sections | ForEach-Object { $_ -split ',' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
foreach ($x in $Sections) { if ($valid -notcontains $x) { throw "Unknown section '$x'. Valid: $($valid -join ', ')" } }
$Roots = @($Roots | ForEach-Object { $_ -split ';' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })
$DupRoots = @($DupRoots | ForEach-Object { $_ -split ';' } | ForEach-Object { $_.Trim() } | Where-Object { $_ })

# ---------------------------------------------------------------- C# helper (fast directory walker)
$code = @'
using System;
using System.IO;
using System.Collections.Generic;
using System.Diagnostics;
using System.Runtime.InteropServices;
using System.Security.Cryptography;

namespace DiskAudit {
  public class DirStat {
    public string Path; public int Depth;
    public long Bytes; public long LocalBytes; public long CloudOnlyBytes; public long PinnedBytes;
    public long Files; public long Errors;
  }
  public class FileRec {
    public string Path; public long Bytes; public DateTime Modified; public bool CloudOnly; public bool Pinned;
  }
  public class ExtStat { public string Ext; public long Count; public long Bytes; }
  public class ScanResult {
    public DirStat Root;
    public List<DirStat> Dirs = new List<DirStat>();
    public List<FileRec> BigFiles = new List<FileRec>();
    public List<FileRec> Archives = new List<FileRec>();
    public List<FileRec> Installers = new List<FileRec>();
    public Dictionary<string, ExtStat> Ext = new Dictionary<string, ExtStat>(StringComparer.OrdinalIgnoreCase);
    public SortedDictionary<int, long> YearLocal = new SortedDictionary<int, long>();
    public SortedDictionary<int, long> YearPinned = new SortedDictionary<int, long>();
    public long NonReparseFiles;
    public double Seconds;
  }
  public static class Walker {
    public const int OFFLINE = 0x1000, RECALL_ON_OPEN = 0x40000, PINNED = 0x80000,
                     UNPINNED = 0x100000, RECALL_ON_DATA_ACCESS = 0x400000;
    const int CLOUD_BITS = OFFLINE | RECALL_ON_OPEN | PINNED | UNPINNED | RECALL_ON_DATA_ACCESS;
    static readonly HashSet<string> ArchiveExt = new HashSet<string>(
      new string[] { ".zip", ".7z", ".rar", ".tar", ".gz", ".tgz", ".xz", ".bz2" }, StringComparer.OrdinalIgnoreCase);
    static readonly HashSet<string> InstallerExt = new HashSet<string>(
      new string[] { ".exe", ".msi", ".msix", ".msixbundle", ".appx", ".appxbundle", ".iso", ".img", ".dmg", ".pkg" },
      StringComparer.OrdinalIgnoreCase);

    public static bool IsCloudOnly(int a) { return (a & (OFFLINE | RECALL_ON_OPEN | RECALL_ON_DATA_ACCESS)) != 0; }

    public static ScanResult Scan(string root, int maxDepth, long bigFileBytes, bool collectKinds, string[] followRoots) {
      ScanResult r = new ScanResult();
      Stopwatch sw = Stopwatch.StartNew();
      DirectoryInfo di = new DirectoryInfo(root);
      if (di.Exists) {
        r.Root = Walk(di, 0, maxDepth, bigFileBytes, collectKinds, followRoots, r);
      } else {
        r.Root = new DirStat(); r.Root.Path = root;
      }
      r.Seconds = sw.Elapsed.TotalSeconds;
      return r;
    }

    static bool ShouldFollow(DirectoryInfo d, string[] followRoots) {
      int a;
      try { a = (int)d.Attributes; } catch { return false; }
      if ((a & (int)FileAttributes.ReparsePoint) == 0) return true;
      if ((a & CLOUD_BITS) != 0) return true;           // OneDrive placeholder folder
      if (followRoots != null) {
        foreach (string fr in followRoots) {
          if (!String.IsNullOrEmpty(fr) && d.FullName.StartsWith(fr, StringComparison.OrdinalIgnoreCase)) return true;
        }
      }
      return false;                                     // junction / symlink: skip (avoid loops & double count)
    }

    static FileRec Rec(FileInfo f, long len, int a) {
      FileRec x = new FileRec();
      x.Path = f.FullName; x.Bytes = len;
      try { x.Modified = f.LastWriteTime; } catch { }
      x.CloudOnly = IsCloudOnly(a); x.Pinned = (a & PINNED) != 0;
      return x;
    }

    static void AddYear(SortedDictionary<int, long> d, int y, long v) {
      long cur; d.TryGetValue(y, out cur); d[y] = cur + v;
    }

    static DirStat Walk(DirectoryInfo dir, int depth, int maxDepth, long bigFileBytes, bool collectKinds,
                        string[] followRoots, ScanResult r) {
      DirStat st = new DirStat();
      st.Path = dir.FullName; st.Depth = depth;
      List<FileSystemInfo> list = new List<FileSystemInfo>();
      try { foreach (FileSystemInfo e in dir.EnumerateFileSystemInfos()) list.Add(e); }
      catch { st.Errors++; }
      foreach (FileSystemInfo e in list) {
        FileInfo f = e as FileInfo;
        if (f != null) {
          long len; int a;
          try { len = f.Length; a = (int)f.Attributes; } catch { st.Errors++; continue; }
          st.Files++; st.Bytes += len;
          bool cloud = IsCloudOnly(a);
          if (cloud) st.CloudOnlyBytes += len; else st.LocalBytes += len;
          bool pinned = (a & PINNED) != 0;
          if (pinned) st.PinnedBytes += len;
          if ((a & (int)FileAttributes.ReparsePoint) == 0) r.NonReparseFiles++;
          if (collectKinds) {
            string ext = f.Extension; if (String.IsNullOrEmpty(ext)) ext = "(none)";
            ExtStat es;
            if (!r.Ext.TryGetValue(ext, out es)) { es = new ExtStat(); es.Ext = ext.ToLowerInvariant(); r.Ext[ext] = es; }
            es.Count++; es.Bytes += len;
            int y = 0; try { y = f.LastWriteTime.Year; } catch { }
            if (!cloud) AddYear(r.YearLocal, y, len);
            if (pinned) AddYear(r.YearPinned, y, len);
            if (len >= 1048576 && ArchiveExt.Contains(f.Extension)) r.Archives.Add(Rec(f, len, a));
            if (len >= 1048576 && InstallerExt.Contains(f.Extension)) r.Installers.Add(Rec(f, len, a));
          }
          if (len >= bigFileBytes) r.BigFiles.Add(Rec(f, len, a));
        } else {
          DirectoryInfo d = e as DirectoryInfo;
          if (d == null || !ShouldFollow(d, followRoots)) continue;
          DirStat c = Walk(d, depth + 1, maxDepth, bigFileBytes, collectKinds, followRoots, r);
          st.Bytes += c.Bytes; st.LocalBytes += c.LocalBytes; st.CloudOnlyBytes += c.CloudOnlyBytes;
          st.PinnedBytes += c.PinnedBytes; st.Files += c.Files; st.Errors += c.Errors;
        }
      }
      if (depth <= maxDepth) r.Dirs.Add(st);
      return st;
    }

    // MD5 of head + middle + tail chunks (plus length). Cheap duplicate candidate check.
    public static string PartialMd5(string path, int chunk) {
      using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite | FileShare.Delete, 65536)) {
        long len = fs.Length;
        using (MD5 md5 = MD5.Create()) {
          byte[] buf = new byte[chunk];
          long[] offs = new long[] { 0, Math.Max(0, len / 2 - chunk / 2), Math.Max(0, len - chunk) };
          foreach (long o in offs) {
            fs.Seek(o, SeekOrigin.Begin);
            int total = 0;
            while (total < chunk) { int n = fs.Read(buf, total, chunk - total); if (n <= 0) break; total += n; }
            md5.TransformBlock(buf, 0, total, null, 0);
          }
          md5.TransformFinalBlock(new byte[0], 0, 0);
          return BitConverter.ToString(md5.Hash).Replace("-", "") + ":" + len;
        }
      }
    }

    [DllImport("kernel32.dll", SetLastError = true, CharSet = CharSet.Unicode)]
    static extern uint GetCompressedFileSizeW(string lpFileName, out uint lpFileSizeHigh);

    // Bytes actually allocated on disk (differs from Length for sparse / compressed files). -1 on error.
    public static long Allocated(string path) {
      uint hi; uint lo = GetCompressedFileSizeW(path, out hi);
      if (lo == 0xFFFFFFFF && Marshal.GetLastWin32Error() != 0) return -1;
      return ((long)hi << 32) + lo;
    }
  }
}
'@
if (-not ('DiskAudit.Walker' -as [type])) { Add-Type -TypeDefinition $code -Language CSharp }

# ---------------------------------------------------------------- helpers
$DirLocal = $env:LOCALAPPDATA; $DirRoaming = $env:APPDATA; $DirUser = $env:USERPROFILE; $DirProgData = $env:ProgramData
$SysDrive = if ($env:SystemDrive) { $env:SystemDrive } else { 'C:' }
$CloudRoots = @($env:OneDrive, $env:OneDriveConsumer, $env:OneDriveCommercial) |
  Where-Object { $_ -and (Test-Path -LiteralPath $_) } | Sort-Object -Unique
$Report = [ordered]@{
  generated = (Get-Date).ToString('s'); computerScope = 'local'; sizesIn = 'GiB (1024^3)'
  sections  = [ordered]@{}; timings = [ordered]@{}
}
$md = New-Object System.Collections.Generic.List[string]

function GB([double]$b) { if ($b -lt 0) { return 'n/a' }; return ('{0:N1}' -f ($b / 1GB)) }
function Rel([string]$p) {
  if (-not $p) { return $p }
  if ($DirUser -and $p.StartsWith($DirUser, [StringComparison]::OrdinalIgnoreCase)) { return '%USERPROFILE%' + $p.Substring($DirUser.Length) }
  return $p
}
function ConvertTo-StringKeyed($dict) {
  $o = [ordered]@{}; foreach ($k in $dict.Keys) { $o[[string]$k] = $dict[$k] }; return $o
}
function Esc([string]$s) { if ($null -eq $s) { return '' }; return $s.Replace('|', '\|') }
function Scan([string]$path, [int]$maxDepth = 0, [long]$big = [long]::MaxValue, [bool]$kinds = $false) {
  return [DiskAudit.Walker]::Scan($path, $maxDepth, $big, $kinds, [string[]]$CloudRoots)
}
function Measure-Loc([string]$Section, [string]$Name, [string]$Path, [string]$Class, [string]$Action, [string]$Note = '') {
  if (-not $Path -or -not (Test-Path -LiteralPath $Path)) { return $null }
  $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
  if ($item -is [IO.FileInfo]) {
    $bytes = $item.Length; $local = $bytes; $errs = 0
  } else {
    $s = (Scan $Path).Root; $bytes = $s.Bytes; $local = $s.LocalBytes; $errs = $s.Errors
  }
  [pscustomobject][ordered]@{
    section = $Section; name = $Name; path = (Rel $Path); bytes = $bytes; localBytes = $local
    class = $Class; action = $Action; note = $Note; accessErrors = $errs
  }
}
function Table-Locations([object[]]$rows) {
  $md.Add('| Location | Size GB | Local GB | Class | Action | Note |')
  $md.Add('|---|---:|---:|:-:|---|---|')
  foreach ($r in ($rows | Sort-Object bytes -Descending)) {
    $note = $r.note; if ($r.accessErrors -gt 0) { $note = ($note + " (access errors: $($r.accessErrors), size may be low)").Trim() }
    $md.Add(('| {0} `{1}` | {2} | {3} | {4} | {5} | {6} |' -f (Esc $r.name), (Esc $r.path), (GB $r.bytes), (GB $r.localBytes), $r.class, (Esc $r.action), (Esc $note)))
  }
  $parts = foreach ($c in 'A', 'B', 'C') {
    $sum = ($rows | Where-Object { $_.class -eq $c } | Measure-Object -Property localBytes -Sum).Sum
    '{0} {1} GB' -f $c, (GB ([double]$sum))
  }
  $md.Add(''); $md.Add(('Subtotal (local) by class: {0}' -f ($parts -join ' / '))); $md.Add('')
}
function Start-Section([string]$name, [string]$title) {
  $script:sectionWatch = [Diagnostics.Stopwatch]::StartNew()
  $md.Add("## $title"); $md.Add('')
  [Console]::Error.WriteLine("[audit-windows] $name ...")
}
function End-Section([string]$name) {
  $Report.timings[$name] = [math]::Round($script:sectionWatch.Elapsed.TotalSeconds, 1)
}

$md.Add('# Windows disk audit (read-only)'); $md.Add('')
$md.Add("Generated: $($Report.generated). Sizes are logical GiB. Class = suggested A (safe, regenerable) / B (move or conditional) / C (user decision). Verify before acting.")
$md.Add('')

# ---------------------------------------------------------------- Drive
if ($Sections -contains 'Drive') {
  Start-Section 'Drive' 'Drive'
  $drv = New-Object IO.DriveInfo($SysDrive)
  $d = [ordered]@{ drive = $SysDrive; totalBytes = $drv.TotalSize; freeBytes = $drv.AvailableFreeSpace; usedBytes = ($drv.TotalSize - $drv.TotalFreeSpace) }
  $Report.sections.drive = $d
  $md.Add(('- {0} total {1} GB / used {2} GB / free **{3} GB**' -f $SysDrive, (GB $d.totalBytes), (GB $d.usedBytes), (GB $d.freeBytes)))
  $isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
  $Report.sections.drive.isAdmin = $isAdmin
  $md.Add("- Running as administrator: $isAdmin (non-admin = some system folders are under-counted)")
  $md.Add('')
  End-Section 'Drive'
}

# ---------------------------------------------------------------- System
if ($Sections -contains 'System') {
  Start-Section 'System' 'System files'
  $rows = New-Object System.Collections.Generic.List[object]
  $rootFiles = @{}
  try { foreach ($f in (New-Object IO.DirectoryInfo("$SysDrive\")).GetFiles()) { $rootFiles[$f.Name.ToLowerInvariant()] = $f.Length } } catch { }
  foreach ($pair in @(
      @('hiberfil.sys', 'C', 'Admin: powercfg /h off (disables hibernation and Fast Startup)'),
      @('pagefile.sys', 'C', 'Do not delete. Consider a fixed size (System > Advanced > Performance > Virtual memory)'),
      @('swapfile.sys', 'C', 'Managed by Windows. Leave as is'))) {
    if ($rootFiles.ContainsKey($pair[0])) {
      $b = $rootFiles[$pair[0]]
      $rows.Add([pscustomobject][ordered]@{ section = 'System'; name = $pair[0]; path = "$SysDrive\$($pair[0])"; bytes = $b; localBytes = $b; class = $pair[1]; action = $pair[2]; note = ''; accessErrors = 0 })
    }
  }
  $win = $env:windir
  $locs = @(
    @('Windows.old', "$SysDrive\Windows.old", 'B', 'Disk Cleanup > "Previous Windows installation(s)"', 'Removes rollback to previous version'),
    @('$WINDOWS.~BT', "$SysDrive\`$WINDOWS.~BT", 'B', 'Disk Cleanup > "Temporary Windows installation files"', ''),
    @('$Windows.~WS', "$SysDrive\`$Windows.~WS", 'B', 'Disk Cleanup > "Temporary Windows installation files"', ''),
    @('ESD', "$SysDrive\ESD", 'B', 'Disk Cleanup', ''),
    @('Update download cache', "$win\SoftwareDistribution\Download", 'A', 'Disk Cleanup > "Windows Update Cleanup" (or stop wuauserv and empty)', ''),
    @('Windows Temp', "$win\Temp", 'A', 'Admin: delete contents (skip files in use)', ''),
    @('LiveKernelReports', "$win\LiveKernelReports", 'A', 'Admin: delete *.dmp', ''),
    @('Minidump', "$win\Minidump", 'A', 'Admin: delete', ''),
    @('MEMORY.DMP', "$win\MEMORY.DMP", 'A', 'Admin: delete', ''),
    @('Windows Error Reporting', "$DirProgData\Microsoft\Windows\WER", 'A', 'Disk Cleanup > "Windows error reports"', ''),
    @('OneDriveTemp', "$SysDrive\OneDriveTemp", 'A', 'Delete folder (OneDrive not syncing)', '')
  )
  foreach ($l in $locs) { $x = Measure-Loc 'System' $l[0] $l[1] $l[2] $l[3] $l[4]; if ($x) { $rows.Add($x) } }
  try {
    $sid = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    $x = Measure-Loc 'System' 'Recycle Bin (current user)' "$SysDrive\`$Recycle.Bin\$sid" 'A' 'Empty the Recycle Bin (confirm contents first)'
    if ($x) { $rows.Add($x) }
  } catch { }
  $Report.sections.system = $rows
  Table-Locations $rows
  $md.Add('- Not measured on purpose: `C:\Windows\WinSxS` (hard links inflate naive sizes). Use admin `DISM /Online /Cleanup-Image /AnalyzeComponentStore`, then `/StartComponentCleanup`.')
  $md.Add('- Never touch: `C:\Windows\Installer`, `C:\Windows\WinSxS` (by hand), `System Volume Information`.')
  $md.Add('')
  End-Section 'System'
}

# ---------------------------------------------------------------- WSL
if ($Sections -contains 'Wsl') {
  Start-Section 'Wsl' 'WSL / Docker virtual disks'
  $rows = New-Object System.Collections.Generic.List[object]
  $lxss = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Lxss'
  if (Test-Path $lxss) {
    foreach ($k in (Get-ChildItem $lxss -ErrorAction SilentlyContinue)) {
      $p = Get-ItemProperty $k.PSPath -ErrorAction SilentlyContinue
      if (-not $p.BasePath) { continue }
      $base = $p.BasePath -replace '^\\\\\?\\', ''
      $vhdName = if ($p.VhdFileName) { $p.VhdFileName } else { 'ext4.vhdx' }
      $vhd = Join-Path $base $vhdName
      $exists = Test-Path -LiteralPath $vhd
      $len = -1; $alloc = -1; $sparse = $false
      if ($exists) {
        $fi = Get-Item -LiteralPath $vhd -Force
        $len = $fi.Length; $alloc = [DiskAudit.Walker]::Allocated($vhd)
        $sparse = (([int]$fi.Attributes) -band 0x200) -ne 0
      }
      $rows.Add([pscustomobject][ordered]@{
          kind = 'wsl'; distro = $p.DistributionName; wslVersion = $p.Version; path = (Rel $vhd)
          bytes = $len; allocatedBytes = $alloc; sparse = $sparse; exists = $exists
        })
    }
  }
  foreach ($dv in @("$DirLocal\Docker\wsl\disk\docker_data.vhdx", "$DirLocal\Docker\wsl\data\ext4.vhdx", "$DirLocal\Docker\wsl\distro\ext4.vhdx", "$DirLocal\Docker\wsl\main\ext4.vhdx")) {
    if (Test-Path -LiteralPath $dv) {
      $fi = Get-Item -LiteralPath $dv -Force
      $rows.Add([pscustomobject][ordered]@{
          kind = 'docker'; distro = 'Docker Desktop'; wslVersion = 2; path = (Rel $dv)
          bytes = $fi.Length; allocatedBytes = [DiskAudit.Walker]::Allocated($dv); sparse = ((([int]$fi.Attributes) -band 0x200) -ne 0); exists = $true
        })
    }
  }
  $cfgPath = Join-Path $DirUser '.wslconfig'
  $cfg = if (Test-Path -LiteralPath $cfgPath) { Get-Content -LiteralPath $cfgPath -Raw } else { $null }
  $sparseCfg = $cfg -and ($cfg -match '(?im)^\s*sparseVhd\s*=\s*true')
  $optimizeVhd = [bool](Get-Command Optimize-VHD -ErrorAction SilentlyContinue)
  $Report.sections.wsl = [ordered]@{ disks = $rows; wslconfigExists = [bool]$cfg; sparseVhdInWslconfig = [bool]$sparseCfg; optimizeVhdAvailable = $optimizeVhd }
  $md.Add('| Kind | Distro | Path | Size GB | Allocated GB | Sparse |')
  $md.Add('|---|---|---|---:|---:|:-:|')
  foreach ($r in ($rows | Sort-Object bytes -Descending)) {
    $md.Add(('| {0} | {1} | `{2}` | {3} | {4} | {5} |' -f $r.kind, (Esc $r.distro), (Esc $r.path), (GB $r.bytes), (GB $r.allocatedBytes), $r.sparse))
  }
  $md.Add('')
  $md.Add("- .wslconfig: $(if ($cfg) { 'present' } else { 'absent' }); sparseVhd=true: $([bool]$sparseCfg)")
  $md.Add("- Optimize-VHD (Hyper-V module) available: $optimizeVhd (Home edition: false -> use diskpart)")
  $md.Add('- Compare each vhdx size with `df` "used" inside the distro to estimate what `compact` can return.')
  $md.Add('')
  End-Section 'Wsl'
}

# ---------------------------------------------------------------- DevCache
if ($Sections -contains 'DevCache') {
  Start-Section 'DevCache' 'Developer caches'
  $rows = New-Object System.Collections.Generic.List[object]
  $locs = @(
    @('Yarn cache', "$DirLocal\Yarn\Cache", 'A', 'yarn cache clean'),
    @('pnpm store', "$DirLocal\pnpm\store", 'A', 'pnpm store prune (only unreferenced packages are removed)'),
    @('pnpm cache', "$DirLocal\pnpm-cache", 'A', 'delete folder'),
    @('.pnpm-store', "$DirUser\.pnpm-store", 'A', 'pnpm store prune'),
    @('npm cache', "$DirLocal\npm-cache", 'A', 'npm cache clean --force'),
    @('npm cache (roaming)', "$DirRoaming\npm-cache", 'A', 'npm cache clean --force'),
    @('Playwright browsers', "$DirLocal\ms-playwright", 'A', 'npx playwright uninstall --all (re-download when needed)'),
    @('pip cache', "$DirLocal\pip\Cache", 'A', 'pip cache purge'),
    @('uv cache', "$DirLocal\uv\cache", 'A', 'uv cache clean'),
    @('Go build cache', "$DirLocal\go-build", 'A', 'go clean -cache'),
    @('NuGet packages', "$DirUser\.nuget\packages", 'B', 'dotnet nuget locals all --clear'),
    @('Gradle caches', "$DirUser\.gradle\caches", 'B', 'delete folder (re-download on next build)'),
    @('Cargo registry', "$DirUser\.cargo\registry", 'B', 'cargo cache -a, or delete registry\cache'),
    @('User Temp', "$DirLocal\Temp", 'A', 'delete contents (skip files in use)'),
    @('CrashDumps', "$DirLocal\CrashDumps", 'A', 'delete *.dmp')
  )
  foreach ($l in $locs) { $x = Measure-Loc 'DevCache' $l[0] $l[1] $l[2] $l[3]; if ($x) { $rows.Add($x) } }
  $Report.sections.devCache = $rows
  Table-Locations $rows
  End-Section 'DevCache'
}

# ---------------------------------------------------------------- AppCache
if ($Sections -contains 'AppCache') {
  Start-Section 'AppCache' 'Application caches'
  $rows = New-Object System.Collections.Generic.List[object]
  $locs = @(
    @('iTunes iPad Software Updates', "$DirRoaming\Apple Computer\iTunes\iPad Software Updates", 'A', 'Close iTunes, delete folder (firmware re-downloads)'),
    @('iTunes iPhone Software Updates', "$DirRoaming\Apple Computer\iTunes\iPhone Software Updates", 'A', 'Close iTunes, delete folder'),
    @('iTunes iPad Temporary Files', "$DirProgData\Apple Computer\iTunes\iPad Temporary Files", 'A', 'Admin: close iTunes, delete folder'),
    @('iTunes iPhone Temporary Files', "$DirProgData\Apple Computer\iTunes\iPhone Temporary Files", 'A', 'Admin: close iTunes, delete folder'),
    @('MobileSync Backup', "$DirRoaming\Apple Computer\MobileSync\Backup", 'C', 'iTunes / Apple Devices > Manage Backups (keep the newest)'),
    @('MobileSync Backup (Store app)', "$DirUser\Apple\MobileSync\Backup", 'C', 'iTunes / Apple Devices > Manage Backups (keep the newest)'),
    @('rekordbox analysis (USBANLZ)', "$DirRoaming\Pioneer\rekordbox\share\PIONEER\USBANLZ", 'C', 'Keep (re-analysis is slow; cues live in master.db)'),
    @('Thunderbird profiles', "$DirRoaming\Thunderbird\Profiles", 'C', 'Reduce offline sync; global-messages-db.sqlite is rebuilt if deleted'),
    @('Docker Desktop data', "$DirLocal\Docker", 'C', 'docker system prune -a, then Docker Desktop > Troubleshoot > Clean / Purge data', 'Includes docker_data.vhdx (also listed in the WSL section)')
  )
  foreach ($l in $locs) { $x = Measure-Loc 'AppCache' $l[0] $l[1] $l[2] $l[3] $l[4]; if ($x) { $rows.Add($x) } }

  # Traktor: older version folders keep their own waveform caches (Stripes / Transients).
  $docs = [Environment]::GetFolderPath('MyDocuments')
  $niDir = Join-Path $docs 'Native Instruments'
  $traktor = @()
  if (Test-Path -LiteralPath $niDir) {
    foreach ($d in (Get-ChildItem -LiteralPath $niDir -Directory -Filter 'Traktor*' -ErrorAction SilentlyContinue)) {
      $nml = Join-Path $d.FullName 'collection.nml'
      $mt = if (Test-Path -LiteralPath $nml) { (Get-Item -LiteralPath $nml).LastWriteTime } else { [datetime]::MinValue }
      $cache = 0
      foreach ($sub in 'Stripes', 'Transients') {
        $sp = Join-Path $d.FullName $sub
        if (Test-Path -LiteralPath $sp) { $cache += (Scan $sp).Root.Bytes }
      }
      $traktor += [pscustomobject]@{ dir = $d.FullName; name = $d.Name; collectionModified = $mt; cacheBytes = $cache }
    }
  }
  if ($traktor.Count -gt 0) {
    $newest = ($traktor | Sort-Object collectionModified -Descending | Select-Object -First 1).dir
    foreach ($t in $traktor) {
      $isNewest = ($t.dir -eq $newest)
      $cls = if ($isNewest) { 'C' } else { 'A' }
      $act = if ($isNewest) { 'Current version: keep' } else { 'Back up collection.nml + Backup\ first, then delete Stripes\ and Transients\' }
      $mtText = if ($t.collectionModified -eq [datetime]::MinValue) { 'no collection.nml' } else { 'collection.nml ' + $t.collectionModified.ToString('yyyy-MM-dd') }
      $rows.Add([pscustomobject][ordered]@{
          section = 'AppCache'; name = "$($t.name) Stripes+Transients"; path = (Rel $t.dir); bytes = $t.cacheBytes; localBytes = $t.cacheBytes
          class = $cls; action = $act; note = $mtText; accessErrors = 0
        })
    }
  }
  $Report.sections.appCache = $rows
  Table-Locations $rows
  End-Section 'AppCache'
}

# ---------------------------------------------------------------- Browser
if ($Sections -contains 'Browser') {
  Start-Section 'Browser' 'Browser caches'
  $rows = New-Object System.Collections.Generic.List[object]
  $chromium = @(
    @('Edge', "$DirLocal\Microsoft\Edge\User Data"),
    @('Chrome', "$DirLocal\Google\Chrome\User Data"),
    @('Brave', "$DirLocal\BraveSoftware\Brave-Browser\User Data"),
    @('Vivaldi', "$DirLocal\Vivaldi\User Data")
  )
  foreach ($b in $chromium) {
    if (-not (Test-Path -LiteralPath $b[1])) { continue }
    $total = 0; $errs = 0
    foreach ($prof in (Get-ChildItem -LiteralPath $b[1] -Directory -ErrorAction SilentlyContinue)) {
      foreach ($sub in 'Cache', 'Code Cache', 'GPUCache', 'Service Worker\CacheStorage') {
        $sp = Join-Path $prof.FullName $sub
        if (Test-Path -LiteralPath $sp) { $s = (Scan $sp).Root; $total += $s.Bytes; $errs += $s.Errors }
      }
    }
    $rows.Add([pscustomobject][ordered]@{
        section = 'Browser'; name = "$($b[0]) cache (all profiles)"; path = (Rel $b[1]); bytes = $total; localBytes = $total
        class = 'A'; action = 'Browser settings > Clear browsing data > Cached images and files only'; note = ''; accessErrors = $errs
      })
  }
  $ff = "$DirLocal\Mozilla\Firefox\Profiles"
  if (Test-Path -LiteralPath $ff) {
    $total = 0
    foreach ($prof in (Get-ChildItem -LiteralPath $ff -Directory -ErrorAction SilentlyContinue)) {
      $sp = Join-Path $prof.FullName 'cache2'; if (Test-Path -LiteralPath $sp) { $total += (Scan $sp).Root.Bytes }
    }
    $rows.Add([pscustomobject][ordered]@{
        section = 'Browser'; name = 'Firefox cache'; path = (Rel $ff); bytes = $total; localBytes = $total
        class = 'A'; action = 'Settings > Privacy > Clear Data > Cached Web Content'; note = ''; accessErrors = 0
      })
  }
  $Report.sections.browser = $rows
  Table-Locations $rows
  End-Section 'Browser'
}

# ---------------------------------------------------------------- OneDrive
if ($Sections -contains 'OneDrive') {
  Start-Section 'OneDrive' 'OneDrive (physical vs cloud-only)'
  $out = New-Object System.Collections.Generic.List[object]
  if ($CloudRoots.Count -eq 0) { $md.Add('- No OneDrive folder found (%OneDrive% not set).'); $md.Add('') }
  foreach ($root in $CloudRoots) {
    $s = Scan $root $OneDriveDepth ([long]::MaxValue) $true
    $rt = $s.Root
    $dirs = @($s.Dirs | Where-Object { $_.Depth -ge 1 } | Sort-Object LocalBytes -Descending)
    $out.Add([pscustomobject][ordered]@{
        root = (Rel $root); bytes = $rt.Bytes; localBytes = $rt.LocalBytes; cloudOnlyBytes = $rt.CloudOnlyBytes; pinnedBytes = $rt.PinnedBytes
        files = $rt.Files; nonReparseFiles = $s.NonReparseFiles; errors = $rt.Errors; seconds = [math]::Round($s.Seconds, 1)
        folders = @($dirs | Select-Object -First ($Top * 2) | ForEach-Object { [ordered]@{ path = (Rel $_.Path); depth = $_.Depth; bytes = $_.Bytes; localBytes = $_.LocalBytes; cloudOnlyBytes = $_.CloudOnlyBytes; pinnedBytes = $_.PinnedBytes } })
        localByYear = (ConvertTo-StringKeyed $s.YearLocal); pinnedByYear = (ConvertTo-StringKeyed $s.YearPinned)
      })
    $md.Add("### ``$(Rel $root)``"); $md.Add('')
    $md.Add(('- Logical {0} GB / **local (uses disk) {1} GB** / cloud-only {2} GB / pinned ("Always keep on this device") {3} GB' -f (GB $rt.Bytes), (GB $rt.LocalBytes), (GB $rt.CloudOnlyBytes), (GB $rt.PinnedBytes)))
    $md.Add(('- Files: {0}; without reparse point (possibly not managed by OneDrive, e.g. desktop.ini): {1}; access errors: {2}; scan {3}s' -f $rt.Files, $s.NonReparseFiles, $rt.Errors, [math]::Round($s.Seconds, 1)))
    $md.Add('- Local but pinned bytes are NOT freed by "Free up space" until "Always keep on this device" is cleared.')
    $md.Add('')
    $md.Add('| Folder | Depth | Local GB | Pinned GB | Cloud-only GB |'); $md.Add('|---|:-:|---:|---:|---:|')
    foreach ($d in ($dirs | Select-Object -First $Top)) {
      $md.Add(('| `{0}` | {1} | {2} | {3} | {4} |' -f (Esc (Rel $d.Path)), $d.Depth, (GB $d.LocalBytes), (GB $d.PinnedBytes), (GB $d.CloudOnlyBytes)))
    }
    $md.Add('')
    $bigCloud = @($dirs | Where-Object { $_.Depth -eq 1 -and $_.CloudOnlyBytes -ge 5GB } | Sort-Object CloudOnlyBytes -Descending)
    if ($bigCloud.Count -gt 0) {
      $md.Add('Large cloud-only folders (opening them - e.g. a DAW project - re-downloads and consumes disk):')
      foreach ($d in $bigCloud) { $md.Add(('- `{0}` {1} GB cloud-only' -f (Esc (Rel $d.Path)), (GB $d.CloudOnlyBytes))) }
      $md.Add('')
    }
    if ($s.YearLocal.Count -gt 0) {
      $md.Add('| Year (mtime) | Local GB | Pinned GB |'); $md.Add('|---|---:|---:|')
      foreach ($y in $s.YearLocal.Keys) {
        $pv = 0L; [void]$s.YearPinned.TryGetValue($y, [ref]$pv)
        if ($s.YearLocal[$y] -ge 100MB) { $md.Add(('| {0} | {1} | {2} |' -f $y, (GB $s.YearLocal[$y]), (GB $pv))) }
      }
      $md.Add('')
    }
  }
  $Report.sections.oneDrive = $out
  End-Section 'OneDrive'
}

# ---------------------------------------------------------------- Downloads
if ($Sections -contains 'Downloads') {
  Start-Section 'Downloads' 'Downloads'
  if (-not $DownloadsPath) {
    try {
      $v = (New-Object -ComObject Shell.Application).NameSpace('shell:Downloads').Self.Path
      if ($v -and (Test-Path -LiteralPath $v)) { $DownloadsPath = $v }
    } catch { }
    if (-not $DownloadsPath) { $DownloadsPath = Join-Path $DirUser 'Downloads' }
  }
  if (-not (Test-Path -LiteralPath $DownloadsPath)) {
    $md.Add("- Downloads not found: $DownloadsPath"); $md.Add('')
  } else {
    $s = Scan $DownloadsPath 1 ([long]$DupMinMB * 1MB) $true
    $rt = $s.Root
    $dl = [ordered]@{ path = (Rel $DownloadsPath); bytes = $rt.Bytes; localBytes = $rt.LocalBytes; files = $rt.Files; seconds = [math]::Round($s.Seconds, 1) }
    $md.Add(('- `{0}`: {1} GB ({2} files, local {3} GB, scan {4}s)' -f (Rel $DownloadsPath), (GB $rt.Bytes), $rt.Files, (GB $rt.LocalBytes), [math]::Round($s.Seconds, 1)))
    $md.Add('')
    $subs = @($s.Dirs | Where-Object { $_.Depth -eq 1 } | Sort-Object Bytes -Descending)
    $dl.subfolders = @($subs | Select-Object -First $Top | ForEach-Object { [ordered]@{ path = (Rel $_.Path); bytes = $_.Bytes; files = $_.Files } })
    $md.Add('| Subfolder | GB | Files |'); $md.Add('|---|---:|---:|')
    foreach ($d in ($subs | Select-Object -First $Top)) { $md.Add(('| `{0}` | {1} | {2} |' -f (Esc (Split-Path $d.Path -Leaf)), (GB $d.Bytes), $d.Files)) }
    $md.Add('')

    $exts = @($s.Ext.Values | Sort-Object Bytes -Descending | Select-Object -First 12)
    $dl.extensions = @($exts | ForEach-Object { [ordered]@{ ext = $_.Ext; count = $_.Count; bytes = $_.Bytes } })
    $md.Add('| Extension | GB | Files |'); $md.Add('|---|---:|---:|')
    foreach ($e in $exts) { $md.Add(('| {0} | {1} | {2} |' -f $e.Ext, (GB $e.Bytes), $e.Count)) }
    $md.Add('')

    # Installers (+ archives whose name looks like an installer)
    $inst = @($s.Installers) + @($s.Archives | Where-Object { (Split-Path $_.Path -Leaf) -match '(?i)setup|install' })
    $inst = @($inst | Sort-Object Bytes -Descending)
    $instSum = ($inst | Measure-Object -Property Bytes -Sum).Sum
    $dl.installers = [ordered]@{ count = $inst.Count; bytes = $instSum; top = @($inst | Select-Object -First $Top | ForEach-Object { [ordered]@{ path = (Rel $_.Path); bytes = $_.Bytes; modified = $_.Modified.ToString('yyyy-MM-dd') } }) }
    $md.Add(('Installers (.exe/.msi/.iso/... and setup/install archives): {0} files, {1} GB. Class A unless needed for license / offline reinstall.' -f $inst.Count, (GB $instSum)))
    $md.Add('')
    if ($inst.Count -gt 0) {
      $md.Add('| Installer | GB | Modified |'); $md.Add('|---|---:|---|')
      foreach ($f in ($inst | Select-Object -First $Top)) { $md.Add(('| `{0}` | {1} | {2} |' -f (Esc (Rel $f.Path)), (GB $f.Bytes), $f.Modified.ToString('yyyy-MM-dd'))) }
      $md.Add('')
    }

    # Archive + extracted folder with the same base name
    $pairs = New-Object System.Collections.Generic.List[object]
    foreach ($a in $s.Archives) {
      $dir = Split-Path $a.Path -Parent
      $base = [IO.Path]::GetFileNameWithoutExtension($a.Path)
      if ($base -match '(?i)\.tar$') { $base = $base.Substring(0, $base.Length - 4) }
      $sib = Join-Path $dir $base
      if (Test-Path -LiteralPath $sib -PathType Container) {
        $fb = (Scan $sib).Root.Bytes
        $pairs.Add([pscustomobject][ordered]@{ archive = (Rel $a.Path); archiveBytes = $a.Bytes; folder = (Rel $sib); folderBytes = $fb })
      }
    }
    $pairsSum = ($pairs | Measure-Object -Property archiveBytes -Sum).Sum
    $dl.archivePairs = [ordered]@{ count = $pairs.Count; archiveBytes = $pairsSum; items = @($pairs | Sort-Object archiveBytes -Descending) }
    $md.Add(('Archives with an extracted folder of the same name: {0}, archive total {1} GB (Class A after checking the folder is complete).' -f $pairs.Count, (GB $pairsSum)))
    $md.Add('')
    if ($pairs.Count -gt 0) {
      $md.Add('| Archive | Archive GB | Folder GB |'); $md.Add('|---|---:|---:|')
      foreach ($p in ($pairs | Sort-Object archiveBytes -Descending | Select-Object -First $Top)) { $md.Add(('| `{0}` | {1} | {2} |' -f (Esc $p.archive), (GB $p.archiveBytes), (GB $p.folderBytes))) }
      $md.Add('')
    }

    $big = @($s.BigFiles | Sort-Object Bytes -Descending | Select-Object -First $Top)
    $dl.largestFiles = @($big | ForEach-Object { [ordered]@{ path = (Rel $_.Path); bytes = $_.Bytes; modified = $_.Modified.ToString('yyyy-MM-dd'); cloudOnly = $_.CloudOnly } })
    $md.Add('| Largest files | GB | Modified |'); $md.Add('|---|---:|---|')
    foreach ($f in $big) { $md.Add(('| `{0}` | {1} | {2} |' -f (Esc (Rel $f.Path)), (GB $f.Bytes), $f.Modified.ToString('yyyy-MM-dd'))) }
    $md.Add('')

    if ($HashDuplicates) {
      $cands = New-Object System.Collections.Generic.List[object]
      foreach ($f in $s.BigFiles) { if (-not $f.CloudOnly) { $cands.Add($f) } }
      foreach ($extra in $DupRoots) {
        if (Test-Path -LiteralPath $extra) {
          foreach ($f in (Scan $extra 0 ([long]$DupMinMB * 1MB) $false).BigFiles) { if (-not $f.CloudOnly) { $cands.Add($f) } }
        }
      }
      $groups = New-Object System.Collections.Generic.List[object]
      $hashed = 0
      foreach ($g in ($cands | Group-Object Bytes | Where-Object { $_.Count -gt 1 })) {
        $byHash = @{}
        foreach ($f in $g.Group) {
          try { $h = [DiskAudit.Walker]::PartialMd5($f.Path, 1MB); $hashed++ } catch { continue }
          if (-not $byHash.ContainsKey($h)) { $byHash[$h] = New-Object System.Collections.Generic.List[string] }
          $byHash[$h].Add((Rel $f.Path))
        }
        foreach ($h in $byHash.Keys) {
          $lst = $byHash[$h]
          if ($lst.Count -gt 1) { $groups.Add([pscustomobject][ordered]@{ bytes = [long]$g.Name; copies = $lst.Count; wastedBytes = [long]$g.Name * ($lst.Count - 1); paths = @($lst) }) }
        }
      }
      $waste = ($groups | Measure-Object -Property wastedBytes -Sum).Sum
      $dl.duplicates = [ordered]@{ minBytes = [long]$DupMinMB * 1MB; filesHashed = $hashed; groups = @($groups | Sort-Object wastedBytes -Descending); wastedBytes = $waste }
      $md.Add(('Duplicates (>= {0} MB, same size AND same head/middle/tail MD5; cloud-only skipped): {1} groups, reclaimable {2} GB. Same size alone is NOT proof.' -f $DupMinMB, $groups.Count, (GB $waste)))
      $md.Add('')
      foreach ($g in ($groups | Sort-Object wastedBytes -Descending | Select-Object -First $Top)) {
        $md.Add(('- {0} GB x{1}: {2}' -f (GB $g.bytes), $g.copies, (($g.paths | ForEach-Object { '`' + (Esc $_) + '`' }) -join ' / ')))
      }
      $md.Add('')
    } else {
      $md.Add('- Duplicate detection skipped (use -HashDuplicates; reads 3 MB per candidate file).'); $md.Add('')
    }
    $Report.sections.downloads = $dl
  }
  End-Section 'Downloads'
}

# ---------------------------------------------------------------- TopDirs
if ($Sections -contains 'TopDirs') {
  Start-Section 'TopDirs' "Largest folders (depth $Depth)"
  $all = New-Object System.Collections.Generic.List[object]
  foreach ($root in $Roots) {
    if (-not $root -or -not (Test-Path -LiteralPath $root)) { $md.Add("- Not found: $root"); continue }
    $s = Scan $root $Depth ([long]$BigFileMB * 1MB) $false
    $rt = $s.Root
    $md.Add(('### `{0}` - {1} GB (local {2} GB), {3} files, access errors {4}, scan {5}s' -f (Esc (Rel $root)), (GB $rt.Bytes), (GB $rt.LocalBytes), $rt.Files, $rt.Errors, [math]::Round($s.Seconds, 1)))
    $md.Add('')
    $lvl1 = @($s.Dirs | Where-Object { $_.Depth -eq 1 } | Sort-Object LocalBytes -Descending)
    $md.Add('| Folder | Local GB | Logical GB | Files |'); $md.Add('|---|---:|---:|---:|')
    foreach ($d in ($lvl1 | Select-Object -First $Top)) {
      $md.Add(('| `{0}` | {1} | {2} | {3} |' -f (Esc (Rel $d.Path)), (GB $d.LocalBytes), (GB $d.Bytes), $d.Files))
      if ($Depth -ge 2) {
        $prefix = $d.Path.TrimEnd('\') + '\'
        $kids = @($s.Dirs | Where-Object { $_.Depth -eq 2 -and $_.Path.StartsWith($prefix, [StringComparison]::OrdinalIgnoreCase) } | Sort-Object LocalBytes -Descending | Select-Object -First 5)
        foreach ($k in $kids) { if ($k.LocalBytes -ge 1GB) { $md.Add(('| &nbsp;&nbsp;`{0}` | {1} | {2} | {3} |' -f (Esc (Rel $k.Path)), (GB $k.LocalBytes), (GB $k.Bytes), $k.Files)) } }
      }
    }
    $md.Add('')
    $big = @($s.BigFiles | Where-Object { -not $_.CloudOnly } | Sort-Object Bytes -Descending | Select-Object -First $Top)
    if ($big.Count -gt 0) {
      $md.Add(('| Files >= {0} MB (local) | GB | Modified |' -f $BigFileMB)); $md.Add('|---|---:|---|')
      foreach ($f in $big) { $md.Add(('| `{0}` | {1} | {2} |' -f (Esc (Rel $f.Path)), (GB $f.Bytes), $f.Modified.ToString('yyyy-MM-dd'))) }
      $md.Add('')
    }
    $all.Add([pscustomobject][ordered]@{
        root = (Rel $root); bytes = $rt.Bytes; localBytes = $rt.LocalBytes; files = $rt.Files; errors = $rt.Errors; seconds = [math]::Round($s.Seconds, 1)
        dirs = @($s.Dirs | Where-Object { $_.Depth -ge 1 } | Sort-Object LocalBytes -Descending | Select-Object -First ($Top * $Depth) | ForEach-Object { [ordered]@{ path = (Rel $_.Path); depth = $_.Depth; bytes = $_.Bytes; localBytes = $_.LocalBytes; files = $_.Files } })
        bigFiles = @($big | ForEach-Object { [ordered]@{ path = (Rel $_.Path); bytes = $_.Bytes; modified = $_.Modified.ToString('yyyy-MM-dd') } })
      })
  }
  $Report.sections.topDirs = $all
  End-Section 'TopDirs'
}

$md.Add('## Timings (s)'); $md.Add('')
foreach ($k in $Report.timings.Keys) { $md.Add("- ${k}: $($Report.timings[$k])") }

# ---------------------------------------------------------------- output
$text = if ($Format -eq 'Json') { $Report | ConvertTo-Json -Depth 8 } else { $md -join "`n" }
if ($OutFile) {
  $full = [IO.Path]::GetFullPath($OutFile)
  [IO.File]::WriteAllText($full, $text, (New-Object Text.UTF8Encoding($false)))
  [Console]::Error.WriteLine("[audit-windows] wrote $full")
} else {
  Write-Output $text
}
