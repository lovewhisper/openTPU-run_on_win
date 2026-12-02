"""`python -m otpuserver` / the `otpu-server` command: bring the card up, serve the API.

On Windows the POSIX shims (win_test/otpuwin/compat.py) have to be in sys.modules before
opentpu.host binds fcntl and the device paths, so they are installed here first when the
port is present -- the same order win_test/otpuwin/__main__.py uses. Nothing in opentpu/ is
touched.

    otpu-server                                  # the card, model qwen3, 127.0.0.1:8080
    otpu-server --model lfm2 --port 9000
    otpu-server --host 0.0.0.0 --api-key secret # serve the network, bearer auth
    otpu-server --backend isa --model qwen3     # the simulator (no card)
"""
from __future__ import annotations

import argparse
import sys
import threading
from pathlib import Path


def _install_windows_shims() -> None:
    """Put the Windows compatibility layer in place before opentpu.host is imported."""
    if sys.platform != "win32":
        return
    root = Path(__file__).resolve().parents[2]
    win = root / "win_test"
    if win.is_dir():
        sys.path.insert(0, str(win))
    try:
        from otpuwin import compat
    except Exception as e:                      # the port is optional
        print(f"otpu-server: continuing without the Windows shims ({e})", file=sys.stderr)
        return
    compat.install()


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="otpu-server",
        description="Serve an openTPU card over an OpenAI-compatible HTTP API.")
    p.add_argument("--model", default=None,
                   help="the model to serve (a short name from opentpu.llm.MODELS, or a "
                        "checkpoint directory)")
    p.add_argument("--backend", default=None, choices=["board", "board-sim", "isa", "rtl"])
    p.add_argument("--dev", "--device", dest="device", default=None,
                   help="the XDMA device (the card host uses /dev/xdma0)")
    p.add_argument("--host", default=None, help="the address to listen on (0.0.0.0 for the network)")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--api-key", action="append", default=None,
                   help="require this bearer token (repeatable); none means no auth")
    p.add_argument("--cap", type=int, default=None, help="KV cache capacity in tokens")
    p.add_argument("--max-new", type=int, default=None, help="the ceiling on tokens per reply")
    p.add_argument("--session-ttl", type=float, default=None,
                   help="seconds an idle session keeps its KV cache")
    p.add_argument("--max-sessions", type=int, default=None)
    p.add_argument("--max-queue", type=int, default=None,
                   help="requests waiting before the API answers 429")
    p.add_argument("--lock-wait", type=float, default=None,
                   help="seconds to wait for the card if another process holds it")
    p.add_argument("--timeout", type=float, default=None,
                   help="a request's ceiling in seconds (prefill + decode)")
    p.add_argument("--greedy", action="store_true", help="greedy by default")
    p.add_argument("--log-file", default=None,
                   help="append one JSON line per turn here (default "
                        "<repo>/win_test/logs/otpu-server.jsonl; 'off' for console only)")
    p.add_argument("--log-console", dest="log_console", action="store_true", default=None,
                   help="echo each request's input and output on stdout (the default)")
    p.add_argument("--no-log-console", dest="log_console", action="store_false",
                   help="write the journal file only, keep stdout to the access log")
    p.add_argument("--log-max-chars", type=int, default=None,
                   help="cut each recorded text field to this many characters")
    p.add_argument("--log-max-bytes", type=int, default=None,
                   help="rotate the journal past this size (default 32 MiB)")
    p.add_argument("--log-keep", type=int, default=None,
                   help="records kept in memory for GET /api/v1/tpu/logs")
    p.add_argument("--temperature", type=float, default=None)
    p.add_argument("--top-p", type=float, default=None)
    p.add_argument("--top-k", type=int, default=None)
    p.add_argument("--seed", type=int, default=None)
    p.add_argument("--think", action="store_true")
    p.add_argument("--clock-mhz", type=float, default=None)
    p.add_argument("--config", default=None, help="a JSON settings file")
    return p


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    # --config has to be known before the settings are read
    cfg_path = None
    if "--config" in argv:
        i = argv.index("--config")
        if i + 1 < len(argv):
            cfg_path = argv[i + 1]
    if cfg_path:
        import os
        os.environ["OTPU_SERVER_CONFIG"] = cfg_path

    _install_windows_shims()

    from .config import ServerConfig

    cfg = ServerConfig.load(argv)
    cfg.validate()

    from .device import Device, DeviceBusy, DeviceError
    from .journal import Journal
    from .scheduler import Scheduler
    from .api import Api, serve

    journal = Journal(path=cfg.log_path(), console=cfg.log_console,
                      max_chars=cfg.log_max_chars, max_bytes=cfg.log_max_bytes,
                      keep=cfg.log_keep)
    dev = Device(cfg)
    try:
        dev.acquire()
    except DeviceBusy as e:
        print(f"otpu-server: {e}", file=sys.stderr)
        print("otpu-server: the card is in use. Stop that run, or pass --lock-wait <seconds> "
              "to wait for it.", file=sys.stderr)
        journal.close()
        return 2
    try:
        dev.load()
    except DeviceError as e:
        print(f"otpu-server: {e}", file=sys.stderr)
        dev.close()
        journal.close()
        return 1
    except KeyboardInterrupt:
        dev.close()
        journal.close()
        return 130

    sched = Scheduler(dev, cfg)
    sched.start()
    api = Api(sched, dev, cfg, journal=journal)
    httpd = serve(api, cfg.host, cfg.port)

    shown = cfg.host if cfg.host not in ("0.0.0.0", "::") else "0.0.0.0 (the network)"
    print(f"otpu-server: {dev.telemetry.model} on {dev.telemetry.device}, "
          f"http://{shown}:{cfg.port}/v1"
          + ("  (bearer auth)" if cfg.auth_required() else "  (no auth)"), flush=True)
    print(f"otpu-server: POST /v1/chat/completions   GET /v1/models   "
          f"GET /api/v1/tpu/status   GET /metrics", flush=True)
    where = journal.path if journal.path else "console only"
    print(f"otpu-server: journal {where}"
          + ("" if journal.path else "  (--log-file off)") +
          f"   last {journal.keep} also at GET /api/v1/tpu/logs", flush=True)

    try:
        httpd.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        print("\notpu-server: stopping", file=sys.stderr)
    finally:
        httpd.shutdown()
        sched.shutdown()
        dev.close()
        journal.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
