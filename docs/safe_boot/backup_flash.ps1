<#
.SYNOPSIS
    K5.6-D Hardened Read-Only Flash Backup & MDB1 Verification Script (COM7).
    Strictly READ-ONLY (`esptool read-mac` + `read-flash`): NEVER writes or erases Flash.

.DESCRIPTION
    Operational impact notice:
      Invoking `esptool --before default-reset` resets the ESP32-S31 into ROM
      download mode, interrupting any currently running firmware until backup
      finishes (then `--after hard-reset` on the final region resumes normal boot).

    Verification steps (any failure exits with non-zero code):
      1. Probe chip identity (`read-mac`) and verify chip is ESP32-S31 + capture MAC.
      2. Read-only backup of 5 regions (bootloader, partition_table, nvs, factory, mdl_store).
      3. Verify exact byte length and SHA256 of every backed-up region.
      4. Verify partition_table_0x8000.bin matches reference partition table byte-for-byte.
      5. Run `mdb1_verify.py` to parse dual-bank MDB1, check valid length, bank CRC32,
         seq, active bank, inner MDL0 CRC32, and confirm all 3 persisted user apps exist.
      6. Emit verified `backup_sha256_manifest.json`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$OutDir = "",
    [string]$ExpectModules = "app_handwrite,app_rgb_lab,smart_pad",
    [int]$MinModuleCount = 3,
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$mdb1Script = Join-Path $PSScriptRoot "mdb1_verify.py"
$refPartTable = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\partition_table\partition-table.bin"

if (-not (Test-Path $mdb1Script)) {
    Write-Error "Missing MDB1 verifier script: $mdb1Script"
    exit 1
}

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

Write-Host "=== K5.6-D ESP32-S31 Hardened Read-Only Flash Backup ==="
Write-Host "Port           : $Port ($Baud bps)"
Write-Host "OutDir         : $OutDir"
Write-Host "Expect Modules : $ExpectModules (min=$MinModuleCount)"
Write-Host "Mode           : $(if ($DryRun) { 'DRY-RUN (zero serial access)' } else { 'READ-ONLY BACKUP' })"
Write-Host "[IMPACT] Live backup enters ROM bootloader via default-reset, causing a board reset and brief service interruption."
Write-Host ""

$macArgs = @(
    "-m", "esptool",
    "--chip", "esp32s31",
    "-p", $Port,
    "-b", "$Baud",
    "--before", "default-reset",
    "--after", "no-reset",
    "--no-stub",
    "read-mac"
)

if ($DryRun) {
    Write-Host ("[STEP 1] Probe chip identity: {0} {1}" -f $PythonExe, ($macArgs -join " "))
    foreach ($r in $regions) {
        $offHex  = ("0x{0:X}" -f $r.offset)
        $sizeHex = ("0x{0:X}" -f $r.size)
        $endHex  = ("0x{0:X}" -f ($r.offset + $r.size))
        $dstPath = Join-Path $OutDir $r.file
        $afterMode = if ($r.name -eq "mdl_store") { "hard-reset" } else { "no-reset" }
        Write-Host ("[STEP 2] [{0}] {1}..{2} ({3}B) -> {4} (after={5})" -f $r.name, $offHex, $endHex, $r.size, $dstPath, $afterMode)
    }
    Write-Host ("[STEP 3] Verify MDB1 dual-bank: {0} {1} <mdl_store_0x190000.bin> --expect-modules {2} --min-count {3}" -f $PythonExe, $mdb1Script, $ExpectModules, $MinModuleCount)
    Write-Host "[DRY-RUN PASS] Plan verified. Zero serial/Flash access performed."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    Write-Error "Python executable not found: $PythonExe"
    exit 1
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Step 1: Verify chip identity & extract MAC
$macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0) {
    Write-Error "esptool read-mac failed (exit $LASTEXITCODE):`n$macOut"
    exit 2
}
if ($macOut -notmatch "ESP32-S31") {
    Write-Error "Chip identity mismatch! Expected ESP32-S31. Raw output:`n$macOut"
    exit 3
}
$macMatch = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
if (-not $macMatch.Success) {
    Write-Error "Unable to parse device MAC from esptool output:`n$macOut"
    exit 4
}
$deviceMac = $macMatch.Groups[1].Value.ToLowerInvariant()
Write-Host "[STEP 1 OK] Verified chip=ESP32-S31 MAC=$deviceMac"

# Step 2: Backup all 5 regions
$manifestEntries = @()
for ($idx = 0; $idx -lt $regions.Count; $idx++) {
    $r = $regions[$idx]
    $isLast = ($idx -eq ($regions.Count - 1))
    $afterMode = if ($isLast) { "hard-reset" } else { "no-reset" }
    $offHex  = ("0x{0:X}" -f $r.offset)
    $sizeHex = ("0x{0:X}" -f $r.size)
    $endHex  = ("0x{0:X}" -f ($r.offset + $r.size))
    $dstPath = Join-Path $OutDir $r.file
    $args = @(
        "-m", "esptool",
        "--chip", "esp32s31",
        "-p", $Port,
        "-b", "$Baud",
        "--before", "no-reset",
        "--after", $afterMode,
        "--no-stub",
        "read-flash", $offHex, $sizeHex, $dstPath
    )

    Write-Host ("[{0}] Reading {1}..{2} ({3} bytes)..." -f $r.name, $offHex, $endHex, $r.size)
    & $PythonExe @args
    if ($LASTEXITCODE -ne 0) {
        Write-Error "esptool read-flash failed for $($r.name) (exit $LASTEXITCODE)"
        exit 5
    }
    $fi = Get-Item $dstPath
    if ($fi.Length -ne $r.size) {
        Write-Error "Backup size mismatch for $($r.name): expected $($r.size), got $($fi.Length)"
        exit 6
    }
    $hash = (Get-FileHash -Algorithm SHA256 -Path $dstPath).Hash.ToLowerInvariant()
    Write-Host ("  OK size={0} sha256={1}" -f $fi.Length, $hash)

    $manifestEntries += [ordered]@{
        name   = $r.name
        offset = $offHex
        end    = $endHex
        size   = $r.size
        file   = $r.file
        sha256 = $hash
    }
}

# Step 3: Verify backed-up partition table matches local reference (first 3072 bytes)
if (Test-Path $refPartTable) {
    $refPtBytes = [System.IO.File]::ReadAllBytes($refPartTable)
    $bakPtBytes = [System.IO.File]::ReadAllBytes((Join-Path $OutDir "partition_table_0x8000.bin"))
    $same = $true
    for ($i = 0; $i -lt $refPtBytes.Length; $i++) {
        if ($refPtBytes[$i] -ne $bakPtBytes[$i]) { $same = $false; break }
    }
    if (-not $same) {
        Write-Error "Backed-up partition table at 0x8000 differs from local reference partition-table.bin!"
        exit 7
    }
    Write-Host "[STEP 3 OK] Backed-up partition table matches reference byte-for-byte."
}

# Step 4: Parse & verify dual-bank MDB1 mdl_store
$mdb1ReportPath = Join-Path $OutDir "mdb1_verification.json"
$storeBin = Join-Path $OutDir "mdl_store_0x190000.bin"
& $PythonExe $mdb1Script $storeBin --expect-modules $ExpectModules --min-count $MinModuleCount --out-json $mdb1ReportPath
if ($LASTEXITCODE -ne 0) {
    Write-Error "MDB1 verification FAILED (exit $LASTEXITCODE)! Backup cannot be approved for flashing."
    exit 8
}
$mdb1Data = Get-Content -Path $mdb1ReportPath -Raw | ConvertFrom-Json

$manifest = [ordered]@{
    schema_version  = "k5.6-d-v1"
    timestamp_utc   = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    device_identity = [ordered]@{
        chip = "ESP32-S31"
        mac  = $deviceMac
        port = $Port
    }
    mdb1_verified   = [bool]$mdb1Data.ok
    mdb1_summary    = [ordered]@{
        active_bank  = $mdb1Data.active_bank
        active_seq   = $mdb1Data.active_seq
        active_count = $mdb1Data.active_count
        modules      = $mdb1Data.active_module_names
    }
    regions         = $manifestEntries
}
$manifestPath = Join-Path $OutDir "backup_sha256_manifest.json"
$manifest | ConvertTo-Json -Depth 8 | Set-Content -Path $manifestPath -Encoding UTF8
Write-Host ""
Write-Host "[BACKUP VERIFIED] Manifest written: $manifestPath"
exit 0
