# rescan_pcie.ps1 - make Windows re-enumerate the card's PCIe device after a JTAG load.
#
#   .\rescan_pcie.ps1            # restart the XDMA device (needs administrator)
#   .\rescan_pcie.ps1 -Reboot    # just reboot the host, the sure way
#
# Why this is needed: JTAG-loading a bitstream replaces the card's function, so it leaves the PCIe
# bus. The XDMA driver binds at enumeration, so until the device is restarted (or the host
# rebooted) no \\user, \\h2c_0, \c2h_0 node exists and every tool reports "no XDMA device". This is
# the Windows counterpart of the Linux build's `sudo otpu-setup --rescan`.
#
# If the upstream port's link never comes back (the card was gone long enough for the port to
# drop it), retry: disable/enable the upstream PCI bridge, or reboot. -Retries does that.
param(
  [switch] $Reboot,
  [int]    $Retries = 3,
  [int]    $WaitSec = 5,
  [string] $DeviceNameLike = "Xilinx DMA*"
)

$ErrorActionPreference = "Stop"
function Say($m) { Write-Host "== $m" -ForegroundColor Cyan }

$isAdmin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
           ).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
  Write-Host "ERROR: needs administrator (right-click PowerShell -> Run as administrator, or"
  Write-Host "       run:  Start-Process powershell -Verb RunAs -ArgumentList '-File','$PSCommandPath','-Retries','$Retries'"
  exit 1
}

if ($Reboot) {
  Say "rebooting the host (the driver binds at enumeration)"
  Restart-Computer -Force
  exit 0
}

function Get-XdmaDevice {
  # The XDMA function shows up as a "Xilinx DMA" device in the 'Xilinx Drivers' class.
  Get-PnpDevice -PresentOnly:$false -ErrorAction SilentlyContinue |
    Where-Object { $_.FriendlyName -like $DeviceNameLike -or $_.InstanceId -like "PCI\VEN_10EE*" } |
    Select-Object Status, Class, FriendlyName, InstanceId
}

Say "XDMA devices before:"
$before = Get-XdmaDevice
if (-not $before) {
  Write-Host "  none found."
  Write-Host "  If the card was just programmed, that is expected: run again after the link is back,"
  Write-Host "  or use -Reboot."
} else { $before | Format-Table -AutoSize | Out-String | Write-Host }

# pnputil /restart-device is the supported way to re-enumerate one device without devcon.
# -DeviceID is matched against the XDMA endpoints (vendor 10EE) only, never the whole bus.
$ids = @($before | Where-Object { $_.InstanceId -like "PCI\VEN_10EE*" } | ForEach-Object { $_.InstanceId })
if (-not $ids) {
  Say "no PCI\\VEN_10EE device to restart; nothing to do (see above)"
  exit 2
}

for ($i = 1; $i -le $Retries; $i++) {
  Say "restart attempt $i/$Retries"
  foreach ($id in $ids) {
    Write-Host "  $id"
    # pnputil wants the instance id without the "PCI\" prefix's escape handling; pass as-is.
    $out = & pnputil /restart-device "$id" 2>&1
    Write-Host ("  " + ($out | Out-String).Trim())
  }
  Start-Sleep -Seconds $WaitSec
  $now = @(Get-XdmaDevice | Where-Object { $_.Status -eq "OK" })
  if ($now.Count -ge $ids.Count) {
    Say "the device came back"
    Get-XdmaDevice | Format-Table -AutoSize | Out-String | Write-Host
    Say "check the nodes:  ..\win_test\.venv\Scripts\python.exe -m otpuwin devices"
    exit 0
  }
  Write-Host "  not back yet"
}

Write-Host "ERROR: the XDMA device did not come back after $Retries attempts." -ForegroundColor Red
Write-Host "  The card's upstream port may need its link retrained, or the host needs a reboot:"
Write-Host "     .\rescan_pcie.ps1 -Reboot"
exit 1