"""The card as the server sees it: one model loaded, one chat, the board's counters.

`Device` owns the exclusive device lock (opentpu.host.runstate.DeviceLock, the same lock
otpu-lock takes) for the whole life of the process. It is what makes the server safe to start
while someone is in otpu-chat: the second one waits or refuses, exactly as the tools do
(OTPU_LOCK_WAIT). Inside the process the scheduler serializes, so the lock is taken once
rather than per request -- taking it per request would let another runner in between and
cost the whole model image a reload.

Engine construction follows otpu-chat's main() exactly (opentpu/host/chat.py): the same
backend selection, the same weight formats, the same resident decode and program cache
settings, so a served reply is the reply the same prompt gets on the command line.
"""
from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from .config import ServerConfig


def model_dir_(name) -> Path:
    """Where a model lives.

    opentpu.llm.model_dir resolves a short name against the repository's models/ directory.
    On the Windows port the checkpoints sit in win_test/models instead (win_test/README.md),
    and OTPU_MODELS_DIR overrides both -- so a short name works wherever the weights were
    put, and an explicit path is always taken as given."""
    from opentpu.llm import MODELS, model_dir

    if name in MODELS:
        override = os.environ.get("OTPU_MODELS_DIR")
        if override:
            p = Path(override) / MODELS[name]
            if p.exists():
                return p
        root = Path(__file__).resolve().parents[2]
        win = root / "win_test" / "models" / MODELS[name]
        if win.exists():
            return win
    return model_dir(name)


class DeviceBusy(RuntimeError):
    """Another process holds the card. The message is the one runstate.DeviceBusy gives."""


class DeviceError(RuntimeError):
    """The card could not be brought up (no card, wrong bitstream, model does not fit)."""


@dataclass
class Telemetry:
    """What the board reports about itself, for /api/v1/tpu/status and /metrics."""

    device: str = ""                  # "board 0" / "ISA simulator"
    model: str = ""
    weights: str = ""                 # "int8, head int8" (chat.weights_label)
    build_id: str | None = None
    core_khz: float | None = None
    clock_mhz: float = 0.0
    dram_bytes: int = 0
    dram_used_bytes: int = 0
    kv_cap: int = 0
    kv_used: int = 0
    temperature: float | None = None
    power_w: float | None = None
    dram_bw_gbs: float | None = None
    busy_pct: dict = field(default_factory=dict)     # per-unit utilization
    extra: dict = field(default_factory=dict)


class Device:
    """The loaded model on the card. `load()` is slow (seconds to minutes: it quantizes the
    weights and builds the image), so it is done once at startup and the engine is kept for
    the life of the process; a model change is a restart with --model."""

    def __init__(self, cfg: ServerConfig):
        self.cfg = cfg
        self.lock = None
        self.board = None              # opentpu.host.board.Board, telemetry only
        self.backend = None            # the BoardBackend the engine writes through
        self.engine = None
        self.chat = None
        self.tok = None
        self.spec = None
        self.telemetry = Telemetry()
        self._snap = None               # the counters' previous sample (rates are a delta)
        self._info_at = 0.0             # when the temperature was last re-read
        self.loaded_at = 0.0
        self._lock_wait_logged = False
        # sample() must not raise (a /status has to answer while the card runs), but "must not
        # raise" turned into "never say anything": the first failure of a request -- the one
        # with the real cause -- was dropped on the floor by a bare `except: pass`, so a 1359
        # in the log looked like it came from nowhere. Count them and publish the last one.
        self._sample_errors = 0
        self._sample_last = None

    # ------------------------------------------------------------------ bring-up
    def acquire(self) -> None:
        """Take the device lock. Honours OTPU_LOCK_WAIT like the tools; raises DeviceBusy."""
        from opentpu.host.runstate import DeviceBusy as _Busy, DeviceLock

        name = self.cfg.device_name
        try:
            self.lock = DeviceLock(name, wait=self.cfg.lock_wait)
        except _Busy as e:
            raise DeviceBusy(str(e)) from None

    def load(self, log=print) -> dict:
        """Load the model onto the card and build a Chat over it. Returns what was loaded."""
        from opentpu.llm import load_spec
        from opentpu.host.chat import Chat, make_backend, weights_label
        from opentpu.llm.formats import auto as fmt_auto

        cfg = self.cfg
        path = model_dir_(cfg.model)
        log(f"loading {path.name} onto openTPU ({cfg.backend}) ...")
        t0 = time.perf_counter()

        from transformers import AutoTokenizer
        self.tok = AutoTokenizer.from_pretrained(path)
        self.spec = load_spec(path)
        wformat = fmt_auto(self.spec, cfg.wformat)

        from opentpu.host.board import ConfigMismatch
        try:
            backend, dev_cfg = make_backend(cfg.backend, self.spec, cfg.cap, cfg.device,
                                            path.name, lookup=not cfg.per_position,
                                            wformat=wformat, head_format=cfg.head_format)
            from opentpu.llm.qwen3 import Engine, load_weights
            self.engine = Engine(self.spec, load_weights(path), cap=cfg.cap, cfg=dev_cfg,
                                 backend=backend, wformat=wformat,
                                 head_format=cfg.head_format, resident=not cfg.per_position,
                                 prog_cache=not cfg.no_prog_cache,
                                 prompt_runs=not cfg.no_prompt_runs)
        except ConfigMismatch as e:
            raise DeviceError(str(e)) from None

        self.backend = getattr(self.engine, "backend", None)
        weights = weights_label(self.engine.image, wformat)
        self.telemetry.weights = weights
        if getattr(self.backend, "status", None) is not None:
            self.backend.status.update(weights=weights)

        sp = self._sampling_defaults()
        pick = self._make_pick(**sp)
        clock = 0.0
        info = getattr(self.backend, "info", None) or {}
        if cfg.backend.startswith("board") and info.get("core_khz"):
            clock = cfg.clock_mhz or info["core_khz"] / 1e3
        self.chat = Chat(self.engine, self.tok, cfg.think, pick, cfg.max_new, clock_mhz=clock)

        self.telemetry.model = path.name
        self.telemetry.clock_mhz = clock
        self.telemetry.kv_cap = cfg.cap
        self.telemetry.build_id = info.get("build_id")
        self.telemetry.core_khz = info.get("core_khz")
        self.telemetry.device = {"board": f"board {cfg.device}",
                                 "board-sim": "Verilator board model"}.get(
                                     cfg.backend, "ISA simulator (host)")
        self._fill_dram()
        self.loaded_at = time.time()
        log(f"ready in {time.perf_counter() - t0:.1f}s: {path.name}, {weights}, "
            f"{self.telemetry.device}")
        return self.info()

    def _sampling_defaults(self) -> dict:
        """The model's generation_config.json (opentpu.host.chat.sampling does this for the
        CLI; here the fields we need, so a served reply samples like the command line)."""
        from opentpu.host.chat import SAMPLING

        cfg, out = self.cfg, {"temperature": 0.7, "top_k": 20, "top_p": 0.8,
                              "repetition_penalty": 1.0, "seed": None}
        gc = Path(model_dir_(self.cfg.model)) / "generation_config.json"
        if gc.exists():
            import json
            g = json.loads(gc.read_text())
            for k in ("temperature", "top_k", "top_p", "repetition_penalty"):
                if g.get(k) is not None:
                    out[k] = g[k]
        else:
            model_type = getattr(self.spec, "family", None)
            for name, d in SAMPLING.items():
                if name == model_type:
                    out.update(d)
                    break
        return out

    def _make_pick(self, temperature, top_k, top_p, seed, repetition_penalty=1.0):
        from opentpu.host.chat import sampler

        return sampler(temperature, top_k, top_p, seed, repetition_penalty,
                       getattr(self.spec, "softcap", None))

    def _fill_dram(self) -> None:
        cfg = self.cfg
        try:
            self.telemetry.dram_bytes = int(getattr(self.engine.cfg, "DRAM_BYTES", 0))
        except Exception:
            pass
        if hasattr(self.backend, "image_bytes"):
            self.telemetry.dram_used_bytes = int(self.backend.image_bytes)

    # ------------------------------------------------------------------ inference
    def chat_turn(self, text: str, on_update=None, stop=None, max_new=None, history=None):
        """One turn on the resident KV cache. `on_update(delta, turn)` streams; `stop()`
        polled between device runs (the reply so far is kept). `history` is the conversation
        this turn answers into, in OpenAI message form -- the roles have to reach the chat
        template intact, or the model is asked a different question than the client sent.
        Returns (reply, Turn)."""
        old_max = self.chat.max_new
        if max_new:
            self.chat.max_new = int(max_new)
        try:
            return self.chat.ask(text, on_update=on_update, stop=stop or (lambda: False),
                                 history=history)
        finally:
            self.chat.max_new = old_max

    def reset(self) -> None:
        if self.chat is not None:
            self.chat.reset()

    def new_chat(self, **pick_kw) -> None:
        """A fresh context on the same engine (a session that timed out and is coming back)."""
        from opentpu.host.chat import Chat

        old_max = self.chat.max_new if self.chat else self.cfg.max_new
        self.chat = Chat(self.engine, self.tok, self.cfg.think,
                         self._make_pick(**self._sampling_defaults()), old_max,
                         clock_mhz=self.telemetry.clock_mhz)

    # ------------------------------------------------------------------ telemetry
    def sample(self) -> Telemetry:
        """Poll the board's counters. Never raises: /status must answer while the card runs.

        Two snapshots and the delta between them give the rates (opentpu.host.board.rates:
        per-unit utilization and DRAM GB/s); the temperature is a register value, read with
        the info dict. A register map 1 bitstream has neither, and then these stay None."""
        from opentpu.host.board import rates

        t = self.telemetry
        board = None                    # set below; also keeps the second block from a NameError
        # BoardBackend holds `info` as a plain dict (the Board read once at construction) and
        # the live registers on `.board`, so the counters come from there.
        be = self.backend
        try:
            i = getattr(be, "info", None)
            info = i() if callable(i) else (i or {})
            board = getattr(be, "board", None)
            # BoardBackend caches info at construction; the temperature moves, so re-read
            # it from the Board once a second (a register read, not a DMA).
            if board is not None and time.time() - self._info_at > 1.0:
                fresh = board.info()
                if isinstance(info, dict) and fresh.get("temp_c") is not None:
                    info = {**info, "temp_c": fresh["temp_c"]}
                self._info_at = time.time()
            if info.get("temp_c") is not None:
                t.temperature = info["temp_c"]
            t.core_khz = t.core_khz or info.get("core_khz")
        except Exception as e:
            # Keep answering with what was already there, but stop hiding it.
            self._sample_errors += 1
            self._sample_last = f"{type(e).__name__}: {e}"
            if os.environ.get("OTPU_SERVER_DEBUG"):
                import traceback
                traceback.print_exc()
        try:
            snap = getattr(board, "snapshot", None) if board is not None else None
            now = snap() if callable(snap) else None
            if now and self._snap is not None:
                r = rates(self._snap, now, t.core_khz)
                t.dram_bw_gbs = r.get("dram_gbs")
                # the utilization is a fraction of the cycles; the API reports percent
                t.busy_pct = {k: v * 100.0 for k, v in (r.get("util") or {}).items()
                              if v is not None}
                t.extra = {"ipc": r.get("ipc"), "cycles": r.get("cycles"),
                           "dram_read_gbs": r.get("dram_rd_gbs"),
                           "dram_write_gbs": r.get("dram_wr_gbs")}
            if now:
                self._snap = now
        except Exception as e:
            self._sample_errors += 1
            self._sample_last = f"{type(e).__name__}: {e}"
            if os.environ.get("OTPU_SERVER_DEBUG"):
                import traceback
                traceback.print_exc()
        try:
            kv = int(getattr(self.engine, "pos", 0))
            t.kv_used = kv
        except Exception:
            pass
        if self._sample_errors:
            # Published through extra, which /api/v1/tpu/status already serialises: a monitor
            # sees the count without a new endpoint, and a nonzero value says "a sample failed"
            # instead of leaving the operator to infer it from a frozen temperature.
            t.extra = {**t.extra, "sample_errors": self._sample_errors,
                       "sample_last_error": self._sample_last}
        # Link health: transfers the transport had to repeat. Present only on the Windows XDMA
        # transport (Linux and the simulators have no such driver quirk), so getattr rather
        # than a hasattr/import dance. A number that grows faster than the traffic does is the
        # driver degrading -- see win_test/README.md on the 1359.
        n = getattr(getattr(board, "t", None), "retries", None)
        if n is not None:
            t.extra = {**t.extra, "dma_retries": n}
        return t

    def info(self) -> dict:
        t = self.telemetry
        return {
            "model": t.model,
            "device": t.device,
            "weights": t.weights,
            "build_id": f"{t.build_id:08x}" if t.build_id is not None else None,
            "core_khz": t.core_khz,
            "clock_mhz": t.clock_mhz or None,
            "kv_capacity": t.kv_cap,
            "kv_used": t.kv_used,
            "max_new": self.cfg.max_new,
            "loaded_at": self.loaded_at or None,
        }

    def close(self) -> None:
        """Let the card go. The Board inside the backend holds the transport; the lock we took
        is released so the next otpu-lock can have the card."""
        try:
            if self.backend is not None and hasattr(self.backend, "close"):
                self.backend.close()
        except Exception:
            pass
        if self.lock is not None:
            try:
                self.lock.release()
            except Exception:
                pass
            self.lock = None


