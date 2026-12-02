"""The request/response journal: what came in, what went out, and what it cost.

A serving process that only logs "POST /v1/chat/completions 200" cannot answer the two
questions that matter after the fact: what did the client actually send, and what did the
card actually answer. This module records both, per turn, as one JSON object per line --
JSONL, because it is append-only, greppable with `grep`, and readable by anything.

Where the record comes from
    Api.chat is the one place every turn passes through, streaming or not: the reply is on
    the request when it returns either way. So one call to `Journal.record` there covers
    both paths, and a turn that raised is recorded too (with the error), which an access
    log cannot do.

What is in a record
    the client-visible input (messages exactly as sent) and the client-visible output (the
    assembled reply, not the deltas -- for a stream these are the same text), plus the
    numbers that turn had: prefill and generated tokens, TTFT, decode time, tok/s, queue
    wait, and why the reply ended.

Truncation
    A long conversation or a runaway reply can be megabytes; a journal nobody can open is
    not a journal. Each text field is cut to `log_max_chars` (default 4000) and marked with
    a `...(+N chars)` tail, so it is always obvious that something was dropped.

Rotation
    One file, rotated once past `log_max_bytes` (default 32 MiB) to `<name>.1`. Simple on
    purpose: a serving process should not need a logrotate to survive a long night.
"""
from __future__ import annotations

import collections
import json
import os
import threading
import time
import uuid
from pathlib import Path


def _clip(text: str, limit: int) -> str:
    """`text`, cut to `limit` characters, saying how much was cut."""
    if limit <= 0 or len(text) <= limit:
        return text
    return text[:limit] + f"...(+{len(text) - limit} chars)"


def _content_of(message: dict) -> str:
    """A message's content as text. OpenAI lets content be a string or a list of parts
    ({type: text, text: ...}), and tool calls put the payload elsewhere again -- render
    what is there rather than dropping the message for being unusual."""
    c = message.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for part in c:
            if isinstance(part, dict):
                out.append(str(part.get("text", part.get("content", ""))))
            else:
                out.append(str(part))
        return "\n".join(out)
    if c is None:
        for k in ("tool_calls", "function_call", "name"):
            if message.get(k):
                return json.dumps(message[k], ensure_ascii=False)
        return ""
    return str(c)


class Journal:
    """Appends one JSON line per turn, and keeps the last few in memory for /logs."""

    def __init__(self, path: str | os.PathLike | None = None, console: bool = True,
                 max_chars: int = 4000, max_bytes: int = 32 << 20, keep: int = 200):
        self.path = Path(path) if path else None
        self.console = console
        self.max_chars = max_chars
        self.max_bytes = max_bytes
        self.keep = max(1, keep)
        self._recent: collections.deque = collections.deque(maxlen=self.keep)
        self._lock = threading.Lock()
        self._bytes = 0
        self.count = 0
        self.dropped = 0                    # records lost to an unwritable file
        self._fh = None
        if self.path is not None:
            self._open()

    # ------------------------------------------------------------------ the file
    def _open(self) -> None:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            # append: a restarted server must not eat the previous run's journal
            self._fh = open(self.path, "a", encoding="utf-8")
            self._bytes = self.path.stat().st_size if self.path.exists() else 0
        except OSError as e:
            print(f"otpu-server: journal disabled, cannot write {self.path}: {e}")
            self._fh = None
            self.path = None

    def _rotate(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        try:
            if self.path.exists():
                os.replace(self.path, self.path.with_suffix(self.path.suffix + ".1"))
        except OSError:
            pass
        self._bytes = 0
        self._open()

    def _write(self, line: str) -> None:
        if self._fh is None:
            return
        if self.max_bytes and self._bytes + len(line) > self.max_bytes:
            self._rotate()
            if self._fh is None:
                return
        try:
            self._fh.write(line + "\n")
            self._fh.flush()               # a journal that loses the last turn on a crash
            self._bytes += len(line) + 1    # is not a journal
        except OSError as e:
            self.dropped += 1
            if self.dropped <= 3:
                print(f"otpu-server: journal write failed: {e}")

    # ------------------------------------------------------------------ recording
    def record(self, *, messages, reply: str, turn=None, sid: str | None = None,
               model: str = "", stream: bool = False, endpoint: str = "/v1/chat/completions",
               queue_s: float = 0.0, error: str | None = None,
               cancelled: bool = False, timed_out: bool = False,
               client: str = "", rid: str | None = None) -> dict:
        """Write one turn's record. `turn` is the scheduler's Turn (may be None: a turn that
        raised before generating has no numbers). Returns the record, for the caller."""
        now = time.time()
        rec = {
            "id": rid or f"chatcmpl-{uuid.uuid4().hex[:24]}",
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S", time.localtime(now)) +
                  f".{int(now % 1 * 1000):03d}",
            "endpoint": endpoint,
            "session": sid,
            "model": model,
            "stream": bool(stream),
            "client": client,
            "input": [{"role": m.get("role", "user"),
                       "content": _clip(_content_of(m), self.max_chars)}
                      for m in (messages or [])
                      if isinstance(m, dict)],
            "output": _clip(reply or "", self.max_chars),
            "status": "error" if error else ("cancelled" if cancelled else
                                             ("empty" if not (reply or "").strip() else "ok")),
            "error": error,
        }
        if queue_s:
            rec["queue_s"] = round(queue_s, 3)
        if turn is not None:
            gen = getattr(turn, "gen_tokens", 0) or 0
            rec["tokens"] = {"prompt": getattr(turn, "prefill_tokens", 0) or 0,
                             "completion": gen,
                             "total": (getattr(turn, "prefill_tokens", 0) or 0) + gen}
            rec["timing"] = {
                "prefill_s": _round(getattr(turn, "prefill_s", 0.0)),
                "ttft_s": _round(getattr(turn, "ttft_s", None)),
                "decode_s": _round(getattr(turn, "decode_s", 0.0)),
                "tok_per_s": _round((gen / turn.decode_s) if gen and turn.decode_s else None),
            }
            rec["finish_reason"] = {"eos": "stop", "max_new": "length", "cap": "length",
                                    "stopped": "stop", "": "stop"}.get(
                                        getattr(turn, "end", "") or "", "stop")
            # Whether the card's KV cache actually served this turn. Chat re-renders the whole
            # history through the model's chat template every turn, and a template that does
            # not produce a stable prefix (Qwen3 with thinking off puts a different marker
            # after the assistant turn) forces a rebuild -- correct, but far more expensive
            # than feeding one new question. This is the field that tells the two apart.
            if getattr(turn, "restarted", False):
                rec["kv_rebuilt"] = True
            rec["context"] = getattr(turn, "context", 0) or 0
        if cancelled:
            rec["timed_out"] = bool(timed_out)
        with self._lock:
            self.count += 1
            self._recent.append(rec)
        self._write(json.dumps(rec, ensure_ascii=False))
        if self.console:
            self._echo(rec)
        return rec

    def _echo(self, rec: dict) -> None:
        """The console line: who asked, what they asked, and what it cost. The full text
        lives in the file; the console gets a preview so a long-running server's output
        stays readable. A turn that produced nothing says so in words: an empty reply is a
        bug, and a status field nobody reads is not a warning."""
        head = rec["input"][-1]["content"] if rec["input"] else ""
        t = rec.get("timing", {})
        bits = [f"{rec['tokens']['completion']}tok" if rec.get("tokens") else "0tok",
                f"{t['prefill_s']}s prefill" if t.get("prefill_s") else None,
                f"ttft {t['ttft_s']}s" if t.get("ttft_s") is not None else None,
                f"{t['tok_per_s']}/s" if t.get("tok_per_s") else None,
                rec.get("finish_reason"),
                None if rec["status"] == "ok" else
                ("EMPTY REPLY" if rec["status"] == "empty" else rec["status"])]
        tail = " ".join(str(b) for b in bits if b)
        print(f"otpu-server: [{rec['id'][-8:]}] {rec['endpoint']}"
              f"{' stream' if rec['stream'] else ''}"
              f"{' sid=' + rec['session'] if rec['session'] else ''}"
              f"  in: {_one_line(head, 100)}", flush=True)
        print(f"otpu-server: [{rec['id'][-8:]}] out: {_one_line(rec['output'], 100)}"
              f"  ({tail})", flush=True)
        if rec.get("error"):
            print(f"otpu-server: [{rec['id'][-8:]}] error: {rec['error']}", flush=True)

    # ------------------------------------------------------------------ reading
    def recent(self, limit: int = 50) -> list:
        """The last `limit` records, oldest first (the /api/v1/tpu/logs view)."""
        with self._lock:
            recs = list(self._recent)
        return recs[-max(1, limit):]

    def info(self) -> dict:
        with self._lock:
            return {"file": str(self.path) if self.path else None,
                    "console": self.console,
                    "records": self.count,
                    "buffered": len(self._recent),
                    "keep": self.keep,
                    "max_chars": self.max_chars,
                    "max_bytes": self.max_bytes,
                    "bytes": self._bytes,
                    "dropped": self.dropped}

    def close(self) -> None:
        with self._lock:
            if self._fh is not None:
                try:
                    self._fh.flush()
                    self._fh.close()
                except OSError:
                    pass
                self._fh = None


def _round(v, nd: int = 3):
    return round(v, nd) if isinstance(v, (int, float)) else None


def _one_line(text: str, limit: int) -> str:
    """A preview for the console: newlines collapsed, cut to `limit`."""
    t = " ".join((text or "").split())
    return t if len(t) <= limit else t[:limit] + " ..."