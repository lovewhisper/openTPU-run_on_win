# program_bit.ps1 - load a bitstream into the openTPU card over JTAG (Windows).
#
#   .\program_bit.ps1                       # build\vivado\otpu.runs\impl_1\otpu_fpga_top_ld.bit
#   .\program_bit.ps1 -Bit path\to\otpu.bit
#   .\program_bit.ps1 -Mcs path\to\otpu.mcs -WriteFlash   # permanent: write the BPI flash
#   .\program_bit.ps1 -Boot                 # configure from the flash (after -WriteFlash)
#   .\program_bit.ps1 -List                # what JTAG sees, no programming
#   .\program_bit.ps1 -Rescan              # after programming: re-enumerate the PCIe bus
#
# JTAG chain: the card puts an Inspur CPLD (IDCODE 0x10931093) ahead of the FPGA, so the scripts
# address the FPGA by name (xc7k480tffg1156) and ignore everything before it. Vivado's hardware
# manager walks the chain for us, which is why this is the default path on Windows; the Linux
# build's openFPGALoader route needs a Platform Cable build with that driver and is not used here.
#
# Vivado: -Vivado <path> or $env:VIVADO. Default: vivado on PATH (Vivado 2023+ is fine; the
# project itself was built with 2026.1, but programming only needs the hw_server).
param(
  [string]   $Bit,
  [string]   $Mcs,
  [string]   $Vivado = $(if ($env:VIVADO) { $env:VIVADO } else { "vivado" }),
  [string]   $FlashPart = $(if ($env:FLASH_PART) { $env:FLASH_PART } else { "mt28gu512aax1e-bpi-x16" }),
  [switch]   $WriteFlash,
  [switch]   $Boot,
  [switch]   $List,
  [switch]   $Rescan,
  [int]      $TimeoutSec = 300
)

$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot          # ...\openTPU-main
if (-not $Bit) {
  # build.tcl writes otpu.bit next to the project; a plain build leaves it in the run directory.
  $cands = @(
    "$root\build\vivado\otpu.bit",
    "$root\build\vivado\otpu.runs\impl_1\otpu_fpga_top_ld.bit",
    "$root\build\vivado\otpu.runs\impl_1\otpu_top.bit"
  )
  $Bit = $cands | Where-Object { Test-Path $_ } | Select-Object -First 1
}
if (-not $Mcs) {
  $cands = @("$root\build\vivado\otpu.mcs", "$root\build\vivado\otpu.runs\impl_1\otpu_fpga_top_ld.mcs")
  $Mcs = $cands | Where-Object { Test-Path $_ } | Select-Object -First 1
}

function Say($m) { Write-Host "== $m" -ForegroundColor Cyan }
function Die($m) { Write-Host "ERROR: $m" -ForegroundColor Red; exit 1 }

if (-not (Get-Command $Vivado -ErrorAction SilentlyContinue) -and -not (Test-Path $Vivado)) {
  Die "Vivado not found ('$Vivado'). Put vivado.bat on PATH, pass -Vivado <path>, or set `$env:VIVADO."
}

# hw_server and cs_server are singletons per session: if a hardware manager of another Vivado
# is already up (the GUI, or a vendor MCP bridge), it owns ports 3121/3042 and this run dies
# with "Error during cs_server initialization: Unable to connect to cs_server" -- which reads
# like a dead cable rather than a version clash. Name it when we can see it.
$vPath = if (Test-Path $Vivado) { $Vivado } else { (Get-Command $Vivado -ErrorAction SilentlyContinue).Source }
$mViv = if ($vPath -match 'Vivado[\\/]([0-9]{4}\.[0-9])') { $Matches[1] } else { "" }
$hws = Get-Process hw_server -ErrorAction SilentlyContinue | Where-Object { $_.Path } |
       Select-Object -First 1
if ($hws) {
  $rViv = if ($hws.Path -match 'Vivado[\\/]([0-9]{4}\.[0-9])') { $Matches[1] } else { "" }
  if ($rViv -and $mViv -and $rViv -ne $mViv) {
    Say "warning: a Vivado $rViv hw_server is already running ($($hws.Path))"
    Say "  this run would use Vivado $mViv; a mixed pair cannot share cs_server and fails with"
    Say "  'Unable to connect to cs_server'. Either pass -Vivado <$rViv install>\bin\vivado.bat,"
    Say "  or close the other hardware manager (and its GUI) first."
  }
}

# ------------------------------------------------------------------ rescan only
if ($Rescan) {
  Say "rescanning the PCIe bus"
  & "$PSScriptRoot\rescan_pcie.ps1"
  exit $LASTEXITCODE
}

# ------------------------------------------------------------------ JTAG tcl
$tcl = Join-Path $env:TEMP ("otpu_prog_" + [guid]::NewGuid().ToString("N") + ".tcl")
try {
  Say "JTAG chain:"
  $lines = @("open_hw_manager", "connect_hw_server", "open_hw_target",
              "puts ""devices: [get_hw_devices]""",
              "set devs [get_hw_devices]",
              "set fpga [lindex [get_hw_devices xc7k480tffg1156] 0]")
  if ($List) {
    # Property names move between Vivado releases: PARAM.FREQUENCY and REGISTER.BOOTSTS.*
    # are 2020.1+ and make a 2019.2 hardware manager abort the whole batch, so a plain
    # listing must not depend on them. catch keeps a missing property from failing the run.
    $lines += @(
      "foreach d `$devs {",
      "  catch { refresh_hw_device `$d }",
      "  set name `$d; catch { set name [get_property NAME `$d] }",
      "  set freq n/a; catch { set freq [get_property PARAM.FREQUENCY `$d] }",
      "  puts ""`$d : `$name : `$freq""",
      "}",
      # where the running image came from (BOOTSTS): 0 = the flash, 1 = JTAG
      "if {`$fpga ne """"} {",
      "  catch { refresh_hw_device `$fpga }",
      "  catch { report_property `$fpga REGISTER.BOOTSTS.* }",
      "}",
      "close_hw_manager")
    Say "listing (no programming)"
  }
  elseif ($WriteFlash) {
    if (-not $Mcs -or -not (Test-Path $Mcs)) { Die "-WriteFlash needs an .mcs (build.tcl writes otpu.mcs); pass -Mcs <file>" }
    $lines += @(
      "if {`$fpga eq """"} { error ""no xc7k480tffg1156 on the JTAG chain"" }",
      "current_hw_device `$fpga",
      "refresh_hw_device `$fpga",
      "set part [lindex [get_cfgmem_parts {$FlashPart}] 0]",
      "if {`$part eq """"} { error ""Vivado has no cfgmem part $FlashPart (set -FlashPart)"" }",
      "create_hw_cfgmem -hw_device `$fpga `$part",
      "set cfg [get_property PROGRAM.HW_CFGMEM `$fpga]",
      "set_property PROGRAM.BPI_RS_PINS {none} `$cfg",
      "set_property PROGRAM.UNUSED_PIN_TERMINATION {pull-none} `$cfg",
      "create_hw_bitstream -hw_device `$fpga [get_property PROGRAM.HW_CFGMEM_BITFILE `$fpga]",
      "program_hw_devices `$fpga",
      "refresh_hw_device `$fpga",
      "set_property PROGRAM.FILES [list {$Mcs}] `$cfg",
      "set_property PROGRAM.ADDRESS_RANGE {use_file} `$cfg",
      "set_property PROGRAM.BLANK_CHECK 0 `$cfg",
      "set_property PROGRAM.ERASE 1 `$cfg",
      "set_property PROGRAM.CFG_PROGRAM 1 `$cfg",
      "set_property PROGRAM.VERIFY 1 `$cfg",
      "set_property PROGRAM.CHECKSUM 0 `$cfg",
      "program_hw_cfgmem `$cfg",
      "close_hw_manager")
    Say "writing the BPI flash from $Mcs (permanent; power-up boots this image)"
  }
  elseif ($Boot) {
    $lines += @(
      "if {`$fpga eq """"} { error ""no xc7k480tffg1156 on the JTAG chain"" }",
      "boot_hw_device [get_property PROGRAM.HW_CFGMEM `$fpga]",
      "close_hw_manager")
    Say "booting from the flash"
  }
  else {
    if (-not $Bit -or -not (Test-Path $Bit)) {
      Die "no bitstream found (looked for otpu.bit / otpu_fpga_top_ld.bit under build\vivado); pass -Bit <file>"
    }
    $lines += @(
      "if {`$fpga eq """"} { error ""no xc7k480tffg1156 on the JTAG chain"" }",
      "current_hw_device `$fpga",
      "set_property PROGRAM.FILE {$Bit} `$fpga",
      "program_hw_devices `$fpga",
      "close_hw_manager")
    Say "programming $Bit"
  }
  Set-Content -Path $tcl -Value ($lines -join "`n") -Encoding ASCII

  # hw_server can be busy; a retry covers the cable being replugged
  $ok = $false
  for ($i = 1; $i -le 3 -and -not $ok; $i++) {
    Write-Host "-- attempt $i"
    & $Vivado -mode batch -nojournal -nolog -notrace -source $tcl
    $ok = ($LASTEXITCODE -eq 0)
    if (-not $ok) { Start-Sleep -Seconds 2 }
  }
  if (-not $ok) { Die "Vivado hardware manager failed (is hw_server running? is the card's JTAG cable plugged?)" }
}
finally {
  Remove-Item $tcl -ErrorAction SilentlyContinue
}

if ($List) { Say "listed the JTAG chain; nothing was programmed"; exit 0 }

Say "programmed."
Say "The card just left the PCIe bus: the host driver sees nothing until it re-enumerates."
Say "Run this now (no reboot needed):  .\rescan_pcie.ps1"
Say "Then:                       ..\win_test\.venv\Scripts\python.exe -m otpuwin devices"