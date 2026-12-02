"""The chat cache keeps what it can when a re-render does not continue it token for token.

Why this exists: every OpenAI client re-sends its whole conversation, so the prompt of turn
N+1 is the prompt of turn N plus what was said since. On this model it never matched, and the
whole prompt was re-prefilled every turn -- 2 s at 700 tokens, 20 s at 2,000 (the card's
prefill is quadratic). The seam is one token:

    fed  ... <|im_start|>assistant \\n <|startoftext|> PCIe Gen2 x8 provides ...
    ids  ... <|im_start|>assistant \\n                   PCIe Gen2 x8 provides ...

LFM2.5 opens a reply with <|startoftext|> (id 1) and apply_chat_template never writes it back,
so the two sequences differ at position 41 of 60 and `ids[:n] != fed`, which used to mean
`eng.reset()`: forget everything, re-feed 2,000 tokens.

Rewinding is exact, not a guess: the K/V rows and the conv state at position k are a function
of the tokens before k, and those are the ones that match. So the cache keeps k positions and
the turn feeds only the rest.

    python win_test/tests/test_chat_rewind.py          (needs numpy, no card)

Run it after touching Chat.ask's prefix handling or the engine's pos/reset.
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# opentpu.host imports fcntl at module scope (the card's run lock); on Windows the shim has
# to be in sys.modules first, the way every otpuwin tool does it.
from otpuwin import compat                                        # noqa: E402
compat.install()

from opentpu.host.chat import Chat, _common_prefix          # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


class FakeTok:
    """A template that is a table: 2/3/4 open a system/user/assistant turn, 5 asks for the
    reply, and a content's ids come from CONTENT. No tokenizer needed to see the seam."""

    chat_template = "fake"
    CONTENT = {"S": [10], "Q1": [11], "A1": [12], "Q2": [13], "Q3": [14]}
    ROLE = {"system": 2, "user": 3, "assistant": 4}

    def apply_chat_template(self, msgs, add_generation_prompt=True, enable_thinking=False,
                            tokenize=True):
        ids = []
        for m in msgs:
            ids.append(self.ROLE[m["role"]])
            ids += self.CONTENT.get(m["content"], [99])
        if add_generation_prompt:
            ids.append(5)
        return {"input_ids": ids}

    def decode(self, ids, skip_special_tokens=True):
        return "".join(chr(65 + i % 26) for i in ids)


class FakeEng:
    """Positions only: prefill advances pos and counts what it fed, reset zeroes it."""

    def __init__(self, cap=64):
        self.cap, self._pos = cap, 0
        self.resets, self.fed, self.stats = 0, 0, []
        self.can_generate = False
        self.spec = SimpleNamespace(eos={9}, softcap=None, mtp=False)

    @property
    def pos(self):
        return self._pos

    @pos.setter
    def pos(self, v):
        self._pos = v

    def reset(self):
        self._pos = 0
        self.resets += 1

    def prefill_chunks(self, tokens, seq=0, chunk=None):
        tokens = list(tokens)
        i = 0
        while i < len(tokens):                      # runs of two, like the card's rows
            part = tokens[i:i + 2]
            self.eng_fed(part)
            i += len(part)
            yield part, ({"last": True} if i >= len(tokens) else None)

    def eng_fed(self, part):
        self._pos += len(part)
        self.fed += len(part)
        self.stats.append({})


class FakePick:
    """Greedy, and it always picks eos: these checks are about what the prefill fed."""

    softcap = None
    greedy = True

    def __call__(self, logits, fed):
        return 9


def new_chat(cap=64):
    eng = FakeEng(cap)
    return Chat(eng, FakeTok(), False, FakePick(), 8), eng


# ---------------------------------------------------------------- the helper
case("common prefix of equal lists is the length",
     _common_prefix([1, 2, 3], [1, 2, 3]) == 3)
case("common prefix stops at the first difference",
     _common_prefix([1, 2, 3, 4], [1, 2, 9, 4]) == 2)
case("common prefix of nothing is 0", _common_prefix([], [1, 2]) == 0)

# ---------------------------------------------------------------- the seam
c, eng = new_chat()
turn1 = c.ask("Q1", history=[{"role": "system", "content": "S"}])[1]
case("turn 1 prefill is the whole prompt", turn1.prefill_tokens == 5,
     f"prefill={turn1.prefill_tokens} fed={c.fed}")
case("the cache holds it", c.fed == [2, 10, 3, 11, 5] and eng.pos == 5,
     f"fed={c.fed} pos={eng.pos}")

turn2 = c.ask("Q2", history=[{"role": "system", "content": "S"},
                             {"role": "user", "content": "Q1"},
                             {"role": "assistant", "content": "A1"}])[1]
case("a re-render that adds an assistant turn does not reset the cache", eng.resets == 0,
     f"resets={eng.resets}")
case("it rewinds to the common prefix instead", turn2.rewound == 4 and turn2.restarted is False,
     f"rewound={turn2.rewound} restarted={turn2.restarted}")
case("only the suffix is fed", turn2.prefill_tokens == 5 and turn2.prefill_total == 5,
     f"prefill={turn2.prefill_tokens} of {turn2.prefill_total}")
case("the cache ends where the prompt does", eng.pos == 9 and c.fed == [2, 10, 3, 11, 4, 12,
                                                                       3, 13, 5],
     f"pos={eng.pos} fed={c.fed}")

# ---------------------------------------------------------------- a different conversation
turn3 = c.ask("Q3", history=[])[1]           # nothing in common with what the cache holds
case("an unrelated conversation still resets", eng.resets == 1 and turn3.restarted is True,
     f"resets={eng.resets} restarted={turn3.restarted}")
case("and feeds all of it", turn3.prefill_tokens == 3 and eng.pos == 3,
     f"prefill={turn3.prefill_tokens} pos={eng.pos}")

# ---------------------------------------------------------------- a stale pos is not trusted
c2, eng2 = new_chat()
c2.ask("Q1", history=[{"role": "system", "content": "S"}])
eng2._pos = 99                                   # e.g. the card ran something else
turn4 = c2.ask("Q2", history=[{"role": "user", "content": "Q2"}])[1]
case("a pos that disagrees with fed falls back to a reset", eng2.resets == 1,
     f"resets={eng2.resets} rewound={turn4.rewound}")

print()
bad = [r for r in results if not r[0]]
print(f"{len(results) - len(bad)}/{len(results)} passed")
sys.exit(1 if bad else 0)
