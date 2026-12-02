# run_selftest.ps1 - the openTPU bring-up on Windows: program the card, then walk the selftest.
#
#   .\run_selftest.ps1                  # steps 4-7: rescan, devices, selftest
#   .\run_selftest.ps1 -FromProgram     # also program the bitstream first (step 3)
#   .\run_selftest.ps1 -Model qwen3     # also the model-level check (needs models\Qwen3-0.6B)
#   .\run_selftest.ps1 -Python C:\Python312\python.exe
#
# What it does, in order:
#   1. the Python environment (numpy; the repository root importable)
#   2. the driver package installed           (scripts\install_driver.ps1 -Check)
#   3. JTAG-load the bitstream                (only with -FromProgram)
#   4. restart the PCIe device so the driver binds
#   5. python -m otpuwin devices              (the \user, \h2c_0, \c2h_0 nodes exist)
#   6. python -m otpuwin selftest            (the staged check: link, config, calib, scrub, regs,
#                                             addr, pattern, bandwidth, kernel, vops, stream, ecc)
#
# Steps 1-2 are skipped when -Quick: only the hardware steps run.
param(
  [switch] $FromProgram,
  [switch] $Quick,
  [switch] $Model,
  [string] $Bit,
  [string] $Python,
  [int]    $Device = 0
)

$ErrorActionPreference = "Stop"
$here = $PSScriptRoot
function Say($m) { Write-Host "== $m" -ForegroundColor Cyan }
function Die($m) { Write-Host "ERROR: $m" -ForegroundColor Red; exit 1 }

# ------------------------------------------------------------------ the interpreter
if (-not $Python) {
  $cands = @(
    "$here\..\.venv\Scripts\python.exe",
    "$here\..\..\.venv\Scripts\python.exe",
    "$env:LOCALAPPDATA\openTPU\.venv\Scripts\python.exe",
    "python"
  )
  $Python = $cands | Where-Object { $_ -eq "python" -or (Test-Path $_) } | Select-Object -First 1
}
if (-not $Python) { Die "no Python found; pass -Python <path>" }
Say "Python: $Python"
& $Python -c "import sys; assert sys.version_info >= (3,10), 'need Python 3.10+'; print(' ', sys.version)"
if ($LASTEXITCODE -ne 0) { Die "Python 3.10+ required" }

# opentpu-win lives in win_test\, the package it needs in the repository root
$env:PYTHONPATH = (Resolve-Path "$here\..").Path
$otpu = @("-m", "otpuwin")   # python -m otpuwin <tool>

# ------------------------------------------------------------------ 1. numpy
if (-not $Quick) {
  Say "checking numpy"
  & $Python -c "import numpy; print('  numpy', numpy.__version__)"
  if ($LASTEXITCODE -ne 0) {
    Die "numpy missing:  & `"$Python -m pip install numpy`"   (and 'textual' for otpu-chat)"
  }
}

# ------------------------------------------------------------------ 2. driver
if (-not $Quick) {
  Say "checking the XDMA driver"
  & powershell -NoProfile -ExecutionPolicy Bypass -File "$here\install_driver.ps1" -Check
  $drvRc = $LASTEXITCODE
  if ($drvRc -ne 0) {
    Write-Host "The driver is not ready. On a lab host:" -ForegroundColor Yellow
    Write-Host "  1) .\install_driver.ps1 -TestSign    (enables test mode; needs a reboot)"
    Write-Host "  2) reboot, then .\install_driver.ps1"
    Write-Host "  3) program the card, then rescan"
    exit $drvRc
  }
}

# ------------------------------------------------------------------ 3. program
if ($FromProgram) {
  Say "programming the bitstream over JTAG"
  $a = @("-NoProfile", "-ExecutionPolicy", "Bypass", "-File", "$here\program_bit.ps1")
  if ($Bit) { $a += @("-Bit", $Bit) }
  & powershell @a
  if ($LASTEXITCODE -ne 0) { Die "JTAG programming failed" }
}

# ------------------------------------------------------------------ 4. rescan
Say "restarting the card's PCIe device (the driver binds at enumeration)"
& powershell -NoProfile -ExecutionPolicy Bypass -File "$here\rescan_pcie.ps1"
$rc = $LASTEXITCODE
if ($rc -eq 1) {
  Die "the card did not come back on the PCIe bus. JTAG-cable the card, then rescan again; if it"
  Die "stays away, .\rescan_pcie.ps1 -Reboot. (A card that was off the bus long enough for the"
  Die "upstream port to drop the link needs the reboot, not the device restart.)"
}
if ($rc -eq 2) { Say "no XDMA device to restart yet (fine if the card was never programmed)" }

# ------------------------------------------------------------------ 5. nodes
Say "the driver's device nodes"
& $Python @otpuwin devices
if ($LASTEXITCODE -ne 0) {
  Die "no XDMA device nodes. Device Manager -> 'Xilinx Drivers' -> 'Xilinx DMA' should be there;"
  Die "if the card is absent entirely, the bitstream is not loaded (.\program_bit.ps1) or the slot"
  Die "is not a Gen2 x8 slot."
}

# ------------------------------------------------------------------ 6. selftest
Say "otpu-selftest (the staged bring-up; each stage needs the previous one)"
$a = @("-m", "otpuwin", "selftest")
if ($Model) { $a += @("--model", $Model) }
& $Python @a
$rc = $LASTEXITCODE

Say "selftest exit code $rc"
if ($rc -eq 0) {
  Say "the card passes bring-up."
  Write-Host "Next:  & `"$Python`" -m otpuwin smi                 (bitstream, link, DDR3, ECC)"
  Write-Host "       & `"$Python`" -m otpuwin diag                (every check, a works/does-not matrix)"
  Write-Host "       & `"$Python`" -m otpuwin chat --model qwen3    (a model on the card)"
} else {
  Write-Host "bring-up stopped at the first failing stage. Read the hint it printed; the usual"
  Write-Host "first failures are: no \user node (driver), STATUS CALIB0/1 low (DDR3 calibration or"
  Write-Host "memory voltage), a slow DMA stage (PCIe link not at the card's Gen2 x8)."
}
exit $rc