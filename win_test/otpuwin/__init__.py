"""otpu-win: the Windows side of openTPU's host stack.

Modules:
    transport   WinXdmaTransport: the card through Xilinx's XDMA Windows driver
    compat      the POSIX shims (fcntl, /tmp/otpu, /proc, /dev, /sys) that let opentpu.host run
    __main__    python -m otpuwin <selftest|diag|smi|chat|memcal|i2c|lens|devices>

The design rule: opentpu/ itself is not modified. Everything Windows-specific lives here and is
applied by compat.install() before opentpu.host is imported, so the same checkout still builds
and runs on Linux.
"""

__version__ = "0.1.0"