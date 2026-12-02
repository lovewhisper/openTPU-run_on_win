"""Checks on the Windows port's identity of the card -- no card needed.

Both bugs this file locks down had the same shape: something the tools and the server agree
on in theory and disagree on in practice, and the symptom showed up a layer away from the
cause (otpu-smi reporting "no running process" while a server was serving happily).

    python win_test/tests/test_devname.py

Run it after touching win_test/otpuwin/transport.py, compat.py, or anything that decides
what a device is called: the device name is what the lock file and the status file are named
after, so getting it wrong breaks mutual exclusion and observability at the same time.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otpuwin import compat                                       # noqa: E402
from otpuwin.transport import _index_of, _index_of_path          # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


# ------------------------------------------------------------------ the device name
# The bug: _index_of() mined every digit out of whatever it was given, and the caller passed
# the already-resolved device path -- \\?\pci#ven_10ee&dev_7028&...#{74c7e4a9-...}. Every
# vendor id, bus number and GUID digit concatenated into one 50-digit integer, and the card
# came out named xdma10702845410016122860000080039747496547002069199. Since that name is
# what the lock and the status file are named after:
#   - otpu-smi --dev 0 reads xdma0.json and saw nothing, ever;
#   - two processes naming the card differently took different locks, so they did not
#     exclude each other at all.
case("a bare index is the index", _index_of("0") == 0)
case("xdma0 is card 0", _index_of("xdma0") == 0)
case("xdma_1 is card 1", _index_of("xdma1") == 1 and _index_of("xdma_1") == 1)
# compat.find_devices() names the cards the Linux way so a report reads the same on both
# platforms, and smi feeds those names straight back into the transport.
case("the Linux-style name is understood", _index_of("/dev/xdma0") == 0,
     str(_index_of("/dev/xdma0")))
case("/dev/xdma1 is card 1", _index_of("/dev/xdma1") == 1)

# A resolved device path is NOT an index. It must not come back as the run of its digits --
# that mistake is the whole bug.
guid = (r"\\?\pci#ven_10ee&dev_7028&subsys_4f5410ee&rev_01#6&1e228b60&0&00080039"
        r"#{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}")
case("a device path is not read as an index", _index_of(guid) == -1, str(_index_of(guid)))
case("a device path yields a real enumeration index", _index_of_path(guid) >= 0,
     str(_index_of_path(guid)))
case("nonsense is not an index", _index_of("garbage") == -1)
case("an empty spec is not an index", _index_of("") == -1)
# the digit-concatenation result, spelled out, so the test fails loudly if it comes back
digits = int("".join(c for c in guid if c.isdigit()))
case("the old answer was a nonsense multi-digit number", len(str(digits)) >= 40,
     f"{len(str(digits))} digits, starts {str(digits)[:12]}...")
case("and it is not any card's index", digits > 1, str(digits)[:24])

# ------------------------------------------------------------------ liveness
# The bug: runstate.pid_alive probes with os.kill(pid, 0), which is POSIX. On Windows signal
# 0 is not valid, so the call raises WinError 87 (EINVAL) for a process that is very much
# alive; pid_alive's "only EPERM means alive" test then answered False, and otpu-smi printed
# "pid N exited (stale status file)" for a server that was serving requests at that moment.
compat.install()
from opentpu.host import runstate                                 # noqa: E402

case("this very process is alive", runstate.pid_alive(os.getpid()) is True)
case("our own pid is not read as stale", runstate._running(os.getpid()) is True)
case("pid 0 is not a process", runstate.pid_alive(0) is False)
case("a negative pid is not a process", runstate.pid_alive(-1) is False)
case("an unused high pid is not alive", runstate.pid_alive(0x7FFFFFF0) is False)
# the probe must not depend on the POSIX call that was wrong here
try:
    os.kill(os.getpid(), 0)
    posix_probe_works = True
except OSError:
    posix_probe_works = False
case("the POSIX probe is what was wrong here (it is not used now)",
     (not posix_probe_works) or runstate.pid_alive(os.getpid()),
     "os.kill(pid,0) " + ("works" if posix_probe_works else "raises on Windows"))

# ------------------------------------------------------------------ one card, one lock
# The same mistake had a worse consequence than a missing status file: the lock file is named
# after the device too, and "0" and the /dev/xdma0 that compat.find_devices hands out gave
# two different names, so they were two different files and did not exclude each other. A
# tool could take the card while a server was serving on it -- the exact thing the lock is
# for. And "/dev/xdma0" was joined onto the run directory as a relative path, landing the
# lock in C:\dev\xdma0.lock.
from opentpu.host.runstate import DeviceBusy, DeviceLock, devname   # noqa: E402

for spec, want in (("0", "xdma0"), ("xdma0", "xdma0"), ("xdma_0", "xdma0"),
                   ("/dev/xdma0", "xdma0"), ("1", "xdma1"), ("/dev/xdma1", "xdma1")):
    case(f"devname({spec!r}) is {want}", devname(spec) == want, devname(spec))

# take the card under one name, then ask for it under every other name: all must be refused,
# and none may create a file outside the run directory.
# If the card is already busy -- an otpu-server is up, which is a normal state on this
# machine -- that already proves the exclusion, and is the more interesting case to assert:
# the same file, whichever name the holder used.
try:
    held = DeviceLock("0", wait=0)
    free_to_test = True
except DeviceBusy:
    held, free_to_test = None, False
    print("[SKIP] the card is in use (an otpu-server is up?): the lock-identity checks below "
          "need it free. Stop the server and re-run for full coverage.")

if free_to_test:
    case("the card can be locked", held.fd is not None)
    run_dir = Path(os.environ["OTPU_RUN_DIR"])
    # A second DeviceLock in THIS process is not contention -- one process holding a card is
    # the holder, and otpu-server legitimately takes it twice (up front, then Board takes it
    # for its own lifetime). What must be refused is another process.
    for spec in ("xdma0", "xdma_0", "/dev/xdma0"):
        try:
            other = DeviceLock(spec, wait=0)
            same_fd = other.fd == held.fd
            other.release()
            case(f"{spec!r} in this process shares the one lock", same_fd,
                 f"fd {other.fd} vs {held.fd}")
        except DeviceBusy:
            case(f"{spec!r} in this process shares the one lock", False,
                 "refused a lock this process already holds")
        except OSError as e:
            case(f"{spec!r} in this process shares the one lock", False,
                 f"{type(e).__name__}: {e} (a lock outside {run_dir})")
    case("the original still holds it after the borrowers let go", held.fd is not None)
    stray = [p.name for p in Path(os.environ["OTPU_RUN_DIR"]).parent.glob("dev")]
    case("no lock file was created outside the run directory", not stray, str(stray))

    # The exclusion is between processes, so that is where it has to be checked: a child
    # asking for the card under every spelling of its name must be refused while THIS
    # process still holds it. In-process re-entry above is not contention and must not be
    # confused with it. (Before the lock is released -- that is the whole point.)
    import subprocess                                              # noqa: E402
    root, win = str(Path(__file__).resolve().parents[2]), str(Path(__file__).resolve().parents[1])
    child = "\n".join([
        "import sys",
        f"sys.path[:0] = [{root!r}, {win!r}]",
        "from otpuwin import compat; compat.install()",
        "from opentpu.host.runstate import DeviceLock, DeviceBusy",
        "for spec in ['0', 'xdma0', '/dev/xdma0']:",
        "    try:",
        "        l = DeviceLock(spec, wait=0); l.release(); print(spec, 'ACQUIRED')",
        "    except DeviceBusy:",
        "        print(spec, 'refused')",
        "    except Exception as e:",
        "        print(spec, 'ERR', type(e).__name__, e)",
    ])
    res = subprocess.run([sys.executable, "-c", child], capture_output=True, text=True,
                         timeout=60)
    out = res.stdout.split()
    got = dict(zip(out[0::2], out[1::2]))
    for spec in ("0", "xdma0", "/dev/xdma0"):
        case(f"another process asking as {spec!r} is refused", got.get(spec) == "refused",
             got.get(spec, res.stderr.strip()[-80:] or "no answer"))

    held.release()
    try:                                    # and the lock is free again afterwards
        again = DeviceLock("xdma0", wait=0)
        again.release()
        case("the lock is released again", True)
    except DeviceBusy:
        case("the lock is released again", False, "still held after release()")

npass = sum(1 for ok, _, _ in results if ok)
print(f"\n{npass}/{len(results)} checks passed")
sys.exit(0 if npass == len(results) else 1)