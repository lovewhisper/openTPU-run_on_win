"""The queue in front of one card.

The card runs one inference at a time (one image, one KV cache, and nothing exports that
cache off it), so concurrency here means queueing, not overlapping. What the queue does add:

  - sessions with their KV pinned. A client that keeps talking to one session_id gets its
    context kept in the card's cache across turns, the way otpu-chat's REPL does. Another
    session's request waits for this one rather than resetting it.
  - fairness inside a session: FIFO per session, so one client's long stream cannot starve
    another's short request behind it round after round.
  - idle eviction: a session that has not been spoken to for session_ttl seconds gives up
    its KV (the next turn to it starts the context over) so a queue of stale sessions does
    not hold the card's capacity hostage. max_sessions caps how many are pinned.
  - one worker thread owns the device. The API threads only touch the queue and the stream
    callbacks; every device access is serialized through `run`, which is the only place that
    touches the engine.

A cancelled or timed-out request keeps whatever tokens it generated: the KV cache holds the
context as fed, so the session continues coherently instead of losing the turn.
"""
from __future__ import annotations

import collections
import os
import sys
import threading
import time
import uuid
from dataclasses import dataclass, field

from .device import Device


@dataclass
class Session:
    """One conversation. `pin` says whether the card's KV cache still holds its context:
    pinned after a turn, cleared by evict_idle / clear / the LRU cap. A session that comes
    back unpinned replays its own message history into a fresh cache, so the client still
    sees its full conversation -- it costs a prefill of the history, which is what otpu-chat
    does too when its chat template rewrites the history."""

    sid: str
    model: str
    history: list = field(default_factory=list)      # [{role, content}], the client's own
    pin: bool = False
    last_used: float = field(default_factory=time.time)
    created: float = field(default_factory=time.time)
    turns: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    # the history the card's KV cache actually holds (None: the cache is not ours, or was
    # rebuilt). Compared against `history` to tell a continuing conversation from a client
    # that rewrote it -- kept per session, since only one session is ever pinned at a time
    # but a stale one may still hold a history we recorded.
    fed: list | None = None

    def touch(self) -> None:
        self.last_used = time.time()


class Cancelled(RuntimeError):
    """The client went away (disconnected) or the deadline passed. The turn's tokens stay
    in the KV cache; the session continues from them."""


@dataclass
class Request:
    """One unit of work. `events` is an optional deque the API drains for SSE; `stop()`
    is what the API flips when the client disconnects."""

    session: Session
    messages: list                          # the full message list the client sent
    max_new: int | None = None
    sampling: dict = field(default_factory=dict)
    stream: bool = False
    events: collections.deque | None = None
    created: float = field(default_factory=time.time)
    # set by the worker when the turn ends; `error` is what it raised (None on success or on
    # a cancel). Both exist from construction so submit() cannot race the worker on them.
    _cancelled: threading.Event = field(default_factory=threading.Event)
    _done: threading.Event = field(default_factory=threading.Event)
    error: BaseException | None = None
    timed_out: bool = False
    turn: object | None = None            # the Turn this request produced (for the metrics)
    reply: str = ""                       # what the model said, set when the turn ends
    rid: str = ""                         # the journal's id for this turn ("" -> generated)
    queue_s: float = 0.0                  # seconds it waited for the card (the journal)

    def cancel(self) -> None:
        self._cancelled.set()

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def stop(self) -> bool:
        return self._cancelled.is_set()


class Scheduler:
    """FIFO across sessions, one at a time on the device."""

    def __init__(self, device: Device, cfg):
        self.device = device
        self.cfg = cfg
        self.sessions: dict[str, Session] = {}
        self._q: collections.deque = collections.deque()      # of Request
        self._cv = threading.Condition()
        self._worker: threading.Thread | None = None
        self._running: Request | None = None
        self._stop = False
        self.stats = {
            "requests": 0, "completed": 0, "failed": 0, "cancelled": 0,
            "queue_peak": 0, "tokens_in": 0, "tokens_out": 0, "turns": 0,
            "queue_wait_s": 0.0, "run_s": 0.0, "waiters": 0,
        }

    # ------------------------------------------------------------------ lifecycle
    def start(self) -> None:
        if self._worker is not None:
            return
        self._worker = threading.Thread(target=self._loop, name="otpu-sched", daemon=True)
        self._worker.start()

    def shutdown(self, wait: float = 5.0) -> None:
        with self._cv:
            self._stop = True
            self._cv.notify_all()
        if self._worker is not None:
            self._worker.join(timeout=wait)
            self._worker = None

    # ------------------------------------------------------------------ sessions
    def session(self, sid: str | None, model: str) -> Session:
        """The named session, or a new one. A session bound to another model is replaced:
        the card holds one image, so a model change is a restart, not a switch."""
        with self._cv:
            s = self.sessions.get(sid) if sid else None
            if s is not None and s.model != model:
                self.sessions.pop(sid, None)
                s = None
            if s is None:
                sid = sid or uuid.uuid4().hex
                s = Session(sid=sid, model=model)
                self.sessions[sid] = s
            s.touch()
            return s

    def drop_session(self, sid: str) -> bool:
        """Forget a session (its context goes with it; the card's cache is overwritten by
        whatever runs next)."""
        with self._cv:
            gone = self.sessions.pop(sid, None) is not None
            self._cv.notify_all()
        return gone
    def clear_all(self) -> int:
        with self._cv:
            n = len(self.sessions)
            self.sessions.clear()
            self._cv.notify_all()
        return n

    def evict_idle(self) -> list[str]:
        """Unpin sessions idle past session_ttl (their history stays; a later turn replays
        it into a fresh cache). The running session is never evicted."""
        now, gone = time.time(), []
        with self._cv:
            running = self._running.session.sid if self._running else None
            for sid, s in list(self.sessions.items()):
                if s.pin and sid != running and now - s.last_used > self.cfg.session_ttl:
                    self._unpin(s)
                    gone.append(sid)
            self._trim_locked()
        return gone

    @staticmethod
    def _unpin(s: Session) -> None:
        """Give up the card's KV cache. `fed` goes with it: the cache no longer holds that
        history, and the next turn must rebuild rather than trust a stale comparison."""
        s.pin = False
        s.fed = None

    def _trim_locked(self) -> None:
        """Keep at most max_sessions pinned, unpinning the least recently used first."""
        pinned = sorted((s for s in self.sessions.values() if s.pin),
                        key=lambda s: s.last_used)
        while len(pinned) > self.cfg.max_sessions:
            self._unpin(pinned.pop(0))

    # ------------------------------------------------------------------ queue
    def submit(self, req: Request, block: bool = True, timeout: float | None = None):
        """Hand a request to the worker. Raises QueueFull when the queue is at max_queue
        (the API turns that into 429, which is the honest answer: the card is the bottleneck)."""
        with self._cv:
            if len(self._q) >= self.cfg.max_queue:
                raise QueueFull(f"{len(self._q)} requests already waiting "
                                f"(max_queue={self.cfg.max_queue})")
            self._q.append(req)
            self.stats["requests"] += 1
            self.stats["queue_peak"] = max(self.stats["queue_peak"], len(self._q))
            self.stats["waiters"] = len(self._q)
            self._cv.notify()
            if not block:
                return None
        deadline = None if timeout is None else time.time() + timeout
        while not req._done.is_set():
            if self._stop:
                raise Cancelled("server is shutting down")
            left = None if deadline is None else deadline - time.time()
            if left is not None and left <= 0:
                with self._cv:                              # still queued: take it back out
                    try:
                        self._q.remove(req)
                    except ValueError:
                        pass
                    self.stats["waiters"] = len(self._q)
                raise Cancelled("timed out waiting for the card")
            req._done.wait(0.1 if left is None else min(0.1, max(left, 0.01)))
        if req.error is not None:
            raise req.error
        return req

    # ------------------------------------------------------------------ the worker
    def _loop(self) -> None:
        while True:
            with self._cv:
                while not self._q and not self._stop:
                    self._evict_if_idle_locked()
                    self._cv.wait(0.5)
                if self._stop and not self._q:
                    return
                if not self._q:
                    continue
                req = self._q.popleft()
                self._running = req
                self.stats["waiters"] = len(self._q)
                self.stats["queue_wait_s"] += time.time() - req.created
            self._execute(req)
            with self._cv:
                self._running = None
                self._cv.notify_all()

    def _evict_if_idle_locked(self) -> None:
        now = time.time()
        for s in self.sessions.values():
            if s.pin and now - s.last_used > self.cfg.session_ttl:
                self._unpin(s)
        self._trim_locked()

    def _execute(self, req: Request) -> None:
        """Run one turn on the device. Everything that touches the engine happens here, on
        the one worker thread, so no lock around the engine is needed."""
        t0 = time.time()
        req.error = None
        req.queue_s = t0 - req.created
        try:
            self._prepare(req)
            reply, turn = self._turn(req)
            req.turn = turn
            self._finish(req, reply, turn)
            self.stats["completed"] += 1
        except Cancelled:
            self.stats["cancelled"] += 1
            req.error = None
        except BaseException as e:                          # noqa: BLE001 - reported to the client
            self.stats["failed"] += 1
            req.error = e
        finally:
            self.stats["run_s"] += time.time() - t0
            req._done.set()
            with self._cv:
                if req.session.sid in self.sessions:
                    req.session.touch()
                self._cv.notify_all()

    @staticmethod
    def _users(messages: list) -> list:
        """Just the user turns, in order: what the conversation is *about*. Comparing these
        is what says whether the client is continuing this conversation or starting a new one,
        independently of how many assistant turns each side happens to carry (the client
        truncates a reply at max_tokens; it may also drop it)."""
        return [m for m in messages if m.get("role") == "user"]

    def _pending(self, messages: list, fed: list) -> tuple[int, list]:
        """What this request adds to what the card already holds: (where the client's list
        stops being ours, the messages to feed).

        Matching is on the user turns, in order. The client's assistant turns are ignored --
        it may hold a truncated or edited copy of a reply, or none at all, and none of that
        changes what the next question depends on. So:
          - the client's user turns start with ours (the usual client, which re-sends the
            whole conversation): everything past our history is new;
          - ours start with the client's (a client that sends only its new turn): its user
            turns past ours are new;
          - otherwise the conversation was rewritten and the caller rebuilds."""
        if not fed:
            return 0, [m for m in messages if m.get("role") != "assistant"]
        ours, theirs = self._users(fed), self._users(messages)
        if len(theirs) == len(ours) + 1 and ours == theirs[:len(ours)]:
            # the client sends only its new question and relies on the session for the rest
            return 0, [{"role": "user", "content": theirs[-1]["content"]}]
        if len(theirs) < len(ours) or ours != theirs[:len(ours)]:
            return -1, []            # shorter than what we fed, or a different conversation

        # Their user turns start with ours. What is new is every user turn past ours, and
        # where the client's list stops being ours is the message after its last one that
        # matches -- which is not `len(fed)`: a client may carry the assistant turns or not,
        # and its copy of a reply may differ from ours.
        extra = theirs[len(ours):]
        if not extra:
            # No new user turn -- but two very different requests look like this, and they
            # must not get the same answer:
            #   - the client replayed the conversation the card already holds, ending on
            #     the reply we gave: there is genuinely nothing to add;
            #   - the client asked the same question again as a new turn (a retry, a
            #     deliberate re-ask, or a client that keeps no history of its own and
            #     relies on the session): it is waiting for an answer, and silence is not
            #     one -- the last user turn is fed again so the model replies afresh.
            # What separates them is the last message: a client waiting for a reply ends
            # its list on a user turn; a replay ends on the assistant turn we produced.
            if messages and messages[-1].get("role") == "user":
                return len(messages) - 1, [{"role": "user", "content": theirs[-1]["content"]}]
            return len(messages), []              # a replay of the conversation we hold
        seen = len(ours)
        cut = 0
        for i, m in enumerate(messages):
            if m.get("role") == "user":
                seen += 1
                if seen > len(ours):
                    cut = i
                    break
        new = [{"role": "user", "content": m["content"]} for m in extra]
        return cut, new

    def _continues(self, messages: list, fed: list) -> bool:
        """Whether the card's cache can serve this request without a rebuild."""
        return self._pending(messages, fed)[0] >= 0

    def _prepare(self, req: Request) -> None:
        """Pin the session and make sure the card's KV cache holds its context.

        The client sends the full message list (the OpenAI convention), so `messages` is the
        conversation as the client sees it and `session.fed` is the prefix of exactly that
        list the card's cache already holds -- recorded in the client's own terms (the
        messages we accepted plus the reply we actually produced), not the Chat's internal
        rendered history, which carries the model's chat template and so can never be
        compared against what the client sent.

        Two cases:
          - the cache still describes this conversation: keep it, feed only what the client
            added (the common multi-turn case: one prefill of the new turns). This covers
            both a client that re-sends the whole list and one that sends only the new turn,
            because the session remembers what it already holds;
          - anything else (a new session, one evicted while idle, or a client that edited or
            rewrote the history): reset the engine and replay the whole history into a fresh
            cache. That costs a prefill of the history, which is what otpu-chat does too when
            its chat template rewrites the history -- refusing the turn would be worse."""
        s = req.session
        messages = self._normalize(req.messages or [])
        req.messages = messages
        s.history = messages
        fed = s.fed if s.pin else None
        if fed is not None and self._continues(messages, fed):
            return                              # the cache still describes this conversation
        # Anything else -- a new session, one evicted while idle, or a client that rewrote
        # the history -- does NOT get a reset here. Chat.ask renders the conversation and
        # compares it against the tokens the card already holds: a request that repeats what
        # is in the cache (the usual case, since a client re-sends the whole conversation)
        # then costs only its new turn, and one that does not resets and re-prefills by
        # itself. Resetting eagerly threw that reuse away on every turn of a client that
        # does not keep a session id -- which is every OpenAI client that sends no `user`.
        s.fed = None
        s.turns = 0
        with self._cv:
            for other in self.sessions.values():     # one card, one cache: this one owns it
                if other is not s:
                    self._unpin(other)
        s.pin = True

    def _normalize(self, messages: list) -> list:
        return [m for m in messages if isinstance(m, dict) and m.get("role") in
                ("system", "user", "assistant", "tool")]

    def _turn(self, req: Request):
        """Feed the messages the cache has not seen and generate one reply."""
        s = req.session
        fed = s.fed or []
        start, new = self._pending(req.messages, fed)
        if not new:
            return "", None
        # The turn to answer is the client's last user message; everything before it is the
        # context it is answered in, and it goes to the model with its roles intact. Folding
        # that context into one user string (what this did) drops the system prompt -- the
        # harness's tool contract and instructions -- and every earlier reply, so the model
        # saw a monologue of user turns and answered the conversation it was never given.
        last = next((i for i in range(len(req.messages) - 1, -1, -1)
                     if req.messages[i].get("role") == "user"), None)
        if last is None:
            return "", None
        text = req.messages[last].get("content") or ""
        if not text.strip():
            return "", None
        # `_pending` has already decided this request continues the session (fed is its
        # history) or rewrites it (fed is empty, and the client's own list is the context).
        # A bare question against a longer session is a rewrite by design: there is nothing
        # to match it against, and guessing "continue" would answer a different conversation.
        hist = [dict(m) for m in (fed if fed and len(req.messages) <= len(fed)
                                  else req.messages[:last])]
        max_new = req.max_new
        sampler = self._pick(req)
        old_pick = self.device.chat.pick
        self.device.chat.pick = sampler
        deadline = req.created + self.cfg.request_timeout

        def stop() -> bool:
            if req.cancelled:
                if os.environ.get("OTPU_SERVER_DEBUG"):
                    print(f"[otpu-server] turn stopped: client gone", file=sys.stderr, flush=True)
                return True
            if time.time() > deadline:
                req.timed_out = True
                if os.environ.get("OTPU_SERVER_DEBUG"):
                    print(f"[otpu-server] turn stopped: deadline "
                          f"{self.cfg.request_timeout}s passed", file=sys.stderr, flush=True)
                return True
            return False

        on_update = None
        if req.events is not None:
            def on_update(delta, turn):
                if delta:
                    req.events.append(("delta", delta))
        try:
            reply, turn = self.device.chat_turn(text, on_update=on_update, stop=stop,
                                                max_new=max_new, history=hist)
        finally:
            self.device.chat.pick = old_pick
        # Record what the card's cache now holds, in the client's own terms: the user turns
        # it has now been fed, plus the reply we just produced. The Chat's internal history
        # is NOT what goes here -- it carries the model's chat template, so the next request's
        # message list could never be compared against it and every turn would rebuild.
        # `fed` is kept as a message list so /status and the session view read naturally;
        # only the user turns of it are ever compared.
        s.fed = [dict(m) for m in hist] + [{"role": "user", "content": text},
                                           {"role": "assistant", "content": reply}]
        s.history = [dict(m) for m in (req.messages + [{"role": "assistant",
                                                          "content": reply}])]
        s.turns += 1
        self.stats["turns"] += 1
        if turn is not None:
            s.tokens_in += turn.prefill_tokens
            s.tokens_out += turn.gen_tokens
            self.stats["tokens_in"] += turn.prefill_tokens
            self.stats["tokens_out"] += turn.gen_tokens
        return reply, turn

    def _pick(self, req: Request):
        """A sampler for this request (its temperature / top_k / top_p / seed, else the
        device's default)."""
        sp = dict(req.sampling or {})
        if not sp:
            return self.device.chat.pick
        from opentpu.host.chat import sampler

        dev = self.device
        base = dev._sampling_defaults()
        merged = {**base, **{k: v for k, v in sp.items() if v is not None}}
        return sampler(float(merged["temperature"]), int(merged["top_k"]),
                       float(merged["top_p"]), merged.get("seed"),
                       float(merged.get("repetition_penalty", 1.0)),
                       getattr(dev.spec, "softcap", None))

    def _finish(self, req: Request, reply: str, turn) -> None:
        # the reply on the request itself (every path reads it), and the marker a streaming
        # response waits for
        req.reply = reply
        if req.events is not None:
            req.events.append(("done", reply))

    # ------------------------------------------------------------------ reporting
    def status(self) -> dict:
        with self._cv:
            sessions = [
                {"id": s.sid, "model": s.model, "pinned": s.pin, "turns": s.turns,
                 "idle_s": round(time.time() - s.last_used, 1),
                 "tokens_in": s.tokens_in, "tokens_out": s.tokens_out}
                for s in self.sessions.values()
            ]
            running = None
            if self._running is not None:
                r = self._running
                running = {"session": r.session.sid, "waiting_s": round(time.time() - r.created, 1)}
            return {
                "queued": len(self._q),
                "running": running,
                "sessions": sessions,
                "pinned": sum(1 for s in self.sessions.values() if s.pin),
                "stats": dict(self.stats),
            }


class QueueFull(RuntimeError):
    """The queue is at max_queue (429)."""
