<#
.SYNOPSIS
    K5.6-D Hardened Guarded Factory-Only Flash Script for esp32s31_kernel (SAFE_BOOT).

.DESCRIPTION
    Hard safety gates enforced BEFORE any byte is written to COM7:
      1. Default mode is DRY-RUN (zero serial access). Live flash requires BOTH
         `-ConfirmFlash` AND a valid `-BackupManifestPath` produced by `backup_flash.ps1`.
      2. Verifies every backed-up region file in the manifest exists with exact size
         and SHA256, AND `mdb1_verified == true` (3 user apps backed up intact).
      3. Verifies target firmware is a SAFE_BOOT build (`CONFIG_MDL_SAFE_BOOT=y`,
         `CONFIG_MDL_AUTO_RESTORE` disabled, `CONFIG_MDL_PERSIST_WRITE` disabled) so
         old user modules will NOT auto-run and `mdl_store` is compile-time read-only.
      4. Verifies firmware SHA256 against `-ExpectedSha256` (or `k5_6_safe_boot_audit.json`).
      5. Strictly constrains write to `factory` (0x10000) with 4 KiB-aligned erase end
         strictly < 0x190000 (`mdl_store`). NEVER invokes `erase-flash`.
      6. On live `-ConfirmFlash`, probes target device MAC via `esptool read-mac` and
         aborts if it does NOT match `device_identity.mac` in the backup manifest!
      7. Immediately runs `esptool verify-flash` after flashing.

    Operational impact notice:
      Flashing resets the MCU, replaces only the `factory` app partition (0x10000),
      and interrupts the existing user firmware until restored via `restore_reference_factory.ps1`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$FirmwarePath = "",
    [string]$SdkconfigPath = "",
    [string]$BackupManifestPath = "",
    [string]$ExpectedSha256 = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmFlash
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
if ([string]::IsNullOrWhiteSpace($FirmwarePath)) {
    $FirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_kernel\build_safe_boot\esp32s31_kernel.bin"
}
if ([string]::IsNullOrWhiteSpace($SdkconfigPath)) {
    $SdkconfigPath = Join-Path (Split-Path -Parent $FirmwarePath) "sdkconfig"
}
if (-not (Test-Path $FirmwarePath)) {
    Write-Error "Firmware binary not found: $FirmwarePath"
    exit 1
}

# Gate 1: Verify SAFE_BOOT compile-time flags (no auto-restore, no persist write!)
if (-not (Test-Path $SdkconfigPath)) {
    Write-Error "SAFETY ABORT: sdkconfig not found at $SdkconfigPath; cannot verify SAFE_BOOT flags."
    exit 2
}
$scText = Get-Content -Path $SdkconfigPath -Raw
$isSafeBoot     = ($scText -match "(?m)^CONFIG_MDL_SAFE_BOOT=y\r?$")
$autoRestoreOff = ($scText -match "(?m)^# CONFIG_MDL_AUTO_RESTORE is not set\r?$")
$persistWriteOff = ($scText -match "(?m)^# CONFIG_MDL_PERSIST_WRITE is not set\r?$")
if (-not ($isSafeBoot -and $autoRestoreOff -and $persistWriteOff)) {
    Write-Error "SAFETY ABORT: firmware is NOT a verified SAFE_BOOT build (SAFE_BOOT=$isSafeBoot AUTO_RESTORE_OFF=$autoRestoreOff PERSIST_WRITE_OFF=$persistWriteOff)!"
    exit 3
}

# Gate 2: Factory partition & 4 KiB sector bounds check
$FACTORY_OFFSET   = 0x00010000
$FACTORY_MAX_SIZE = 0x00180000
$MDL_STORE_OFFSET = 0x00190000
$SECTOR_SIZE      = 0x1000

$fi = Get-Item $FirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    Write-Error "SAFETY ABORT: firmware size $binSize bytes exceeds factory partition cap ($FACTORY_MAX_SIZE bytes)."
    exit 4
}
$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$writeEnd  = $FACTORY_OFFSET + $binSize
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    Write-Error ("SAFETY ABORT: erase end 0x{0:X} overlaps mdl_store at 0x{1:X}!" -f $eraseEnd, $MDL_STORE_OFFSET)
    exit 5
}

# Gate 3: Firmware SHA256 verification
$actualSha = (Get-FileHash -Algorithm SHA256 -Path $FirmwarePath).Hash.ToLowerInvariant()
if ([string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    $auditFile = Join-Path $repoRoot "docs\evidence\k5_6_safe_boot_audit.json"
    if (Test-Path $auditFile) {
        $audit = Get-Content -Path $auditFile -Raw | ConvertFrom-Json
        if ($audit.firmware_binaries.kernel_safe_boot.sha256) {
            $ExpectedSha256 = $audit.firmware_binaries.kernel_safe_boot.sha256
        }
    }
}
if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    if ($actualSha -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
        Write-Error "SAFETY ABORT: firmware SHA256 mismatch! expected=$ExpectedSha256 actual=$actualSha"
        exit 6
    }
}

# Gate 4: Validate Backup Manifest (mandatory on live -ConfirmFlash, validated whenever provided)
$expectedMac = ""
if ($ConfirmFlash -and [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    Write-Error "SAFETY ABORT: -ConfirmFlash REQUIRES -BackupManifestPath from backup_flash.ps1!"
    exit 7
}
if (-not [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    if (-not (Test-Path $BackupManifestPath)) {
        Write-Error "SAFETY ABORT: backup manifest not found: $BackupManifestPath"
        exit 8
    }
    $bm = Get-Content -Path $BackupManifestPath -Raw | ConvertFrom-Json
    $bmDir = Split-Path -Parent (Resolve-Path $BackupManifestPath)
    if (-not $bm.mdb1_verified) {
        Write-Error "SAFETY ABORT: backup manifest does not have mdb1_verified=true!"
        exit 9
    }
    if (-not $bm.device_identity -or $bm.device_identity.chip -ne "ESP32-S31" -or [string]::IsNullOrWhiteSpace($bm.device_identity.mac)) {
        Write-Error "SAFETY ABORT: backup manifest missing valid ESP32-S31 device_identity/mac!"
        exit 10
    }
    $expectedMac = $bm.device_identity.mac.ToLowerInvariant()

    $requiredRegions = @("bootloader", "partition_table", "nvs", "factory", "mdl_store")
    $seen = @{}
    foreach ($reg in $bm.regions) {
        $rPath = Join-Path $bmDir $reg.file
        if (-not (Test-Path $rPath)) {
            Write-Error "SAFETY ABORT: backup file missing: $rPath"
            exit 11
        }
        $rfi = Get-Item $rPath
        if ($rfi.Length -ne [int64]$reg.size) {
            Write-Error "SAFETY ABORT: backup file size mismatch for $($reg.name): expected $($reg.size), got $($rfi.Length)"
            exit 12
        }
        $rSha = (Get-FileHash -Algorithm SHA256 -Path $rPath).Hash.ToLowerInvariant()
        if ($rSha -ne $reg.sha256.ToLowerInvariant()) {
            Write-Error "SAFETY ABORT: backup SHA256 mismatch for $($reg.name)! manifest=$($reg.sha256) actual=$rSha"
            exit 13
        }
        $seen[$reg.name] = $true
    }
    foreach ($req in $requiredRegions) {
        if (-not $seen.ContainsKey($req)) {
            Write-Error "SAFETY ABORT: backup manifest missing required region '$req'!"
            exit 14
        }
    }
    Write-Host ("[BACKUP GATE OK] All 5 backup regions SHA256-verified; device MAC={0}; MDB1 modules={1}" -f $expectedMac, ($bm.mdb1_summary.modules -join ","))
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

Write-Host "=== K5.6-D Hardened Guarded Factory-Only Flash Plan ==="
Write-Host ("Firmware       : {0}" -f $FirmwarePath)
Write-Host ("Size           : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256         : {0}" -f $actualSha)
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
    Write-Error "Python executable not found: $PythonExe"
    exit 15
}

# Gate 5 (Live): Verify target device MAC matches backup manifest MAC!
$macArgs = @("-m", "esptool", "--chip", "esp32s31", "-p", $Port, "-b", "$Baud", "--before", "default-reset", "--after", "no-reset", "--no-stub", "read-mac")
$macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
if ($LASTEXITCODE -ne 0) {
    Write-Error "Target chip identity check failed (exit $LASTEXITCODE):`n$macOut"
    exit 16
}
$m = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
if (-not $m.Success -or $m.Groups[1].Value.ToLowerInvariant() -ne $expectedMac) {
    Write-Error "SAFETY ABORT: target device MAC mismatch! backup=$expectedMac actual=$($m.Groups[1].Value)"
    exit 17
}
Write-Host "[DEVICE GATE OK] Target ESP32-S31 MAC matches backup manifest ($expectedMac)."

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "esptool write-flash failed (exit $LASTEXITCODE)"
    exit 18
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "esptool verify-flash failed (exit $LASTEXITCODE)"
    exit 19
}

Write-Host "[FLASH VERIFIED] Factory-only SAFE_BOOT flash + verify-flash PASSED. mdl_store (0x190000) untouched."
exit 0
