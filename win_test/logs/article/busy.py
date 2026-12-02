"""Hold the card busy so otpu-smi has something to show."""
import json
import sys
import time
import urllib.request as u

OP = u.build_opener(u.ProxyHandler({}))
q = sys.argv[1] if len(sys.argv) > 1 else "请写一段两百字的短文，介绍 FPGA 在推理加速中的作用。"
body = {"model": "Qwen3-0.6B", "messages": [{"role": "user", "content": q}], "max_tokens": 480}
req = u.Request("http://127.0.0.1:8080/v1/chat/completions",
                data=json.dumps(body).encode(),
                headers={"Content-Type": "application/json", "X-Session-Id": f"busy{int(time.time())}"})
t = time.time()
r = json.loads(OP.open(req, timeout=600).read())
print(f"{time.time()-t:.1f}s {r['usage']}")
