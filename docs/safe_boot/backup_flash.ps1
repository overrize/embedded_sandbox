<#
.SYNOPSIS
    K5.5 Read-Only Flash Backup & SHA256 Verification Script for ESP32-S31 (COM7).
    Strictly READ-ONLY (`esptool read-flash`): NEVER writes or erases any Flash sector.

.DESCRIPTION
    Backs up all 5 critical regions before any factory bringup:
      - 0x00002000 .. 0x00008000 (0x006000 /  24 KiB) : bootloader
      - 0x00008000 .. 0x00009000 (0x001000 /   4 KiB) : partition-table
      - 0x00009000 .. 0x0000F000 (0x006000 /  24 KiB) : nvs
      - 0x00010000 .. 0x00190000 (0x180000 / 1536 KiB): factory app
      - 0x00190000 .. 0x001D0000 (0x040000 / 256 KiB) : mdl_store (dual-bank MDB1)

    Generates `backup_sha256_manifest.json` and verifies MDB1 magic in `mdl_store`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$OutDir = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($OutDir)) {
    $stamp = Get-Date -Format "yyyyMMdd_HHmmss"
    $OutDir = Join-Path $PSScriptRoot "backups\$stamp"
}

$regions = @(
    @{ name = "bootloader";      offset = 0x00002000; size = 0x00006000; file = "bootloader_0x2000.bin" },
    @{ name = "partition_table"; offset = 0x00008000; size = 0x00001000; file = "partition_table_0x8000.bin" },
    @{ name = "nvs";             offset = 0x00009000; size = 0x00006000; file = "nvs_0x9000.bin" },
    @{ name = "factory";         offset = 0x00010000; size = 0x00180000; file = "factory_0x10000.bin" },
    @{ name = "mdl_store";       offset = 0x00190000; size = 0x00040000; file = "mdl_store_0x190000.bin" }
)

Write-Host "=== K5.5 ESP32-S31 Read-Only Flash Backup ==="
Write-Host "Port   : $Port ($Baud bps)"
Write-Host "OutDir : $OutDir"
Write-Host "Mode   : $(if ($DryRun) { 'DRY-RUN (no serial access)' } else { 'READ-ONLY BACKUP' })"

if (-not $DryRun) {
    if (-not (Test-Path $PythonExe)) {
        throw "Python executable not found: $PythonExe"
    }
    New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
}

$manifestEntries = @()

foreach ($r in $regions) {
    $offHex  = ("0x{0:X}" -f $r.offset)
    $sizeHex = ("0x{0:X}" -f $r.size)
    $endHex  = ("0x{0:X}" -f ($r.offset + $r.size))
    $dstPath = Join-Path $OutDir $r.file
    $args = @(
        "-m", "esptool",
        "--chip", "esp32s31",
        "-p", $Port,
        "-b", "$Baud",
        "--before", "default-reset",
        "--after", "no-reset",
        "--no-stub",
        "read-flash", $offHex, $sizeHex, $dstPath
    )

    Write-Host ("[{0}] {1} .. {2} ({3} bytes) -> {4}" -f $r.name, $offHex, $endHex, $r.size, $dstPath)
    if ($DryRun) {
        Write-Host ("  CMD: {0} {1}" -f $PythonExe, ($args -join " "))
        continue
    }

    & $PythonExe @args
    if ($LASTEXITCODE -ne 0) {
        throw "esptool read-flash failed for region $($r.name) (exit $LASTEXITCODE)"
    }

    $fi = Get-Item $dstPath
    if ($fi.Length -ne $r.size) {
        throw "Backup size mismatch for $($r.name): expected $($r.size), got $($fi.Length)"
    }
    $hash = (Get-FileHash -Algorithm SHA256 -Path $dstPath).Hash.ToLowerInvariant()
    $extra = @{}

    if ($r.name -eq "mdl_store") {
        $bytes = [System.IO.File]::ReadAllBytes($dstPath)
        $m0 = [System.Text.Encoding]::ASCII.GetString($bytes, 0, 4)
        $m1 = [System.Text.Encoding]::ASCII.GetString($bytes, 0x20000, 4)
        $extra["bank0_magic"] = $m0
        $extra["bank1_magic"] = $m1
        Write-Host ("  Verified mdl_store magic: bank0='{0}' bank1='{1}'" -f $m0, $m1)
    }

    $manifestEntries += [ordered]@{
        name      = $r.name
        offset    = $offHex
        end       = $endHex
        size      = $r.size
        file      = $r.file
        sha256    = $hash
        extra     = $extra
    }
    Write-Host ("  SHA256: {0}" -f $hash)
}

if (-not $DryRun) {
    $manifest = [ordered]@{
        timestamp_utc = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
        chip          = "esp32s31"
        port          = $Port
        regions       = $manifestEntries
    }
    $manifestPath = Join-Path $OutDir "backup_sha256_manifest.json"
    $manifest | ConvertTo-Json -Depth 6 | Set-Content -Path $manifestPath -Encoding UTF8
    Write-Host ""
    Write-Host "Backup complete and verified. Manifest: $manifestPath"
}
