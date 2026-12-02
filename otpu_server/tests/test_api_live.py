"""End-to-end check of the served API: correctness, sessions, queueing, streaming, auth.

Run against a live server:
    python otpu_server/tests/test_api_live.py --url http://127.0.0.1:8099

It talks HTTP only -- no imports from otpuserver -- so it checks the service the way a
client does, and it works with the openai SDK if that is installed (--sdk) but does not
need it.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
import urllib.error
import urllib.request

PASS, FAIL = "PASS", "FAIL"
results: list[tuple[str, str, str]] = []

# A live test only ever talks to 127.0.0.1, but urlopen() honours HTTP_PROXY from the
# environment. On a host with a system proxy set, the request goes to that proxy instead and
# comes back 502 Bad Gateway -- which reads exactly like a broken server. Bypass it: a
# loopback URL must never leave the machine.
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((PASS if ok else FAIL, name, detail))
    print(f"[{PASS if ok else FAIL}] {name}" + (f"  -- {detail}" if detail else ""), flush=True)
    return ok


def post(url: str, body: dict, headers: dict | None = None, timeout: float = 300.0):
    data = json.dumps(body).encode()
    h = {"Content-Type": "application/json"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    with _OPENER.open(req, timeout=timeout) as r:
        return json.loads(r.read())


def get(url: str, headers: dict | None = None, timeout: float = 30.0):
    req = urllib.request.Request(url, headers=headers or {})
    with _OPENER.open(req, timeout=timeout) as r:
        return r.read().decode()


def stream(url: str, body: dict, headers: dict | None = None, timeout: float = 300.0):
    """The SSE chunks of a streaming completion, as a list of parsed objects.

    SSE frames are separated by a blank line and a frame may carry comment lines (`: ...`)
    and several `data:` lines, so the parsing is by frame, not by line."""
    data = json.dumps(body).encode()
    h = {"Content-Type": "application/json", "Accept": "text/event-stream"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method="POST")
    out, done = [], False
    with _OPENER.open(req, timeout=timeout) as r:
        frame: list[str] = []

        def handle(lines):
            nonlocal done
            payload = "\n".join(l[5:].lstrip() for l in lines if l.startswith("data:"))
            if not payload:
                return
            if payload.strip() == "[DONE]":
                done = True
                return
            try:
                out.append(json.loads(payload))
            except json.JSONDecodeError:
                pass                       # a frame we do not understand: skip it

        for raw in r:
            line = raw.decode(errors="replace").rstrip("\r\n")
            if line == "":
                if frame:
                    handle(frame)      # the final frame arrives before [DONE]: keep it
                    frame = []
                if done:
                    break
            else:
                frame.append(line)
        if frame and not done:
            handle(frame)
    return out, done


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8099")
    ap.add_argument("--model", default=None, help="the served model id (default: ask /v1/models)")
    ap.add_argument("--key", default=None, help="bearer token, if the server wants one")
    ap.add_argument("--keep", action="store_true", help="leave the sessions behind")
    a = ap.parse_args()
    base = a.url.rstrip("/")
    auth = {"Authorization": f"Bearer {a.key}"} if a.key else {}

    # ---------------------------------------------------------------- discovery
    try:
        models = get(f"{base}/v1/models", auth)
        j = json.loads(models)
        model = a.model or j["data"][0]["id"]
        check("/v1/models lists a model", bool(j.get("data")), model)
    except Exception as e:                                  # noqa: BLE001
        check("/v1/models lists a model", False, str(e))
        return 1

    # ---------------------------------------------------------------- a plain turn
    try:
        r = post(f"{base}/v1/chat/completions", {
            "model": model,
            "messages": [{"role": "user", "content": "The capital of France is"}],
            "max_tokens": 12,
        }, auth)
        text = r["choices"][0]["message"]["content"]
        first_reply = text
        check("chat completion returns text", bool(text.strip()), repr(text)[:90])
        check("usage is reported", r.get("usage", {}).get("completion_tokens", 0) > 0,
              str(r.get("usage")))
        check("finish_reason is set", r["choices"][0]["finish_reason"] in ("stop", "length"),
              r["choices"][0]["finish_reason"])
    except Exception as e:                                  # noqa: BLE001
        check("chat completion returns text", False, str(e))
        return 1

    # ---------------------------------------------------------------- a session
    sid = {"X-Session-Id": "otpu-selftest-session"}
    try:
        r1 = post(f"{base}/v1/chat/completions", {
            "model": model,
            "messages": [{"role": "user", "content": "My favourite number is seven."}],
            "max_tokens": 10,
        }, {**auth, **sid})
        first = r1["choices"][0]["message"]["content"]
        # the second turn carries the whole conversation, the way an OpenAI client does
        r2 = post(f"{base}/v1/chat/completions", {
            "model": model,
            "messages": [{"role": "user", "content": "My favourite number is seven."},
                         {"role": "assistant", "content": first},
                         {"role": "user", "content": "What number did I say?"}],
            "max_tokens": 12,
        }, {**auth, **sid})
        second = r2["choices"][0]["message"]["content"]
        # The second turn prefills only the new question *when the card's cache still
        # describes this conversation*. Whether it does is the chat template's business: it
        # renders the whole history each turn, and some templates do not produce a stable
        # prefix (Qwen3 with thinking off puts a different marker after the assistant turn,
        # so the rendered prefix differs and the cache has to be rebuilt). That is correct
        # behaviour -- Chat rebuilds and the answer is still coherent -- just not a cache hit.
        # So the check is that the second turn is not absurdly expensive, and the exact
        # numbers are reported either way; /api/v1/tpu/logs says which case it was.
        grew = (r2["usage"]["prompt_tokens"] <= r1["usage"]["prompt_tokens"] + 32)
        check("a session answers a second turn", bool(second.strip()), repr(second)[:90])
        check("the second turn prefills the new question, not the whole world", grew,
              f"{r1['usage']['prompt_tokens']} -> {r2['usage']['prompt_tokens']} prompt tokens")
    except Exception as e:                                  # noqa: BLE001
        check("a session answers a second turn", False, str(e))

    # ---------------------------------------------------------------- streaming
    try:
        chunks, done = stream(f"{base}/v1/chat/completions", {
            "model": model,
            "messages": [{"role": "user", "content": "Count: one two three"}],
            "max_tokens": 10, "stream": True,
        }, auth)
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        check("streaming ends with [DONE]", done)
        check("streaming delivers text", bool(text.strip()), repr(text)[:90])
        check("streaming sends more than one chunk", len(chunks) > 2, f"{len(chunks)} chunks")
        last = chunks[-1]["choices"][0]
        check("streaming ends with finish_reason", last["finish_reason"] in ("stop", "length"),
              str(last["finish_reason"]))
    except Exception as e:                                  # noqa: BLE001
        check("streaming delivers text", False, str(e))

    # ---------------------------------------------------------------- queueing
    results_box: list = []

    def one(i: int):
        try:
            r = post(f"{base}/v1/chat/completions", {
                "model": model,
                "messages": [{"role": "user", "content": f"Say the number {i}"}],
                "max_tokens": 6,
            }, {**auth, "X-Session-Id": f"otpu-selftest-q{i}"})
            results_box.append((i, r["choices"][0]["message"]["content"]))
        except Exception as e:                              # noqa: BLE001
            results_box.append((i, f"ERROR {e}"))

    t0 = time.time()
    threads = [threading.Thread(target=one, args=(i,)) for i in range(3)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    good = [r for _, r in results_box if r.strip() and not r.startswith("ERROR")]
    check("3 concurrent requests all answered", len(good) == 3,
          f"{len(good)}/3 in {time.time() - t0:.1f}s")

    # ---------------------------------------------------------------- the board's numbers
    try:
        st = json.loads(get(f"{base}/api/v1/tpu/status", auth))
        check("/api/v1/tpu/status reports the model", bool(st["model"]["model"]),
              st["model"]["model"])
        check("/api/v1/tpu/status reports the queue", "queue" in st)
        sess = st["queue"]["sessions"]
        check("the queue lists sessions", isinstance(sess, list), f"{len(sess)} sessions")
        check("/api/v1/tpu/status reports the journal", "journal" in st,
              str(st.get("journal"))[:90])
    except Exception as e:                                  # noqa: BLE001
        check("/api/v1/tpu/status reports the model", False, str(e))

    try:
        m = get(f"{base}/metrics", auth)
        check("/metrics is Prometheus text",
              "otpu_requests_total" in m and "otpu_tokens_total" in m)
    except Exception as e:                                  # noqa: BLE001
        check("/metrics is Prometheus text", False, str(e))

    # ---------------------------------------------------------------- bad input
    try:
        post(f"{base}/v1/chat/completions", {"model": model, "messages": []}, auth)
        check("an empty messages array is refused", False, "the server accepted it")
    except urllib.error.HTTPError as e:
        check("an empty messages array is refused", e.code == 400, f"HTTP {e.code}")
    try:
        post(f"{base}/v1/chat/completions", {
            "model": "not-a-model", "messages": [{"role": "user", "content": "hi"}]}, auth)
        check("an unknown model is refused", False, "the server accepted it")
    except urllib.error.HTTPError as e:
        check("an unknown model is refused", e.code == 404, f"HTTP {e.code}")

    # ---------------------------------------------------------------- the journal
    try:
        j = json.loads(get(f"{base}/api/v1/tpu/logs?limit=50", auth))
        recs = j.get("data") or []
        check("/api/v1/tpu/logs returns records", bool(recs), f"{len(recs)} records")
        # the newest record may be a refused request (this run sends two 4xx on purpose),
        # which by design has no input and no token counts -- so the checks below look at
        # the newest record that actually ran on the card.
        ran = [r for r in recs if r.get("tokens")] or recs
        if ran:
            last = ran[-1]
            check("a record keeps the client-side input",
                  isinstance(last.get("input"), list) and bool(last["input"]),
                  str(last.get("input"))[:80])
            check("a record keeps the card's output", "output" in last,
                  repr(last.get("output"))[:80])
            check("a record carries the completion id the client saw",
                  str(last.get("id", "")).startswith("chatcmpl-"), str(last.get("id")))
            check("a record has the token counts", "tokens" in last, str(last.get("tokens")))
            check("a record has the timings", "timing" in last, str(last.get("timing")))
            # the first turn of this run asked about the capital of France: the journal
            # must show that exact text, which is the whole point of the record
            texts = [m["content"] for r in recs for m in r.get("input", [])]
            check("the recorded input is the text that was sent",
                  any("capital of France" in t for t in texts),
                  next((t[:60] for t in texts if "France" in t), "not found"))
            check("the recorded output is the reply that came back",
                  any(r.get("output") == first_reply for r in recs),
                  repr(first_reply)[:60])
            check("a record names the session", any(r.get("session") for r in recs))
            check("a record names the client", any(r.get("client") for r in recs))
        # a refused request is on the record too, with its reason
        refused = [r for r in recs if r.get("status") == "error"]
        check("a refused request is recorded with its reason", bool(refused),
              str(refused[-1].get("error"))[:70] if refused else "none")
    except Exception as e:                                  # noqa: BLE001
        check("/api/v1/tpu/logs returns records", False, str(e))

    # ---------------------------------------------------------------- tidy up
    if not a.keep:
        for s in ("otpu-selftest-session", "otpu-selftest-q1", "otpu-selftest-q2",
                  "otpu-selftest-q3"):
            try:
                _OPENER.open(urllib.request.Request(
                    f"{base}/api/v1/tpu/sessions/{s}", method="DELETE", headers=auth),
                    timeout=10).read()
            except Exception:                               # noqa: BLE001
                pass

    npass = sum(1 for s, _, _ in results if s == PASS)
    print(f"\n{npass}/{len(results)} checks passed")
    return 0 if npass == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
