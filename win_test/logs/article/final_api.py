"""Final client transcript for the article screenshot: real requests, real bytes.

Note: keep every prompt unique across the whole server's life -- the server's replay
detection returns an empty 200 when a fresh session's first turn exactly matches content
already in the device cache (a bug to file separately).
"""
from __future__ import annotations

import json
import time
import urllib.request as u

OP = u.build_opener(u.ProxyHandler({}))
BASE = "http://127.0.0.1:8080"
SYS = "你是一个简洁的硬件助教，只回答一句话，不要展开，不要列表。"


def get(path):
    with OP.open(BASE + path, timeout=30) as r:
        return json.loads(r.read().decode())


def chat(messages, sid=None, max_tokens=90):
    body = {"model": "Qwen3-0.6B", "messages": messages, "max_tokens": max_tokens}
    h = {"Content-Type": "application/json"}
    if sid:
        h["X-Session-Id"] = sid
    req = u.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers=h)
    t = time.time()
    with OP.open(req, timeout=600) as r:
        out = json.loads(r.read().decode())
    return out, time.time() - t


L = []
L.append(("PS D:\\openTPU> curl http://127.0.0.1:8080/v1/models", "prompt"))
m = get("/v1/models")
for ln in json.dumps(m, indent=2, ensure_ascii=False).splitlines():
    L.append((ln, "out"))

L.append(("", "out"))
L.append(("# 客户端就是标准的 OpenAI SDK：base_url 指向这块卡", "note"))
L.append(("client = OpenAI(base_url=\"http://127.0.0.1:8080/v1\", api_key=\"unused\")", "out"))
L.append(("", "out"))

sid = "article-" + str(int(time.time()))
msgs = [{"role": "system", "content": SYS}, {"role": "user", "content": "水的沸点在标准大气压下是多少摄氏度？"}]
r, wall = chat(msgs)
L.append((">>> 问: 水的沸点在标准大气压下是多少摄氏度？", "cmd"))
L.append(("<<< 答: " + r["choices"][0]["message"]["content"].strip(), "out"))
L.append((f"    prompt={r['usage']['prompt_tokens']} completion={r['usage']['completion_tokens']} "
          f"finish={r['choices'][0]['finish_reason']} wall={wall:.2f}s", "dim"))

msgs2 = [{"role": "user", "content": "中国的首都是哪座城市？"}]
r, wall = chat(msgs2, sid=sid)
L.append((">>> 问(会话 %s): 中国的首都是哪座城市？" % sid, "cmd"))
L.append(("<<< 答: " + r["choices"][0]["message"]["content"].strip(), "out"))
L.append((f"    prompt={r['usage']['prompt_tokens']} completion={r['usage']['completion_tokens']} "
          f"finish={r['choices'][0]['finish_reason']} wall={wall:.2f}s", "dim"))
L.append(("    ^ 同一会话第二轮：prompt 只算新问题，上一轮的 KV 缓存还钉在卡上", "note"))

L.append(("", "out"))
L.append(("PS D:\\openTPU> curl http://127.0.0.1:8080/api/v1/tpu/status", "prompt"))
s = get("/api/v1/tpu/status")
brief = {
    "model": s["model"]["model"], "device": s["model"]["device"],
    "weights": s["model"]["weights"], "core_mhz": s["model"]["clock_mhz"],
    "kv_capacity": s["model"]["kv_capacity"], "kv_used": s["model"]["kv_used"],
    "temperature_c": s["board"]["temperature_c"],
    "dram_bytes": s["board"]["dram_bytes"],
    "queue": {"queued": s["queue"]["queued"], "pinned": s["queue"]["pinned"]},
    "stats": s["queue"]["stats"],
}
for ln in json.dumps(brief, indent=2, ensure_ascii=False).splitlines():
    L.append((ln, "out"))

with open("api_session.txt", "w", encoding="utf-8") as f:
    for text, kind in L:
        f.write(f"{kind}\t{text}\n")
print("wrote", len(L), "lines")
for text, kind in L:
    if kind in ("cmd", "dim", "note"):
        print(f"  [{kind}] {text[:100]}")
