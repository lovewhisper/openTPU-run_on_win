"""What the server actually hands the model: the client's turns, with their roles.

The bug this pins down: `_turn` used to flatten the request into

    text = "\\n".join(m["content"] for m in new if m["role"] == "user")

and call Chat.ask(text). `new` holds every non-assistant message, so that join kept the user
turns and dropped the system prompt, and `_pending` had already dropped the assistant turns.
An agent harness sends a 4 KB system prompt (its tool contract, its rules) and its own replies;
the card saw neither -- just a growing monologue of user utterances, answered as one turn. That
is why the model looked like it was answering the previous question: the conversation it was
given consisted only of questions.

    python otpu_server/tests/test_turn_shape.py            (no card, no server)
"""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otpuserver.scheduler import Request, Scheduler, Session       # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class Dev:
    """Records the turn it was asked to run: the text, and the history around it."""

    def __init__(self):
        self.chat = SimpleNamespace(pick=None, max_new=8)
        self.seen, self.resets = None, 0

    def chat_turn(self, text, on_update=None, stop=None, max_new=None, history=None):
        self.seen = (text, [dict(m) for m in history] if history is not None else None)
        return "reply", SimpleNamespace(prefill_tokens=1, gen_tokens=1)

    def reset(self):
        self.resets += 1


def new_sched(dev):
    s = Scheduler.__new__(Scheduler)
    s.device = dev
    s.cfg = SimpleNamespace(request_timeout=60, session_ttl=900, max_sessions=8)
    s.stats = {"turns": 0, "tokens_in": 0, "tokens_out": 0}
    s.sessions, s._cv, s._running, s._q = {}, threading.Condition(), None, []
    s._pick = lambda req: None
    return s


U = lambda t: {"role": "user", "content": t}                      # noqa: E731
A = lambda t: {"role": "assistant", "content": t}                 # noqa: E731
S = lambda t: {"role": "system", "content": t}                    # noqa: E731

# ---------------------------------------------------------------- a harness-shaped request
dev = Dev()
s = new_sched(dev)
sess = Session(sid="s1", model="m")
req = Request(session=sess, messages=[S("TOOLS: read, write. Rules: be terse."),
                                      U("q1"), A("a1"), U("q2")])
s._prepare(req)
s._turn(req)

text, hist = dev.seen
case("the turn is the client's last user message", text == "q2", f"text={text!r}")
case("the system prompt reaches the model", hist[0] == S("TOOLS: read, write. Rules: be terse."),
     f"hist[0]={hist[0] if hist else None}")
case("so does the earlier reply", hist[-1] == A("a1"), f"hist={hist}")
case("and the earlier user turn", U("q1") in hist)
case("nothing is folded into the user turn", "\n" not in text, f"text={text!r}")
case("the session records what the cache holds",
     [m["role"] for m in sess.fed] == ["system", "user", "assistant", "user", "assistant"]
     and sess.fed[-2] == U("q2"), f"fed={[(m['role'], m['content']) for m in sess.fed]}")

# ---------------------------------------------------------------- a bare question
# A request that carries only a question matches nothing in the cache, so `_pending` calls it
# a rewrite (test_session_logic pins that down) and the context is the request's own: the
# session's older history is not spliced in behind the client's back.
dev2 = Dev()
s2 = new_sched(dev2)
sess2 = Session(sid="s2", model="m", pin=True, fed=[S("SYS"), U("q1"), A("a1")])
req2 = Request(session=sess2, messages=[U("q2")])
s2._prepare(req2)
s2._turn(req2)
case("a bare question is answered as its own conversation", dev2.seen[1] == [],
     f"hist={dev2.seen[1]}")
case("and the session's stale record is dropped", sess2.fed is None or
     [m["content"] for m in sess2.fed] == ["q2", "reply"], f"fed={sess2.fed}")

# ---------------------------------------------------------------- no eager reset
dev3 = Dev()
s3 = new_sched(dev3)
other = Session(sid="other", model="m", pin=True, fed=[U("x")])
s3.sessions["other"] = other
req3 = Request(session=Session(sid="s3", model="m"), messages=[U("hello")])
s3._prepare(req3)
case("a new session does not reset the engine itself", dev3.resets == 0, f"resets={dev3.resets}")
case("it takes the cache over instead", other.pin is False and other.fed is None,
     f"other.pin={other.pin} other.fed={other.fed}")

print()
bad = [r for r in results if not r[0]]
print(f"{len(results) - len(bad)}/{len(results)} passed")
sys.exit(1 if bad else 0)
