"""otpu-win: run the openTPU host tools on Windows against the XDMA driver.

    python -m otpuwin selftest [args]      otpu-selftest (staged bring-up)
    python -m otpuwin diag [args]          otpu-diag (every check)
    python -m otpuwin smi                  otpu-smi (the cards' state)
    python -m otpuwin chat [args]          otpu-chat (a model on the card)
    python -m otpuwin memcal [args]        otpu-memcal (DDR3 calibration)
    python -m otpuwin i2c [args]           otpu-i2c (the card's I2C buses)
    python -m otpuwin lens [args]          otpu-lens (hardware trace)
    python -m otpuwin devices              list the XDMA devices and their node paths

Every argument after the tool name goes to the tool unchanged, so `python -m otpuwin selftest
--sim` and `python -m otpuwin diag --dev 0` work as on Linux. `--dev 0` is the default on both
(the first enumerated XDMA card); the tools' Linux default is /dev/xdma0, which the compatibility
layer rewrites.

Import order matters: the shims have to be in sys.modules before opentpu.host binds fcntl and the
device paths, so this module installs them and only then imports the tool.
"""

from __future__ import annotations

import sys
from pathlib import Path

TOOLS = {
    "selftest": ("opentpu.host.selftest", "otpu-selftest"),
    "diag": ("opentpu.host.diag", "otpu-diag"),
    "smi": ("opentpu.host.smi", "otpu-smi"),
    "chat": ("opentpu.host.chat", "otpu-chat"),
    "memcal": ("opentpu.host.memcal", "otpu-memcal"),
    "i2c": ("opentpu.host.i2c", "otpu-i2c"),
    "lens": ("opentpu.host.hwlens", "otpu-lens"),
}

USAGE = __doc__


def _stdio() -> None:
    """Make the tools' output survive the stream it was given.

    A pipe is encoded with the locale's code page (cp936 on a Chinese Windows) instead of the
    console's Unicode API, so any character that code page lacks raises UnicodeEncodeError out
    of print() -- which is how `python -m otpuwin smi` died inside Watch-Command
    ('gbk' codec can't encode '\\u2591'), after the card had been read fine. smi now picks
    drawing characters the stream can carry (opentpu/host/smi.py:glyphs); this is the floor for
    everything else (a model path, an argv entry with an unusual name): a monitor should degrade
    its punctuation, never lose the reading it just took.
    """
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass                    # not a TextIOWrapper: a test harness, a closed stream


def _rewrite_dev(argv: list[str]) -> list[str]:
    """The tools default --dev to /dev/xdma0; on Windows the card is "0" (the same card: the
    first enumerated XDMA device). An explicit --dev is left alone."""
    out = []
    for i, a in enumerate(argv):
        if a.startswith("--dev=") and a == "--dev=/dev/xdma0":
            out.append("--dev=0")
        elif a == "--dev" and i + 1 < len(argv) and argv[i + 1] == "/dev/xdma0":
            out += [a, "0"]
        else:
            out.append(a)
    return out


def main(argv: list[str] | None = None) -> int:
    _stdio()
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(USAGE)
        return 0

    tool, rest = argv[0], _rewrite_dev(argv[1:])

    if tool == "devices":
        return _devices()

    if tool not in TOOLS:
        print(f"otpu-win: unknown tool {tool!r}; one of {', '.join(TOOLS)}, devices", file=sys.stderr)
        return 2

    if "--sim" in rest:
        # The board model runs the RTL through Verilator, and opentpu.rtlsim.run_sim launches it
        # through /bin/sh -c plus a POSIX process group. That toolchain is Linux/macOS: on
        # Windows there is no /bin/sh, so the simulator never starts. Say so plainly instead of
        # letting it surface as a confusing TypeError deep inside the transport.
        print("otpu-win: --sim (the Verilator board model) is not available on Windows.\n"
              "  It needs the Linux RTL toolchain (verilator + a POSIX shell); this Windows port\n"
              "  covers the hardware path only. Use the hardware tools instead:\n"
              "    python -m otpuwin selftest\n"
              "  or run the model on a Linux host (see ../docs/host.md).", file=sys.stderr)
        return 2

    # The repository root (the parent of win_test/) so `import opentpu` works from a checkout
    # without installing the package.
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))

    from . import compat
    compat.install()

    module, func = TOOLS[tool]
    mod = __import__(module, fromlist=["main"])
    sys.argv = [func, *rest]
    return mod.main() or 0


def _devices() -> int:
    """The XDMA device interfaces, so a driver problem is visible without a tool."""
    root = Path(__file__).resolve().parents[2]
    if str(root) not in sys.path:
        sys.path.insert(0, str(root))
    from .transport import enumerate_device_paths, enumerate_pci_functions
    try:
        paths = enumerate_device_paths()
    except OSError as e:
        print(f"otpu-win: no XDMA device interface: {e}")
        print("  the card must be enumerated and the driver bound: win_test/README.md steps 2-4")
        return 1
    if not paths:
        # No interface is two different faults, and the fix for each is the opposite of the
        # other. Ask the PCI enumerator which one this is instead of naming a cause we did not
        # check: a card that lost its bitstream is absent from the bus entirely, while a card
        # that is present but unbound still shows up as a VEN_10EE function.
        try:
            pci = enumerate_pci_functions("10EE")
        except OSError as e:
            print(f"otpu-win: no XDMA device interface, and the PCI bus cannot be queried: {e}")
            return 1
        if not pci:
            print("otpu-win: the card is not on the PCIe bus (no VEN_10EE function present).")
            print("  The FPGA has no bitstream, is unpowered, or its link never trained. A card")
            print("  that lost its configuration disappears from the bus completely, so rebooting")
            print("  will not bring it back -- it has to be configured:")
            print("    scripts\\program_bit.ps1 -Bit <bitstream>     # JTAG load")
            print("    scripts\\rescan_pcie.ps1                      # then re-enumerate")
        else:
            print(f"otpu-win: the card IS on the PCIe bus, but no XDMA interface is exposed "
                  f"({len(pci)} VEN_10EE function(s)):")
            for d in pci:
                print(f"  {d['hardware_id']}")
                print(f"      name:   {d['name'] or '(none)'}")
                print(f"      driver: {d['service'] or '(unbound)'}")
            names = " ".join(d["hardware_id"].upper() for d in pci)
            if "DEV_FFFF" in names:
                print("  DEV_FFFF / REV_FF is what the PCIe hard block reports before the FPGA is")
                print("  configured: the card is powered and the link trained, but the bitstream")
                print("  is not loaded. Program it (scripts\\program_bit.ps1), then rescan.")
            elif any(not d["service"] for d in pci):
                print("  at least one function has no driver bound. Point Device Manager at")
                print("  'Xilinx Drivers' -> 'Xilinx DMA', or run scripts\\install_driver.ps1.")
            else:
                print("  the driver is bound but published no device interface: this bitstream")
                print("  may have no XDMA endpoint, or the driver needs a restart")
                print("  (scripts\\rescan_pcie.ps1).")
        return 1
    for i, p in enumerate(paths):
        print(f"xdma{i}  {p}")
        print(f"        \\user  \\h2c_0  \\c2h_0  \\event_0")
    print(f"\n{len(paths)} XDMA device(s). Use --dev {0 if len(paths) == 1 else '0..' + str(len(paths) - 1)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())