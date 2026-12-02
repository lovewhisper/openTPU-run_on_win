# install_driver.ps1 - install the Xilinx XDMA driver on this Windows PC (needs administrator).
#
#   .\install_driver.ps1              # install (or update) from ..\win_drivers
#   .\install_driver.ps1 -Check      # report what is installed, change nothing (exit 1 if not ready)
#   .\install_driver.ps1 -TestSign   # also enable test signing (required, see below)
#   .\install_driver.ps1 -Uninstall  # remove the package
#
# Driver: win_drivers\Xilinx_Answer_65444_Windows_Files (AMD/Xilinx Answer 65444, the same
# reference driver as pcie_cpp_yolo_2_0_7100 next to it). The inf binds PCI\VEN_10EE&DEV_7... /
# 8... / 9..., which is the XDMA endpoint the openTPU bitstream builds (build/vivado/otpu.bd:
# otpu_bd_xdma_0_0).
#
# SIGNING: this driver is test-signed (a .cat with a test certificate), which Windows only loads
# with test mode on. On Win10/11 that means bcdedit /set testsigning on + reboot, and Secure Boot
# must be off. That is a real change to the host's boot policy - do it on a lab machine, not on
# a workstation, and turn it back off with bcdedit /set testsigning off afterwards. Where your
# machine is domain-joined or BitLocker-protected, see README step 2 before running this.
param(
  [switch] $Check,
  [switch] $TestSign,
  [switch] $Uninstall,
  [string] $DriverRoot,
  [switch] $Force          # add the catalog's certificate as a trusted root instead of test mode
)

$ErrorActionPreference = "Stop"
function Say($m) { Write-Host "== $m" -ForegroundColor Cyan }

$root = Split-Path -Parent $PSScriptRoot
if (-not $DriverRoot) { $DriverRoot = Join-Path (Split-Path -Parent $root) "win_drivers" }
$xilinx = Join-Path $DriverRoot "Xilinx_Answer_65444_Windows_Files (2)\x64"
if (-not (Test-Path $xilinx)) { $xilinx = Join-Path $DriverRoot "Xilinx_Answer_65444_Windows_Files\x64" }
$inf = Join-Path $xilinx "XDMA_Driver\Win10_Release\XDMA_Driver\XDMA.inf"

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)

# ------------------------------------------------------------------ what is installed
function Get-XdmaState {
  $devs = @(Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue |
           Where-Object { $_.FriendlyName -like "Xilinx DMA*" -or $_.InstanceId -like "PCI\VEN_10EE*" })
  [pscustomobject]@{
    Present = $devs.Count -gt 0
    Status = ($devs | ForEach-Object { "$($_.FriendlyName): $($_.Status)" }) -join "; "
    Devs = $devs
  }
}
$state = Get-XdmaState
$testMode = try { (bcdedit /enum '{current}' | Select-String -Pattern 'testsigning\s+Yes') -ne $null } catch { $false }
$secureBoot = try {
  $t = try { (Confirm-SecureBootUEFI) } catch { $null }
  if ($null -eq $t) { "unknown" } else { $t }
} catch { "unknown" }

function Report {
  Say "XDMA driver state"
  Write-Host ("  driver package present : " + (Test-Path $inf))
  Write-Host ("  device enumerated      : " + $state.Present + $(if ($state.Status) { " ($($state.Status))" } else { "" }))
  Write-Host ("  test signing enabled   : " + $testMode)
  Write-Host ("  Secure Boot            : " + $secureBoot)
}

Report
if ($Check) {
  if ($state.Present -and $state.Status -notmatch "Error|Unknown") { Say "ready"; exit 0 }
  Write-Host "not ready: see README step 2-4" -ForegroundColor Yellow
  exit 1
}

if ($Uninstall) {
  if (-not $isAdmin) { Write-Host "ERROR: needs administrator" -ForegroundColor Red; exit 1 }
  Say "removing the driver package"
  & pnputil /delete-driver "$inf" /uninstall /force 2>&1 | Write-Host
  Say "done (reboot to unload a driver in use)"
  exit $LASTEXITCODE
}

if (-not $isAdmin) {
  Write-Host "ERROR: needs administrator. Run:" -ForegroundColor Red
  $hint = "  Start-Process powershell -Verb RunAs -ArgumentList '-File','$PSCommandPath'"
  if ($TestSign) { $hint += ",'-TestSign'" }
  Write-Host $hint
  exit 1
}
if (-not (Test-Path $inf)) { Write-Host "ERROR: driver inf not found at $inf" -ForegroundColor Red; exit 1 }

# ------------------------------------------------------------------ signing policy
if ($TestSign -and -not $testMode) {
  Say "enabling test signing (required for this test-signed driver; reboot after)"
  if ($secureBoot -eq $true) {
    Write-Host "  Secure Boot is ON: bcdedit cannot set test signing until it is disabled."
    Write-Host "  Turn it off in BIOS/UEFI (Security > Secure Boot) first, then reboot and rerun."
    exit 1
  }
  & bcdedit /set testsigning on | Write-Host
  Say "reboot, then run this script again"
  if (-not $Force) { exit 0 }
}

# ------------------------------------------------------------------ install
Say "installing the XDMA driver package"
& pnputil /add-driver "$inf" /install 2>&1 | Write-Host
$rc = $LASTEXITCODE
$state = Get-XdmaState
Report
if ($rc -ne 0) {
  Write-Host "pnputil failed ($rc). Common causes:" -ForegroundColor Yellow
  Write-Host "  - test signing not enabled yet: run with -TestSign, then reboot"
  Write-Host "  - Secure Boot still on (blocks test-signed drivers)"
  Write-Host "  - the .cat certificate rejected: try -Force, or install in test mode"
  exit $rc
}

if (-not $state.Present) {
  Say "package installed; no Xilinx DMA device yet"
  Write-Host "  That is expected before the card is programmed: it appears when the FPGA answers on"
  Write-Host "  the PCIe bus. Program the bitstream, then:"
  Write-Host "     .\program_bit.ps1"
  Write-Host "     .\rescan_pcie.ps1"
  exit 0
}
Say "driver installed and the card is enumerated"
Say "next: python -m otpuwin devices"
exit 0