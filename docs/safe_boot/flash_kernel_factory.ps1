<#
.SYNOPSIS
    K5.7-D Hardened Guarded Factory-Only Flash Script for esp32s31_kernel (SAFE_BOOT).
    Default mode is DRY-RUN (zero serial access). Live flash requires `-ConfirmFlash` + `-BackupManifestPath`.

.DESCRIPTION
    Hard safety gates enforced BEFORE any byte is written to COM7 (every failure emits
    a single unwrapped `ERR_CODE=<CODE> | <detail>` line on stderr and exits non-zero):
      1. SAFE_BOOT compile-time flags (`CONFIG_MDL_SAFE_BOOT=y`, `AUTO_RESTORE` off, `PERSIST_WRITE` off).
      2. Factory partition bounds (0x10000..0x190000) and 4 KiB erase alignment strictly < 0x190000.
      3. Mandatory ExpectedSha256: if not supplied via `-ExpectedSha256` AND unavailable in
         audit report (`-AuditReportPath` / `preflight_report.json` / `k5_6_safe_boot_audit.json`),
         FAIL CLOSED with `ERR_MISSING_EXPECTED_SHA256`!
      4. Backup manifest validation (mandatory on `-ConfirmFlash`, checked whenever supplied):
         verifies `mdb1_verified=true`, `partition_table_verified=true`, ESP32-S31 MAC, and
         cross-checks EVERY region's `name`, `offset`, `end`, `size`, on-disk size, and pure .NET SHA256
         against the fixed authorized 5-region partition layout!
      5. On live `-ConfirmFlash`: verifies target MAC via `esptool read-mac`, flashes ONLY `factory`,
         and immediately executes `esptool verify-flash`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$FirmwarePath = "",
    [string]$SdkconfigPath = "",
    [string]$BackupManifestPath = "",
    [string]$ExpectedSha256 = "",
    [string]$AuditReportPath = "",
    [string]$RefPartitionTablePath = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmFlash
)

$ErrorActionPreference = "Stop"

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

function Get-BytesSha256Hex {
    param([Parameter(Mandatory=$true)][byte[]]$Data)
    $sha = [System.Security.Cryptography.SHA256]::Create()
    try {
        $hashBytes = $sha.ComputeHash($Data)
        return ([System.BitConverter]::ToString($hashBytes)).Replace("-", "").ToLowerInvariant()
    } finally {
        $sha.Dispose()
    }
}

function Parse-HexOrInt64 {
    param($Value)
    if ($null -eq $Value) { return $null }
    if ($Value -is [int] -or $Value -is [long] -or $Value -is [int64]) {
        return [int64]$Value
    }
    $s = ([string]$Value).Trim()
    if ($s -match "^0[xX][0-9a-fA-F]+$") {
        return [Convert]::ToInt64($s.Substring(2), 16)
    }
    if ($s -match "^[0-9]+$") {
        return [int64]$s
    }
    return $null
}

$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
if ([string]::IsNullOrWhiteSpace($FirmwarePath)) {
    $FirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_kernel\build_safe_boot\esp32s31_kernel.bin"
}
if ([string]::IsNullOrWhiteSpace($SdkconfigPath)) {
    $SdkconfigPath = Join-Path (Split-Path -Parent $FirmwarePath) "sdkconfig"
}
if (-not (Test-Path $FirmwarePath)) {
    Fail-Gate "ERR_FW_NOT_FOUND" 1 "Firmware binary not found: $FirmwarePath"
}

# Gate 1: Verify SAFE_BOOT compile-time flags (no auto-restore, no persist write!)
if (-not (Test-Path $SdkconfigPath)) {
    Fail-Gate "ERR_SDKCONFIG_NOT_FOUND" 2 "sdkconfig not found at $SdkconfigPath; cannot verify SAFE_BOOT flags."
}
$scText = Get-Content -Path $SdkconfigPath -Raw
$isSafeBoot      = ($scText -match "(?m)^CONFIG_MDL_SAFE_BOOT=y\r?$")
$autoRestoreOff  = ($scText -match "(?m)^# CONFIG_MDL_AUTO_RESTORE is not set\r?$")
$persistWriteOff = ($scText -match "(?m)^# CONFIG_MDL_PERSIST_WRITE is not set\r?$")
if (-not ($isSafeBoot -and $autoRestoreOff -and $persistWriteOff)) {
    Fail-Gate "ERR_NOT_SAFE_BOOT" 3 "Firmware is NOT a verified SAFE_BOOT build (SAFE_BOOT=$isSafeBoot AUTO_RESTORE_OFF=$autoRestoreOff PERSIST_WRITE_OFF=$persistWriteOff)."
}

# Gate 2: Factory partition & 4 KiB sector bounds check
$FACTORY_OFFSET   = 0x00010000
$FACTORY_MAX_SIZE = 0x00180000
$MDL_STORE_OFFSET = 0x00190000
$SECTOR_SIZE      = 0x1000

$fi = Get-Item $FirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    Fail-Gate "ERR_FW_SIZE_EXCEEDS_FACTORY" 4 "Firmware size $binSize bytes exceeds factory partition cap ($FACTORY_MAX_SIZE bytes)."
}
$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$writeEnd  = $FACTORY_OFFSET + $binSize
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    Fail-Gate "ERR_ERASE_OVERLAPS_MDL_STORE" 5 ("Erase end 0x{0:X} overlaps mdl_store at 0x{1:X}." -f $eraseEnd, $MDL_STORE_OFFSET)
}

# Gate 3: Mandatory Firmware SHA256 verification (FAIL CLOSED if ExpectedSha256 unavailable!)
$actualSha = Get-Sha256Hex -Path $FirmwarePath
if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    $candidateAudits = @()
    if (-not [string]::IsNullOrWhiteSpace($AuditReportPath)) {
        $candidateAudits += $AuditReportPath
    } else {
        $candidateAudits += (Join-Path $repoRoot "docs\evidence\preflight_report.json")
        $candidateAudits += (Join-Path $repoRoot "docs\evidence\k5_6_safe_boot_audit.json")
    }
    foreach ($af in $candidateAudits) {
        if (Test-Path $af) {
            try {
                $audit = Get-Content -Path $af -Raw | ConvertFrom-Json
                if ($audit.firmware_binaries -and $audit.firmware_binaries.kernel_safe_boot -and $audit.firmware_binaries.kernel_safe_boot.sha256) {
                    $ExpectedSha256 = [string]$audit.firmware_binaries.kernel_safe_boot.sha256
                    break
                }
            } catch {
                # Ignore unreadable audit file and continue to fail-closed check below.
            }
        }
    }
}
if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    Fail-Gate "ERR_MISSING_EXPECTED_SHA256" 6 "ExpectedSha256 not provided and unavailable from audit report; refusing unverified SAFE_BOOT flash."
}
$normExpectedSha = $ExpectedSha256.Trim().ToLowerInvariant()
if ($normExpectedSha -notmatch "^[0-9a-f]{64}$") {
    Fail-Gate "ERR_INVALID_EXPECTED_SHA256" 6 "ExpectedSha256 is not a valid 64-hex SHA256 digest: $ExpectedSha256"
}
if ($actualSha -ne $normExpectedSha) {
    Fail-Gate "ERR_FW_SHA256_MISMATCH" 6 "Firmware SHA256 mismatch: expected=$normExpectedSha actual=$actualSha"
}

# Gate 4: Validate Backup Manifest against FIXED AUTHORIZED PARTITION LAYOUT
$authorizedLayout = @{
    "bootloader"      = @{ offset = [int64]0x00002000; size = [int64]0x00006000 }
    "partition_table" = @{ offset = [int64]0x00008000; size = [int64]0x00001000 }
    "nvs"             = @{ offset = [int64]0x00009000; size = [int64]0x00006000 }
    "factory"         = @{ offset = [int64]0x00010000; size = [int64]0x00180000 }
    "mdl_store"       = @{ offset = [int64]0x00190000; size = [int64]0x00040000 }
}

$expectedMac = ""
if ($ConfirmFlash -and [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    Fail-Gate "ERR_MISSING_BACKUP_MANIFEST" 7 "-ConfirmFlash REQUIRES -BackupManifestPath from backup_flash.ps1."
}
if (-not [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    if (-not (Test-Path $BackupManifestPath)) {
        Fail-Gate "ERR_BACKUP_MANIFEST_NOT_FOUND" 8 "Backup manifest not found: $BackupManifestPath"
    }
    $bm = Get-Content -Path $BackupManifestPath -Raw | ConvertFrom-Json
    $bmDir = Split-Path -Parent (Resolve-Path $BackupManifestPath)

    if (-not $bm.mdb1_verified) {
        Fail-Gate "ERR_MDB1_NOT_VERIFIED" 9 "Backup manifest does not have mdb1_verified=true."
    }
    if ($null -eq $bm.partition_table_verified -or (-not [bool]$bm.partition_table_verified)) {
        Fail-Gate "ERR_PART_TABLE_NOT_VERIFIED" 9 "Backup manifest does not have partition_table_verified=true (trusted reference partition table required)."
    }
    # Independent trusted reference partition table (NEVER chosen by the manifest under test!)
    $REF_PT_SIZE = 3072
    if ([string]::IsNullOrWhiteSpace($RefPartitionTablePath)) {
        $RefPartitionTablePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\partition_table\partition-table.bin"
    }
    if (-not (Test-Path $RefPartitionTablePath)) {
        Fail-Gate "ERR_MISSING_REF_PART_TABLE" 9 "Trusted reference partition-table.bin not found at $RefPartitionTablePath; refusing unanchored backup manifest."
    }
    $refPtBytes = [System.IO.File]::ReadAllBytes($RefPartitionTablePath)
    if ($refPtBytes.Length -ne $REF_PT_SIZE) {
        Fail-Gate "ERR_INVALID_REF_PART_TABLE" 9 "Trusted reference partition-table.bin size invalid: expected $REF_PT_SIZE bytes, got $($refPtBytes.Length) bytes."
    }
    $trustedRefPtSha = Get-BytesSha256Hex -Data $refPtBytes
    $manifestRefPtSha = ([string]$bm.ref_partition_table_sha256).Trim().ToLowerInvariant()
    if ($manifestRefPtSha -notmatch "^[0-9a-f]{64}$" -or $manifestRefPtSha -ne $trustedRefPtSha) {
        Fail-Gate "ERR_PART_TABLE_REF_MISMATCH" 9 "Backup manifest ref_partition_table_sha256 mismatch vs trusted reference: manifest=$manifestRefPtSha trusted_ref=$trustedRefPtSha"
    }
    if (-not $bm.device_identity -or $bm.device_identity.chip -ne "ESP32-S31" -or [string]::IsNullOrWhiteSpace($bm.device_identity.mac)) {
        Fail-Gate "ERR_INVALID_DEVICE_IDENTITY" 10 "Backup manifest missing valid ESP32-S31 device_identity/mac."
    }
    $expectedMac = ([string]$bm.device_identity.mac).ToLowerInvariant()

    if ($null -eq $bm.regions) {
        Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 "Backup manifest missing regions array."
    }
    $seen = @{}
    $regionPaths = @{}
    foreach ($reg in $bm.regions) {
        $rName = [string]$reg.name
        if (-not $authorizedLayout.ContainsKey($rName)) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 "Unauthorized or unknown backup region '$rName'."
        }
        if ($seen.ContainsKey($rName)) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 "Duplicate backup region '$rName' in manifest."
        }
        $expLayout = $authorizedLayout[$rName]
        $regOff = Parse-HexOrInt64 $reg.offset
        $regSize = Parse-HexOrInt64 $reg.size
        $regEnd = Parse-HexOrInt64 $reg.end

        if ($null -eq $regOff -or $regOff -ne $expLayout.offset) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 ("Region '{0}' offset mismatch: expected 0x{1:X}, got '{2}'." -f $rName, $expLayout.offset, $reg.offset)
        }
        if ($null -eq $regSize -or $regSize -ne $expLayout.size) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 ("Region '{0}' size mismatch: expected 0x{1:X}, got '{2}'." -f $rName, $expLayout.size, $reg.size)
        }
        if ($null -ne $regEnd -and $regEnd -ne ($expLayout.offset + $expLayout.size)) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 ("Region '{0}' end mismatch: expected 0x{1:X}, got '{2}'." -f $rName, ($expLayout.offset + $expLayout.size), $reg.end)
        }
        $regSha = ([string]$reg.sha256).Trim().ToLowerInvariant()
        if ($regSha -notmatch "^[0-9a-f]{64}$") {
            Fail-Gate "ERR_BACKUP_SHA256_MISMATCH" 13 "Region '$rName' manifest sha256 is missing or malformed."
        }

        $rPath = Join-Path $bmDir ([string]$reg.file)
        if (-not (Test-Path $rPath)) {
            Fail-Gate "ERR_BACKUP_FILE_MISSING" 11 "Backup file missing: $rPath"
        }
        $rfi = Get-Item $rPath
        if ([int64]$rfi.Length -ne $expLayout.size) {
            Fail-Gate "ERR_BACKUP_SIZE_MISMATCH" 12 "Backup file size mismatch for ${rName}: expected $($expLayout.size), got $($rfi.Length)"
        }
        $rSha = Get-Sha256Hex -Path $rPath
        if ($rSha -ne $regSha) {
            Fail-Gate "ERR_BACKUP_SHA256_MISMATCH" 13 "Backup SHA256 mismatch for ${rName}: manifest=$regSha actual=$rSha"
        }
        $seen[$rName] = $true
        $regionPaths[$rName] = $rPath
    }
    foreach ($req in $authorizedLayout.Keys) {
        if (-not $seen.ContainsKey($req)) {
            Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 14 "Backup manifest missing required authorized region '$req'."
        }
    }
    # 3-way partition table binding: trusted ref (3072B) <-> manifest ref_sha <-> backed-up 4096B[:3072]
    $bakPtBytes = [System.IO.File]::ReadAllBytes($regionPaths["partition_table"])
    $bakPtPrefix = New-Object byte[] $REF_PT_SIZE
    [Array]::Copy($bakPtBytes, 0, $bakPtPrefix, 0, $REF_PT_SIZE)
    $bakPtPrefixSha = Get-BytesSha256Hex -Data $bakPtPrefix
    $ptPrefixMatch = ($bakPtPrefixSha -eq $trustedRefPtSha)
    if ($ptPrefixMatch) {
        for ($i = 0; $i -lt $REF_PT_SIZE; $i++) {
            if ($bakPtPrefix[$i] -ne $refPtBytes[$i]) { $ptPrefixMatch = $false; break }
        }
    }
    if (-not $ptPrefixMatch) {
        Fail-Gate "ERR_PART_TABLE_REF_MISMATCH" 9 "Backed-up partition_table[:$REF_PT_SIZE] mismatch vs trusted reference: backup_prefix=$bakPtPrefixSha trusted_ref=$trustedRefPtSha"
    }
    Write-Host ("[BACKUP GATE OK] All 5 authorized regions (name/offset/size/SHA256) + 3-way partition table ref verified; device MAC={0}; MDB1 modules={1}" -f $expectedMac, ($bm.mdb1_summary.modules -join ","))
}

$flashArgs = @(
    "-m", "esptool",
    "--chip", "esp32s31",
    "-p", $Port,
    "-b", "$Baud",
    "--before", "default-reset",
    "--after", "hard-reset",
    "--no-stub",
    "write-flash",
    "--flash-mode", "dio",
    "--flash-size", "16MB",
    "--flash-freq", "80m",
    ("0x{0:X}" -f $FACTORY_OFFSET),
    $FirmwarePath
)

$verifyArgs = @(
    "-m", "esptool",
    "--chip", "esp32s31",
    "-p", $Port,
    "-b", "$Baud",
    "--before", "default-reset",
    "--after", "hard-reset",
    "--no-stub",
    "verify-flash",
    ("0x{0:X}" -f $FACTORY_OFFSET),
    $FirmwarePath
)

Write-Host "=== K5.7-D Hardened Guarded Factory-Only Flash Plan ==="
Write-Host ("Firmware       : {0}" -f $FirmwarePath)
Write-Host ("Size           : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256         : {0} (VERIFIED)" -f $actualSha)
Write-Host ("SAFE_BOOT Gate : SAFE_BOOT=y | AUTO_RESTORE=n | PERSIST_WRITE=n (VERIFIED)")
Write-Host ("Write Range    : 0x{0:X8} .. 0x{1:X8}" -f $FACTORY_OFFSET, $writeEnd)
Write-Host ("Erase Range    : 0x{0:X8} .. 0x{1:X8} ({2} sectors x 4 KiB)" -f $FACTORY_OFFSET, $eraseEnd, ($eraseSize / $SECTOR_SIZE))
Write-Host ("Gap to store   : {0} bytes untouched before mdl_store (0x{1:X8})" -f ($MDL_STORE_OFFSET - $eraseEnd), $MDL_STORE_OFFSET)
Write-Host ("Protected      : bootloader(0x2000), partition-table(0x8000), nvs(0x9000), phy_init(0xF000), mdl_store(0x190000..0x1D0000)")
Write-Host "[IMPACT] Flashing resets the board and replaces ONLY factory(0x10000), interrupting current LVGL user apps until restore_reference_factory.ps1 is run."
Write-Host ""
Write-Host ("FLASH  CMD     : {0} {1}" -f $PythonExe, ($flashArgs -join " "))
Write-Host ("VERIFY CMD     : {0} {1}" -f $PythonExe, ($verifyArgs -join " "))

if (-not $ConfirmFlash) {
    Write-Host ""
    Write-Host "[DRY-RUN PASS] Pass -ConfirmFlash -BackupManifestPath <manifest.json> ONLY after obtaining flash authorization."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    Fail-Gate "ERR_PYTHON_NOT_FOUND" 15 "Python executable not found: $PythonExe"
}

# Gate 5 (Live): Verify target device MAC matches backup manifest MAC!
$macArgs = @("-m", "esptool", "--chip", "esp32s31", "-p", $Port, "-b", "$Baud", "--before", "default-reset", "--after", "no-reset", "--no-stub", "read-mac")
$macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_READ_MAC" 16 "Target chip identity check failed (exit $LASTEXITCODE)"
}
$m = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
if (-not $m.Success -or $m.Groups[1].Value.ToLowerInvariant() -ne $expectedMac) {
    Fail-Gate "ERR_DEVICE_MAC_MISMATCH" 17 "Target device MAC mismatch: backup=$expectedMac actual=$($m.Groups[1].Value)"
}
Write-Host "[DEVICE GATE OK] Target ESP32-S31 MAC matches backup manifest ($expectedMac)."

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_WRITE_FLASH" 18 "esptool write-flash failed (exit $LASTEXITCODE)"
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_VERIFY_FLASH" 19 "esptool verify-flash failed (exit $LASTEXITCODE)"
}

Write-Host "[FLASH VERIFIED] Factory-only SAFE_BOOT flash + verify-flash PASSED. mdl_store (0x190000) untouched."
exit 0
