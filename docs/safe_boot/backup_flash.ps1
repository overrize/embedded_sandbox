<#
.SYNOPSIS
    K5.7-D / K5.9-C Hardened Read-Only Flash Backup & MDB1 Verification Script (COM7).
    Default mode is DRY-RUN (zero serial access). Live read-only backup requires `-ConfirmBackup`.

.DESCRIPTION
    Operational impact notice:
      Invoking `esptool --before default-reset` resets the ESP32-S31 into ROM
      download mode, interrupting any currently running firmware until backup
      finishes (then `--after hard-reset` on the final region resumes normal boot).

    ROM baudrate reliability invariant (K5.9-C):
      ESP32-S31 uses `--no-stub` (ROM bootloader). In cross-process backup, Step 1
      (`read-mac --before default-reset --after no-reset`) leaves the ROM bootloader
      running for Step 2 (`read-flash --before no-reset`). Switching ROM baud away from
      its initial 115200 bps in Step 1 causes subsequent cross-process `--before no-reset`
      sync attempts (which always probe at 115200 bps) to fail with "No serial data received".
      Therefore default `-Baud` is 115200 and non-115200 baud is rejected before serial access.

    Verification steps (any failure emits `ERR_CODE=<CODE>` on stderr and exits non-zero):
      1. Require a trusted local reference `partition-table.bin` and valid ROM baud (115200);
         refuse invalid config before opening serial (`ERR_MISSING_REF_PART_TABLE` / `ERR_UNSAFE_NO_RESET_BAUD`).
      2. Probe chip identity (`read-mac`) and verify chip is ESP32-S31 + capture MAC.
      3. Read-only backup of 5 fixed authorized regions (bootloader, partition_table, nvs, factory, mdl_store).
      4. Verify exact byte length and SHA256 (pure .NET SHA256, zero module autoload) of every region.
      5. Verify partition_table_0x8000.bin matches reference partition table byte-for-byte.
      6. Run `mdb1_verify.py` to parse dual-bank MDB1 and confirm all 3 persisted user apps exist.
      7. Emit verified `backup_sha256_manifest.json` with `partition_table_verified=true` and `mdb1_verified=true`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 115200,
    [string]$OutDir = "",
    [string]$ExpectModules = "app_handwrite,app_rgb_lab,smart_pad",
    [int]$MinModuleCount = 3,
    [string]$RefPartitionTablePath = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$DryRun,
    [switch]$ConfirmBackup
)

$ErrorActionPreference = "Stop"
$RomInitialBaud = 115200

function Fail-Gate {
    param(
        [Parameter(Mandatory=$true)][string]$Code,
        [Parameter(Mandatory=$true)][int]$ExitCode,
        [Parameter(Mandatory=$true)][string]$Detail
    )
    [Console]::Error.WriteLine(("ERR_CODE={0} | {1}" -f $Code, $Detail))
    exit $ExitCode
}

function Get-Sha256Hex {
    param([Parameter(Mandatory=$true)][string]$Path)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $fs = [System.IO.File]::OpenRead($Path)
        try {
            $hashBytes = $sha.ComputeHash($fs)
            return ([System.BitConverter]::ToString($hashBytes)).Replace("-", "").ToLowerInvariant()
        } finally {
            $fs.Dispose()
        }
    } finally {
        $sha.Dispose()
    }
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
$mdb1Script = Join-Path $PSScriptRoot "mdb1_verify.py"
if ([string]::IsNullOrWhiteSpace($RefPartitionTablePath)) {
    $RefPartitionTablePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\partition_table\partition-table.bin"
}

# K5.9-C Pre-Serial Config Gates: fail closed with clear diagnostics before touching any serial port.
if ([string]::IsNullOrWhiteSpace($Port)) {
    Fail-Gate "ERR_INVALID_PORT" 9 "Port must not be empty (e.g. -Port COM7)."
}
if ($MinModuleCount -lt 1) {
    Fail-Gate "ERR_INVALID_MIN_MODULES" 9 "MinModuleCount must be >= 1 (got $MinModuleCount)."
}
if ($Baud -le 0) {
    Fail-Gate "ERR_INVALID_BAUD" 9 ("Invalid -Baud '{0}': must be a positive integer; ESP32-S31 cross-process --no-stub/--before no-reset backup requires ROM initial baud {1}." -f $Baud, $RomInitialBaud)
}
if ($Baud -ne $RomInitialBaud) {
    Fail-Gate "ERR_UNSAFE_NO_RESET_BAUD" 9 ("Unsupported -Baud {0} for cross-process --no-stub/--before no-reset ROM backup: switching ESP32-S31 ROM away from initial {1} bps in Step 1 (read-mac --after no-reset) causes subsequent cross-process --before no-reset read-flash sync to fail (No serial data received). Use -Baud {1} (default)." -f $Baud, $RomInitialBaud)
}

if (-not (Test-Path $mdb1Script)) {
    Fail-Gate "ERR_MISSING_MDB1_SCRIPT" 1 "Missing MDB1 verifier script: $mdb1Script"
}

# K5.7-D Gate: Trusted reference partition table MUST exist; never allow an unverified manifest!
if (-not (Test-Path $RefPartitionTablePath)) {
    Fail-Gate "ERR_MISSING_REF_PART_TABLE" 7 "Trusted reference partition-table.bin not found at $RefPartitionTablePath; refusing to approve backup or generate flash-usable manifest."
}
$refPtBytes = [System.IO.File]::ReadAllBytes($RefPartitionTablePath)
if ($refPtBytes.Length -lt 3072) {
    Fail-Gate "ERR_INVALID_REF_PART_TABLE" 7 "Reference partition-table.bin truncated ($($refPtBytes.Length)B < 3072B)."
}
$refPtSha = Get-Sha256Hex -Path $RefPartitionTablePath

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

# Default to DRY-RUN unless -ConfirmBackup is explicitly supplied (and -DryRun is not set).
$isLive = ($ConfirmBackup.IsPresent -and (-not $DryRun.IsPresent))

Write-Host "=== K5.9-C ESP32-S31 Hardened Read-Only Flash Backup ==="
Write-Host "Port           : $Port ($Baud bps; ROM initial baud locked for cross-process --no-stub/--before no-reset)"
Write-Host "OutDir         : $OutDir"
Write-Host "Ref PartTable  : $RefPartitionTablePath (sha256=$refPtSha)"
Write-Host "Expect Modules : $ExpectModules (min=$MinModuleCount)"
Write-Host "Mode           : $(if (-not $isLive) { 'DRY-RUN (default; zero serial access)' } else { 'READ-ONLY BACKUP (-ConfirmBackup)' })"
Write-Host "[IMPACT] Live backup enters ROM bootloader via default-reset, causing a board reset and brief service interruption."
Write-Host ""

$macArgs = @(
    "-m", "esptool",
    "--chip", "esp32s31",
    "-p", $Port,
    "-b", "$RomInitialBaud",
    "--before", "default-reset",
    "--after", "no-reset",
    "--no-stub",
    "read-mac"
)

if (-not $isLive) {
    Write-Host ("[STEP 1] Probe chip identity: {0} {1}" -f $PythonExe, ($macArgs -join " "))
    foreach ($r in $regions) {
        $offHex  = ("0x{0:X}" -f $r.offset)
        $endHex  = ("0x{0:X}" -f ($r.offset + $r.size))
        $dstPath = Join-Path $OutDir $r.file
        $afterMode = if ($r.name -eq "mdl_store") { "hard-reset" } else { "no-reset" }
        Write-Host ("[STEP 2] [{0}] {1}..{2} ({3}B) -> {4} (before=no-reset after={5} baud={6} --no-stub)" -f $r.name, $offHex, $endHex, $r.size, $dstPath, $afterMode, $RomInitialBaud)
    }
    Write-Host ("[STEP 3] Verify partition table against reference sha256={0}" -f $refPtSha)
    Write-Host ("[STEP 4] Verify MDB1 dual-bank: {0} {1} <mdl_store_0x190000.bin> --expect-modules {2} --min-count {3}" -f $PythonExe, $mdb1Script, $ExpectModules, $MinModuleCount)
    Write-Host "[DRY-RUN PASS] Plan verified. Zero serial/Flash access performed. Pass -ConfirmBackup ONLY when authorized."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    Fail-Gate "ERR_PYTHON_NOT_FOUND" 1 "Python executable not found: $PythonExe"
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null

# Step 1: Verify chip identity & extract MAC
$macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_READ_MAC" 2 "esptool read-mac failed (exit $LASTEXITCODE)"
}
if ($macOut -notmatch "ESP32-S31") {
    Fail-Gate "ERR_CHIP_MISMATCH" 3 "Chip identity mismatch; expected ESP32-S31."
}
$macMatch = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
if (-not $macMatch.Success) {
    Fail-Gate "ERR_MAC_PARSE_FAILED" 4 "Unable to parse device MAC from esptool output."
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
        "-b", "$RomInitialBaud",
        "--before", "no-reset",
        "--after", $afterMode,
        "--no-stub",
        "read-flash", $offHex, $sizeHex, $dstPath
    )

    Write-Host ("[{0}] Reading {1}..{2} ({3} bytes)..." -f $r.name, $offHex, $endHex, $r.size)
    & $PythonExe @args
    if ($LASTEXITCODE -ne 0) {
        Fail-Gate "ERR_ESPTOOL_READ_FLASH" 5 "esptool read-flash failed for $($r.name) (exit $LASTEXITCODE)"
    }
    $fi = Get-Item $dstPath
    if ($fi.Length -ne $r.size) {
        Fail-Gate "ERR_BACKUP_SIZE_MISMATCH" 6 "Backup size mismatch for $($r.name): expected $($r.size), got $($fi.Length)"
    }
    $hash = Get-Sha256Hex -Path $dstPath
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

# Step 3: Mandatory byte-for-byte verification against trusted reference partition table
$bakPtBytes = [System.IO.File]::ReadAllBytes((Join-Path $OutDir "partition_table_0x8000.bin"))
if ($bakPtBytes.Length -lt $refPtBytes.Length) {
    Fail-Gate "ERR_PART_TABLE_MISMATCH" 7 "Backed-up partition table shorter than reference ($($bakPtBytes.Length)B < $($refPtBytes.Length)B)."
}
for ($i = 0; $i -lt $refPtBytes.Length; $i++) {
    if ($refPtBytes[$i] -ne $bakPtBytes[$i]) {
        Fail-Gate "ERR_PART_TABLE_MISMATCH" 7 "Backed-up partition table at 0x8000 differs from reference at byte $i!"
    }
}
Write-Host "[STEP 3 OK] Backed-up partition table matches reference byte-for-byte."

# Step 4: Parse & verify dual-bank MDB1 mdl_store
$mdb1ReportPath = Join-Path $OutDir "mdb1_verification.json"
$storeBin = Join-Path $OutDir "mdl_store_0x190000.bin"
& $PythonExe $mdb1Script $storeBin --expect-modules $ExpectModules --min-count $MinModuleCount --out-json $mdb1ReportPath
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_MDB1_VERIFY_FAILED" 8 "MDB1 verification FAILED (exit $LASTEXITCODE); refusing to emit flash-usable manifest."
}
$mdb1Data = Get-Content -Path $mdb1ReportPath -Raw | ConvertFrom-Json
if (-not $mdb1Data.ok) {
    Fail-Gate "ERR_MDB1_VERIFY_FAILED" 8 "MDB1 verifier returned ok=false."
}

$manifest = [ordered]@{
    schema_version             = "k5.7-d-v1"
    timestamp_utc              = (Get-Date).ToUniversalTime().ToString("yyyy-MM-ddTHH:mm:ssZ")
    device_identity            = [ordered]@{
        chip = "ESP32-S31"
        mac  = $deviceMac
        port = $Port
    }
    partition_table_verified   = $true
    ref_partition_table_sha256 = $refPtSha
    mdb1_verified              = [bool]$mdb1Data.ok
    mdb1_summary               = [ordered]@{
        active_bank  = $mdb1Data.active_bank
        active_seq   = $mdb1Data.active_seq
        active_count = $mdb1Data.active_count
        modules      = $mdb1Data.active_module_names
    }
    regions                    = $manifestEntries
}
$manifestPath = Join-Path $OutDir "backup_sha256_manifest.json"
$manifest | ConvertTo-Json -Depth 8 | Set-Content -Path $manifestPath -Encoding UTF8
Write-Host ""
Write-Host "[BACKUP VERIFIED] Manifest written: $manifestPath"
exit 0
