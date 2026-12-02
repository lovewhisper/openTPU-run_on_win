"""Checks on the Windows transport's locking discipline -- no card needed.

The investigation this file came out of started as one line in a server log:

    otpu-server: [822d4298] error: OSError: [Errno 1359] ReadFile(64 bytes at 0x8ff47ec0)
                 (win32 1359: 出现了内部错误。)

The locking below is still worth having on its own terms -- the read, the merge and the write
back of a sub-beat write were three separate critical sections, so another thread's DMA could
land between them and lose the card's own store into that beat (docs/host.md, "Sub-beat
writes"), and register access took no lock at all although on Windows it is a synchronous IRP
on the same device queue as the DMA. Both are now fixed, and a failure names its node and
caller.

But the lock is NOT what caused the 1359, and this docstring used to say it was. Measured later
on the board: one thread, no concurrent register traffic, no sub-beat writes -- plain 64-byte
reads -- still failed at ~1 in 7,500, the card's STATUS stayed 0x0268 with ST_ERROR and
ST_AXI_ERR clear, and every failure succeeded on the first retry. So the 1359 is the XDMA
driver dropping an IRP, not two threads racing; test_transport_retry.py covers that, and
transport._attempt retries it at the single transfer. Keep both files honest.

    python win_test/tests/test_transport_lock.py

Run it after touching transport.py's mem_write / mem_read / reg_* / the error helpers.
"""
from __future__ import annotations

import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:                                            # the transport imports numpy at module scope
    import numpy                                # noqa: F401
except ImportError:                             # a bare interpreter: the DMA path only needs a
    import types                                # byte buffer, so a stand-in is enough for the
                                                # checks below (control flow, not arithmetic)
    import sys as _sys                          # noqa: F401

    _np = types.ModuleType("numpy")

    class _Buf(bytearray):
        def reshape(self, *a):
            return self

    _np.uint8 = "u1"
    _np.empty = lambda n, dt=None: _Buf(n)
    _np.ascontiguousarray = lambda x, dt=None: x if isinstance(x, _Buf) else _Buf(x)
    _sys.modules["numpy"] = _np

import otpuwin.transport as T                                    # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


LOCK = T._DMA_LOCK
held = lambda: LOCK._t._is_owned()              # noqa: E731  CPython's RLock._is_owned


def transport():
    """A transport with the three handles faked out and the ctypes calls replaced."""
    tr = T.WinXdmaTransport.__new__(T.WinXdmaTransport)
    tr._dma_lock = LOCK
    tr.h2c, tr.c2h, tr._user = 1, 2, 3
    tr.words = None
    return tr


# ------------------------------------------------------------------ mem_write's merge
# A write that is not a whole number of beats widens to its edge beat(s) and must read them
# back. That read, the merge and the write have to be one critical section: between them
# another thread's transfer used to fit, and the card's own store into that beat could be lost
# (docs/host.md, "Sub-beat writes").
rf, wf = {}, {}

def install():
    rf["reads"], rf["nodes"], rf["writes"], rf["wnodes"], rf["regs"] = [], [], [], [], []

    def read_into(h, off, n, mv, node="c2h"):
        rf["reads"].append(held())
        rf["nodes"].append(node)
        mv[:] = b"\0" * n
        return n

    def write_exact(h, off, data, node="user"):
        rf["writes"].append(held())
        rf["wnodes"].append(node)

    def read_exact(h, off, n, node="user"):
        rf["regs"].append(held())
        return b"\0" * n

    T._read_into, T._write_exact, T._read_exact = read_into, write_exact, read_exact


tr = transport()
install()
tr.mem_write(1, 0x0FF47EC0 + 8, bytearray(b"\x01" * 8))          # one beat, offset 8 in it
case("a sub-beat write reads its edge beat with the lock held", rf["reads"] == [True])
case("the edge beat is the one the log named",
     rf["nodes"] and rf["nodes"][0] == "c2h ch1 rmw-edge", str(rf["nodes"]))
case("the merged beat is written in the same critical section", rf["writes"] == [True])

install()
tr.mem_write(0, 0x1000 - 8, bytearray(b"\x02" * 16))            # starts and ends mid-beat
case("a straddling write reads both edge beats, locked", rf["reads"] == [True, True])
case("and writes the two merged beats", len(rf["writes"]) >= 1 and all(rf["writes"]))

# ------------------------------------------------------------------ registers
# Every register access is a synchronous IRP on one \\user handle here (on Linux it is an mmap
# of BAR0, which no transfer can disturb). Serialising them against the DMA calls is the fix
# for the "two things at once on one device queue" half of the 1359.
install()
tr.reg_read(0x38)
case("reg_read takes the lock", rf["regs"] == [True])
install()
tr.reg_write(0x38, 1)
case("reg_write takes the lock", held() is False and rf["writes"] == [True],
     f"writes={rf['writes']}")
install()
blocks = [0x24 + 4 * i for i in range(16)]                       # a counter block, 64 bytes
tr.reg_read_many(blocks)
case("reg_read_many takes the lock", rf["regs"] == [True])
case("a counter block goes out as one 64-byte transfer, not 16",
     len(rf["regs"]) == 1, f"{len(rf['regs'])} transfer(s)")
install()
tr.reg_read_many([0x24, 0x2C, 0x210])                           # scattered: no span
case("scattered registers are read one by one", len(rf["regs"]) == 3,
     f"{len(rf['regs'])} transfer(s)")

# ------------------------------------------------------------------ ordering
# The sampler thread (otpu-server's telemetry, /metrics) reads counters while the scheduler
# thread is mid-transfer. It has to wait.
order = []


def dma_in_flight():
    with LOCK:
        order.append("dma-start")
        time.sleep(0.12)
        order.append("dma-end")


th = threading.Thread(target=dma_in_flight)
th.start()
time.sleep(0.02)
install()
tr.reg_read(0x38)                                               # blocks until the lock is free
order.append("reg-read")
th.join()
case("a register read waits for a DMA in flight",
     order == ["dma-start", "dma-end", "reg-read"], " ".join(order))

# ------------------------------------------------------------------ the message
# What the log line was missing: which node, and who called.
case("the failure text can name the caller outside this module",
     "test_transport_lock.py" in T._where(), T._where())
msg = str(T._last_error(f"ReadFile(64 bytes at 0x8ff47ec0) on c2h ch1 rmw-edge{T._where()}"))
case("the failure text names the node and the reason",
     "on c2h ch1 rmw-edge" in msg and "test_transport_lock.py" in msg, msg)

npass = sum(1 for ok, _, _ in results if ok)
print(f"\n{npass}/{len(results)} checks passed")
sys.exit(0 if npass == len(results) else 1)
