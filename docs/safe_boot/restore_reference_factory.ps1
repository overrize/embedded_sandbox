<#
.SYNOPSIS
    K5.6-D Hardened Factory Restore Script (supports live backup factory_0x10000.bin OR reference esp32s31_mdl.bin).

.DESCRIPTION
    Restores the factory partition (0x10000) from either:
      - `-BackupManifestPath`: uses the exact `factory_0x10000.bin` captured during
        `backup_flash.ps1` (verifies SHA256 and target device MAC match first!), OR
      - `-ReferenceFirmwarePath`: uses the local untouched `esp32s31_mdl.bin` reference.

    After `write-flash` + `verify-flash`, when `-VerifyPostRestore` is passed, opens
    COM7 read-only (`json`) to verify restored firmware identity and persisted user apps.
    Default mode is DRY-RUN (zero serial access); live execution requires `-ConfirmRestore`.
#>
[CmdletBinding()]
param(
    [string]$Port = "COM7",
    [int]$Baud = 460800,
    [string]$BackupManifestPath = "",
    [string]$ReferenceFirmwarePath = "",
    [string]$ExpectedSha256 = "",
    [string]$ExpectModules = "app_handwrite,app_rgb_lab,smart_pad",
    [string]$PythonExe = "C:\esp-tools\python_env\idf6.1_py3.12_env\Scripts\python.exe",
    [switch]$ConfirmRestore,
    [switch]$VerifyPostRestore
)

$ErrorActionPreference = "Stop"

$repoRoot = Resolve-Path (Join-Path $PSScriptRoot "..\..")
$expectedMac = ""
$sourceKind = "reference_build"

if (-not [string]::IsNullOrWhiteSpace($BackupManifestPath)) {
    if (-not (Test-Path $BackupManifestPath)) {
        Write-Error "Backup manifest not found: $BackupManifestPath"
        exit 1
    }
    $bm = Get-Content -Path $BackupManifestPath -Raw | ConvertFrom-Json
    $bmDir = Split-Path -Parent (Resolve-Path $BackupManifestPath)
    $facReg = $bm.regions | Where-Object { $_.name -eq "factory" } | Select-Object -First 1
    if ($null -eq $facReg) {
        Write-Error "Backup manifest has no 'factory' region entry!"
        exit 2
    }
    $ReferenceFirmwarePath = Join-Path $bmDir $facReg.file
    $ExpectedSha256 = $facReg.sha256
    if ($bm.device_identity -and $bm.device_identity.mac) {
        $expectedMac = $bm.device_identity.mac.ToLowerInvariant()
    }
    $sourceKind = "verified_live_backup"
} elseif ([string]::IsNullOrWhiteSpace($ReferenceFirmwarePath)) {
    $ReferenceFirmwarePath = Join-Path $repoRoot "mdl\tests\hil\esp32s31_mdl\build\esp32s31_mdl.bin"
}

if (-not (Test-Path $ReferenceFirmwarePath)) {
    Write-Error "Restore firmware binary not found: $ReferenceFirmwarePath"
    exit 3
}

$FACTORY_OFFSET   = 0x00010000
$FACTORY_MAX_SIZE = 0x00180000
$MDL_STORE_OFFSET = 0x00190000
$SECTOR_SIZE      = 0x1000

$fi = Get-Item $ReferenceFirmwarePath
$binSize = [int64]$fi.Length
if ($binSize -le 0 -or $binSize -gt $FACTORY_MAX_SIZE) {
    Write-Error "Restore image size $binSize bytes exceeds factory partition limit ($FACTORY_MAX_SIZE bytes)."
    exit 4
}
$eraseSize = [int64](([math]::Ceiling($binSize / [double]$SECTOR_SIZE)) * $SECTOR_SIZE)
$eraseEnd  = $FACTORY_OFFSET + $eraseSize
if ($eraseEnd -gt $MDL_STORE_OFFSET) {
    Write-Error ("SAFETY ABORT: erase end 0x{0:X} overlaps mdl_store at 0x{1:X}!" -f $eraseEnd, $MDL_STORE_OFFSET)
    exit 5
}

$actualSha = (Get-FileHash -Algorithm SHA256 -Path $ReferenceFirmwarePath).Hash.ToLowerInvariant()
if (-not [string]::IsNullOrWhiteSpace($ExpectedSha256)) {
    if ($actualSha -ne $ExpectedSha256.Trim().ToLowerInvariant()) {
        Write-Error "SAFETY ABORT: restore image SHA256 mismatch! expected=$ExpectedSha256 actual=$actualSha"
        exit 6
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

Write-Host "=== K5.6-D Factory Restore Plan ==="
Write-Host ("Source Kind : {0}" -f $sourceKind)
Write-Host ("Image       : {0}" -f $ReferenceFirmwarePath)
Write-Host ("Size        : {0} bytes ({1:N2} KiB)" -f $binSize, ($binSize / 1024.0))
Write-Host ("SHA256      : {0}" -f $actualSha)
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
    Write-Error "Python executable not found: $PythonExe"
    exit 7
}

if (-not [string]::IsNullOrWhiteSpace($expectedMac)) {
    $macArgs = @("-m", "esptool", "--chip", "esp32s31", "-p", $Port, "-b", "$Baud", "--before", "default-reset", "--after", "no-reset", "--no-stub", "read-mac")
    $macOut = (& $PythonExe @macArgs 2>&1 | Out-String)
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Target chip identity check failed (exit $LASTEXITCODE):`n$macOut"
        exit 8
    }
    $m = [regex]::Match($macOut, "MAC:\s*([0-9a-fA-F:]{17})")
    if (-not $m.Success -or $m.Groups[1].Value.ToLowerInvariant() -ne $expectedMac) {
        Write-Error "SAFETY ABORT: target MAC mismatch! backup=$expectedMac actual=$($m.Groups[1].Value)"
        exit 9
    }
    Write-Host "[DEVICE GATE OK] Target ESP32-S31 MAC matches backup ($expectedMac)."
}

& $PythonExe @flashArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "esptool restore write-flash failed (exit $LASTEXITCODE)"
    exit 10
}

& $PythonExe @verifyArgs
if ($LASTEXITCODE -ne 0) {
    Write-Error "esptool restore verify-flash failed (exit $LASTEXITCODE)"
    exit 11
}

if ($VerifyPostRestore) {
    Write-Host "[POST-RESTORE] Probing restored firmware identity & user apps via read-only 'json'..."
    $pyCheck = @"
import json, sys, time, serial
port, expect_csv = sys.argv[1], sys.argv[2]
expect = [x.strip() for x in expect_csv.split(',') if x.strip()]
time.sleep(2.5)
with serial.Serial(port, 921600, timeout=1.5) as ser:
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
print('ERROR: timed out waiting for restored firmware JSON reply', file=sys.stderr)
sys.exit(4)
"@
    & $PythonExe -c $pyCheck $Port $ExpectModules
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Post-restore verification FAILED (exit $LASTEXITCODE)!"
        exit 12
    }
}

Write-Host "[RESTORE VERIFIED] Factory partition restored + verified cleanly."
exit 0
