r"""Windows XDMA transport for the openTPU card (YPCB-00338 over PCIe, Xilinx XDMA).

Drop-in replacement for `opentpu.host.board.XdmaTransport`: same constructor signature, same
methods (mem_write / mem_read / reg_write / reg_read / reg_read_many / poll / close) and the same
class attributes the Board reads (ecc / threaded / streams / run_h2c / host_idle). Everything
above it -- Board, BoardBackend, checks, selftest, diag, chat -- is unchanged and runs on
Windows once `otpuwin.bootstrap` has patched the POSIX-only pieces of the host stack.

Why a separate transport instead of a shim
------------------------------------------
The Linux transport talks to /dev/xdma0_user, /dev/xdma0_h2c_0 and /dev/xdma0_c2h_0 with
os.open / os.pread / os.pwrite and mmaps BAR0. Windows has none of those. The Xilinx reference
driver (win_drivers/Xilinx_Answer_65444_Windows_Files, and the same driver the vendor's
pcie_cpp_yolo sample uses) instead exposes one device interface per node:

    \\?\GUID#...#...<index>#...{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}\user
    ...\h2c_0        host -> card, file offset = card AXI address
    ...\c2h_0        card -> host, same offset convention
    ...\event_0      user interrupt (unused here; the host polls the status register)

enumerated through SetupAPI with GUID_DEVINTERFACE_XDMA, and accessed with
CreateFile + SetFilePointerEx + ReadFile/WriteFile -- exactly what the vendor sample
(win_drivers/pcie_cpp_yolo_2_0_7100/xdma.cpp) does. So this module is that, in ctypes.

BAR0 access
-----------
The register file is read with ReadFile/WriteFile on the \\user node at BAR0 offsets. That costs
a syscall pair per 32-bit register access (~2-5 us over PCIe), where the Linux mmap costs ~1 us
(a cache hit on the BAR mapping). The polling loops (Board.poll, the STATUS spin in
wait_halted) are hot on this, so:

  - POLL_* below keep the Linux shape but spin longer before the first sleep, and
  - `map_bar()` optionally asks the driver for a user-mode mapping of BAR0
    (IOCTL_MAP_BAR) and, when that succeeds, register accesses become plain memory accesses at
    Linux-like cost. It is off by default because the mapping is a per-file handle object the
    driver tears down when the handle closes, and it is not available on every driver build;
    enable with OTPU_WIN_MAP_BAR=1 once the card answers over ReadFile/WriteFile.

DMA buffer placement
--------------------
The Linux host aligns its DMA buffers against the card address (board.DMA_PLACE: h2c needs
d % 64 == 0, c2h needs d % 4096 in [32, 4064]) because Linux's XDMA driver splits a transfer by
host virtual address. The Windows driver instead builds an MDL per transfer, so the placement
trick buys nothing here and is skipped: buffers are plain numpy allocations. `_stage_buf` is
still provided (an unaligned-safe bounce buffer) for the sub-beat merge path, which needs a
writable contiguous buffer, not a placement.
"""

from __future__ import annotations

import ctypes
import os
import re
import sys
import threading
import time
import traceback
from ctypes import wintypes
from pathlib import Path

import numpy as np

# ------------------------------------------------------------------ the driver's ABI
# GUID_DEVINTERFACE_XDMA in its canonical string form, the way the driver headers and every
# sample spell it: {74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}. Parsed from the string (not from the
# C tuple) because the C initialiser's field order does not line up with the wire order.
GUID_DEVINTERFACE_XDMA = "{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}"

FILE_DEVICE_UNKNOWN = 0x22
METHOD_BUFFERED = 0
FILE_ANY_ACCESS = 0


def _ctl_code(dev_type: int, func: int, method: int, access: int) -> int:
    return (dev_type << 16) | (access << 14) | (func << 2) | method


IOCTL_MAP_BAR = _ctl_code(FILE_DEVICE_UNKNOWN, 0x7, METHOD_BUFFERED, FILE_ANY_ACCESS)

GENERIC_READ = 0x80000000
GENERIC_WRITE = 0x40000000
OPEN_EXISTING = 3
FILE_ATTRIBUTE_NORMAL = 0x80
INVALID_HANDLE_VALUE = wintypes.HANDLE(-1).value
ERROR_INSUFFICIENT_BUFFER = 122
DIGCF_PRESENT = 2
DIGCF_DEVICEINTERFACE = 0x10
DIGCF_ALLCLASSES = 0x04
SP_DEVICE_INTERFACE_DATA_SIZE = 32

# SetupDiGetDeviceRegistryPropertyW property ids (winuser/setupapi.h SPDRP_*).
SPDRP_HARDWAREID = 0x01
SPDRP_SERVICE = 0x04
SPDRP_FRIENDLYNAME = 0x0C

# board.BEAT / BASE / CH_BYTES: the card's AXI map (docs/host.md). Kept here so this module can
# be read on its own; the transport only needs BEAT for the sub-beat merge.
BEAT = 64
BASE = (0x0000_0000, 0x8000_0000)
CH_BYTES = 1 << 31

DMA_CHUNK = 8 << 20      # bytes per ReadFile/WriteFile, as on Linux (board.DMA_CHUNK)
RUN_H2C = 4096           # board.RUN_H2C: keep small host->card pieces during a run

# Poll tuning. The Linux numbers assume a ~1 us register read; a Windows ReadFile round trip is
# ~3-10 us, so a sleep of 1 ms is only ~100 reads instead of ~1000. These keep the same "spin
# first, then back off by elapsed/32" shape with a longer spin and a slightly larger floor.
POLL_SPIN = 300e-6
POLL_MAX_SLEEP = 2e-3
POLL_MIN_SLEEP = 50e-6


class _GUID(ctypes.Structure):
    _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                ("Data3", wintypes.WORD), ("Data4", ctypes.c_ubyte * 8)]


class _SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.DWORD), ("InterfaceClassGuid", _GUID),
                ("Flags", wintypes.DWORD), ("Reserved", ctypes.c_size_t)]


class _SP_DEVINFO_DATA(ctypes.Structure):
    """SP_DEVINFO_DATA: one devnode, used when walking an enumerator rather than an interface
    class. cbSize is set by the caller (28 on x64: DWORD + GUID + DWORD + pointer)."""
    _fields_ = [("cbSize", wintypes.DWORD), ("ClassGuid", _GUID),
                ("DevInst", wintypes.DWORD), ("Reserved", ctypes.c_void_p)]


class _SP_DEVICE_INTERFACE_DETAIL_DATA_W(ctypes.Structure):
    """SP_DEVICE_INTERFACE_DETAIL_DATA_W: cbSize, then the device path as a wide string.

    Only used for two things: cbSize (which the API requires the caller to set) and the offset at
    which DevicePath starts. The declared array is one wchar because the real structure is
    variable-length -- the buffer is allocated with the size the driver asks for and the path is
    read out with wstring_at at DevicePath.offset. Note the offset ctypes computes is 4 (a DWORD
    plus a wchar needs no padding on either x64 or x86), not 8: getting that wrong yields a path
    that starts one character late.
    """
    _fields_ = [("cbSize", wintypes.DWORD), ("DevicePath", wintypes.WCHAR * 1)]


class _OVERLAPPED(ctypes.Structure):
    _fields_ = [("Internal", ctypes.c_size_t), ("InternalHigh", ctypes.c_size_t),
                ("Offset", wintypes.DWORD), ("OffsetHigh", wintypes.DWORD),
                ("hEvent", wintypes.HANDLE)]


class _BAR_INFO(ctypes.Structure):
    """XDMA_BAR_INFO from inc/xdma_public.h: the driver's user-mode BAR mapping."""
    _fields_ = [("mappedAddress", ctypes.c_void_p), ("barLength", wintypes.ULONG)]


_SETUPAPI = ctypes.WinDLL("setupapi", use_last_error=True)
_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)

# The W (wide) exports: setupapi.dll has no ANSI SetupDiGetClassDevs. The driver samples call the
# unsuffixed names because their projects define UNICODE, so the linker resolves these.
_SetupDiGetClassDevs = _SETUPAPI.SetupDiGetClassDevsW
_SetupDiGetClassDevs.restype = wintypes.HANDLE
_SetupDiGetClassDevs.argtypes = [ctypes.POINTER(_GUID), wintypes.LPCWSTR,
                                  wintypes.HWND, wintypes.DWORD]
_SetupDiEnumDeviceInterfaces = _SETUPAPI.SetupDiEnumDeviceInterfaces
_SetupDiEnumDeviceInterfaces.argtypes = [wintypes.HANDLE, ctypes.c_void_p,
                                          ctypes.POINTER(_GUID), wintypes.DWORD,
                                          ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA)]
_SetupDiGetDeviceInterfaceDetailW = _SETUPAPI.SetupDiGetDeviceInterfaceDetailW
_SetupDiGetDeviceInterfaceDetailW.argtypes = [wintypes.HANDLE,
                                              ctypes.POINTER(_SP_DEVICE_INTERFACE_DATA),
                                              ctypes.c_void_p, wintypes.DWORD,
                                              ctypes.POINTER(wintypes.DWORD), ctypes.c_void_p]
_SetupDiDestroyDeviceInfoList = _SETUPAPI.SetupDiDestroyDeviceInfoList
_SetupDiDestroyDeviceInfoList.argtypes = [wintypes.HANDLE]
_SetupDiEnumDeviceInfo = _SETUPAPI.SetupDiEnumDeviceInfo
_SetupDiEnumDeviceInfo.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                                   ctypes.POINTER(_SP_DEVINFO_DATA)]
_SetupDiGetDeviceRegistryPropertyW = _SETUPAPI.SetupDiGetDeviceRegistryPropertyW
_SetupDiGetDeviceRegistryPropertyW.argtypes = [wintypes.HANDLE,
                                               ctypes.POINTER(_SP_DEVINFO_DATA),
                                               wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                                               ctypes.c_void_p, wintypes.DWORD,
                                               ctypes.POINTER(wintypes.DWORD)]

_CreateFileW = _KERNEL32.CreateFileW
_CreateFileW.restype = wintypes.HANDLE
_CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
                         wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
_SetFilePointerEx = _KERNEL32.SetFilePointerEx
_SetFilePointerEx.restype = wintypes.BOOL
_SetFilePointerEx.argtypes = [wintypes.HANDLE, ctypes.c_longlong, ctypes.POINTER(ctypes.c_longlong),
                              wintypes.DWORD]
_ReadFile = _KERNEL32.ReadFile
_ReadFile.restype = wintypes.BOOL
_ReadFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                      ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
_WriteFile = _KERNEL32.WriteFile
_WriteFile.restype = wintypes.BOOL
_WriteFile.argtypes = [wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD,
                       ctypes.POINTER(wintypes.DWORD), ctypes.POINTER(_OVERLAPPED)]
_DeviceIoControl = _KERNEL32.DeviceIoControl
_DeviceIoControl.restype = wintypes.BOOL
_DeviceIoControl.argtypes = [wintypes.HANDLE, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
                             ctypes.c_void_p, wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                             ctypes.c_void_p]
_CloseHandle = _KERNEL32.CloseHandle
_CloseHandle.argtypes = [wintypes.HANDLE]


def _last_error(what: str) -> OSError:
    code = ctypes.get_last_error()
    return OSError(code, f"{what} (win32 {code}: {ctypes.FormatError(code)})")


# ------------------------------------------------------------------ the driver's bad days
# ERROR_INTERNAL_ERROR. The XDMA 17.48 driver returns it for a transfer it gave up on, and the
# card never hears about it: measured on this board (Win11, XDMA 17.48.0.739 of 2018, VBS/HVCI
# on), STATUS stays at 0x0268 with ST_ERROR and ST_AXI_ERR clear across every failure.
#
# What it is not: not the address (single-threaded, the logged addresses read clean 20/20), not
# the size (same rate at 64 B and 4 KiB), not concurrency (it happens with one thread), not an
# idle link (the gaps at failure are 0.0-0.1 ms, and it fires within 70 ms of the first read).
# It is one IRP in ~7,000, at random, on either channel -- and every one of 35 tested failures
# succeeded on the first retry. So retry here, at the single IRP: one place, both directions,
# and the code above never sees it.
ERROR_INTERNAL_ERROR = 1359
RETRY_CODES = frozenset({ERROR_INTERNAL_ERROR})
RETRY_TRIES = 3
_retries = 0
_retries_lock = threading.Lock()


def retry_stats() -> int:
    """Transfers this process had to repeat since it started. 0 is a healthy link; a number
    that climbs with traffic is the driver, not the card (see RETRY_CODES)."""
    return _retries

def _attempt(call, what: str):
    """Run one driver transfer, retrying ERROR_INTERNAL_ERROR a bounded number of times.

    `call` must re-seek before it transfers: after a failed IRP the file pointer is whatever the
    driver left it as, so the retry has to start over rather than continue.
    """
    global _retries
    for i in range(RETRY_TRIES):
        try:
            return call()
        except OSError as e:
            # Only the driver's internal error. A removed device (1167), a timeout, or a short
            # read is a different problem and must reach the caller unchanged.
            if e.errno not in RETRY_CODES or i == RETRY_TRIES - 1:
                raise
            with _retries_lock:
                _retries += 1
            time.sleep(0)       # let the driver's DPC retire the failed IRP before resubmitting


def _where() -> str:
    """The first frame outside this module: " <- board.py:795 mem_write".

    Called only when a transfer fails, so it costs nothing on the good path, and it is the
    thing these messages were missing: the driver reports ERROR_INTERNAL_ERROR (1359) for a
    register read on \\user and for a DMA descriptor on c2h alike, and neither the node nor
    the caller was in the text. A 1359 in a log then says nothing about which of the two
    failed -- this does.
    """
    for f in reversed(traceback.extract_stack()[:-1]):
        if f.filename != __file__:
            return f" <- {os.path.basename(f.filename)}:{f.lineno} {f.name}"
    return ""


def guid_bytes(text: str) -> _GUID:
    """The 16 on-the-wire bytes of a GUID string. ctypes cannot fill the Data4 byte array from a
    constructor argument, so this goes through bytes."""
    import uuid
    return _GUID.from_buffer_copy(uuid.UUID(text).bytes_le)


def enumerate_device_paths() -> list[str]:
    """Every XDMA device interface path on this PC, in the driver's own order.

    The path is what CreateFile takes; the node is a suffix (\\user, \\h2c_0, ...). The order is
    SetupDiEnumDeviceInterfaces' index order, which is the same order Linux's /dev/xdma0,
    xdma1 ... get, so `--dev 0` means the same card as on Linux.
    """
    guid = guid_bytes(GUID_DEVINTERFACE_XDMA)
    info = _SetupDiGetClassDevs(ctypes.byref(guid), None, None,
                                DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
    if info == INVALID_HANDLE_VALUE:
        raise _last_error("SetupDiGetClassDevs(GUID_DEVINTERFACE_XDMA)")
    out: list[str] = []
    try:
        idx = 0
        while True:
            iface = _SP_DEVICE_INTERFACE_DATA()
            iface.cbSize = SP_DEVICE_INTERFACE_DATA_SIZE
            if not _SetupDiEnumDeviceInterfaces(info, None, ctypes.byref(guid), idx,
                                                ctypes.byref(iface)):
                break
            idx += 1
            # Two calls: the first with a zero buffer returns the size it needs, the second gets
            # the detail structure (cbSize + the null-terminated wide path). The struct declares
            # that layout, so cbSize is sizeof() and DevicePath is read through the field.
            need = wintypes.DWORD(0)
            _SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(iface), None, 0,
                                              ctypes.byref(need), None)
            if ctypes.get_last_error() != ERROR_INSUFFICIENT_BUFFER:
                raise _last_error("SetupDiGetDeviceInterfaceDetailW(size)")
            detail_sz = ctypes.sizeof(_SP_DEVICE_INTERFACE_DETAIL_DATA_W)
            # need keeps the length the driver asked for: it is both the buffer size and the value
            # the driver writes back. Do not raise it to detail_sz -- the second call takes the
            # length as an input, and a different one makes it fail with a zeroed buffer.
            buf = ctypes.create_string_buffer(max(need.value, detail_sz))
            detail = ctypes.cast(buf, ctypes.POINTER(_SP_DEVICE_INTERFACE_DETAIL_DATA_W))
            detail.contents.cbSize = detail_sz            # 8 on x64, 8 on x86 (DWORD + WCHAR[1])
            if not _SetupDiGetDeviceInterfaceDetailW(info, ctypes.byref(iface), buf, need,
                                                      None, None):
                raise _last_error("SetupDiGetDeviceInterfaceDetailW(data)")
            out.append(ctypes.wstring_at(ctypes.addressof(buf)
                                         + _SP_DEVICE_INTERFACE_DETAIL_DATA_W.DevicePath.offset))
    finally:
        _SetupDiDestroyDeviceInfoList(info)
    return out


def _devnode_prop(info, devinfo, prop: int) -> str:
    """One string property of a devnode ("" when it has none). Multi-sz values such as the
    hardware id list come back with only the first entry, which is the one carrying VEN_x."""
    buf = ctypes.create_unicode_buffer(1024)
    need = wintypes.DWORD(0)
    if not _SetupDiGetDeviceRegistryPropertyW(info, ctypes.byref(devinfo), prop, None, buf,
                                              ctypes.sizeof(buf), ctypes.byref(need)):
        return ""
    return buf.value


def enumerate_pci_functions(vendor: str = "10EE") -> list[dict]:
    """Present PCI functions of one vendor, straight from the PCI enumerator.

    enumerate_device_paths() asks the XDMA *driver* for its device interfaces, which are the
    \\\\?\\pci#... paths CreateFile takes. It returns nothing in two very different situations:
    the card is not on the bus at all (FPGA unconfigured, unpowered, link never trained) or the
    card is on the bus but XDMA.sys has not claimed it. The fixes are opposite -- load a
    bitstream versus bind the driver -- so the tools must not guess between them.

    Walking the PCI enumerator answers it: a function appears here as soon as the link trains,
    whether or not a driver is bound. Fields: hardware_id, name (the devnode's friendly name,
    empty when the driver never described it) and service (the driver bound to it, empty when
    unbound). Raising here would mean SetupAPI itself failed, which is not the card's fault.
    """
    out: list[dict] = []
    info = _SetupDiGetClassDevs(None, "PCI", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
    if info == INVALID_HANDLE_VALUE:
        raise _last_error("SetupDiGetClassDevs(PCI)")
    try:
        idx = 0
        while True:
            devinfo = _SP_DEVINFO_DATA()
            devinfo.cbSize = ctypes.sizeof(_SP_DEVINFO_DATA)
            if not _SetupDiEnumDeviceInfo(info, idx, ctypes.byref(devinfo)):
                break
            idx += 1
            hwid = _devnode_prop(info, devinfo, SPDRP_HARDWAREID)
            if f"VEN_{vendor.upper()}" not in hwid.upper():
                continue
            out.append({"hardware_id": hwid,
                        "name": _devnode_prop(info, devinfo, SPDRP_FRIENDLYNAME),
                        "service": _devnode_prop(info, devinfo, SPDRP_SERVICE)})
    finally:
        _SetupDiDestroyDeviceInfoList(info)
    return out


def _open(path: str, access: int) -> int:
    h = _CreateFileW(path, access, 0, None, OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
    if h == INVALID_HANDLE_VALUE:
        raise _last_error(f"CreateFile({path})")
    return int(h)


def _read_exact(h: int, off: int, n: int, node: str = "user") -> bytes:
    """n bytes at BAR/DMA offset `off`. Short reads are an error here, not a resume: the driver
    returns what the transfer moved, and a short one means the card or the link dropped it."""
    def once() -> bytes:
        if not _SetFilePointerEx(h, off, None, 0):      # FILE_BEGIN
            raise _last_error(f"SetFilePointerEx({off:#x})")
        buf = ctypes.create_string_buffer(n)
        got = wintypes.DWORD(0)
        if not _ReadFile(h, buf, n, ctypes.byref(got), None):
            raise _last_error(f"ReadFile({n} bytes at {off:#x}) on {node}{_where()}")
        if got.value != n:
            raise OSError(f"short read at {off:#x}: {got.value} of {n} bytes")
        return buf.raw
    return _attempt(once, "read")


def _write_exact(h: int, off: int, data, node: str = "user") -> None:
    """Write `data` (bytes-like or a plain int, the register case) at card offset `off`."""
    if isinstance(data, int):
        data = data.to_bytes(4, "little") if off % 4 == 0 else data.to_bytes(8, "little")
    mv = memoryview(data).cast("B")
    n = mv.nbytes
    # A c_void_p argument does not accept a memoryview (ctypes raises "cannot be interpreted as
    # ctypes.c_void_p"), so wrap the buffer as a char array and pass that: it is a ctypes object,
    # it shares the caller's memory (no copy), and it keeps the buffer alive across the call.
    # from_buffer needs a writable buffer, so a read-only view (memoryview of bytes / of a
    # read-only numpy array) is copied; a writable one (the mem_write data path) is not.
    # Done once, outside the retry: the same bytes go out again, so a retried write is idempotent.
    try:
        src = (ctypes.c_char * n).from_buffer(mv)
    except TypeError:
        src = (ctypes.c_char * n).from_buffer_copy(bytes(mv))

    def once() -> None:
        if not _SetFilePointerEx(h, off, None, 0):
            raise _last_error(f"SetFilePointerEx({off:#x})")
        if not _WriteFile(h, src, n, None, None):
            raise _last_error(f"WriteFile({n} bytes at {off:#x}) on {node}{_where()}")
    _attempt(once, "write")


def _read_into(h: int, off: int, n: int, mv: memoryview, node: str = "c2h") -> int:
    """n bytes at `off` straight into `mv` (no intermediate bytes object)."""
    # from_buffer needs a writable view; a read-only one gets a scratch copy (never the card's
    # DMA path, which always hands over a writable numpy buffer).
    copied = False
    try:
        dst = (ctypes.c_char * n).from_buffer(mv)
    except TypeError:
        dst, copied = (ctypes.c_char * n)(), True

    def once() -> int:
        if not _SetFilePointerEx(h, off, None, 0):
            raise _last_error(f"SetFilePointerEx({off:#x})")
        got = wintypes.DWORD(0)
        if not _ReadFile(h, dst, n, ctypes.byref(got), None):
            raise _last_error(f"ReadFile({n} bytes at {off:#x}) on {node}{_where()}")
        return got.value

    got = _attempt(once, "read")
    if copied:
        mv[:got] = bytes(bytearray(dst)[:got])
    return got


class _DmaLock:
    """One DMA call on the card at a time, per process: a host->card and a card->host call never
    overlap. Same in-process thread lock as board._DmaLock (board.py documents why: the card
    slips host->card data when the two overlap), minus the flock: on Windows the per-process
    thread lock plus the DeviceLock file lock cover what the Linux flock covered across
    processes."""

    def __init__(self):
        self._t = threading.RLock()

    def __enter__(self):
        self._t.acquire()
        return self

    def __exit__(self, *exc):
        self._t.release()


_DMA_LOCK = _DmaLock()


class WinXdmaTransport:
    """The card through the Xilinx XDMA Windows driver.

    dev: the card's index ("0", "xdma0", or a full device path). "0" is the first enumerated
    XDMA device, matching Linux's /dev/xdma0. dma=False opens only the register node (monitors:
    no DMA channel is touched).
    """

    ecc = True                  # the card's DRAM needs Board.scrub after configuration
    threaded = True             # Board may run the DMA calls in a worker thread
    streams = True              # DMA while the accelerator runs
    run_h2c = RUN_H2C
    host_idle = 0.0

    @property
    def retries(self) -> int:
        """Transfers this process had to repeat. Read by the server's telemetry so link health
        is a number in /status, not something an operator infers from a log. Module-level, so
        every handle in the process reports the same count."""
        return _retries
    # Not batched: that is the Verilator board model's script interface (board.SimTransport),
    # not a property of a driver.
    batched = False

    def __init__(self, dev: str = "0", dma: bool = True):
        self.dev = dev
        path = self._resolve(dev)
        # devname is the card's identity for the lock and the status file, so it must come
        # out the SAME for every way of naming the card: --dev 0, --dev xdma0 and an
        # explicit device path all have to land on xdma0. Otherwise they take different
        # locks (so the exclusion is not exclusive) and otpu-smi reads a file nobody wrote.
        self.base = path
        i = _index_of(dev)
        self.devname = f"xdma{i if i >= 0 else _index_of_path(path)}"
        self._dma_lock = _DMA_LOCK
        self.h2c = self.c2h = -1
        self._bar = None
        self.node_user = self.node_h2c = self.node_c2h = ""
        try:
            if dma:
                self.node_h2c = path + "\\h2c_0"
                self.node_c2h = path + "\\c2h_0"
                self.h2c = _open(self.node_h2c, GENERIC_WRITE)
                self.c2h = _open(self.node_c2h, GENERIC_READ)
            self.node_user = path + "\\user"
            self._user = _open(self.node_user, GENERIC_READ | GENERIC_WRITE)
            self.words = None       # set by map_bar(); register access goes through ReadFile
        except BaseException:
            self.close()
            raise
        if os.environ.get("OTPU_WIN_MAP_BAR", "0") == "1":
            try:
                self.map_bar()
            except OSError as e:
                print(f"otpu-win: BAR0 mapping unavailable ({e}); register access through "
                      "ReadFile/WriteFile", file=sys.stderr)

    # ------------------------------------------------------------------ setup
    @staticmethod
    def _resolve(dev: str) -> str:
        r"""The Windows device path for a device spec. Accepts everything the tools and the
        shared code pass around: "0", "xdma0", "xdma_0", the Linux-style "/dev/xdma0" that
        otpu-smi's device list produces on this port (compat.find_devices names the cards
        the Linux way so a report reads the same on both), and an explicit \\?\pci#... path."""
        d = str(dev).strip()
        if d.startswith("\\\\"):
            return d                      # an explicit device path
        paths = enumerate_device_paths()
        if not paths:
            # Same distinction devices makes: absent from the bus is a bitstream/power problem,
            # present-but-unbound is a driver problem. Neither is fixed by rescanning blindly.
            try:
                pci = enumerate_pci_functions()
            except OSError:
                pci = []
            if pci:
                raise OSError(
                    "the card is on the PCIe bus but exposes no XDMA interface "
                    f"({pci[0]['hardware_id']}): the driver is not bound "
                    f"(driver={pci[0]['service'] or 'none'}). See win_test/README.md step 3.")
            raise OSError(
                "no Xilinx (VEN_10EE) device on the PCIe bus: the FPGA has no bitstream, or "
                "the card is unpowered / its link never trained. Program it over JTAG "
                "(win_test/scripts/program_bit.ps1), then rescan (scripts/rescan_pcie.ps1).")
        i = _index_of(d)
        if not 0 <= i < len(paths):
            raise OSError(f"XDMA device {dev} out of range: {len(paths)} device(s) present")
        return paths[i]

    def map_bar(self) -> None:
        """Ask the driver for a user-mode mapping of BAR0 (IOCTL_MAP_BAR) and serve register
        accesses from it. Optional: ReadFile/WriteFile always works, this is faster."""
        info = _BAR_INFO()
        got = wintypes.DWORD(0)
        if not _DeviceIoControl(self._user, IOCTL_MAP_BAR, None, 0, ctypes.byref(info),
                                ctypes.sizeof(info), ctypes.byref(got), None):
            raise _last_error("DeviceIoControl(IOCTL_MAP_BAR)")
        if not info.mappedAddress or info.barLength < 0x10000:
            raise OSError("the driver returned no BAR0 mapping")
        # The driver mapped MmNonCached BAR0 into user space: a memoryview over it is exactly
        # what the Linux transport gets from mmap(), so reg_read/reg_write keep their shape.
        self.words = memoryview(
            (ctypes.c_char * info.barLength).from_address(info.mappedAddress)).cast("I")

    def close(self) -> None:
        """Close the device handles (the mapping dies with the \\user handle)."""
        self.words = None
        for name in ("_user", "h2c", "c2h"):
            h = getattr(self, name, None)
            if isinstance(h, int) and h >= 0:
                _CloseHandle(h)
                setattr(self, name, None if name == "_user" else -1)
        self.h2c = self.c2h = -1

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()

    # ------------------------------------------------------------------ DMA
    def _stage(self, n: int) -> np.ndarray:
        """A writable contiguous bounce buffer of n bytes (the sub-beat merge path needs one;
        the Linux transport also uses it for placement, which the Windows driver does not
        need)."""
        if getattr(self, "_stage_buf", None) is None:
            self._stage_buf = np.empty(DMA_CHUNK + 8192, np.uint8)
        return self._stage_buf[:n]

    def mem_write(self, ch: int, off: int, data: np.ndarray) -> None:
        """Whole 64-byte beats only: a range that does not start and end on a beat boundary is
        widened, its edge beats read and merged here (a sub-beat write can wedge the card's
        write path; docs/host.md "Sub-beat writes").

        The read-merge-write is ONE critical section, not three. It used to take the lock per
        transfer, so another thread (the telemetry thread, another turn) could start a DMA
        between the edge-beat read and the write that puts the beat back -- which is the
        documented way to lose the card's own store into that beat, and on the Windows driver
        is also the window where a 1359 is seen.
        """
        a = np.ascontiguousarray(data, np.uint8).reshape(-1)
        if len(a) == 0:
            return
        with self._dma_lock:            # RLock: mem_read below re-enters it
            if off % BEAT or len(a) % BEAT:
                o0 = off // BEAT * BEAT
                o1 = -(-(off + len(a)) // BEAT) * BEAT
                if o1 - o0 == BEAT:
                    buf = self.mem_read(ch, o0, BEAT, why="rmw-edge")
                else:
                    buf = np.empty(o1 - o0, np.uint8)
                    buf[:BEAT] = self.mem_read(ch, o0, BEAT, why="rmw-edge")
                    buf[-BEAT:] = self.mem_read(ch, o1 - BEAT, BEAT, why="rmw-edge")
                buf[off - o0:off - o0 + len(a)] = a
                a, off = buf, o0
            base, pos = BASE[ch] + off, 0
            while pos < len(a):
                k = min(DMA_CHUNK, len(a) - pos)
                _write_exact(self.h2c, base + pos, a[pos:pos + k], node=f"h2c ch{ch}")
                pos += k

    def mem_read(self, ch: int, off: int, n: int, out: np.ndarray | None = None,
                 why: str = "read") -> np.ndarray:
        """n bytes of channel `ch` at `off` into `out` (or a fresh buffer).

        `why` only labels a failure ("rmw-edge": the beat a sub-beat write read back to merge
        into), because the driver's message has no idea what the call was for.
        """
        base, pos = BASE[ch] + off, 0
        buf = out if out is not None else np.empty(n, np.uint8)
        mv = memoryview(buf).cast("B")
        with self._dma_lock:            # one logical read: no write slips into the middle of it
            while pos < n:
                want = min(DMA_CHUNK, n - pos)
                k = _read_into(self.c2h, base + pos, want, mv[pos:pos + want],
                               node=f"c2h ch{ch} {why}")
                if k <= 0:
                    raise IOError(f"XDMA c2h read failed at {base + pos:#x}")
                pos += k
        return buf

    # ------------------------------------------------------------------ registers
    # Register access takes the same lock as the DMA calls. On Linux the registers are an mmap
    # of BAR0, so a read there cannot disturb a transfer; here every access is a synchronous
    # ReadFile/WriteFile IRP on one \user handle, and the resident decode makes them arrive from
    # several threads at once (the scheduler thread's wait_halted poll, otpu-server's telemetry
    # thread sampling the counters, the run's own SNAP writes). The vendor's Windows driver is
    # written for the single-threaded sample it ships with: interleaving IRPs is not something
    # its queue design covers, and the failure it returns for that is 1359 -- the same code a
    # broken DMA descriptor returns, which is why it looked like a DMA fault.
    def reg_write(self, off: int, val: int) -> None:
        if self.words is not None:
            self.words[off >> 2] = val & 0xFFFFFFFF
            return
        with self._dma_lock:
            _write_exact(self._user, off, struct_pack_u32(val & 0xFFFFFFFF), node="user reg")

    def reg_read(self, off: int) -> int:
        if self.words is not None:
            return self.words[off >> 2]
        with self._dma_lock:
            return int.from_bytes(_read_exact(self._user, off, 4, node="user reg"), "little")

    def reg_read_many(self, offs: list[int]) -> list[int]:
        """Several registers in one 4-byte-aligned span where they are contiguous (a counter
        block): one ReadFile instead of one per register. Not worth it for scattered offsets."""
        if self.words is not None:
            return [self.words[o >> 2] for o in offs]
        # step 4, not 1: the offsets are byte offsets of 32-bit registers, so a counter block is
        # [0x24, 0x28, 0x2c, ...] and `range(lo, lo + 4n)` (step 1) never matched it -- every
        # block went out as one IRP per register, which is 16 IRPs where the comment above
        # promises one, and is the wrong thing to do to this driver.
        if len(offs) > 2 and offs == list(range(offs[0], offs[0] + 4 * len(offs), 4)):
            lo = offs[0] & ~3
            with self._dma_lock:
                raw = _read_exact(self._user, lo, 4 * len(offs) + (offs[0] - lo),
                                  node="user reg")
            return [int.from_bytes(raw[(o - lo):(o - lo) + 4], "little") for o in offs]
        return [self.reg_read(o) for o in offs]

    def poll(self, off: int, mask: int, val: int, timeout: float = 600.0,
             expect: float = 0.0) -> int:
        """Wait until (reg & mask) == val. Same shape as board.XdmaTransport.poll: back-to-back
        reads for the first POLL_SPIN, then sleeps of elapsed/32 so the wake-up is a few percent
        of the run late. expect: the wait the caller expects (seconds), from the previous run.
        """
        t0 = time.perf_counter()
        spin = max(expect, 0.0) + POLL_SPIN
        self.poll_exact = False
        while True:
            r = self.reg_read(off)
            if r & mask == val:
                return r
            self.poll_exact = True
            el = time.perf_counter() - t0
            if el > timeout:
                raise TimeoutError(f"register {off:#x} = {r:#x}, waiting for {val:#x}/{mask:#x}")
            if el > spin:
                late = el - max(expect, 0.0)
                time.sleep(min(POLL_MAX_SLEEP, max(POLL_MIN_SLEEP, late / 32)))
                self.poll_exact = False


def struct_pack_u32(v: int) -> bytes:
    return v.to_bytes(4, "little")


def _is_index(dev: str) -> bool:
    return dev.isdigit()


_XDMA_INDEX = re.compile(r"^(?:/dev/)?xdma[_-]?(\d+)$")


def _index_of(dev: str) -> int:
    """The card's index out of a device spec: "0", "xdma0", "xdma_1", "/dev/xdma0" -- the
    shared code names cards the Linux way so a report reads the same on both platforms, and
    this is what has to accept that spelling. A spec that is none of those is not an index
    and must not be mined for digits; see _index_of_path."""
    d = str(dev).strip()
    if d.isdigit():
        return int(d)
    m = _XDMA_INDEX.match(d.lower())
    return int(m.group(1)) if m else -1


def _index_of_path(path: str) -> int:
    """Which enumerated card a resolved device path is, by position in the enumeration --
    the same order `--dev 0` addresses. Parsing the digits out of the path instead would
    concatenate the PCI vendor/device ids, the bus number and the interface GUID's digits
    into nonsense: the card came out named
    xdma10702845410016122860000080039747496547002069199.

    That name was the lock file AND the status file, so `otpu-smi --dev 0` (which reads
    xdma0.json) never saw a running server, and two processes naming the card differently
    took different locks -- the exclusion was not actually exclusive.

    A path that is not in the enumeration (a card that just went away, a stale status file)
    falls back to 0: one card is the case that has ever been seen on this port, and a wrong
    lock name is better than refusing to serve."""
    try:
        paths = enumerate_device_paths()
    except OSError:
        paths = []
    try:
        return paths.index(path)
    except ValueError:
        pass
    # the enumeration differs in case or prefix sometimes; match on the GUID when we can
    guid = path.rpartition("#")[2].partition("{")[2]
    if guid:
        for i, p in enumerate(paths):
            if guid.lower() in p.lower():
                return i
    return 0