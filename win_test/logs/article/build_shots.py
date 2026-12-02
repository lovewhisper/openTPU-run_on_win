"""Build the article's terminal screenshots from the captured output."""
from __future__ import annotations

import pathlib
import re

from shots import render

HERE = pathlib.Path(__file__).parent


def read(name: str) -> list[str]:
    raw = pathlib.Path(HERE / name).read_bytes()
    for enc in ("utf-8-sig", "utf-16", "gb18030"):
        try:
            return raw.decode(enc).splitlines()
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace").splitlines()


def plain(path: str, cmd: str, kind_of=lambda ln: "out") -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = [(cmd, "prompt")]
    for ln in read(path):
        out.append((ln.rstrip(), kind_of(ln)))
    return out


def passes(ln: str) -> str:
    if "[PASS]" in ln:
        return "pass"
    if "[FAIL]" in ln:
        return "fail"
    if ln.startswith("ALL PASS") or ln.startswith("openTPU self-test"):
        return "pass"
    return "out"


# 1. devices
render("PowerShell  —  python -m otpuwin devices",
       plain("01_devices.txt", "PS D:\\openTPU> python -m otpuwin devices"),
       str(HERE / "shot1_devices.png"), cols=118, font_px=13)

# 2. smi
render("PowerShell  —  otpu-smi（Qwen3-0.6B 服务运行中）",
       plain("03_smi.txt", "PS D:\\openTPU> python -m otpuwin smi"),
       str(HERE / "shot2_smi.png"), cols=96, font_px=14)

# 3. memcal
render("PowerShell  —  python -m otpuwin memcal status",
       plain("02_memcal.txt", "PS D:\\openTPU> python -m otpuwin memcal status"),
       str(HERE / "shot3_memcal.png"), cols=124, font_px=13)

# 4. selftest
render("PowerShell  —  python -m otpuwin selftest",
       plain("04_selftest.txt", "PS D:\\openTPU> python -m otpuwin selftest", passes),
       str(HERE / "shot4_selftest.png"), cols=138, font_px=13)

# 5. server startup (verbatim from the run that served this article's captures)
server = [
    ("PS D:\\openTPU> .\\win_test\\scripts\\start_server.ps1 -Model qwen3 -Port 8080 -Cap 4096", "prompt"),
    ("otpu-server: python  ...\\.workbuddy\\binaries\\python\\envs\\default\\Scripts\\python.exe", "out"),
    ("otpu-server: model   qwen3", "out"),
    ("otpu-server: listen  http://127.0.0.1:8080/v1", "out"),
    ("loading Qwen3-0.6B onto openTPU (board) ...", "out"),
    ("ready in 43.0s: Qwen3-0.6B, int8, head int8, board 0", "pass"),
    ("otpu-server: Qwen3-0.6B on board 0, http://127.0.0.1:8080/v1  (no auth)", "out"),
    ("otpu-server: POST /v1/chat/completions   GET /v1/models   GET /api/v1/tpu/status   GET /metrics", "out"),
    ("otpu-server: journal D:\\openTPU\\win_test\\logs\\otpu-server.jsonl   last 200 also at GET /api/v1/tpu/logs", "out"),
    ("", "out"),
    ("PS D:\\openTPU> curl http://127.0.0.1:8080/health", "prompt"),
    ('{"status": "ok"}', "out"),
    ("", "out"),
    ("# 一个进程独占板卡；模型加载只发生在启动时，之后每个请求都是热的", "note"),
]
render("PowerShell  —  otpu-server 启动（Qwen3-0.6B）", server,
       str(HERE / "shot5_server.png"), cols=108, font_px=14)

# 6/7. client session, split at the status call
api: list[tuple[str, str]] = []
status: list[tuple[str, str]] = []
target = api
for line in read("api_session.txt"):
    kind, _, text = line.partition("\t")
    if kind == "prompt" and "api/v1/tpu/status" in text:
        target = status
    target.append((text, kind))
render("PowerShell  —  OpenAI SDK / curl 打到这块卡上", api,
       str(HERE / "shot6_api.png"), cols=112, font_px=14)
render("PowerShell  —  /api/v1/tpu/status：卡自己报的账", status,
       str(HERE / "shot7_status.png"), cols=112, font_px=14)
