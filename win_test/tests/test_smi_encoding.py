"""The status table must survive the stream it is written to -- no card needed.

The bug: `otpu-smi` drew its frame and its bars with box-drawing and block characters, and a
redirected stream is encoded with the locale's code page, not the console's Unicode API. On a
Chinese Windows that is cp936, which has █ and │ but **not** ░ (U+2591), so this

    Watch-Command { python -m otpuwin smi } -Interval 5      # watch.ps1 pipes through Tee-Object

died every round after the card had been read successfully:

    print(table(devs))
    UnicodeEncodeError: 'gbk' codec can't encode character '\u2591' in position 726

i.e. the tool lost a reading it already had, to a font. smi.glyphs() now picks each drawing
character from what the stream can encode (ASCII as the floor) and table() ends with a pass that
makes the whole report encodable, so:

    python win_test/tests/test_smi_encoding.py

Run it after touching smi.py's output section (glyphs/_bar/_line/_head/_portable).
"""
from __future__ import annotations

import io
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# opentpu.host imports fcntl at module scope; on Windows the shim has to be in sys.modules
# first, the same way every otpuwin tool does it. Without this the file only ran under a stub.
from otpuwin import compat                                        # noqa: E402
compat.install()

from opentpu.host import smi                                      # noqa: E402

W = smi.W
results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


# A card that is up, busy, and has a process on it: every row of the table, bars included.
DEV = {
    "device": "/dev/xdma0", "ok": True, "link": "ok", "pcie": "5.0 GT/s x8", "regmap": 3,
    "bitstream": {"D": 64, "MCOLS": 8, "LANES": 4, "core_mhz": 133.0,
                  "build_id": 0x1234ABCD, "ddr_mts": 1066},
    "calib": (True, True), "status": 0, "running": True, "caps": {"i2c": True}, "temp_c": 41.0,
    "util": {"RUNNING": 0.72, "MXU_BUSY": 0.81, "MXU_MAC": 0.63, "VPU_BUSY": 0.04,
             "QNT_BUSY": 0.11, "DMA_BUSY": 0.30, "MXU_STARVE": 0.18, "TMEM_DENY": 0.02,
             "DRAM_WAIT": 0.05, "DRAM": 0.40},
    "sample": {"cycles": 133_000_000, "seconds": 1.0, "ipc": 1.2e-3, "dram_beats": 53_000_000},
    "dram_gbs": 4.64, "dram_rd_gbs": 3.1, "dram_wr_gbs": 1.5,
    "dram": {"total": 512 << 20, "free": 300 << 20,
             "kv_used": 40 << 20, "kv_capacity": 128 << 20},
    "power": {"w": 21.4}, "measured": {"w": None, "board_temp_c": 38.0},
    "process": {"pid": 4242, "argv": ["python", "-m", "otpu_server"], "model": "lfm2",
                "tokens": 812, "tok_s_device": 56.1, "tok_s_wall": 54.0},
}
DEAD = {"device": "/dev/xdma1", "ok": False, "link": "down (registers read 0xffffffff)"}


def render(enc: str, devs: list[dict]) -> tuple[str, bytes]:
    """table() written to a stream of `enc`, as the tool does it: strict, so a glyph the code
    page lacks raises UnicodeEncodeError exactly where the monitor did."""
    buf = io.BytesIO()
    w = io.TextIOWrapper(buf, encoding=enc, errors="strict", newline="\n")
    old, sys.stdout = sys.stdout, w
    try:
        text = smi.table(devs)
        print(text)
        w.flush()
    finally:
        sys.stdout = old
    return text, buf.getvalue()


# ------------------------------------------------------------------ the character that broke it
try:
    "\u2591".encode("gbk")
    cp936_lacks_shade = False
except UnicodeEncodeError:
    cp936_lacks_shade = True
case("cp936 really cannot carry ░ -- the character that killed the monitor", cp936_lacks_shade,
     "so a fixed glyph set cannot work on a pipe here")

# ------------------------------------------------------------------ every stream, one shape
for enc in ("utf-8", "gbk", "cp437", "ascii"):
    for label, devs in (("a live card", [DEV]), ("a dead link", [DEAD]), ("two cards", [DEV, DEAD])):
        try:
            text, raw = render(enc, devs)
            widths = sorted({len(line) for line in text.splitlines()})
            case(f"{enc}: {label} prints", True,
                 f"{len(raw)} bytes, {len(text.splitlines())} lines")
            case(f"{enc}: {label} keeps the {W}-column frame", widths == [W], str(widths))
        except UnicodeEncodeError as e:
            case(f"{enc}: {label} prints", False, f"UnicodeEncodeError: {e}")

# the sets differ exactly as far as they have to: pgbk keeps the frame, only the shade goes
g_utf, g_gbk, g_asc = smi.glyphs("utf-8"), smi.glyphs("gbk"), smi.glyphs("ascii")
case("utf-8 gets the full set", (g_utf["bar_full"], g_utf["bar_empty"]) == ("█", "░"),
     repr(g_utf["bar_full"] + g_utf["bar_empty"]))
case("cp936 keeps the frame and loses only ░", g_gbk["tl"] == "╭" and g_gbk["bar_empty"] == "-",
     repr(g_gbk["tl"] + g_gbk["h"] + g_gbk["tr"]))
case("ascii gets a plain table", (g_asc["tl"], g_asc["bar_full"], g_asc["bar_empty"]) == ("+", "#", "-"),
     repr(g_asc["tl"] + g_asc["bar_full"] + g_asc["bar_empty"]))

# ------------------------------------------------------------------ nothing the card says is lost
# The floor: a report goes out even when the stream cannot spell what the card reported (a
# Chinese model name, a path). It must degrade to '?', not take the reading with it.
CN = dict(DEV, process=dict(DEV["process"], model="LFM2.5-230M 中文"))
text_cn, _ = render("gbk", [CN])
case("a Chinese model name survives cp936", "中文" in text_cn)
text_asc, _ = render("ascii", [CN])
case("and degrades to '?' on an ASCII stream, without raising", text_asc.isascii(),
     [c for c in set(text_asc) if not c.isascii()][:4])
case("the ASCII report is still a table", sorted({len(x) for x in text_asc.splitlines()}) == [W])

# the counters a monitor reads must be in there whichever set was used
for enc in ("utf-8", "gbk", "ascii"):
    t, _ = render(enc, [DEV])
    case(f"{enc}: the reading is intact (util/bw/tok/s)", all(
        s in t for s in ("MXU", "81%", "4.64 GB/s", "56.10 tok/s", "PID 4242")), enc)

npass = sum(1 for ok, _, _ in results if ok)
print(f"\n{npass}/{len(results)} checks passed")
sys.exit(0 if npass == len(results) else 1)
