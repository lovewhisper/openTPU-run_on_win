"""A worked client for a served openTPU card.

Not a test: this is the shape a real caller has -- OpenAI's SDK pointed at the server, and
the raw HTTP underneath so the example works without the SDK installed.

    # the SDK path (pip install openai), with the two things that are not OpenAI: the
    # base_url and the session id
    python client_openai.py --url http://127.0.0.1:8100 --model LFM2.5-230M

    # the same conversation over raw HTTP, no dependencies beyond the standard library
    python client_openai.py --url http://127.0.0.1:8100 --model LFM2.5-230M --raw

    # streaming, and the board's own numbers while it runs
    python client_openai.py --url http://127.0.0.1:8100 --stream
    python client_openai.py --url http://127.0.0.1:8100 --status

The session is what makes it a conversation rather than a series of unrelated prompts: it
keeps the model's KV cache pinned on the card, so turn two only prefills turn two.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
import urllib.error
import urllib.request


# ---------------------------------------------------------------------------- HTTP
def _post(url: str, body: dict, headers: dict, timeout: float) -> dict:
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", **headers},
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _get(url: str, headers: dict, timeout: float = 30.0):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode()


def stream_chat(url: str, body: dict, headers: dict, timeout: float = 600.0):
    """Yield the text of a streaming completion as it arrives."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json",
                                          "Accept": "text/event-stream", **headers},
                                 method="POST")
    t0, first = time.time(), None
    with urllib.request.urlopen(req, timeout=timeout) as r:
        frame: list[str] = []
        for raw in r:
            line = raw.decode(errors="replace").rstrip("\r\n")
            if line:
                frame.append(line)
                continue
            data = "\n".join(l[5:].lstrip() for l in frame if l.startswith("data:"))
            frame = []
            if not data:
                continue                                   # a comment (keep-alive)
            if data.strip() == "[DONE]":
                break
            chunk = json.loads(data)
            delta = chunk["choices"][0]["delta"].get("content", "")
            if delta:
                now = time.time()
                if first is None:
                    first = now
                    print(f"  [ttft {first - t0:.2f}s]", flush=True)
                print(delta, end="", flush=True)
                yield delta
            if chunk["choices"][0]["finish_reason"]:
                u = chunk.get("usage")
                if u:
                    print(f"\n  usage: {u}", flush=True)
                print(f"  finish: {chunk['choices'][0]['finish_reason']}", flush=True)


# ---------------------------------------------------------------------------- conversations
CONVO = [
    "The capital of France is",
    "What is its population?",
    "Name one famous museum there.",
]


def talk(url: str, model: str, headers: dict, stream: bool, max_tokens: int) -> None:
    """A three-turn conversation on one session -- the thing the card's KV cache makes cheap."""
    history: list[dict] = []
    for i, prompt in enumerate(CONVO, 1):
        history.append({"role": "user", "content": prompt})
        body = {"model": model, "messages": history, "max_tokens": max_tokens}
        if stream:
            body["stream"] = True
        print(f"\n--- turn {i}: {prompt}")
        t0 = time.time()
        if stream:
            reply = "".join(stream_chat(f"{url}/v1/chat/completions", body, headers))
            usage = None
        else:
            r = _post(f"{url}/v1/chat/completions", body, headers, timeout=600.0)
            reply = r["choices"][0]["message"]["content"]
            usage = r.get("usage")
            print(reply)
        dt = time.time() - t0
        n = (usage or {}).get("completion_tokens")
        rate = f"{n / dt:.2f} tok/s wall" if n and dt else ""
        print(f"  [{dt:.2f}s{', ' + rate if rate else ''}"
              f"{', usage ' + str(usage) if usage else ''}]")
        history.append({"role": "assistant", "content": reply})


def show_status(url: str, headers: dict) -> None:
    st = json.loads(_get(f"{url}/api/v1/tpu/status", headers))
    m, b = st["model"], st["board"]
    print(f"model      {m['model']}  ({m['weights']})")
    print(f"device     {m['device']}  build {m['build_id']}  {m['clock_mhz']} MHz")
    print(f"KV cache   {b['kv_used']} / {b['kv_capacity']} positions")
    print(f"board      {b['temperature_c']} °C   DRAM {b['dram_bandwidth_gbs']} GB/s")
    if b.get("utilization_pct"):
        print("units      " + "  ".join(f"{k} {v:.0f}%" for k, v in b["utilization_pct"].items()))
    q = st["queue"]
    print(f"queue      {q['queued']} waiting, {q['pinned']} sessions pinned, "
          f"{q['stats']['completed']} turns done")
    for s in q["sessions"]:
        print(f"  - {s['id'][:12]:12s} pinned={str(s['pinned']):5s} turns={s['turns']} "
              f"idle={s['idle_s']}s  in={s['tokens_in']} out={s['tokens_out']}")


def show_metrics(url: str, headers: dict) -> None:
    print(_get(f"{url}/metrics", headers))


# ---------------------------------------------------------------------------- main
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8100")
    ap.add_argument("--model", default=None, help="the served model (default: ask the server)")
    ap.add_argument("--key", default=None, help="bearer token, if the server wants one")
    ap.add_argument("--session", default=None, help="session id (default: a fresh one)")
    ap.add_argument("--max-tokens", type=int, default=64)
    ap.add_argument("--raw", action="store_true", help="raw HTTP even if the SDK is installed")
    ap.add_argument("--stream", action="store_true", help="stream the reply token by token")
    ap.add_argument("--status", action="store_true", help="print the board's numbers and exit")
    ap.add_argument("--metrics", action="store_true", help="print /metrics and exit")
    a = ap.parse_args()
    url = a.url.rstrip("/")
    headers = {"Authorization": f"Bearer {a.key}"} if a.key else {}

    if a.status or a.metrics:
        (show_status if a.status else show_metrics)(url, headers)
        return 0

    try:
        model = a.model or json.loads(_get(f"{url}/v1/models", headers))["data"][0]["id"]
    except Exception as e:                                       # noqa: BLE001
        print(f"cannot reach the server at {url}: {e}", file=sys.stderr)
        return 1
    sid = a.session or f"client-{int(time.time())}"
    print(f"serving {model} from {url}, session {sid}")
    headers = {**headers, "X-Session-Id": sid}

    if not a.raw:
        try:
            from openai import OpenAI
        except ImportError:
            pass
        else:
            client = OpenAI(base_url=f"{url}/v1", api_key=a.key or "unused", timeout=600.0)
            history: list[dict] = []
            for i, prompt in enumerate(CONVO, 1):
                history.append({"role": "user", "content": prompt})
                print(f"\n--- turn {i}: {prompt}")
                t0 = time.time()
                if a.stream:
                    reply = ""
                    for part in client.chat.completions.create(
                            model=model, messages=history, max_tokens=a.max_tokens,
                            stream=True, extra_headers={"X-Session-Id": sid}):
                        delta = part.choices[0].delta.content or ""
                        reply += delta
                        print(delta, end="", flush=True)
                    print()
                else:
                    r = client.chat.completions.create(
                        model=model, messages=history, max_tokens=a.max_tokens,
                        extra_headers={"X-Session-Id": sid})
                    reply = r.choices[0].message.content
                    print(reply)
                print(f"  [{time.time() - t0:.2f}s, {r.usage.completion_tokens} tokens]"
                      if not a.stream else f"  [{time.time() - t0:.2f}s]")
                history.append({"role": "assistant", "content": reply})
            show_status(url, headers)
            return 0

    talk(url, model, headers, a.stream, a.max_tokens)
    show_status(url, headers)
    return 0


if __name__ == "__main__":
    sys.exit(main())
