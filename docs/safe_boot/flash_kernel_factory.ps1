<#
.SYNOPSIS
    K5.5 Guarded Factory-Only Flash Script for esp32s31_kernel (SAFE_BOOT default).

.DESCRIPTION
    Safety invariants enforced by this script:
      1. NEVER invokes `erase-flash` and NEVER touches bootloader (0x2000),
         partition-table (0x8000), nvs (0x9000), phy_init (0xF000), or
         mdl_store (0x190000..0x1D0000).
      2. Writes strictly to factory partition offset 0x10000.
      3. Refuses firmware > 0x180000 bytes (hard partition cap) or whose
         4 KiB-aligned erase end address >= 0x190000 (mdl_store boundary).
      4. Requires explicit `-ConfirmFlash` switch; without it, runs pre-flight
         validation and prints the exact esptool command only (dry-run).
      5. Runs `esptool verify-flash` immediately after flashing.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$FirmwarePath = "",
    [string]$ExpectedSha256 = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmFlash
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
if ([string]::IsNullOrWhiteSpace($FirmwarePath)) {
    $FirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_kernel\build_safe_boot\esp32s31_kernel.bin"
}
if (-not (Test-Path $FirmwarePath)) {
    throw "Firmware binary not found: $FirmwarePath"
}

$FACTORY_OFFSET    = 0x00010000
$FACTORY_MAX_SIZE  = 0x00180000
$MDL_STORE_OFFSET  = 0x00190000
$SECTOR_SIZE       = 0x1000

$fi = Get-Item $FirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    throw "Firmware size $binSize bytes violates factory partition limit ($FACTORY_MAX_SIZE bytes)."
}

$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$writeEnd  = $FACTORY_OFFSET + $binSize
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    throw ("SAFETY ABORT: erase end 0x{0:X} overlaps mdl_store at 0x{1:X}!" -f $eraseEnd, $MDL_STORE_OFFSET)
}

$actualSha = (Get-FileHash -Algorithm SHA256 -Path $FirmwarePath).Hash.ToLowerInvariant()
if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    if ($actualSha -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
        throw "SHA256 mismatch! expected=$ExpectedSha256 actual=$actualSha"
    }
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

Write-Host "=== K5.5 Guarded Factory-Only Flash Plan ==="
Write-Host ("Firmware    : {0}" -f $FirmwarePath)
Write-Host ("Size        : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256      : {0}" -f $actualSha)
Write-Host ("Write Range : 0x{0:X8} .. 0x{1:X8}" -f $FACTORY_OFFSET, $writeEnd)
Write-Host ("Erase Range : 0x{0:X8} .. 0x{1:X8} ({2} sectors x 4 KiB)" -f $FACTORY_OFFSET, $eraseEnd, ($eraseSize / $SECTOR_SIZE))
Write-Host ("Gap to store: {0} bytes untouched before mdl_store (0x{1:X8})" -f ($MDL_STORE_OFFSET - $eraseEnd), $MDL_STORE_OFFSET)
Write-Host ("Protected   : bootloader(0x2000), partition-table(0x8000), nvs(0x9000), phy_init(0xF000), mdl_store(0x190000..0x1D0000)")
Write-Host ""
Write-Host ("FLASH  CMD  : {0} {1}" -f $PythonExe, ($flashArgs -join " "))
Write-Host ("VERIFY CMD  : {0} {1}" -f $PythonExe, ($verifyArgs -join " "))

if (-not $ConfirmFlash) {
    Write-Host ""
    Write-Host "[DRY-RUN ONLY] Pass -ConfirmFlash AFTER completing backup_flash.ps1 and obtaining flash authorization."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    throw "Python executable not found: $PythonExe"
}

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    throw "esptool write-flash failed (exit $LASTEXITCODE)"
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    throw "esptool verify-flash failed (exit $LASTEXITCODE)"
}

Write-Host "Factory-only flash + verify-flash PASSED. mdl_store (0x190000) was NOT touched."
