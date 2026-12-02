"""Isolate why temperature=0 replies look degenerate."""
import json
import time
import urllib.request as u

OP = u.build_opener(u.ProxyHandler({}))
BASE = "http://127.0.0.1:8080"
SYS = "你是一个简洁的硬件助教，只回答一句话，不要展开，不要列表。"


def chat(messages, temp=None, sid=None):
    body = {"model": "LFM2.5-230M", "messages": messages, "max_tokens": 60}
    if temp is not None:
        body["temperature"] = temp
    h = {"Content-Type": "application/json"}
    if sid:
        h["X-Session-Id"] = sid
    req = u.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers=h)
    r = json.loads(OP.open(req, timeout=300).read())
    return r


cases = [
    ("no-temp, sys+user", [{"role": "system", "content": SYS},
                           {"role": "user", "content": "PCIe 是什么？"}], None),
    ("temp=0,   sys+user", [{"role": "system", "content": SYS},
                            {"role": "user", "content": "PCIe 是什么？"}], 0),
    ("temp=0.7, sys+user", [{"role": "system", "content": SYS},
                            {"role": "user", "content": "PCIe 是什么？"}], 0.7),
    ("no-temp, user only", [{"role": "user", "content": "用一句话说明 PCIe 是什么。"}], None),
]
for name, msgs, temp in cases:
    r = chat(msgs, temp=temp, sid=f"iso-{abs(hash(name)) % 99999}")
    print(f"{name:20s} prompt={r['usage']['prompt_tokens']:3d} "
          f"out={r['choices'][0]['message']['content'].strip()[:60]!r}")
