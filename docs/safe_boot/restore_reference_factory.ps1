<#
.SYNOPSIS
    K5.7-D Hardened Factory Restore Script (supports live backup factory_0x10000.bin OR reference esp32s31_mdl.bin).
    Default mode is DRY-RUN (zero serial access). Live execution requires `-ConfirmRestore`.

.DESCRIPTION
    Hard safety gates (every failure emits unwrapped `ERR_CODE=<CODE>` on stderr and exits non-zero):
      1. Mandatory ExpectedSha256: resolved from `-ExpectedSha256`, backup manifest `factory` entry,
         or audit report (`-AuditReportPath` / `preflight_report.json` / `k5_6_safe_boot_audit.json`).
         If unavailable, FAIL CLOSED with `ERR_MISSING_EXPECTED_SHA256`!
      2. Pure .NET SHA256 verification (zero PowerShell module autoload dependency).
      3. When restoring from `-BackupManifestPath`, validates `factory` region offset=0x10000 and size=0x180000.
      4. Post-restore serial check sets `dtr=False, rts=False` BEFORE `open()` to prevent unintentional reset.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$BackupManifestPath = "",
    [string]$ReferenceFirmwarePath = "",
    [string]$ExpectedSha256 = "",
    [string]$AuditReportPath = "",
    [string]$RefPartitionTablePath = "",
    [string]$ExpectModules = "app_handwrite,app_rgb_lab,smart_pad",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmRestore,
    [switch]$VerifyPostRestore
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
$expectedMac = ""
$sourceKind = "reference_build"

$FACTORY_OFFSET   = [int64]0x00010000
$FACTORY_MAX_SIZE = [int64]0x00180000
$MDL_STORE_OFFSET = [int64]0x00190000
$SECTOR_SIZE      = [int64]0x1000

if (-not [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    if (-not (Test-Path $BackupManifestPath)) {
        Fail-Gate "ERR_BACKUP_MANIFEST_NOT_FOUND" 1 "Backup manifest not found: $BackupManifestPath"
    }
    $bm = Get-Content -Path $BackupManifestPath -Raw | ConvertFrom-Json
    $bmDir = Split-Path -Parent (Resolve-Path $BackupManifestPath)

    # 3-way partition table binding gate (same constraint as HIL & flash_kernel_factory.ps1):
    # trusted ref 3072B <-> manifest ref_partition_table_sha256 <-> backed-up 4096B[:3072], retaining full 4096B SHA256.
    if ($null -eq $bm.partition_table_verified -or (-not [bool]$bm.partition_table_verified)) {
        Fail-Gate "ERR_PART_TABLE_NOT_VERIFIED" 2 "Backup manifest does not have partition_table_verified=true."
    }
    $REF_PT_SIZE = 3072
    if ([string]::IsNullOrWhiteSpace($RefPartitionTablePath)) {
        $RefPartitionTablePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\partition_table\partition-table.bin"
    }
    if (-not (Test-Path $RefPartitionTablePath)) {
        Fail-Gate "ERR_MISSING_REF_PART_TABLE" 2 "Trusted reference partition-table.bin not found at $RefPartitionTablePath; refusing unanchored restore manifest."
    }
    $refPtBytes = [System.IO.File]::ReadAllBytes($RefPartitionTablePath)
    if ($refPtBytes.Length -ne $REF_PT_SIZE) {
        Fail-Gate "ERR_INVALID_REF_PART_TABLE" 2 "Trusted reference partition-table.bin size invalid: expected $REF_PT_SIZE bytes, got $($refPtBytes.Length) bytes."
    }
    $trustedRefPtSha = Get-BytesSha256Hex -Data $refPtBytes
    $manifestRefPtSha = ([string]$bm.ref_partition_table_sha256).Trim().ToLowerInvariant()
    if ($manifestRefPtSha -notmatch "^[0-9a-f]{64}$" -or $manifestRefPtSha -ne $trustedRefPtSha) {
        Fail-Gate "ERR_PART_TABLE_REF_MISMATCH" 2 "Backup manifest ref_partition_table_sha256 mismatch vs trusted reference: manifest=$manifestRefPtSha trusted_ref=$trustedRefPtSha"
    }
    $ptReg = $bm.regions | Where-Object { $_.name -eq "partition_table" } | Select-Object -First 1
    if ($null -eq $ptReg) {
        Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 2 "Backup manifest has no 'partition_table' region entry."
    }
    $ptOff = Parse-HexOrInt64 $ptReg.offset
    $ptSz  = Parse-HexOrInt64 $ptReg.size
    if ($null -eq $ptOff -or $ptOff -ne 0x8000 -or $null -eq $ptSz -or $ptSz -ne 0x1000) {
        Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 2 "Backup manifest 'partition_table' region layout mismatch (expected offset=0x8000 size=0x1000)."
    }
    $ptShaExp = ([string]$ptReg.sha256).Trim().ToLowerInvariant()
    if ($ptShaExp -notmatch "^[0-9a-f]{64}$") {
        Fail-Gate "ERR_BACKUP_SHA256_MISMATCH" 2 "Backup manifest 'partition_table' sha256 missing or malformed."
    }
    $ptPath = Join-Path $bmDir ([string]$ptReg.file)
    if (-not (Test-Path $ptPath)) {
        Fail-Gate "ERR_BACKUP_FILE_MISSING" 2 "Backup partition_table file missing: $ptPath"
    }
    $bakPtBytes = [System.IO.File]::ReadAllBytes($ptPath)
    if ($bakPtBytes.Length -ne 0x1000) {
        Fail-Gate "ERR_BACKUP_SIZE_MISMATCH" 2 "Backup partition_table size mismatch: expected 4096, got $($bakPtBytes.Length)."
    }
    $ptFullSha = Get-BytesSha256Hex -Data $bakPtBytes
    if ($ptFullSha -ne $ptShaExp) {
        Fail-Gate "ERR_BACKUP_SHA256_MISMATCH" 2 "Backup partition_table full-region SHA256 mismatch: manifest=$ptShaExp actual=$ptFullSha"
    }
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
        Fail-Gate "ERR_PART_TABLE_REF_MISMATCH" 2 "Backed-up partition_table[:$REF_PT_SIZE] mismatch vs trusted reference: backup_prefix=$bakPtPrefixSha trusted_ref=$trustedRefPtSha"
    }

    $facReg = $bm.regions | Where-Object { $_.name -eq "factory" } | Select-Object -First 1
    if ($null -eq $facReg) {
        Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 2 "Backup manifest has no 'factory' region entry."
    }
    $facOff = Parse-HexOrInt64 $facReg.offset
    $facSz  = Parse-HexOrInt64 $facReg.size
    if ($null -eq $facOff -or $facOff -ne $FACTORY_OFFSET -or $null -eq $facSz -or $facSz -ne $FACTORY_MAX_SIZE) {
        Fail-Gate "ERR_BACKUP_LAYOUT_MISMATCH" 2 "Backup manifest 'factory' region layout mismatch (expected offset=0x10000 size=0x180000)."
    }
    $ReferenceFirmwarePath = Join-Path $bmDir ([string]$facReg.file)
    if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
        $ExpectedSha256 = [string]$facReg.sha256
    }
    if ($bm.device_identity -and $bm.device_identity.mac) {
        $expectedMac = ([string]$bm.device_identity.mac).ToLowerInvariant()
    }
    $sourceKind = "verified_live_backup"
} elseif ([string]::IsNullOrWhiteSpace($ReferenceFirmwarePath)) {
    $ReferenceFirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\esp32s31_mdl.bin"
}

if (-not (Test-Path $ReferenceFirmwarePath)) {
    Fail-Gate "ERR_FW_NOT_FOUND" 3 "Restore firmware binary not found: $ReferenceFirmwarePath"
}

$fi = Get-Item $ReferenceFirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    Fail-Gate "ERR_FW_SIZE_EXCEEDS_FACTORY" 4 "Restore image size $binSize bytes exceeds factory partition limit ($FACTORY_MAX_SIZE bytes)."
}
$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    Fail-Gate "ERR_ERASE_OVERLAPS_MDL_STORE" 5 ("Erase end 0x{0:X} overlaps mdl_store at 0x{1:X}." -f $eraseEnd, $MDL_STORE_OFFSET)
}

# K5.7-D Gate: Mandatory ExpectedSha256 for traditional/reference restore as well!
$actualSha = Get-Sha256Hex -Path $ReferenceFirmwarePath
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
                if ($audit.firmware_binaries -and $audit.firmware_binaries.reference_mdl -and $audit.firmware_binaries.reference_mdl.sha256) {
                    $ExpectedSha256 = [string]$audit.firmware_binaries.reference_mdl.sha256
                    break
                }
            } catch {
                # Continue to fail-closed check below.
            }
        }
    }
}
if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    Fail-Gate "ERR_MISSING_EXPECTED_SHA256" 6 "ExpectedSha256 not provided and unavailable from audit report/manifest; refusing unverified factory restore."
}
$normExpectedSha = $ExpectedSha256.Trim().ToLowerInvariant()
if ($normExpectedSha -notmatch "^[0-9a-f]{64}$") {
    Fail-Gate "ERR_INVALID_EXPECTED_SHA256" 6 "ExpectedSha256 is not a valid 64-hex SHA256 digest: $ExpectedSha256"
}
if ($actualSha -ne $normExpectedSha) {
    Fail-Gate "ERR_FW_SHA256_MISMATCH" 6 "Restore image SHA256 mismatch: expected=$normExpectedSha actual=$actualSha"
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
    $ReferenceFirmwarePath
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
    $ReferenceFirmwarePath
)

Write-Host "=== K5.7-D Factory Restore Plan ==="
Write-Host ("Source Kind : {0}" -f $sourceKind)
Write-Host ("Image       : {0}" -f $ReferenceFirmwarePath)
Write-Host ("Size        : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256      : {0} (VERIFIED)" -f $actualSha)
Write-Host ("Erase Range : 0x{0:X8} .. 0x{1:X8} ({2} sectors x 4 KiB)" -f $FACTORY_OFFSET, $eraseEnd, ($eraseSize / $SECTOR_SIZE))
Write-Host ("mdl_store   : 0x190000 .. 0x1D0000 (UNTOUCHED)")
Write-Host "[IMPACT] Restoring resets the board and writes ONLY factory(0x10000), resuming original user firmware and persisted apps."
Write-Host ""
Write-Host ("RESTORE CMD : {0} {1}" -f $PythonExe, ($flashArgs -join " "))
Write-Host ("VERIFY  CMD : {0} {1}" -f $PythonExe, ($verifyArgs -join " "))

if (-not $ConfirmRestore) {
    Write-Host ""
    Write-Host "[DRY-RUN PASS] Pass -ConfirmRestore (and optionally -BackupManifestPath / -VerifyPostRestore) to restore factory."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    Fail-Gate "ERR_PYTHON_NOT_FOUND" 7 "Python executable not found: $PythonExe"
}

if (-not [string]::IsNullOrWhiteSpace($expectedMac)) {
    $macArgs = @("-m", "esptool", "--chip", "esp32s31", "-p", $Port, "-b", "$Baud", "--before", "default-reset", "--after", "no-reset", "--no-stub", "read-mac")
    $macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        Fail-Gate "ERR_ESPTOOL_READ_MAC" 8 "Target chip identity check failed (exit $LASTEXITCODE)"
    }
    $m = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
    if (-not $m.Success -or $m.Groups[1].Value.ToLowerInvariant() -ne $expectedMac) {
        Fail-Gate "ERR_DEVICE_MAC_MISMATCH" 9 "Target MAC mismatch: backup=$expectedMac actual=$($m.Groups[1].Value)"
    }
    Write-Host "[DEVICE GATE OK] Target ESP32-S31 MAC matches backup ($expectedMac)."
}

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_WRITE_FLASH" 10 "esptool restore write-flash failed (exit $LASTEXITCODE)"
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    Fail-Gate "ERR_ESPTOOL_VERIFY_FLASH" 11 "esptool restore verify-flash failed (exit $LASTEXITCODE)"
}

if ($VerifyPostRestore) {
    Write-Host "[POST-RESTORE] Probing restored firmware identity & user apps via read-only 'json'..."
    $pyCheck = @"
import json, sys, time, serial
port, expect_csv = sys.argv[1], sys.argv[2]
expect = [x.strip() for x in expect_csv.split(',') if x.strip()]
time.sleep(2.5)
ser = serial.Serial()
ser.port = port
ser.baudrate = 921600
ser.timeout = 1.5
ser.dtr = False
ser.rts = False
ser.open()
try:
    ser.reset_input_buffer()
    ser.write(b'json\r\n')
    ser.flush()
    buf = ''
    t0 = time.time()
    while time.time() - t0 < 4.0:
        chunk = ser.read(4096).decode('utf-8', errors='replace')
        if chunk:
            buf += chunk
            for line in buf.splitlines():
                line = line.strip()
                if line.startswith('{') and line.endswith('}'):
                    data = json.loads(line)
                    build = data.get('build', '')
                    sha = data.get('app_elf_sha256', '')
                    slots = [s.get('name') for s in data.get('slots', []) if s.get('state') == 'RUNNING']
                    persisted = [p.get('name') for p in data.get('persisted_modules', [])]
                    print(json.dumps({'build': build, 'app_elf_sha256': sha, 'running_slots': slots, 'persisted': persisted}, ensure_ascii=False))
                    missing = [m for m in expect if m not in persisted]
                    if 'kernel' in build:
                        print('ERROR: still running esp32s31_kernel instead of reference firmware!', file=sys.stderr)
                        sys.exit(2)
                    if missing:
                        print(f'ERROR: missing persisted user apps after restore: {missing}', file=sys.stderr)
                        sys.exit(3)
                    sys.exit(0)
finally:
    ser.close()
print('ERROR: timed out waiting for restored firmware JSON reply', file=sys.stderr)
sys.exit(4)
"@
    & $PythonExe -c $pyCheck $Port $ExpectModules
    if ($LASTEXITCODE -ne 0) {
        Fail-Gate "ERR_POST_RESTORE_VERIFY" 12 "Post-restore verification FAILED (exit $LASTEXITCODE)"
    }
}

Write-Host "[RESTORE VERIFIED] Factory partition restored + verified cleanly."
exit 0
