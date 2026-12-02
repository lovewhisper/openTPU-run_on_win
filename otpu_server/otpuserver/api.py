"""The HTTP API: OpenAI-compatible on /v1, the card's own numbers on /api/v1/tpu.

Standard library only (http.server.ThreadingHTTPServer): openTPU ships numpy and textual and
nothing else, and a serving process that needs no web framework is one less thing between the
card and the network. Threading matters here because a streaming response occupies its thread
for the whole reply while the worker runs -- that is the concurrency.

  /v1/models                     the served model
  /v1/chat/completions           messages in, a reply out; stream=true gives SSE
  /v1/completions                prompt in, a completion out (the same chat path)
  /v1/embeddings                 not supported (the card does no embedding pass)
  /health, /api/v1/tpu/status    the card, the queue and the sessions
  /api/v1/tpu/sessions           list, and DELETE /…/sessions/<id> to drop one
  /api/v1/tpu/logs?limit=N       the last N turns' input and output (the journal's tail)
  /metrics                       Prometheus text format

Every turn is recorded in the journal (otpuserver/journal.py): the messages as sent, the
reply as returned, and the numbers in between -- one JSON line per turn on disk, plus the
tail in memory behind /api/v1/tpu/logs. An access log says a request happened; this says
what it said.

A request carries its conversation in `session_id` (a header or the body's `user` field), the
way a chat client would keep a handle. With no session_id the request is stateless: its
messages are fed fresh every time.

Streaming is Server-Sent Events in the OpenAI shape: a first chunk with role=assistant, then
one chunk per delta, then a final chunk with finish_reason and the [DONE] sentinel. A client
that disconnects mid-stream flips the request's stop flag, so the card stops at its next
opportunity instead of finishing a reply nobody will read.
"""
from __future__ import annotations

import json
import os
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .scheduler import Cancelled, QueueFull, Request

SSE_DONE = "data: [DONE]\n\n"


def _now_ms() -> int:
    return int(time.time() * 1000)


class Api:
    """Routing and the request/response shapes, independent of the HTTP plumbing."""

    def __init__(self, sched, device, cfg, journal=None):
        self.sched = sched
        self.device = device
        self.cfg = cfg
        self.started = time.time()
        # No journal (the unit tests) means no recording; the server always passes one.
        self.journal = journal

    # ------------------------------------------------------------------ auth
    def authorized(self, header: str | None) -> bool:
        if not self.cfg.auth_required():
            return True
        if not header or not header.startswith("Bearer "):
            return False
        return header[7:].strip() in self.cfg.api_keys

    # ------------------------------------------------------------------ v1
    def models(self) -> dict:
        t = self.device.telemetry
        return {"object": "list", "data": [{
            "id": t.model or self.cfg.model,
            "object": "model",
            "created": int(self.started),
            "owned_by": "opentpu",
            "root": t.model or self.cfg.model,
            "parent": None,
            "permission": [],
        }]}

    def chat(self, body: dict, sid: str | None, events, cancelled,
             endpoint: str = "/v1/chat/completions", client: str = "",
             rid: str | None = None) -> tuple[str, object]:
        """One chat completion. Returns (reply, turn_metrics). `events`, when given, is the
        deque the worker appends deltas to and this drains for the stream.

        Every turn -- streaming or not, replied or raised -- is recorded in the journal
        here, which is the one place all of them pass through."""
        messages = body.get("messages")
        if not isinstance(messages, list) or not messages:
            if isinstance(messages, list):        # an empty array: still worth a record
                self._record_messages([], body.get("model") or self.cfg.model,
                                      bool(body.get("stream")), endpoint, client, sid,
                                      "'messages' must be a non-empty array", rid=rid)
            raise BadRequest("'messages' must be a non-empty array")
        model = body.get("model") or self.cfg.model
        if model not in (self.cfg.model, self.device.telemetry.model):
            raise NotFound(f"model {model!r} is not served here "
                           f"(this server has {self.device.telemetry.model or self.cfg.model!r})")
        stream = bool(body.get("stream"))
        session = self.sched.session(sid, model)
        try:
            max_new = self._max_new(body)
            sampling = self._sampling(body)
        except BadRequest as e:
            # a request the server refused is still a request someone made: it goes on the
            # record too, so the journal answers "what did that client send?" for the 400s
            # and not only for the replies
            self._record_messages(messages, model, stream, endpoint, client, sid,
                                  str(e), rid=rid)
            raise
        req = Request(session=session, messages=messages,
                      max_new=max_new,
                      sampling=sampling,
                      stream=stream,
                      events=events)
        if rid:
            req.rid = rid
        if cancelled is not None:
            # the client went away: stop the turn at its next opportunity
            threading.Thread(target=self._watch_disconnect, args=(req, cancelled),
                             daemon=True).start()
        # submit() blocks until the worker has finished the turn (or raised), so the reply
        # is on the request by the time this returns; `events` only carries the deltas a
        # streaming response relays while that happens.
        try:
            self.sched.submit(req)
        except BaseException as e:                          # noqa: BLE001
            # record the failure too: "the client got a 500" is not something an access
            # log can explain. `reply` still holds whatever the card generated before it
            # stopped, so the partial answer is on the record.
            self._record(req, model, stream, endpoint, client, error=f"{type(e).__name__}: {e}")
            raise
        if events is not None:
            while events:                       # drain the tail (the done marker)
                events.popleft()
        self._record(req, model, stream, endpoint, client)
        return req.reply, req.turn

    def _record_messages(self, messages, model: str, stream: bool, endpoint: str,
                         client: str, sid: str | None, error: str,
                         rid: str | None = None) -> None:
        """Record a request that never became a turn (a refused one)."""
        if self.journal is None:
            return
        try:
            self.journal.record(messages=messages, reply="", turn=None, sid=sid,
                                model=model, stream=stream, endpoint=endpoint,
                                error=error, client=client, rid=rid)
        except Exception:                                # noqa: BLE001
            if os.environ.get("OTPU_SERVER_DEBUG"):
                import traceback
                traceback.print_exc()

    def _record(self, req: Request, model: str, stream: bool, endpoint: str,
                client: str, error: str | None = None) -> None:
        """Write this turn to the journal. Never raises: a journal that takes the API down
        with it is worse than no journal."""
        if self.journal is None:
            return
        try:
            self.journal.record(
                messages=req.messages or [],
                reply=req.reply,
                turn=req.turn,
                sid=req.session.sid,
                model=model,
                stream=stream,
                endpoint=endpoint,
                queue_s=getattr(req, "queue_s", 0.0),
                error=error,
                cancelled=req.cancelled,
                timed_out=req.timed_out,
                client=client,
                rid=req.rid,
            )
        except Exception:                                # noqa: BLE001
            if os.environ.get("OTPU_SERVER_DEBUG"):
                import traceback
                traceback.print_exc()

    def _watch_disconnect(self, req: Request, alive) -> None:
        """Cancel the turn when the response's connection is gone. `alive` reports whether
        the client is still there, so its falling False -- not its being True -- is the
        cancel. The worker stops at the next opportunity and keeps what it generated."""
        while not req._done.is_set():
            if not alive():
                req.cancel()
                return
            time.sleep(0.2)

    def _max_new(self, body: dict) -> int | None:
        v = body.get("max_tokens", body.get("max_completion_tokens"))
        if v is None:
            return None
        try:
            v = int(v)
        except (TypeError, ValueError):
            raise BadRequest("'max_tokens' must be an integer") from None
        if v < 1:
            raise BadRequest("'max_tokens' must be at least 1")
        return min(v, self.cfg.max_new)

    def _sampling(self, body: dict) -> dict:
        out = {}
        for src, dst in (("temperature", "temperature"), ("top_p", "top_p"),
                         ("top_k", "top_k"), ("seed", "seed"),
                         ("repetition_penalty", "repetition_penalty")):
            if body.get(src) is not None:
                out[dst] = body[src]
        if body.get("temperature") == 0:
            out["temperature"] = 0.0
        return out

    # ------------------------------------------------------------------ status
    def status(self) -> dict:
        t = self.device.sample()
        return {
            "ok": True,
            "uptime_s": round(time.time() - self.started, 1),
            "model": self.device.info(),
            "board": {
                "temperature_c": t.temperature,
                "power_w": t.power_w,
                "dram_bandwidth_gbs": t.dram_bw_gbs,
                "dram_read_gbs": t.extra.get("dram_read_gbs"),
                "dram_write_gbs": t.extra.get("dram_write_gbs"),
                "ipc": t.extra.get("ipc"),
                "utilization_pct": t.busy_pct or None,
                "dram_bytes": t.dram_bytes or None,
                "dram_used_bytes": t.dram_used_bytes or None,
                "kv_used": t.kv_used,
                "kv_capacity": t.kv_cap,
                # Windows XDMA only: transfers the driver dropped and the transport repeated.
                # Absent elsewhere, so clients must treat it as optional.
                **({"dma_retries": t.extra["dma_retries"]}
                   if "dma_retries" in t.extra else {}),
                **({"sample_errors": t.extra["sample_errors"],
                    "sample_last_error": t.extra["sample_last_error"]}
                   if "sample_errors" in t.extra else {}),
            },
            "queue": self.sched.status(),
            "journal": self.journal.info() if self.journal else {"file": None},
            "auth": "bearer" if self.cfg.auth_required() else "none",
        }

    def logs(self, limit: int = 50) -> dict:
        """The journal's tail: the input and output of the last N turns, in memory. The
        file has everything (log_keep records are what this holds)."""
        j = self.journal
        if j is None:
            return {"object": "list", "data": [], "journal": {"file": None}}
        return {"object": "list", "data": j.recent(limit), "journal": j.info()}

    def metrics(self) -> str:
        """Prometheus text format."""
        t = self.device.sample()
        st = self.sched.status()
        s = st["stats"]
        lines = [
            "# HELP otpu_requests_total requests accepted",
            "# TYPE otpu_requests_total counter",
            f"otpu_requests_total {s['requests']}",
            "# HELP otpu_requests_completed_total turns finished",
            "# TYPE otpu_requests_completed_total counter",
            f"otpu_requests_completed_total {s['completed']}",
            "# HELP otpu_requests_failed_total turns that raised",
            "# TYPE otpu_requests_failed_total counter",
            f"otpu_requests_failed_total {s['failed']}",
            "# HELP otpu_requests_cancelled_total turns stopped by the client or the deadline",
            "# TYPE otpu_requests_cancelled_total counter",
            f"otpu_requests_cancelled_total {s['cancelled']}",
            "# HELP otpu_queue_depth requests waiting for the card",
            "# TYPE otpu_queue_depth gauge",
            f"otpu_queue_depth {st['queued']}",
            "# HELP otpu_queue_wait_seconds_total time requests spent waiting",
            "# TYPE otpu_queue_wait_seconds_total counter",
            f"otpu_queue_wait_seconds_total {s['queue_wait_s']:.3f}",
            "# HELP otpu_run_seconds_total time spent on the card",
            "# TYPE otpu_run_seconds_total counter",
            f"otpu_run_seconds_total {s['run_s']:.3f}",
            "# HELP otpu_tokens_total tokens through the card",
            "# TYPE otpu_tokens_total counter",
            f'otpu_tokens_total{{direction="in"}} {s["tokens_in"]}',
            f'otpu_tokens_total{{direction="out"}} {s["tokens_out"]}',
            "# HELP otpu_sessions_pinned sessions holding the card's KV cache",
            "# TYPE otpu_sessions_pinned gauge",
            f"otpu_sessions_pinned {st['pinned']}",
            "# HELP otpu_uptime_seconds server uptime",
            "# TYPE otpu_uptime_seconds gauge",
            f"otpu_uptime_seconds {time.time() - self.started:.1f}",
        ]
        if t.temperature is not None:
            lines += ["# HELP otpu_board_temperature_celsius board temperature",
                      "# TYPE otpu_board_temperature_celsius gauge",
                      f"otpu_board_temperature_celsius {t.temperature:.1f}"]
        if t.dram_bw_gbs is not None:
            lines += ["# HELP otpu_board_dram_bandwidth_gbs DRAM bandwidth",
                      "# TYPE otpu_board_dram_bandwidth_gbs gauge",
                      f"otpu_board_dram_bandwidth_gbs {t.dram_bw_gbs:.2f}"]
        if t.extra.get("ipc") is not None:
            lines += ["# HELP otpu_board_ipc instructions per cycle",
                      "# TYPE otpu_board_ipc gauge",
                      f"otpu_board_ipc {t.extra['ipc']:.3f}"]
        if t.kv_cap:
            lines += ["# HELP otpu_board_kv_used_tokens KV positions filled",
                      "# TYPE otpu_board_kv_used_tokens gauge",
                      f"otpu_board_kv_used_tokens {t.kv_used}"]
        for unit, pct in sorted((t.busy_pct or {}).items()):
            lines += [f"# HELP otpu_board_unit_utilization_pct per-unit utilization",
                      "# TYPE otpu_board_unit_utilization_pct gauge",
                      f'otpu_board_unit_utilization_pct{{unit="{unit}"}} {pct:.1f}']
        return "\n".join(lines) + "\n"


class BadRequest(RuntimeError):
    pass


class NotFound(RuntimeError):
    pass


def _completion(model: str, reply: str, turn, finish: str, cid: str | None = None) -> dict:
    return {
        "id": cid or f"chatcmpl-{uuid.uuid4().hex[:24]}",
        "object": "chat.completion",
        "created": _now_ms(),
        "model": model,
        "choices": [{"index": 0, "message": {"role": "assistant", "content": reply},
                     "finish_reason": finish, "logprobs": None}],
        "usage": _usage(turn),
    }


class Handler(BaseHTTPRequestHandler):
    api: Api = None            # set by serve()
    protocol_version = "HTTP/1.1"
    server_version = "otpu-server"

    def log_message(self, fmt, *args):        # quieter than the default
        if self.path.startswith("/metrics"):
            return
        super().log_message(fmt, *args)

    # ------------------------------------------------------------------ helpers
    def _json(self, code: int, obj: dict, ctype="application/json") -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _text(self, code: int, body: str, ctype="text/plain") -> None:
        b = body.encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype + "; charset=utf-8")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw)
        except json.JSONDecodeError as e:
            raise BadRequest(f"invalid JSON body: {e}") from None

    def _sid(self, body: dict) -> str | None:
        return (self.headers.get("X-Session-Id") or body.get("user")
                or body.get("session_id"))

    def _client(self) -> str:
        """Who is asking, for the journal: an explicit header if there is one, else the
        peer address. OpenAI clients send X-Forwarded-For when a proxy is in front."""
        fwd = self.headers.get("X-Forwarded-For")
        if fwd:
            return fwd.split(",")[0].strip()
        real = self.headers.get("X-Real-IP")
        if real:
            return real.strip()
        try:
            return self.client_address[0]
        except Exception:
            return ""

    def _guard(self) -> bool:
        if self.api.authorized(self.headers.get("Authorization")):
            return True
        self._json(401, {"error": {"message": "missing or wrong bearer token",
                                   "type": "invalid_request_error"}})
        return False

    # ------------------------------------------------------------------ routes
    def do_GET(self):
        path, _, query = self.path.partition("?")
        path = path.rstrip("/") or "/"
        if path == "/health":
            return self._json(200, {"status": "ok"})
        if path == "/metrics":
            return self._text(200, self.api.metrics(), "text/plain; version=0.0.4")
        if not self._guard():
            return
        if path == "/v1/models":
            return self._json(200, self.api.models())
        if path == "/api/v1/tpu/status":
            return self._json(200, self.api.status())
        if path == "/api/v1/tpu/logs":
            return self._json(200, self.api.logs(_limit(query)))
        if path == "/api/v1/tpu/sessions":
            return self._json(200, {"object": "list", "data": self.api.sched.status()})
        self._json(404, {"error": {"message": f"no route for GET {path}",
                                   "type": "invalid_request_error"}})

    def do_POST(self):
        path = self.path.split("?")[0].rstrip("/") or "/"
        if not self._guard():
            return
        try:
            body = self._body()
        except BadRequest as e:
            return self._json(400, {"error": {"message": str(e), "type": "invalid_request_error"}})
        try:
            if path == "/v1/chat/completions":
                return self._chat(body)
            if path == "/v1/completions":
                return self._completion(body)
        except QueueFull as e:
            return self._json(429, {"error": {"message": str(e), "type": "rate_limit_error"}})
        except BadRequest as e:
            return self._json(400, {"error": {"message": str(e), "type": "invalid_request_error"}})
        except NotFound as e:
            return self._json(404, {"error": {"message": str(e), "type": "invalid_request_error"}})
        except Cancelled as e:
            return self._json(504, {"error": {"message": str(e), "type": "timeout_error"}})
        except Exception as e:                      # noqa: BLE001
            return self._json(500, {"error": {"message": f"{type(e).__name__}: {e}",
                                              "type": "server_error"}})
        self._json(404, {"error": {"message": f"no route for POST {path}",
                                   "type": "invalid_request_error"}})

    def do_DELETE(self):
        path = self.path.split("?")[0].rstrip("/")
        if not self._guard():
            return
        prefix = "/api/v1/tpu/sessions"
        if path.startswith(prefix):
            sid = path[len(prefix):].lstrip("/")
            if not sid:
                self.api.sched.clear_all()
                return self._json(200, {"cleared": True})
            ok = self.api.sched.drop_session(sid)
            return self._json(200 if ok else 404,
                              {"dropped": ok, "id": sid})
        self._json(404, {"error": {"message": f"no route for DELETE {path}",
                                   "type": "invalid_request_error"}})

    # ------------------------------------------------------------------ endpoints
    def _chat(self, body: dict):
        if not isinstance(body.get("messages"), (list, tuple)):
            self.api._record_messages([], body.get("model") or self.api.cfg.model,
                                      bool(body.get("stream")), "/v1/chat/completions",
                                      self._client(), self._sid(body),
                                      "'messages' must be an array")
            return self._json(400, {"error": {"message": "'messages' must be an array",
                                              "type": "invalid_request_error"}})
        if body.get("stream"):
            return self._stream(body)
        # one id for both the response and the journal record, so a client complaint can be
        # matched to a line in the log
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        reply, turn = self.api.chat(body, self._sid(body), None, None,
                                    client=self._client(), rid=cid)
        return self._json(200, _completion(body.get("model") or self.api.cfg.model,
                                           reply, turn, "stop", cid=cid))

    def _completion(self, body: dict):
        prompt = body.get("prompt")
        if isinstance(prompt, list):
            prompt = prompt[0] if prompt else ""
        if not prompt:
            return self._json(400, {"error": {"message": "'prompt' must be a string",
                                              "type": "invalid_request_error"}})
        body = dict(body)
        body["messages"] = [{"role": "user", "content": prompt}]
        reply, turn = self.api.chat(body, self._sid(body), None, None,
                                   endpoint="/v1/completions", client=self._client())
        out = {
            "id": f"cmpl-{uuid.uuid4().hex[:24]}", "object": "text_completion",
            "created": _now_ms(), "model": body.get("model") or self.api.cfg.model,
            "choices": [{"index": 0, "text": reply, "finish_reason": "stop", "logprobs": None}],
            "usage": {"prompt_tokens": getattr(turn, "prefill_tokens", 0) or 0,
                      "completion_tokens": getattr(turn, "gen_tokens", 0) or 0,
                      "total_tokens": (getattr(turn, "prefill_tokens", 0) or 0) +
                                      (getattr(turn, "gen_tokens", 0) or 0)},
        }
        return self._json(200, out)

    def _stream(self, body: dict):
        """Server-Sent Events. The worker appends deltas to a deque; this thread relays them
        as they arrive, then the final chunk and [DONE]. If the socket dies mid-reply the
        request is cancelled, so the card stops instead of decoding into the void."""
        import collections

        events = collections.deque()
        sid = self._sid(body) or uuid.uuid4().hex
        cid = f"chatcmpl-{uuid.uuid4().hex[:24]}"
        model = body.get("model") or self.api.cfg.model
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        # A stream has no Content-Length, so the only end-of-body signal under HTTP/1.1 is
        # the connection closing. Saying so up front lets a client read to EOF (and stops a
        # keep-alive pool from holding the connection open after the last chunk).
        self.send_header("Connection", "close")
        self.send_header("X-Session-Id", sid)
        self.end_headers()
        self.close_connection = True

        def chunk(delta: dict, finish=None) -> bytes:
            o = {"id": cid, "object": "chat.completion.chunk", "created": _now_ms(),
                 "model": model, "choices": [{"index": 0, "delta": delta,
                                              "finish_reason": finish}]}
            return ("data: " + json.dumps(o, ensure_ascii=False) + "\n\n").encode()

        # A plain Event, owned by this response: `closed` is set when the relay sees the
        # socket go away, and the worker's disconnect watcher turns that into a stop. (Not a
        # handler attribute: a keep-alive connection reuses the handler, and a stale flag
        # from an earlier response would cancel this turn before it began.)
        closed = threading.Event()

        def alive() -> bool:
            return not closed.is_set()

        # The worker is fed through api.chat, which blocks until the turn ends; run it in a
        # thread so this one can relay deltas while the card decodes.
        result = {}

        def worker():
            try:
                result["value"] = self.api.chat(body, sid, events, alive,
                                                client=self._client(), rid=cid)
            except BaseException as e:                  # noqa: BLE001
                result["error"] = e

        t = threading.Thread(target=worker, daemon=True)
        t.start()
        try:
            self.wfile.write(chunk({"role": "assistant", "content": ""}))
            self.wfile.flush()
            last = time.time()
            while True:
                try:
                    kind, payload = events.popleft()
                except IndexError:
                    if t.is_alive():
                        # Nothing new yet. A long prefill or a slow first token must not
                        # look like a dead connection, so send a comment line -- and that
                        # write is also the probe: a client that has gone away fails here.
                        # Sparse enough not to drown the deltas it is meant to protect.
                        if time.time() - last > 5.0:
                            self.wfile.write(b": keep-alive\n\n")
                            self.wfile.flush()
                            last = time.time()
                        time.sleep(0.02)
                        continue
                    if "error" in result:
                        raise result["error"]
                    break                     # the worker is done and the deque is empty
                if kind == "delta":
                    self.wfile.write(chunk({"content": payload}))
                    self.wfile.flush()
                    last = time.time()
                elif kind == "done":
                    break
            if "error" in result:
                raise result["error"]
            reply, turn = result.get("value", ("", None))
            finish = getattr(turn, "end", "") or "stop"
            finish = {"eos": "stop", "max_new": "length", "cap": "length",
                      "stopped": "stop", "": "stop"}.get(finish, "stop")
            # the last chunk: no delta, the finish reason, and the usage (OpenAI puts
            # stream_options.include_usage's usage in a final chunk of its own; carrying it
            # on the finish chunk keeps the count of frames what a client expects)
            final = {"id": cid, "object": "chat.completion.chunk", "created": _now_ms(),
                     "model": model,
                     "choices": [{"index": 0, "delta": {}, "finish_reason": finish}],
                     "usage": _usage(turn)}
            self.wfile.write(("data: " + json.dumps(final, ensure_ascii=False) + "\n\n").encode())
            self.wfile.write(SSE_DONE.encode())
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            closed.set()                   # the client left: the worker stops the turn
        except Exception as e:                       # noqa: BLE001
            closed.set()
            try:
                o = {"error": {"message": f"{type(e).__name__}: {e}", "type": "server_error"}}
                self.wfile.write(("data: " + json.dumps(o) + "\n\n").encode())
                self.wfile.write(SSE_DONE.encode())
                self.wfile.flush()
            except Exception:
                pass
        finally:
            closed.set()                   # never leave a watcher polling after we are done


def _usage(turn) -> dict:
    p = getattr(turn, "prefill_tokens", 0) or 0
    c = getattr(turn, "gen_tokens", 0) or 0
    return {"prompt_tokens": p, "completion_tokens": c, "total_tokens": p + c}


def _limit(query: str, default: int = 50, ceiling: int = 500) -> int:
    """?limit=N out of a query string, clamped -- a client asking for 10^9 records should
    get the buffer, not the server's memory."""
    for part in (query or "").split("&"):
        k, _, v = part.partition("=")
        if k.strip() == "limit":
            try:
                return max(1, min(ceiling, int(v)))
            except ValueError:
                return default
    return default


def serve(api: Api, host: str, port: int):
    """The listening server. ThreadingHTTPServer: one thread per connection, so a streaming
    reply and a status poll do not wait for each other (the card work is serialized by the
    scheduler, not by the HTTP threads)."""
    handler = type("BoundHandler", (Handler,), {"api": api})
    httpd = ThreadingHTTPServer((host, port), handler)
    httpd.daemon_threads = True
    return httpd
