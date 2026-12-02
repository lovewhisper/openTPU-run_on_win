"""Unit checks for the session's context bookkeeping -- no card, no server.

The question these answer is the one that decides whether a served conversation is cheap:
given what the card's cache holds (`fed`) and what a client sends (`messages`), does the
request continue that conversation (feed only the new turn) or rewrite it (rebuild)?

    python otpu_server/tests/test_session_logic.py
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otpuserver.scheduler import Scheduler          # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


def u(text: str) -> dict:
    return {"role": "user", "content": text}


def a(text: str) -> dict:
    return {"role": "assistant", "content": text}


s = Scheduler.__new__(Scheduler)          # only the pure methods are exercised

# ---------------------------------------------------------------- the usual client
fed = [u("q1"), a("a1"), u("q2"), a("a2")]
start, new = s._pending([u("q1"), a("a1"), u("q2"), a("a2"), u("q3")], fed)
case("a full-history client continues the conversation", start >= 0, f"start={start}")
case("only the new turn is fed", [m["content"] for m in new] == ["q3"],
      str([m.get("content") for m in new]))

# a client whose copy of a reply was truncated at max_tokens: still the same conversation
fed2 = [u("q1"), a("a very long reply that the client cut short")]
start, new = s._pending([u("q1"), a("a very long reply that the client"), u("q2")], fed2)
case("a truncated reply still continues", start >= 0, f"start={start}")
case("the next question is still fed", [m["content"] for m in new] == ["q2"],
      str([m.get("content") for m in new]))

# A client that keeps the conversation and adds exactly one new question, but sends the
# messages in the order the API expects -- its own copy, which may lack the assistant turns.
start, new = s._pending([u("q1"), u("q3")], [u("q1"), a("a1")])
case("a client sending only user turns still continues", start >= 0, f"start={start}")

# A client that re-sends the full conversation including assistant turns, adding one
# question. This is the most common shape (the OpenAI SDK's default).
start, new = s._pending([u("q1"), a("a1"), u("q3")], [u("q1"), a("a1")])
case("a client adding one question continues", start >= 0, f"start={start}")
case("and that question is what gets fed", [m["content"] for m in new] == ["q3"],
      str([m.get("content") for m in new]))

# A client whose next request is only its new question, with no history at all: this is a
# different conversation unless the session happens to have only that one question. It does
# not here, so it is a rewrite -- which is the honest answer.
start, new = s._pending([u("q3")], fed)
case("a bare question against a longer session is a rewrite", start < 0, f"start={start}")

# ---------------------------------------------------------------- the rewrites
start, new = s._pending([u("different question entirely")], fed)
case("an unrelated question is a rewrite", start < 0, f"start={start}")
case("a rewrite feeds nothing yet", new == [], str(new))

start, new = s._pending([u("q1"), u("other"), a("x"), u("q9")], fed)
case("an edited earlier turn is a rewrite", start < 0, f"start={start}")

# a brand new session: nothing fed, so everything is new
start, new = s._pending([u("hello")], [])
case("a new session feeds everything", [m["content"] for m in new] == ["hello"],
      str([m.get("content") for m in new]))

# a duplicate request (nothing added): no work, but not a rewrite. A client replaying the
# exact conversation ends on our reply, so there is genuinely nothing to feed.
start, new = s._pending([u("q1"), a("a1")], [u("q1"), a("a1")])
case("a duplicate request feeds nothing new", start >= 0 and new == [], f"start={start}")

# ...but a client that asks the SAME question again, ending on its own question, is not a
# replay -- it is waiting for an answer. Feeding it nothing returns an empty 200, which is
# the bug the journal found: a silent reply is worse than a repeated one.
start, new = s._pending([u("q1")], [u("q1"), a("a1")])
case("a re-asked question is fed again, not silently dropped",
     [m["content"] for m in new] == ["q1"], str([m.get("content") for m in new]))
case("and it is not treated as a rewrite", start >= 0, f"start={start}")

# the same, with the client keeping its own history: it re-sends the whole conversation and
# ends on the question it is asking again.
start, new = s._pending([u("q1"), a("a1"), u("q1")], [u("q1"), a("a1")])
case("a re-ask with history is fed again",
     [m["content"] for m in new] == ["q1"], str([m.get("content") for m in new]))

# a system prompt on the first turn must not break the chain
start, new = s._pending([{"role": "system", "content": "be brief"}, u("q1")], [])
case("a system message is passed through", [m.get("content") for m in new] ==
      ["be brief", "q1"], str([m.get("content") for m in new]))

# after that turn, the system message is part of fed and must still match
fed3 = [{"role": "system", "content": "be brief"}, u("q1"), a("a1")]
start, new = s._pending([{"role": "system", "content": "be brief"}, u("q1"), a("a1"), u("q2")],
                        fed3)
case("a system message survives the next turn", start >= 0, f"start={start}")

npass = sum(1 for ok, _, _ in results if ok)
print(f"\n{npass}/{len(results)} checks passed")
sys.exit(0 if npass == len(results) else 1)
