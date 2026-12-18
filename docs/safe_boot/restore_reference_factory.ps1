<#
.SYNOPSIS
    K5.5 One-Step Restore Script for Original Reference Firmware (`esp32s31_mdl.bin`).

.DESCRIPTION
    Restores the factory partition (0x10000) to the untouched reference `esp32s31_mdl.bin`
    (or an explicit `factory_0x10000.bin` backup), verifies the written bytes with
    `esptool verify-flash`, and leaves NVS (0x9000) and `mdl_store` (0x190000) untouched
    so the original LVGL SpringBoard and persisted user apps resume immediately.

    Requires explicit `-ConfirmRestore` switch; without it runs dry-run validation only.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$ReferenceFirmwarePath = "",
    [string]$ExpectedSha256 = "",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmRestore
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
if ([string]::IsNullOrWhiteSpace($ReferenceFirmwarePath)) {
    $ReferenceFirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\esp32s31_mdl.bin"
}
if (-not (Test-Path $ReferenceFirmwarePath)) {
    throw "Reference firmware not found: $ReferenceFirmwarePath"
}

$FACTORY_OFFSET   = 0x00010000
$FACTORY_MAX_SIZE = 0x00180000
$MDL_STORE_OFFSET = 0x00190000
$SECTOR_SIZE      = 0x1000

$fi = Get-Item $ReferenceFirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    throw "Reference firmware size $binSize exceeds factory partition ($FACTORY_MAX_SIZE bytes)."
}
$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    throw ("SAFETY ABORT: erase end 0x{0:X} overlaps mdl_store at 0x{1:X}!" -f $eraseEnd, $MDL_STORE_OFFSET)
}

$actualSha = (Get-FileHash -Algorithm SHA256 -Path $ReferenceFirmwarePath).Hash.ToLowerInvariant()
if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    if ($actualSha -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
        throw "Reference SHA256 mismatch! expected=$ExpectedSha256 actual=$actualSha"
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

Write-Host "=== K5.5 Original Reference Firmware Restore Plan ==="
Write-Host ("Reference   : {0}" -f $ReferenceFirmwarePath)
Write-Host ("Size        : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256      : {0}" -f $actualSha)
Write-Host ("Erase Range : 0x{0:X8} .. 0x{1:X8} ({2} sectors x 4 KiB)" -f $FACTORY_OFFSET, $eraseEnd, ($eraseSize / $SECTOR_SIZE))
Write-Host ("mdl_store   : 0x190000 .. 0x1D0000 (UNTOUCHED)")
Write-Host ""
Write-Host ("RESTORE CMD : {0} {1}" -f $PythonExe, ($flashArgs -join " "))
Write-Host ("VERIFY  CMD : {0} {1}" -f $PythonExe, ($verifyArgs -join " "))

if (-not $ConfirmRestore) {
    Write-Host ""
    Write-Host "[DRY-RUN ONLY] Pass -ConfirmRestore to restore factory partition to reference firmware."
    exit 0
}

if (-not (Test-Path $PythonExe)) {
    throw "Python executable not found: $PythonExe"
}

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    throw "esptool restore write-flash failed (exit $LASTEXITCODE)"
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    throw "esptool restore verify-flash failed (exit $LASTEXITCODE)"
}

Write-Host "Restore + verify-flash PASSED. Original esp32s31_mdl firmware is active."
