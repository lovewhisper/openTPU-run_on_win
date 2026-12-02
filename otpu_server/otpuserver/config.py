"""Server settings: command line, environment, file.

Precedence: command line over environment (OTPU_SERVER_*) over the file
(otpu_server.json, or OTPU_SERVER_CONFIG). The names follow the tools' conventions, so a
setting that means the same thing has the same name in both places (OTPU_LOCK_WAIT for the
device lock, OTPU_IMAGE_CACHE for the quantization cache).
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, fields
from pathlib import Path


def _env(name: str, default):
    v = os.environ.get("OTPU_SERVER_" + name.upper())
    if v is None or v == "":
        return default
    if isinstance(default, bool):
        return v.lower() not in ("0", "false", "no", "off")
    if isinstance(default, int) and not isinstance(default, bool):
        try:
            return int(v)
        except ValueError:
            return default
    if isinstance(default, float):
        try:
            return float(v)
        except ValueError:
            return default
    return v


@dataclass
class ServerConfig:
    # ---- what to serve
    model: str = "qwen3"                   # a short name from opentpu.llm.MODELS, or a dir
    backend: str = "board"                 # board | board-sim | isa | rtl
    device: str = "0"                      # XDMA device (the card host uses /dev/xdma0)
    cap: int = 2048                        # KV cache capacity in tokens
    max_new: int = 512                     # the ceiling; a request may ask for less
    wformat: str = "auto"
    head_format: str | None = None
    think: bool = False
    per_position: bool = False             # no resident decode (the fallback)
    no_prog_cache: bool = False
    no_prompt_runs: bool = False
    clock_mhz: float | None = None

    # ---- the listener
    host: str = "127.0.0.1"                # 0.0.0.0 to serve the network
    port: int = 8080
    api_keys: list = field(default_factory=list)   # empty: no authentication

    # ---- scheduling
    max_queue: int = 64                    # requests waiting before 429
    session_ttl: float = 900.0             # an idle session loses its KV after this
    max_sessions: int = 8                  # live sessions; the least recently used is evicted
    lock_wait: float = 0.0                 # seconds to wait for the card lock
    request_timeout: float = 1800.0        # a request's ceiling, prefill + decode

    # ---- what to record (otpuserver/journal.py)
    log_file: str = ""                      # "" or "off": console only
    log_console: bool = True                # echo input/output on stdout too
    log_max_chars: int = 4000               # each text field is cut to this
    log_max_bytes: int = 33554432           # rotate the journal past this (32 MiB)
    log_keep: int = 200                     # records kept in memory for /logs

    # ---- sampling defaults (a request may override any of them)
    temperature: float | None = None        # None: the model's generation_config.json
    top_k: int | None = None
    top_p: float | None = None
    repetition_penalty: float | None = None
    seed: int | None = None
    greedy: bool = False

    @property
    def device_name(self) -> str:
        """The name runstate.DeviceLock uses: the device prefix, without /dev."""
        d = str(self.device)
        return Path(d).name or d

    def auth_required(self) -> bool:
        return bool(self.api_keys)

    def log_path(self):
        """Where the journal goes, or None to keep it off disk. `off`, `none`, `-` and an
        empty value all mean the same thing, so the flag can be turned off from a config
        file as easily as from the command line.

        Unset means the default location, next to the other Windows-port logs rather than
        in the repository root: win_test/logs/otpu-server.jsonl (win_test/logs on the
        POSIX side). The file is appended to, so a restarted server keeps the history."""
        v = (self.log_file or "").strip()
        if v.lower() in ("off", "none", "-", "no"):
            return None
        if v:
            return Path(v)
        root = Path(__file__).resolve().parents[2]
        for parent in (root / "win_test", root):
            if parent.is_dir():
                return parent / "logs" / "otpu-server.jsonl"
        return Path("otpu-server.jsonl")

    @classmethod
    def load(cls, argv=None, environ=os.environ):
        c = cls()
        # environment first, so the file overrides it and the command line overrides both
        for f in fields(cls):
            if f.name in ("api_keys",):
                continue
            v = _env(f.name, getattr(c, f.name))
            setattr(c, f.name, v)
        keys = _env("api_keys", None)
        if isinstance(keys, str):
            c.api_keys = [k.strip() for k in keys.split(",") if k.strip()]
        path = environ.get("OTPU_SERVER_CONFIG") or "otpu_server.json"
        p = Path(path)
        if p.exists():
            try:
                data = json.loads(p.read_text())
            except Exception as e:
                raise SystemExit(f"otpu-server: {p}: {e}") from None
            for k, v in data.items():
                if hasattr(c, k):
                    setattr(c, k, v)
        if argv:
            c._apply_argv(argv)
        return c

    def _apply_argv(self, argv: list[str]) -> None:
        """--key value and --flag for every field, plus --api-key (repeatable) and
        --no-flag to turn a boolean off (the argparse layer offers both)."""
        i, keys = 0, set(self.__dataclass_fields__)
        while i < len(argv):
            a = argv[i]
            if not a.startswith("--"):
                i += 1
                continue
            name = a[2:].replace("-", "_")
            if name == "api_key":
                if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                    self.api_keys.append(argv[i + 1])
                    i += 2
                    continue
                self.api_keys.append("")
                i += 1
                continue
            if name.startswith("no_") and name[3:] in keys:
                target = name[3:]
                if isinstance(getattr(self, target), bool):
                    setattr(self, target, False)
                    i += 1
                    continue
            if name not in keys:
                i += 1
                continue
            cur = getattr(self, name)
            if isinstance(cur, bool):
                setattr(self, name, True)
                i += 1
                continue
            if i + 1 < len(argv) and not argv[i + 1].startswith("--"):
                raw = argv[i + 1]
                try:
                    if isinstance(cur, int):
                        val = int(raw)
                    elif isinstance(cur, float):
                        val = float(raw)
                    else:
                        val = raw
                except ValueError:
                    val = raw
                setattr(self, name, val)
                i += 2
                continue
            i += 1

    def validate(self) -> None:
        if self.backend not in ("board", "board-sim", "isa", "rtl"):
            raise SystemExit(f"otpu-server: --backend {self.backend!r}: "
                             "board, board-sim, isa or rtl")
        if not 1 <= self.port <= 65535:
            raise SystemExit(f"otpu-server: --port {self.port}")
        if self.cap < 64:
            raise SystemExit(f"otpu-server: --cap {self.cap}: too small for a KV cache")
        if self.top_p is not None and not 0 <= self.top_p <= 1:
            raise SystemExit(f"otpu-server: --top-p {self.top_p}: 0 .. 1")
        if self.auth_required() and "" in self.api_keys:
            raise SystemExit("otpu-server: an empty --api-key would let everyone in")
        if self.log_max_chars < 0:
            raise SystemExit("otpu-server: --log-max-chars cannot be negative")
        if self.log_keep < 1:
            raise SystemExit("otpu-server: --log-keep must be at least 1")
