# otpu-server 的 Postman 测试套件

用图形界面把 `otpu-server` 的每个接口点一遍、看清每个回包、并且**自带走对错判断**。
不是"手点几下看返回非空"，每条请求都带 `pm.test` 断言，跑完告诉你哪条不符预期。

- `otpu-server.postman_collection.json` —— 6 组 16 条请求，53 条断言
- `otpu-server.postman_environment.json` —— 环境变量（换端口/换 key 只改这里）

接口定义以 `otpuserver/api.py` 为准，端到端回归以
`python otpu_server/tests/test_api_live.py` 为准；这套集合是给人用的那一层。

---

## 1. 起服务

一个进程只服务一个模型，且**独占卡锁**（`opentpu.host.runstate.DeviceLock`），
所以先把 `otpu-chat` / `otpu-smi` 停掉。

```powershell
# 真卡
.\win_test\scripts\start_server.ps1 -Model lfm2 -Port 8080

# 没有卡、只想调 HTTP 形状与协议细节（ISA 模拟器，慢，但不需要板子）
.\win_test\scripts\start_server.ps1 -Model lfm2 -Backend isa -Port 8080

# 要在别的机器上用 Postman 测，或要测 401：绑网卡 + 带 token
.\win_test\scripts\start_server.ps1 -Model lfm2 -Bind 0.0.0.0 -ApiKey my-secret
```

看到 `otpu-server: listen http://127.0.0.1:8080/v1` 才算起来了（模型加载 24 s 左右，
Qwen3-0.6B 要 54 s，这期间 `/health` 还没通）。

## 2. 导入

Postman → Import → 选这两个文件 → 右上角环境选 `otpu-server · 127.0.0.1:8080`。

变量（都在环境里，**不用改任何一条请求**）：

| 变量 | 默认 | |
|:--|:--|:--|
| `baseUrl` | `http://127.0.0.1:8080` | 改端口只改这里 |
| `apiKey` | 空 | 服务端用了 `-ApiKey` 就填同一个值；没配就留空 |
| `model` | 空 | **故意留空**：`01` 会把 `/v1/models` 返回的 id 写进来。留空时服务端回落到 `--model`，所以手动跑单条也不会 404 |
| `sessionId` | `postman-session-1` | 会话测试用的固定 id，`05`→`06`→`14` 共用 |

集合级 Authorization 是 Bearer `{{apiKey}}`。`apiKey` 为空时这条头是空的，
服务端没配 key 就完全忽略它。

## 3. 请求清单

按编号顺序点；`05 → 06` 有依赖（06 用 05 的真实回答拼历史）。

| # | 请求 | 断言要点 |
|:--|:--|:--|
| 00 | `GET /health` | 200、`status=ok`；**不鉴权** |
| 01 | `GET /v1/models` | 列出模型，并把 id 存进 `{{model}}` |
| 02 | `POST /v1/chat/completions` | 回复非空、`usage.completion_tokens>0`、`finish_reason` 是 `stop`/`length`、`id` 形如 `chatcmpl-` |
| 03 | 同上 `stream:true` | Content-Type 是 SSE、至少 3 个 data 帧、首帧 `role=assistant`、末帧带 `finish_reason`、以 `data: [DONE]` 收尾、帧拼起来是那段回复 |
| 04 | `POST /v1/completions` | `object=text_completion`、`choices[0].text` 非空、`usage.total_tokens>0` |
| 05 | 会话第 1 轮（`X-Session-Id`） | 有回复；把回答存 `replyTurn1`、`prompt_tokens` 存 `p1` |
| 06 | 会话第 2 轮（历史回放） | 有回复；`prompt_tokens ≤ p1+32`（KV 复用，或模板导致的合理重建） |
| 07 | `GET /api/v1/tpu/sessions` | 有 `sessions/queued/pinned/stats` |
| 08 | `GET /api/v1/tpu/status` | 模型名、队列、journal、`auth` 字段；`board` 各值可为 `null` |
| 09 | `GET /api/v1/tpu/logs?limit=20` | 有记录；记录含 `input/output/tokens/timing`；被拒的请求 `status=error` |
| 10 | `GET /metrics` | Prometheus 文本、含 5 个关键指标；**不鉴权** |
| 11 | 负路径：`messages: []` | 400 + `invalid_request_error` |
| 12 | 负路径：未知 `model` | 404 + `not served` |
| 13 | 负路径：不带 token | 有 key 时 401、没 key 时 200（**结果本身有信息量**：这口是不是裸奔） |
| 14 | `DELETE /api/v1/tpu/sessions/<id>` | 200/404，回包带 `dropped` 与 `id` |
| 15 | `DELETE /api/v1/tpu/sessions` | 清空所有会话（破坏性） |

## 4. 会误判成 bug 的五件事

1. **并发不会加速。** 三个请求同时发，看到的是 0.6 / 1.0 / 1.4 s 的阶梯 —— 卡上一次只跑得下
   一轮（一份 image、一份 KV，且没有东西能把 cache 导出）。这是设计，不是性能问题。
2. **多轮不一定命中 KV cache。** 取决于模型的 chat template 给不给稳定前缀：LFM2.5 稳定
   （11→15 token），Qwen3 关思考时前缀会变（14→29，重建），Qwen3.5 两个模式都重建。
   重建是**正确行为**，只是多付一次历史 prefill；`09` 里的 `kv_rebuilt` 说明是哪一种。
3. **Postman 先超时，不是服务挂了。** Settings → General → Request timeout 设 `0`（不超时）
   或 ≥ 300000；服务端 `--timeout` 默认 1800 s。
4. **系统代理会把 127.0.0.1 也代理掉。** 症状是 502 / `upstream connect error`。
   Settings → Proxy 关掉 *Use system proxy*，或把 `127.0.0.1` 加进 bypass。
   本仓库的 `test_api_live.py` 是显式绕代理的，原因就在这里。
5. **流式看的是 SSE 原文。** `03` 的响应体是一行行 `data: {...}`（中间可能夹 `: keep-alive`
   注释帧，那是 prefill 慢时的保活，不是数据）。要直接读答案用 `02`。
   新版 Postman 会边收边显示，旧版在连接关闭后一次性显示，两种都正常。

## 5. 批量跑（回归用）

Postman 里：集合 → ⋯ → Run collection，顺序与上面的编号一致，`Delay` 设 0 即可。
命令行（需要 `npm i -g newman`）：

```powershell
newman run otpu-server.postman_collection.json `
  -e otpu-server.postman_environment.json `
  --env-var "apiKey=my-secret" --reporters cli
```

`05 → 06` 的顺序依赖 newman 也遵守（集合内顺序执行）。

## 6. 断言不符预期时

1. 先看 `09 · /api/v1/tpu/logs`：它记录的是**客户端发来的原文 + 卡真实返回的文本 +
   tokens/timing/kv_rebuilt**，比 access log 信息量大得多。
2. 再看服务端 stdout 的两行预览（每个 turn 一条 `in:` / `out:`）。
3. 全文在 `win_test\logs\otpu-server.jsonl`，一行一轮，可以直接 `Select-String`。
4. 还不对就跑 `python otpu_server/tests/test_api_live.py --url http://127.0.0.1:8080`
   （29 项，含并发与 journal 的逐字比对），它能区分"服务的问题"和"集合的问题"。

## 7. 这套集合是怎么验的

写完后用真实 `otpuserver` 的 `Handler` / `Api` / `Journal` 起了一个真的 HTTP 服务
（调度器与设备是假的：不需要卡和 numpy），把 16 条请求按集合原样发一遍，
并用 node 执行每条 `pm.*` 脚本、逐条判定断言 —— 53/53 通过。
所以集合里的路径、状态码、字段名、SSE 帧结构都是对着实现核过的，不是照 README 抄的。
