"""The 1359 retry, checked without a card.

Measured on the board (2026-11-07, Win11, XDMA 17.48.0.739 of 2018, VBS/HVCI on):

  * one IRP in ~7,500 fails with ERROR_INTERNAL_ERROR (1359),
  * single-threaded, at 64 B and at 4 KiB alike (so it is per transfer, not per byte),
  * the logged addresses, read one at a time, succeed 20/20 (so it is not the address),
  * the card's own STATUS stays 0x0268 with ST_ERROR and ST_AXI_ERR clear (so it is not the
    card), and
  * 35 of 35 observed failures succeeded on the FIRST retry.

That last number is why the fix is a retry at the single IRP and not a redesign: the transfer
never half-happened, the driver just dropped it. What this file pins down is the retry's
contract -- which errors it swallows, which it must not, and that a retried transfer re-seeks
and re-sends the same bytes.

    python win_test/tests/test_transport_retry.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import numpy as np
except ImportError:                                 # bare interpreter: byte buffers are enough
    import types
    np = types.ModuleType("numpy")
    sys.modules["numpy"] = np

from otpuwin import transport as T
from ctypes import wintypes

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class Driver:
    """Stands in for the kernel32 calls. `fail` is the queue of errnos the next transfers
    return (None = success); `last_code` is what _last_error must report."""

    def __init__(self, fail=()):
        self.fail = list(fail)
        self.reads = self.writes = self.seeks = 0
        self.written: list[bytes] = []
        self.last_code = 0
        self.payload = b"\x5a" * 8192

    def install(self):
        T._SetFilePointerEx = self._seek
        T._ReadFile = self._read
        T._WriteFile = self._write
        T._last_error = self._last_error

    def _next_code(self):
        self.last_code = self.fail.pop(0) if self.fail else 0
        return self.last_code

    def _seek(self, h, off, dist, method):
        self.seeks += 1
        return True

    def _read(self, h, buf, n, got, ov):
        self.reads += 1
        if self._next_code():
            got._obj.value = 0
            return False
        got._obj.value = n
        T.ctypes.memmove(buf, (self.payload * (n // len(self.payload) + 1))[:n], n)
        return True

    def _write(self, h, src, n, got, ov):
        self.writes += 1
        self.written.append(T.ctypes.string_at(src, n))
        return self._next_code() == 0

    def _last_error(self, what):
        return OSError(self.last_code or 1359, f"{what} (win32 {self.last_code})")


# --------------------------------------------------------------- 1. a 1359 is retried
d = Driver([1359])
d.install()
before = T.retry_stats()
data = T._read_exact(1, 0x1000, 64, node="user")
dr = T.retry_stats() - before
case("a 1359 on a read is retried and the caller gets the full buffer",
     len(data) == 64 and dr == 1, f"{dr} retry, {len(data)} bytes, {d.reads} IRPs")
case("the retry re-seeks: a failed IRP leaves the file pointer somewhere else",
     d.seeks == 2, f"{d.seeks} seeks for 2 attempts")

# --------------------------------------------------------------- 2. bounded
d = Driver([1359] * (T.RETRY_TRIES + 2))
d.install()
try:
    T._read_exact(1, 0x1000, 64)
    code = "no error"
except OSError as e:
    code = e.errno
case(f"a link that always fails surfaces the error after {T.RETRY_TRIES} tries",
     code == 1359 and d.reads == T.RETRY_TRIES, f"errno={code}, {d.reads} IRPs")

# --------------------------------------------------------------- 3. other errors are not swallowed
for errno, what in ((1167, "ERROR_DEVICE_REMOVED"), (995, "ERROR_OPERATION_ABORTED"),
                    (121, "ERROR_SEM_TIMEOUT")):
    d = Driver([errno])
    d.install()
    try:
        T._read_exact(1, 0x1000, 64)
        got = "no error"
    except OSError as e:
        got = e.errno
    case(f"{what} ({errno}) is NOT retried -- it reaches the caller on the first failure",
         got == errno and d.reads == 1, f"errno={got}, {d.reads} IRP")

# --------------------------------------------------------------- 4. a retried write resends the same bytes
d = Driver([1359])
d.install()
payload = bytes(range(64)) * 4
T._write_exact(1, 0x2000, payload, node="h2c")
case("a retried write sends the same bytes again, so repeating it is idempotent",
     d.writes == 2 and len(set(d.written)) == 1 and d.written[0] == payload,
     f"{d.writes} WriteFile calls, identical body: {len(set(d.written)) == 1}")

# --------------------------------------------------------------- 5. the good path is untouched
d = Driver()
d.install()
before = T.retry_stats()
T._read_exact(1, 0x1000, 64)
case("a clean transfer does not retry and does not count one",
     T.retry_stats() == before and d.reads == 1, f"{d.reads} IRP")

# --------------------------------------------------------------- 6. a short read is still an error
class Short(Driver):
    def _read(self, h, buf, n, got, ov):
        self.reads += 1
        got._obj.value = n // 2
        return True


d = Short()
d.install()
try:
    T._read_exact(1, 0x1000, 64)
    short = "no error"
except OSError as e:
    short = str(e)
case("a short read is not retried into a silent success",
     "short read" in str(short) and d.reads == 1, str(short)[:60])

# --------------------------------------------------------------- 7. observable
case("retry_stats() is exposed so a monitor can watch link health",
     callable(T.retry_stats) and isinstance(T.retry_stats(), int), f"count={T.retry_stats()}")

npass = sum(1 for ok, _, _ in results if ok)
print(f"\n{npass}/{len(results)} checks passed")
sys.exit(0 if npass == len(results) else 1)
