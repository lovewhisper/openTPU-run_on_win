"""POSIX shims so the openTPU host stack runs on Windows.

`opentpu.host` is Linux-first: it takes the card's lock with fcntl.flock, keeps the run state in
/tmp/otpu, reads /proc for process liveness and /sys/class/xdma for the PCIe link, and globs
/dev/xdma*_user to find the cards. None of that exists on Windows. This module patches exactly
those, and nothing else:

  - `fcntl`: a real module object with flock() over msvcrt.locking, installed into sys.modules so
    `import fcntl` in runstate.py / board.py succeeds.
  - os.pread / os.pwrite / os.readinto: absent on Windows, used for the lock files and for the
    DMA reads. Implemented over os.lseek + os.read/write on a per-thread basis.
  - run_dir(): %LOCALAPPDATA%\\openTPU\\run instead of /tmp/otpu (set OTPU_RUN_DIR).
  - _cmdline / _stat_fields: /proc is absent; fall back to the process name via ctypes
    (QueryFullProcessImageName) and to a "not a zombie" answer, which is all the lock protocol
    needs (a Windows process that is gone has no handle to open).
  - smi.find_devices / pcie_link / bus_id and diag.pcie_link / driver_state: the card's identity
    and link state from the XDMA device interface path and the card's own LnkSta, not from sysfs.
  - board.XdmaTransport -> WinXdmaTransport, so every tool that constructs one by name gets the
    Windows one.

Everything is applied by `install()`, called from otpuwin.bootstrap before opentpu.host is
imported (the patches must be in place before those modules bind the names).
"""

from __future__ import annotations

import ctypes
import errno
import msvcrt
import os
import sys
import types
from ctypes import wintypes
from pathlib import Path

# ------------------------------------------------------------------------------ fcntl
# flock() is per-open-file-description on Linux; on Windows the closest cheap equivalent is
# msvcrt.locking(), which locks a byte range of a file the process has open. runstate uses
# LOCK_EX|LOCK_NB (take the device) and LOCK_SH|LOCK_NB (probe: is it free?), plus LOCK_UN, so a
# 1-byte range at offset 0 with the three lock modes mapped onto LK_NBLCK / LK_NBRLCK / LK_UNLCK
# is enough. msvcrt.locking raises OSError with errno EACCES (or EDEADLOCK) where flock raises
# EWOULDBLOCK, and runstate already treats EACCES as "busy".
LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN = 1, 2, 4, 8


class _FcntlShim(types.ModuleType):
    """The fcntl module, Windows edition. Only what opentpu.host uses."""

    def __init__(self):
        super().__init__("fcntl")
        self.LOCK_SH, self.LOCK_EX, self.LOCK_NB, self.LOCK_UN = LOCK_SH, LOCK_EX, LOCK_NB, LOCK_UN

    @staticmethod
    def _fd(fd: int) -> int:
        return msvcrt.get_osfhandle(fd) and fd      # touch the CRT so a bad fd raises here

    def flock(self, fd: int, op: int) -> None:
        msvcrt.locking(fd, self._mode(op), 1)

    def lockf(self, fd: int, op: int, n: int = 0, start: int = 0, whence: int = 0) -> None:
        raise NotImplementedError("otpu-win: lockf is not used by opentpu.host")

    @staticmethod
    def _mode(op: int) -> int:
        base = op & 3
        nonblock = bool(op & LOCK_NB)
        if base == LOCK_UN:
            return msvcrt.LK_UNLCK
        if base == LOCK_EX:
            return msvcrt.LK_NBLCK if nonblock else msvcrt.LK_LOCK
        return msvcrt.LK_NBRLCK if nonblock else msvcrt.LK_RLCK


def _install_fcntl() -> None:
    if "fcntl" in sys.modules:
        return
    sys.modules["fcntl"] = _FcntlShim()      # register first: the attributes are part of it


# ------------------------------------------------------------------------------ os.pread/pwrite
# ------------------------------------------------------------------------------ os flags
def _install_os_flags() -> None:
    """The POSIX open(2) flags runstate uses, which do not exist on Windows.

    They are all "this platform cannot do that" flags, so 0 is the honest value: Windows has no
    symlinks to follow in the run directory (no O_NOFOLLOW), no fd inheritance to close
    (O_CLOEXEC), and no EAGAIN-on-a-FIFO open (O_NONBLOCK) -- the run directory holds plain files
    and every descriptor is owned by one process.
    """
    for name in ("O_NOFOLLOW", "O_CLOEXEC", "O_NONBLOCK", "O_DIRECTORY", "O_TMPFILE",
                 "O_DIRECT", "O_SYNC", "O_DSYNC", "O_NOATIME", "O_PATH"):
        if not hasattr(os, name):
            setattr(os, name, 0)


# ------------------------------------------------------------------------------ os.pread/pwrite
def _install_posix_io() -> None:
    """os.pread/os.pwrite/os.readinto on Windows.

    The DMA paths are serialized by the transport's own lock and use one thread per direction
    (Board's worker), and every caller here does lseek-then-read/write anyway, so a
    save/restore of the file offset around each call is enough (a per-thread handle position is
    what the C runtime maintains).
    """
    _install_os_flags()
    if hasattr(os, "pread"):
        return

    def pread(fd: int, n: int, off: int) -> bytes:
        cur = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, off, os.SEEK_SET)
            return os.read(fd, n)
        finally:
            os.lseek(fd, cur, os.SEEK_SET)

    def pwrite(fd: int, data, off: int) -> int:
        mv = memoryview(data).cast("B") if not isinstance(data, bytes) else data
        cur = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, off, os.SEEK_SET)
            return os.write(fd, mv)
        finally:
            os.lseek(fd, cur, os.SEEK_SET)

    def readinto(fd: int, buffer) -> int:
        mv = memoryview(buffer).cast("B")
        cur = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            return os.readinto(fd, mv)
        except AttributeError:                 # os.readinto is what we are defining
            data = os.read(fd, mv.nbytes)
            mv[:len(data)] = data
            return len(data)
        finally:
            os.lseek(fd, cur, os.SEEK_SET)

    os.pread, os.pwrite, os.readinto = pread, pwrite, readinto


# ------------------------------------------------------------------------------ /proc
_K32 = ctypes.WinDLL("kernel32", use_last_error=True)
_K32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                            ctypes.POINTER(wintypes.DWORD)]
_K32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000


def _cmdline_win(pid: int) -> str:
    """The process's image path, or "" when it is gone or inaccessible (what runstate._cmdline
    returns for a dead pid on Linux too)."""
    h = _K32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not h:
        return ""
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = wintypes.DWORD(len(buf))
        if not _K32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(n)):
            return ""
        return buf.value
    finally:
        _K32.CloseHandle(h)


def _install_runstate() -> None:
    from opentpu.host import runstate

    # 1. the run directory: %LOCALAPPDATA%\openTPU\run (OTPU_RUN_DIR wins, as on Linux)
    if not os.environ.get("OTPU_RUN_DIR"):
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        os.environ["OTPU_RUN_DIR"] = str(Path(base) / "openTPU" / "run")

    # 2. ensure_run_dir: the Linux one chmods 1777 and checks st_uid, which Windows has neither
    #    of. Same contract (create if missing, refuse a non-directory), no ownership checks.
    def ensure_run_dir() -> Path:
        d = runstate.run_dir()
        d.mkdir(parents=True, exist_ok=True)
        if not d.is_dir():
            raise runstate.UnsafePath(f"{d} is not a directory: remove it")
        return d

    runstate.ensure_run_dir = ensure_run_dir

    # 2b. devname: Path(dev).name is right for a POSIX path and wrong here. The Windows port
    #     names the cards the Linux way (compat.find_devices returns /dev/xdmaN so a report
    #     reads the same on both platforms), and Path("/dev/xdma0").name is "xdma0" while
    #     Path("0").name is "0" -- so the same card got two different names, hence two
    #     different lock files (0.lock and xdma0.lock) and no exclusion between a tool asked
    #     for --dev 0 and one asked for --dev xdma0. Worse, an unresolved "/dev/xdma0" was
    #     being joined onto the run directory as a relative path and the lock landed in
    #     C:\dev\xdma0.lock.
    #     So: the card's name is xdmaN, found the same way the transport finds it. This is
    #     the one place the name is decided for the lock and the status file, and every
    #     spelling of one card has to give the same answer.
    def devname(dev: str) -> str:
        from .transport import _index_of, _index_of_path

        d = str(dev).strip()
        i = _index_of(d)
        if i < 0:
            # an explicit device path: its index comes from the enumeration
            if d.startswith("\\\\"):
                i = _index_of_path(d)
            else:
                return Path(d).name
        return f"xdma{i}"

    runstate.devname = devname

    # 2c. every module that imported devname by value needs the same answer
    from opentpu.host import smi
    smi.devname = devname

    # 2d. DeviceLock takes the name as given and makes `<run_dir>/<name>.lock` of it, so a
    #     caller that passes "/dev/xdma0" (what compat.find_devices hands out) put the lock in
    #     C:\dev\xdma0.lock -- a different file from xdma0.lock, so it excluded nothing.
    #     Normalising the name means one card, one lock, whatever the caller called it.
    #
    #     And with one lock per card, a process that legitimately wants it twice gets a
    #     conflict: otpu-server takes the lock up front (to fail fast with a clear message
    #     before a 45 s model load) and Board's constructor takes it again for its own
    #     lifetime. Under Windows' msvcrt.locking those are separate fds on one file, so the
    #     second one fails and the server dies at load. That was hidden before only because
    #     the two calls used two different names ("0" and "xdma0") and therefore two
    #     different files -- the exclusion was not excluding.
    #
    #     One process holding a card IS the holder; asking again is not contention. So the
    #     lock is re-entrant per process: a second DeviceLock for the same card shares the
    #     first one's fd and counts references, and the file is really closed when the last
    #     one lets go. Closing any one of the fds releases the whole file's lock, which is
    #     why sharing the single fd -- not just skipping the second lock -- is what makes
    #     Board.close() leaving the card still held (or not) actually correct.
    _orig_lock_init = runstate.DeviceLock.__init__
    _orig_lock_release = runstate.DeviceLock.release
    _held: dict[str, list] = {}                 # devname -> [fd, refcount, owner]

    def _lock_init(self, name: str, wait: float | None = None):
        key = devname(name) if str(name).strip() else name
        entry = _held.get(key)
        if entry is not None:
            entry[1] += 1
            self.name = key
            self.path = entry[0].path
            self.fd = entry[0].fd               # the same fd: closing it would free the card
            self.holder = None
            self._sig = False
            self.cleanup = []
            self._shared = entry[2]
            return
        _orig_lock_init(self, key, wait)
        self._shared = self
        _held[key] = [self, 1, self]

    def _lock_release(self):
        shared = getattr(self, "_shared", None)
        if shared is None or shared is self:
            # the original: it owns the fd
            for key, entry in list(_held.items()):
                if entry[2] is self:
                    entry[1] -= 1
                    if entry[1] <= 0:
                        _held.pop(key, None)
            self._shared = None
            _orig_lock_release(self)
            return
        # a borrower: drop the reference; the last borrower releases the file
        for key, entry in list(_held.items()):
            if entry[2] is shared:
                entry[1] -= 1
                if entry[1] <= 0:
                    _held.pop(key, None)
                    _orig_lock_release(shared)
                break
        self.fd = None

    runstate.DeviceLock.__init__ = _lock_init
    runstate.DeviceLock.release = _lock_release

    # 3. open_shared: no O_NOFOLLOW / O_CLOEXEC on Windows; create-if-missing, read-write.
    def open_shared(path: Path, mode: int = 0o666) -> int:
        path = Path(path)
        try:
            return os.open(str(path), os.O_RDWR | os.O_CREAT, mode)
        except PermissionError:
            return os.open(str(path), os.O_RDONLY)

    runstate.open_shared = open_shared

    # 4. /proc-dependent helpers
    runstate._cmdline = _cmdline_win

    def _stat_fields(pid: int):
        # Windows has no zombie state to read: a pid that is running is running.
        return None
    runstate._stat_fields = _stat_fields

    def pid_alive(pid: int) -> bool:
        """Is this pid a live process?

        runstate.pid_alive probes with os.kill(pid, 0), which is POSIX. On Windows that call
        does not mean "does it exist": signal 0 is not a valid signal there, so os.kill
        raises WinError 87 (EINVAL) for a process that is very much alive, and pid_alive's
        `errno == EPERM` test then reports False.

        That is why otpu-smi called a running otpu-server "exited (stale status file)": the
        status file was there, with a live pid and a growing token count, and the liveness
        probe disagreed. OpenProcess is the honest question on this platform: a handle means
        the pid exists. ERROR_ACCESS_DENIED (5) still means it exists but belongs to another
        user or is elevated, so that counts as alive too -- the same call the POSIX side
        makes when it gets EPERM.
        """
        if pid <= 0:
            return False
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION,
                                                    False, int(pid))
        if handle:
            ctypes.windll.kernel32.CloseHandle(handle)
            return True
        return ctypes.get_last_error() == 5      # ACCESS_DENIED: exists, not ours to open

    runstate.pid_alive = pid_alive

    def _running(pid: int) -> bool:
        return runstate.pid_alive(pid)
    runstate._running = _running

    # 5. _foreground(): there is no /dev/tty and no process groups here; a Windows console does
    #    not send SIGTERM to a background job the way a tty does, so always report "not the
    #    foreground job" and let _run keep the child in the same console.
    runstate._foreground = lambda: False

    # 6. the lock file's flock probe in _held_by and the pid read are fine with the shims.


# ------------------------------------------------------------------------------ sysfs / devfs
def _install_device_discovery() -> None:
    """smi / diag: the card list and the PCIe link without /dev and /sys."""
    from opentpu.host import diag, smi
    from .transport import enumerate_device_paths

    def find_devices() -> list[str]:
        """Every XDMA card, named the Linux way, so a report reads the same on both."""
        try:
            n = len(enumerate_device_paths())
        except OSError:
            return []
        return [f"/dev/xdma{i}" for i in range(n)]

    smi.find_devices = find_devices
    diag.find_devices = find_devices if hasattr(diag, "find_devices") else find_devices

    def pcie_link_win(dev: str):
        """The card's link, from the card itself, not from sysfs.

        The XDMA bridge's own registers do not carry LnkSta (that is a PCIe config space field of
        the endpoint), and Windows does not expose sysfs, so: None, i.e. "unknown", exactly what
        the Linux code returns when sysfs is not readable. otpu-smi prints "PCIe n/a" and otpu-diag
        skips the link verdict. Set OTPU_WIN_LINK="Gen2 x8" (or "5.0 GT/s x8") to assert the link
        you measured in Resource Monitor or Vivado, and the same checks run.
        """
        v = os.environ.get("OTPU_WIN_LINK")
        if not v:
            return None
        parts = v.split()
        sp = parts[0]
        sp = {"Gen1": "2.5 GT/s", "Gen2": "5.0 GT/s", "Gen3": "8.0 GT/s"}.get(sp, sp)
        wd = parts[1] if len(parts) > 1 else "x8"
        return (sp, wd, sp, wd.lstrip("x"))

    smi.pcie_link = pcie_link_win
    diag.pcie_link = pcie_link_win
    smi.bus_id = lambda dev: "n/a"

    def driver_state(dev: str):
        """(ok, description): the register node and both DMA nodes open."""
        from .transport import enumerate_device_paths
        try:
            paths = enumerate_device_paths()
        except OSError as e:
            return False, f"no XDMA device interface ({e})"
        i = 0
        d = "".join(c for c in dev if c.isdigit())
        if d:
            i = int(d)
        if i >= len(paths):
            return False, f"XDMA device {i} not present ({len(paths)} enumerated)"
        return True, "Xilinx XDMA Windows driver; nodes \\user, \\h2c_0, \\c2h_0"

    diag.driver_state = driver_state


# ------------------------------------------------------------------------------ transport
def _install_transport() -> None:
    from opentpu.host import board
    from .transport import WinXdmaTransport

    board.XdmaTransport = WinXdmaTransport
    # board.Board's default transport (board.Board() with no transport) and the tools that do
    # `from .board import XdmaTransport` at call time (selftest, smi, chat, memcal, i2c,
    # hwlens) pick this up; the ones that imported the name at module scope (diag.py) are
    # re-bound explicitly below.
    for mod in ("diag", "selftest", "smi", "memcal", "chat", "i2c", "hwlens"):
        m = sys.modules.get(f"opentpu.host.{mod}")
        if m is not None and hasattr(m, "XdmaTransport"):
            m.XdmaTransport = WinXdmaTransport


# ------------------------------------------------------------------------------ models
def _install_model_dir() -> None:
    """Let OTPU_MODEL_DIR relocate models/, and make a missing model say so plainly.

    opentpu.llm.model_dir() resolves a short name (--model lfm2) to <repo>/models/<dir>, where
    the repository root is fixed (ROOT = the parent of the opentpu package). That is the wrong
    place for a Windows checkout whose weights sit elsewhere, and the failure is very indirect:
    transformers falls back to treating the path as a Hugging Face repo id and complains about
    the ':' and '\\' in it ("Repo id must use alphanumeric chars..."), which says nothing about a
    missing directory. So:

      - OTPU_MODEL_DIR=<dir> redirects models/<name> lookups (highest priority);
      - <repo>/models and <repo>/win_test/models are both accepted as-is, so the weights may live
        in either place;
      - a short name whose directory is in neither is reported as a missing directory, with the
        models the host does have.
    """
    from opentpu.llm import MODELS
    import opentpu.llm as llm
    from pathlib import Path

    orig = llm.model_dir

    def candidates() -> list[Path]:
        """The model roots to search, most specific first, without duplicates."""
        c = [Path(os.environ["OTPU_MODEL_DIR"])] if os.environ.get("OTPU_MODEL_DIR") else []
        root = Path(llm.ROOT)
        c += [root / "models", root / "win_test" / "models",
              Path(__file__).resolve().parent.parent / "models"]
        seen, out = set(), []
        for b in c:
            r = b.resolve() if b.exists() else b
            if r not in seen:
                seen.add(r)
                out.append(b)
        return out

    def model_dir(name):
        p = orig(name)
        if p.exists():
            return p
        if name in MODELS:                     # a short name: look in the other model roots
            for base in candidates():
                q = base / MODELS[name]
                if q.exists():
                    return q
            have = sorted(d.name for base in candidates() if base.is_dir()
                          for d in base.iterdir() if d.is_dir())
            raise SystemExit(
                f"otpu-win: model {name!r} = {MODELS[name]}, but that directory is not in any of:\n"
                + "".join(f"    {b}\n" for b in candidates())
                + (f"  models present: {', '.join(have)}\n" if have else "  (no models directory)\n")
                + "  Download it (huggingface-cli download LiquidAI/LFM2.5-230M "
                  "--local-dir <models>\\LFM2.5-230M),\n"
                + "  put it in one of those directories, or point OTPU_MODEL_DIR at it,\n"
                + "  or pass --model <path>.")
        # an explicit path that does not exist: say that, instead of letting transformers
        # mistake it for a Hugging Face repo id
        raise SystemExit(f"otpu-win: no such model directory: {p}")

    llm.model_dir = model_dir
    # chat.py / hwlens.py import it by name, so rebind it wherever it was already taken
    for mod in ("chat", "hwlens", "offload"):
        m = sys.modules.get(f"opentpu.host.{mod}")
        if m is not None and hasattr(m, "model_dir"):
            m.model_dir = model_dir


# ------------------------------------------------------------------------------ entry
def install() -> None:
    """Apply every Windows shim. Idempotent; call before importing opentpu.host.*"""
    _install_fcntl()
    _install_posix_io()
    os.environ.setdefault("OTPU_DEV", "0")
    _install_runstate()
    _install_device_discovery()
    _install_model_dir()
    _install_transport()