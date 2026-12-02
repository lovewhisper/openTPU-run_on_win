"""A served openTPU: the card behind an HTTP API.

The card is one model image and one KV cache (docs/board.md, docs/host.md): two inferences
cannot run on it at once, and a context cannot be copied off it (nothing exports the cache).
So a server here is not a pool of workers but a queue in front of one engine:

  device.py     one Engine on the card: load, chat, telemetry; owns the device lock
  scheduler.py  the queue: sessions with their KV pinned, FIFO inside a session, one at a time
  api.py        OpenAI-compatible HTTP: /v1/chat/completions, /v1/completions, /v1/models,
                SSE streaming, and the board's own numbers under /api/v1/tpu
  __main__.py   `python -m otpuserver` / the otpu-server command

Nothing in opentpu/ is modified; the Windows port's shims (win_test/otpuwin/compat.py) are
installed by the entry point before opentpu.host is imported, as every other Windows tool does.
"""
from __future__ import annotations

__version__ = "0.1.0"
