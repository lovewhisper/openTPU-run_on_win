"""Capture a client's view of otpu-server for the article's screenshots.

Every request goes through a proxy-free opener (the system proxy intercepts 127.0.0.1).
Prints a transcript that reads like a terminal session, so the image that follows is the
real bytes, not a redrawing.
"""
from __future__ import annotations

import json
import time
import urllib.request as u

BASE = "http://127.0.0.1:8080"
OP = u.build_opener(u.ProxyHandler({}))


def get(path: str):
    with OP.open(BASE + path, timeout=30) as r:
        return json.loads(r.read().decode())


def post(path: str, body: dict, headers: dict | None = None):
    req = u.Request(BASE + path, data=json.dumps(body).encode(),
                    headers={"Content-Type": "application/json", **(headers or {})})
    with OP.open(req, timeout=600) as r:
        return json.loads(r.read().decode())


def main() -> None:
    print("PS D:\\openTPU> curl http://127.0.0.1:8080/v1/models\n")
    m = get("/v1/models")
    print(json.dumps(m, indent=2, ensure_ascii=False))

    print("\nPS D:\\openTPU> python -c \"...client.chat.completions.create(...)\"\n")
    t = time.time()
    r = post("/v1/chat/completions", {
        "model": "LFM2.5-230M",
        "messages": [{"role": "user", "content": "用两句话说明 openTPU 这块卡在做什么。"}],
        "max_tokens": 120,
    })
    print("reply  :", r["choices"][0]["message"]["content"].strip())
    print("usage  :", json.dumps(r["usage"]))
    print("finish :", r["choices"][0]["finish_reason"])
    print(f"wall   : {time.time() - t:.2f} s")

    print("\n--- 第二轮：带上 session id，KV 缓存继续用 ---\n")
    sid = "art" + str(int(time.time()))
    for i, q in enumerate(["这块卡用什么接口连主机？", "它的片上暂存有多大？"], 1):
        t = time.time()
        r = post("/v1/chat/completions", {
            "model": "LFM2.5-230M",
            "messages": [{"role": "user", "content": q}],
            "max_tokens": 100,
        }, {"X-Session-Id": sid})
        print(f"turn {i} in : {q}")
        print(f"       out: {r['choices'][0]['message']['content'].strip()}")
        print(f"       tok: prompt={r['usage']['prompt_tokens']} "
              f"completion={r['usage']['completion_tokens']}  wall={time.time() - t:.2f}s")

    print("\nPS D:\\openTPU> curl http://127.0.0.1:8080/api/v1/tpu/status\n")
    s = get("/api/v1/tpu/status")
    keep = {
        "model": s.get("model"),
        "image": s.get("image"),
        "board": s.get("board"),
        "queue": s.get("queue"),
    }
    print(json.dumps({k: v for k, v in keep.items() if v is not None},
                     indent=2, ensure_ascii=False)[:2200])


if __name__ == "__main__":
    main()
