"""Pick prompts the 230M model answers correctly for the screenshot."""
import json
import time
import urllib.request as u

OP = u.build_opener(u.ProxyHandler({}))
BASE = "http://127.0.0.1:8080"
SYS = "你是一个简洁的硬件助教，只回答一句话，不要展开，不要列表。"


def chat(messages, sid=None, max_tokens=80):
    body = {"model": "LFM2.5-230M", "messages": messages, "max_tokens": max_tokens}
    h = {"Content-Type": "application/json"}
    if sid:
        h["X-Session-Id"] = sid
    req = u.Request(BASE + "/v1/chat/completions", data=json.dumps(body).encode(), headers=h)
    return json.loads(OP.open(req, timeout=300).read())


CANDS = [
    (None, "中国的首都是哪座城市？"),
    ("你是一个简洁的百科助教，只回答一句话。", "水的沸点在标准大气压下是多少摄氏度？"),
    (None, "一年有多少个月？"),
    (None, "一周有几天？"),
    ("你是一个简洁的百科助教，只回答一句话。", "太阳从哪个方向升起？"),
]
tag = str(int(time.time()))
for i, (sysmsg, q) in enumerate(CANDS):
    msgs = ([{"role": "system", "content": sysmsg}] if sysmsg else []) + \
           [{"role": "user", "content": q}]
    r = chat(msgs, sid=f"pick{tag}-{i}")
    print(f"Q={q}  ->  {r['choices'][0]['message']['content'].strip()[:70]!r}  "
          f"(prompt={r['usage']['prompt_tokens']})")
