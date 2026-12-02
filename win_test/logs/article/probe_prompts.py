"""Probe a few prompts so the article's screenshot shows a reply worth looking at."""
import json
import time
import urllib.request as u

OP = u.build_opener(u.ProxyHandler({}))
BASE = "http://127.0.0.1:8080"

PROMPTS = [
    (None, "用一句话说明 PCIe 是什么。"),
    ("你是一个简洁的硬件助教，只回答一句话，不要展开，不要列表。", "用一句话说明 DDR3 是什么。"),
    ("你是一个简洁的硬件助教，只回答一句话，不要展开，不要列表。", "FPGA 和 GPU 最大的区别是什么？"),
]

for sysmsg, q in PROMPTS:
    msgs = ([{"role": "system", "content": sysmsg}] if sysmsg else []) + \
           [{"role": "user", "content": q}]
    req = u.Request(BASE + "/v1/chat/completions",
                    data=json.dumps({"model": "LFM2.5-230M", "messages": msgs,
                                     "max_tokens": 90, "temperature": 0}).encode(),
                    headers={"Content-Type": "application/json"})
    t = time.time()
    r = json.loads(OP.open(req, timeout=300).read())
    print(f"[{time.time()-t:.2f}s tok={r['usage']['completion_tokens']}] sys={bool(sysmsg)} {q}")
    print("   ", r["choices"][0]["message"]["content"].strip().replace("\n", "\n    "))
