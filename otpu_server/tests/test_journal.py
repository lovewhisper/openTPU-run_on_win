"""Unit checks for the request/response journal -- no card, no server, no network.

The journal is the record of what the API was actually asked and actually answered, so what
these verify is that a record can be read back: the input survives, the output survives,
long text is clipped instead of filling the disk, a failed turn is on the record with its
error, and the file survives a restart (append, not truncate).

    python otpu_server/tests/test_journal.py
"""
from __future__ import annotations

import json
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from otpuserver.journal import Journal, _clip, _content_of   # noqa: E402

results: list[tuple[bool, str, str]] = []


def case(name: str, ok: bool, detail: str = "") -> None:
    results.append((ok, name, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f"  -- {detail}" if detail else ""))


@dataclass
class FakeTurn:
    """The scheduler's Turn, as far as the journal reads it."""
    prefill_tokens: int = 14
    gen_tokens: int = 96
    prefill_s: float = 0.211
    ttft_s: float | None = 0.09
    decode_s: float = 1.83
    end: str = "eos"
    restarted: bool = False
    context: int = 110


def lines(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()]


def main() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "logs" / "journal.jsonl"
        j = Journal(path=p, console=False, max_chars=50)

        j.record(messages=[{"role": "system", "content": "be brief"},
                           {"role": "user", "content": "你好，介绍一下你自己"}],
                 reply="我是一个跑在 openTPU 上的小模型。", turn=FakeTurn(),
                 sid="s1", model="LFM2.5-230M", stream=False, client="127.0.0.1",
                 queue_s=0.04, rid="chatcmpl-abc")
        case("the file is created (with its directory)", p.exists())
        recs = lines(p)
        case("one record per turn", len(recs) == 1, str(len(recs)))
        r = recs[0]
        case("the id is the one the client was given", r["id"] == "chatcmpl-abc", r["id"])
        case("both input messages are recorded", len(r["input"]) == 2, str(r["input"]))
        case("the input text survives", r["input"][1]["content"] == "你好，介绍一下你自己")
        case("the roles are kept",
             [m["role"] for m in r["input"]] == ["system", "user"])
        case("the output is recorded", r["output"] == "我是一个跑在 openTPU 上的小模型。")
        case("the tokens are counted", r["tokens"] == {"prompt": 14, "completion": 96,
                                                       "total": 110}, str(r["tokens"]))
        case("TTFT is on the record", r["timing"]["ttft_s"] == 0.09, str(r["timing"]))
        case("tok/s is derived from the decode time",
             round(96 / 1.83, 3) == r["timing"]["tok_per_s"], str(r["timing"]["tok_per_s"]))
        case("eos becomes finish_reason=stop", r["finish_reason"] == "stop", r["finish_reason"])
        case("the session is on the record", r["session"] == "s1", r["session"])
        case("the client is on the record", r["client"] == "127.0.0.1", r["client"])
        case("queue wait is on the record", r["queue_s"] == 0.04, str(r.get("queue_s")))
        case("a good turn is status ok", r["status"] == "ok", r["status"])

        # a turn that raised: the error and the partial reply are what matter
        j.record(messages=[{"role": "user", "content": "boom"}], reply="half an ans",
                 turn=None, sid="s1", model="LFM2.5-230M", error="RuntimeError: card fell over")
        r = lines(p)[-1]
        case("a failed turn is recorded", r["status"] == "error", r["status"])
        case("the error text is recorded", "card fell over" in r["error"], r["error"])
        case("the partial reply is kept", r["output"] == "half an ans", r["output"])
        case("a failed turn with no Turn has no tokens", "tokens" not in r)

        # a cancelled stream
        j.record(messages=[{"role": "user", "content": "long one"}], reply="cut off",
                 turn=FakeTurn(), sid="s2", stream=True, cancelled=True, timed_out=True)
        r = lines(p)[-1]
        case("a cancelled turn is marked", r["status"] == "cancelled", r["status"])
        case("a stream is marked as one", r["stream"] is True)
        case("the timeout is on the record", r.get("timed_out") is True, str(r.get("timed_out")))

        # a refused request: no turn happened, but the client still sent something
        j.record(messages=[], reply="", turn=None, sid="s9", model="LFM2.5-230M",
                 error="BadRequest: 'messages' must be a non-empty array")
        r = lines(p)[-1]
        case("a refused request is recorded", r["status"] == "error", r["status"])
        case("the refusal reason is recorded", "non-empty" in r["error"], r["error"])
        case("a refused request has no tokens", "tokens" not in r)

        # a turn that produced nothing at all: status must not read as a plain "ok"
        j.record(messages=[{"role": "user", "content": "nothing came back"}], reply="  ",
                 turn=None, sid="s10")
        case("an empty reply is its own status, not a quiet ok",
             lines(p)[-1]["status"] == "empty", lines(p)[-1]["status"])

        # truncation: a runaway reply must not fill the disk
        j.record(messages=[{"role": "user", "content": "x" * 5000}],
                 reply="y" * 5000, turn=FakeTurn(), sid="s3")
        r = lines(p)[-1]
        case("a long input is clipped", r["input"][0]["content"].endswith("...(+4950 chars)"),
              r["input"][0]["content"][-24:])
        case("a long output is clipped", r["output"].endswith("...(+4950 chars)"),
              r["output"][-24:])
        case("the clip marker is visible in the text",
              "(+" in r["output"] and "chars)" in r["output"])

        # content that is not a plain string (the OpenAI parts form)
        j.record(messages=[{"role": "user", "content":
                            [{"type": "text", "text": "part one"},
                             {"type": "text", "text": "part two"}]}],
                 reply="ok", turn=FakeTurn())
        r = lines(p)[-1]
        case("a parts-style content is flattened",
             r["input"][0]["content"] == "part one\npart two", r["input"][0]["content"])

        # max_chars=0 means no clipping at all
        j2 = Journal(path=Path(td) / "all.jsonl", console=False, max_chars=0)
        j2.record(messages=[{"role": "user", "content": "z" * 3000}], reply="w" * 3000)
        r = lines(Path(td) / "all.jsonl")[-1]
        case("max_chars=0 records the whole text", len(r["output"]) == 3000, str(len(r["output"])))
        j2.close()

        # the in-memory tail backs GET /api/v1/tpu/logs
        tail = j.recent(3)
        case("recent() returns the last N", len(tail) == 3, str(len(tail)))
        case("recent() is oldest first", tail[0]["input"][-1]["content"] == "nothing came back",
              str(tail[0]["input"][-1]["content"])[:40])
        case("recent() ends with the newest", tail[-1]["status"] == "ok",
              tail[-1]["status"])
        case("recent(1) returns one", len(j.recent(1)) == 1)
        case("recent(1000) is capped at the buffer", len(j.recent(1000)) <= j.keep)
        info = j.info()
        case("info counts the records", info["records"] == 7, str(info["records"]))
        case("info names the file", info["file"] == str(p), str(info["file"]))

        # a restart appends: the previous run's records are still there
        j.close()
        j2 = Journal(path=p, console=False, max_chars=50)
        j2.record(messages=[{"role": "user", "content": "after the restart"}], reply="ok")
        case("a restart appends, not truncates", len(lines(p)) == 8, str(len(lines(p))))
        j2.close()

        # rotation: past max_bytes the old file moves aside and the new one starts
        small = Path(td) / "small.jsonl"
        j3 = Journal(path=small, console=False, max_bytes=400)
        for i in range(20):
            j3.record(messages=[{"role": "user", "content": f"q{i}"}],
                      reply="r" * 60, turn=FakeTurn())
        j3.close()
        case("the journal stays under its cap", small.stat().st_size <= 1200,
              str(small.stat().st_size))
        case("the rotated file is kept", (Path(str(small) + ".1")).exists())
        case("rotation keeps the newest records",
              json.loads(small.read_text(encoding="utf-8").splitlines()[-1])
              ["input"][0]["content"] == "q19")

        # an unwritable path disables the journal instead of taking the server down
        bad = Journal(path=p / "sub" / "y.jsonl", console=False)   # p is a file: mkdir must fail
        case("an unwritable journal is disabled, not fatal", bad.path is None, str(bad.path))
        bad.record(messages=[{"role": "user", "content": "still fine"}], reply="ok")
        case("recording into a disabled journal is a no-op", bad.count == 1)
        bad.close()

        # --log-file off: console only, no file
        off = Journal(path=None, console=False)
        off.record(messages=[{"role": "user", "content": "console only"}], reply="ok")
        case("a journal with no path writes no file", off.info()["file"] is None)
        off.close()

    # the helpers on their own
    case("_clip leaves short text alone", _clip("short", 50) == "short")
    case("_clip counts the cut honestly", _clip("a" * 60, 50).endswith("...(+10 chars)"),
          _clip("a" * 60, 50)[-16:])
    case("_content_of flattens plain text", _content_of({"content": "hi"}) == "hi")
    case("_content_of survives a null content with tool_calls",
          "function" in _content_of({"content": None, "tool_calls": [
              {"function": {"name": "f"}}]}))

    npass = sum(1 for ok, _, _ in results if ok)
    print(f"\n{npass}/{len(results)} checks passed")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())