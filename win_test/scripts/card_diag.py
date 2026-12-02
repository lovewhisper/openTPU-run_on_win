#!/usr/bin/env python
"""One command that says whether the card, the link, or the driver is at fault.

Builds on what the 1359 investigation of 2026-11-07 established, and checks the same things in
the same order, so a failure points at one layer instead of "something DMA":

  0 environment  driver version/date, VBS/HVCI, PCIe ASPM -- the three settings that decide
                  how much the OS sits between the driver and the card
  1 identity     ID, VERSION, REGMAP, CAPS, core clock, build id: is the bitstream the card
                  is running the one this host expects?
  2 registers    thousands of reads: do they stay put, and does the register path ever fail?
  3 DMA read     the error rate, reported as "1 IRP in N" -- the metric to watch over time
  4 DMA write    --write only: backup, write, verify, restore, so it cannot leave data behind
  5 verdict      what the numbers mean, and what to do about it

Read-only by default. `--write` adds the one destructive stage, which saves and restores.

    python win_test/scripts/card_diag.py
    python win_test/scripts/card_diag.py --seconds 60 --write
    python win_test/scripts/card_diag.py --dev 0 --json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "win_test"))

import numpy as np                                          # noqa: E402

from otpuwin import transport as T                          # noqa: E402

# ------------------------------------------------------------------ registers (opentpu/host/regs.py)
R = {"ID": 0x00, "VERSION": 0x04, "STATUS": 0x0C, "REGMAP": 0x3C, "CAPS": 0x40,
     "CORE_KHZ": 0x44, "BUILD_ID": 0x48, "TEMP": 0x4C, "DDR_MTS": 0x54}
ST = {"HALTED": 1, "ERROR": 2, "LOADING": 4, "WR_IDLE": 8, "AXI_ERR": 16}
COUNTERS = [0x24, 0x28, 0x2C, 0x30, 0x34, 0x38, 0x1C, 0x20, 0x18]

results: list[tuple[str, str, str]] = []        # (level, name, detail)


def say(level: str, name: str, detail: str = "") -> None:
    results.append((level, name, detail))
    mark = {"OK": "  ok  ", "WARN": " warn ", "FAIL": " FAIL ", "INFO": " info "}[level]
    print(f"[{mark}] {name}" + (f"\n          {detail}" if detail else ""))


def head(title: str) -> None:
    print(f"\n=== {title} " + "=" * max(0, 62 - len(title)))


# ------------------------------------------------------------------ 0 environment
PS = r"""
$ErrorActionPreference='SilentlyContinue'
$d = Get-PnpDevice -PresentOnly | Where-Object { $_.FriendlyName -match 'Xilinx|XDMA' } | Select-Object -First 1
if ($d) {
  "DRIVER="    + (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_DriverVersion).Data
  "DRIVERDATE="+ (Get-PnpDeviceProperty -InstanceId $d.InstanceId -KeyName DEVPKEY_Device_DriverDate).Data
  "STATUS="    + $d.Status
}
$dg = Get-CimInstance -ClassName Win32_DeviceGuard -Namespace root\Microsoft\Windows\DeviceGuard
"VBS="  + $dg.VirtualizationBasedSecurityStatus
"HVCI=" + ($dg.SecurityServicesRunning -contains 2)
$p = powercfg /query SCHEME_CURRENT SUB_PCIEXPRESS
$line = ($p | Select-String '(\u5f53\u524d\u4ea4\u6d41|Current AC)').Line
if ($line -match '0x([0-9a-fA-F]+)') { "ASPM=" + $matches[1] }
"""


def environment() -> dict:
    head("0. environment")
    info: dict = {}
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", PS],
                             capture_output=True, timeout=60).stdout.decode("utf-8", "replace")
        for line in out.splitlines():
            if "=" in line:
                k, _, v = line.strip().partition("=")
                info[k.strip()] = v.strip()
    except Exception as e:
        say("WARN", "could not read the environment", str(e))
        return info

    drv = info.get("DRIVER", "?")
    date = info.get("DRIVERDATE", "?")          # comes back as the OS locale spells it
    year = next((int(t) for t in re.findall(r"\b(?:19|20)\d\d\b", date)), 0)
    stale = 0 < year < 2022
    if drv == "?":
        say("WARN", "no Xilinx/XDMA device found in the PnP tree")
    else:
        say("WARN" if stale else "OK", f"XDMA driver {drv} ({date})",
             f"this driver is {2026 - year} years old and is the layer that returns 1359. A "
             "newer XDMA release is the one change that removes the retries instead of hiding "
             "them -- worth trying before blaming the board."
             if stale else "version looks recent")

    vbs, hvci = info.get("VBS", "?"), info.get("HVCI", "?")
    on = hvci.lower() == "true"
    say("INFO", f"VBS={vbs}  HVCI={hvci}",
        "HVCI puts an IOMMU translation in front of every DMA. Fine, but it is one more layer "
        "the driver has to be correct against -- worth remembering if the retry rate rises."
        if on else "no hypervisor-enforced DMA translation in play")

    raw = info.get("ASPM", "")
    try:
        aspm = int(raw, 16)                     # powercfg prints the index as 0xNNNNNNNN
    except ValueError:
        aspm = -1
    say("WARN" if aspm >= 1 else "INFO", f"PCIe ASPM index = {aspm if aspm >= 0 else raw!r}",
        "the link drops to L1 when idle. It did not cause the failures measured on this board "
        "(they occur at 0.05 ms spacing, not after idle), but it is the first thing to turn off "
        "if errors ever cluster after an idle period." if aspm >= 1 else "")
    return info


# ------------------------------------------------------------------ 1 identity
def identity(t) -> dict:
    head("1. identity")
    vals = {}
    for name, off in R.items():
        try:
            vals[name] = t.reg_read(off)
        except Exception as e:
            say("FAIL", f"register {name} unreadable", str(e))
            return vals
    ident = vals["ID"]
    say("OK" if ident == 0x4F545055 else "FAIL", f"ID = 0x{ident:08x}" +
        ("  (\"OTPU\")" if ident == 0x4F545055 else "  -- not an openTPU bitstream"))
    say("OK" if vals["REGMAP"] >= 2 else "WARN", f"regmap v{vals['REGMAP']}",
        "" if vals["REGMAP"] >= 2 else "a v1 map has neither the counters nor the temperature")
    caps = vals["CAPS"]
    say("INFO", f"CAPS = 0x{caps:08x}",
        "  ".join(f"{k}" for k, bit in (("DDR", 8), ("ACT", 1 << 24), ("ARGS", 1 << 25),
                                        ("HOSTCAL", 1 << 27), ("GEN", 1 << 30))
                  if caps & bit) or "no optional features")
    # XADC 12-bit die temperature (regs.temp_c, UG480), valid bit 31
    tp = vals["TEMP"]
    temp = ((tp & 0xFFF) * 503.975 / 4096 - 273.15) if tp & (1 << 31) else None
    build = vals["BUILD_ID"]
    say("OK" if temp is not None and temp < 85 else ("WARN" if temp is not None else "INFO"),
        f"core = {vals['CORE_KHZ']/1000:.2f} MHz   DDR3-{vals['DDR_MTS']}   "
        f"die {temp:.1f} °C" if temp is not None else
        f"core = {vals['CORE_KHZ']/1000:.2f} MHz   DDR3-{vals['DDR_MTS']}   die n/a",
        "hot: check airflow before running long jobs" if temp is not None and temp >= 85 else "")
    say("INFO", f"build_id = {build:#010x}",
        "0 means the bitstream was built without one (the default in boards/*/Makefile); not "
        "a fault, just unsourced -- you cannot tell two bitstreams apart by this card alone."
        if build == 0 else "")
    st = vals["STATUS"]
    flags = [k for k, b in ST.items() if st & b]
    bad = any(st & ST[k] for k in ("ERROR", "AXI_ERR", "HALTED"))
    say("FAIL" if bad else "OK", f"STATUS = 0x{st:04x}  [{', '.join(flags) or 'idle'}]",
        "the card is reporting a fault of its own -- that is a hardware/RTL problem, not the "
        "host driver" if bad else "")
    return vals


# ------------------------------------------------------------------ 2 register stability
def registers(t, n: int = 4000) -> dict:
    head(f"2. register stability ({n:,} reads)")
    errs: dict[str, int] = {}
    seen: dict[int, set] = {off: set() for off in R.values()}
    t0 = time.time()
    for i in range(n):
        off = COUNTERS[i % len(COUNTERS)]
        try:
            t.reg_read(off)
            for k, o in R.items():
                if k in ("TEMP", "STATUS"):
                    continue
                seen[o].add(t.reg_read(o))
        except Exception as e:
            key = f"{type(e).__name__}: {str(e)[:70]}"
            errs[key] = errs.get(key, 0) + 1
    dt = time.time() - t0
    if errs:
        say("FAIL", f"{sum(errs.values())} register read failures in {n:,}", "; ".join(errs))
    else:
        say("OK", f"{n:,} register reads, no failures ({n/dt:,.0f}/s)")
    volatile = {hex(o): len(v) for o, v in seen.items() if len(v) > 1}
    say("OK" if not volatile else "WARN",
        "identity registers are stable" if not volatile
        else f"these changed while read: {volatile}",
        "" if not volatile else "expected only for counters; an ID that moves means a "
                                "misaligned read or a bus problem")
    return errs


# ------------------------------------------------------------------ 3 DMA read
def dma_read(t, seconds: float) -> dict:
    head(f"3. DMA read ({seconds:.0f}s, 64 B and 4 KiB)")
    out = {}
    for size, span, label in ((64, 64 << 20, "64 B"), (4096, 64 << 20, "4 KiB")):
        n = errs = 0
        before = T.retry_stats()
        first: list[str] = []
        t0 = time.time()
        while time.time() - t0 < seconds:
            off = (int.from_bytes(os.urandom(4), "little") % (span - size)) & ~63
            n += 1
            try:
                t.mem_read(1, off, size)
            except Exception as e:
                errs += 1
                if len(first) < 2:
                    first.append(str(e)[:100])
        retries = T.retry_stats() - before
        out[label] = {"tries": n, "errors": errs, "retries": retries}
        rate = f"1 IRP in {n/retries:,.0f}" if retries else "none"
        if errs:
            say("FAIL", f"{label}: {errs} failures reached the caller in {n:,} transfers",
                "; ".join(first))
        elif retries:
            say("WARN", f"{label}: {n:,} transfers clean, {retries} needed a retry ({rate})",
                "this is the driver dropping IRPs, not the card. Bounded and harmless at this "
                "rate; watch it, and read the verdict below for what to do if it climbs.")
        else:
            say("OK", f"{label}: {n:,} transfers, no errors, no retries", f"{rate}")
    return out


# ------------------------------------------------------------------ 4 DMA write
def dma_write(t, cycles: int = 2000) -> dict:
    head(f"4. DMA write ({cycles:,} cycles: write, read back, compare)")
    say("INFO", "probing 508 MiB logical (ch1 offset 254 MiB), saved and restored")
    OFF, LEN = 0x0FE0_0000, 4096
    orig = t.mem_read(1, OFF, LEN).copy()
    tried = mism = 0
    retries_at_start = T.retry_stats()
    try:
        for k in range(cycles):
            pat = np.frombuffer((f"card-diag-{k:07d}-".encode() * 400)[:LEN], np.uint8)
            tried += 1
            t.mem_write(1, OFF, pat)
            if not np.array_equal(t.mem_read(1, OFF, LEN), pat):
                mism += 1
    except Exception as e:
        say("FAIL", "write path raised", str(e)[:140])
    finally:
        try:
            t.mem_write(1, OFF, orig)
            restored = np.array_equal(t.mem_read(1, OFF, LEN), orig)
        except Exception as e:
            restored = False
            say("FAIL", "could not restore the probed region", str(e)[:140])
    got = tried
    say("INFO", f"internal retries during the write test: {T.retry_stats() - retries_at_start}")
    if not mism:
        say("OK", f"{got:,} write+readback cycles, every byte matched")
    else:
        say("FAIL", f"{mism} of {got:,} write+readback cycles did not match",
            "data corruption, not a dropped IRP -- this is the serious class of failure")
    say("OK" if restored else "FAIL", "probe region restored" if restored else "REGION NOT RESTORED",
        f"ch1 offset 0x{OFF:08x}, {LEN} bytes" if restored else "re-write this region by hand")
    return {"cycles": got, "mismatches": mism, "restored": restored}


# ------------------------------------------------------------------ 5 verdict
def verdict(env: dict, ident: dict, dmaread: dict, dmawrite: dict | None) -> None:
    head("5. verdict")
    total_tries = sum(v["tries"] for v in dmaread.values())
    total_retries = sum(v["retries"] for v in dmaread.values())
    total_errors = sum(v["errors"] for v in dmaread.values())
    card_fault = bool(ident) and any(ident["STATUS"] & ST[k] for k in ("ERROR", "AXI_ERR", "HALTED"))

    if card_fault:
        print("  The card reports its own fault (STATUS ERROR/AXI_ERR/HALTED). That is above the")
        print("  driver: check the bitstream, the DDR calibration, and the board's power/thermal.")
    elif total_errors:
        print("  Transfers still fail after the built-in retry. That is no longer the benign")
        print("  driver drop: capture the exact message and the card's STATUS at that moment")
        print("  before anything else.")
    elif dmawrite and dmawrite["mismatches"]:
        print("  Silent data corruption on write+readback. Stop using the card for results;")
        print("  this is the failure class that produces wrong answers instead of errors.")
    elif total_retries:
        r = total_tries / total_retries
        print(f"  Card is healthy: STATUS clean, no transfer failed the caller, and the only")
        print(f"  anomaly is {total_retries} dropped IRP(s) in {total_tries:,} (1 in {r:,.0f}),")
        print( "  each recovered by one retry. This is the XDMA driver, not the board.")
        print(f"  If that ratio drops below ~1 in 1,000, in this order: update the XDMA driver")
        print( "  (17.48 is from 2018), turn ASPM off, then repeat with HVCI off to tell the")
        print( "  IOMMU apart from the driver.")
    else:
        print("  Clean run: no failures, no retries. Nothing to chase on this path.")

    print(f"\n  {len(results)} checks: "
          f"{sum(1 for l, _, _ in results if l == 'OK')} ok, "
          f"{sum(1 for l, _, _ in results if l == 'WARN')} warn, "
          f"{sum(1 for l, _, _ in results if l == 'FAIL')} fail")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dev", default="0")
    ap.add_argument("--seconds", type=float, default=20.0, help="DMA time per transfer size")
    ap.add_argument("--write", action="store_true", help="also test the write path (save/restore)")
    ap.add_argument("--json", action="store_true", help="machine-readable summary at the end")
    a = ap.parse_args()

    env = environment()
    try:
        t = T.WinXdmaTransport(dev=a.dev, dma=True)
    except Exception as e:
        say("FAIL", "cannot open the card", f"{type(e).__name__}: {e}")
        print("\n  Check: is the XDMA device present in Device Manager, and is another process")
        print("  (otpu-server, otpu-chat, otpu-smi with DMA) holding it?")
        return 2
    try:
        ident = identity(t)
        registers(t)
        dr = dma_read(t, a.seconds)
        dw = dma_write(t) if a.write else None
        verdict(env, ident, dr, dw)
    finally:
        t.close()

    if a.json:
        print(json.dumps({"environment": env,
                          "identity": {k: v for k, v in ident.items()},
                          "dma_read": dr, "dma_write": dw,
                          "retries_total": T.retry_stats(),
                          "checks": [{"level": l, "name": n, "detail": d}
                                     for l, n, d in results]}, indent=2))
    return 0 if not any(l == "FAIL" for l, _, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
