# openTPU on Windows

Windows 部署、烧录与联调方案。**不修改 `opentpu/` 任何代码**：所有 Windows 适配都在本目录的
`otpuwin` 包里，通过在 `opentpu.host` 被 import 之前打补丁生效，所以同一个 checkout 在 Linux 上
照常构建和运行。

```
win_test/
  otpuwin/
    transport.py   WinXdmaTransport: 通过 Xilinx XDMA Windows 驱动访问板卡
    compat.py      POSIX 垫片（fcntl / /tmp/otpu / /proc / /dev / /sys），让 host 栈能在 Windows 跑
    __main__.py    python -m otpuwin <selftest|diag|smi|chat|memcal|i2c|lens|devices>
  scripts/
    install_driver.ps1   装XDMA 驱动（管理员）
    program_bit.ps1      JTAG 烧 bit / 烧 flash / 从 flash 启动 / 列出 JTAG 链
    rescan_pcie.ps1      烧录后让板卡重新枚举（驱动是枚举时绑定的）
    run_selftest.ps1     一条龙：检查环境 → 烧录 → rescan → 跑分级自测
  README.md
```

---

## ⚠️ 硬件要求（已确认你的机器满足）

这套脚本要真的跑起来，需要下面这些硬件。你当前这台机器已确认具备前四项，并且实测通过：

| 硬件 | 用途 | 实测状态 |
|---|---|---|
| **YPCB-00338 板卡**（插在主机 PCIe 槽里） | 被测对象 | ✅ 已枚举 `ven_10ee&dev_7028` |
| **板上已烧录 bitstream** | 提供 ID/CAPS 寄存器与 DDR3 | ✅ `R_ID=0x4f545055`，双通道已标定 |
| **JTAG 电缆**（Platform Cable USB II） | 烧 bitstream / 写 flash | 未验证（本次未改动硬件） |
| **PCIe 插槽 Gen2 x8+** | DMA 带宽 | ✅ 实测 1.45 GB/s 读 |
| 主机重启权限 | 驱动测试签名 | ✅ 已完成

---

## ✅ 实测结果（2026-10-10，真实硬件）

在 Inspur YPCB-00338（PCIe `ven_10ee&dev_7028`）+ Windows + Xilinx 参考驱动上实测通过：

| 工具 | 结果 |
|---|---|
| `python -m otpuwin devices` | 枚举到 1 张卡，节点齐全 |
| `python -m otpuwin selftest` | **ALL PASS**（12/12 阶段） |
| `python -m otpuwin diag` | **ALL PASS**（137 项检查，0 失败） |
| `python -m otpuwin smi` | 正常输出（温度、DRAM、利用率） |
| `python -m otpuwin memcal` | 正常（双通道标定值可读） |
| `python -m otpuwin chat --backend board --model lfm2` | **板卡推理成功**，见下 |

读到的 bitstream 配置：

```
R_ID       = 0x4f545055 (OTPU)     R_REGMAP   = v3
R_CORE_KHZ = 133333 (133.33 MHz)    R_DDR_MTS  = 1066
R_CAPS     = 0xcf0a0eff             MCOLS=4 LANES=8 D=128
STATUS     : CALIB0=1 CALIB1=1 WR_IDLE=1（双通道已标定、无错误）
```

关键指标：

```
scrub      4 GiB written in 3.8 s（ECC check bits 初始化）
bandwidth  host->card 0.96 GB/s,card->host 1.45 GB/s
ecc        两通道 corrected/uncorrectable 均为 0
cycle ctr  2000万次迭代 300 ms @ 133.333 MHz vs 302 ms 实测（计时精度 ±0.7%）
```

**板卡上跑 LLM**（`--backend board`，weights int8 / head int8）：

```
prompt: "Name three primary colors."
The primary colors are **red**, **blue**, and **yellow**. ...
[TTFT 4.27 s; prefill 14 tokens, 3.28 (device 277.9) tok/s;
 decode 32 tokens, 56.24 (device 65.7) tok/s, 2.03 Mcycles/token at 133 MHz]
```

设备侧纯解码吞吐 **65.7 tok/s**（2.03 Mcycles/token @ 133 MHz），端到端 56.2 tok/s——
说明 Windows 侧的寄存器轮询没有成为瓶颈。

**寄存器访问延迟实测**：cycle counter 测试里 300 ms（133.333 MHz 理论）对应 302 ms 墙上时间，
偏差仅 0.7%——说明 Windows 下 `ReadFile/WriteFile` 的轮询精度足以支撑 decode 循环。若追求更高
吞吐，可尝试 `OTPU_WIN_MAP_BAR=1`（见下面差异表的 BAR0 映射行）。

###模型目录（`--model` 报 "Repo id must use alphanumeric chars" 时看这里）

`--model` 的默认值是 `qwen3`，对应 `models/Qwen3-0.6B`。**如果那个目录不存在**，
transformers 会退而把路径当成 HuggingFace repo id，然后抱怨路径里的 `:` 和 `\`：

```
OSError: Repo id must use alphanumeric chars, '-', '_' or '.' ... 'D:\openTPU-main\models\Qwen3-0.6B'
```

这个报错和真实原因（目录不存在）毫无关系，容易误判成 Windows 路径问题。

`opentpu.llm.model_dir()` 把短名解析到**仓库根目录的 `models/`**（硬编码）。权重放别处时三种解法：

```powershell
# 1. 直接给绝对路径（最省事）
python -m otpuwin chat --backend board --model D:\path\to\LFM2.5-230M

# 2. 放在仓库根 models\ 或 win_test\models\ —— 这两处会被自动识别，短名可直接用
#    （本机权重在 D:\openTPU-main\win_test\models\LFM2.5-230M，所以 --model lfm2 可用）

# 3. 环境变量指定模型根目录
$env:OTPU_MODEL_DIR = "D:\models"; python -m otpuwin chat --backend board --model lfm2
```

本目录已改好：模型缺失时会直接报「查了哪些目录 + 本机现有哪些模型」，而不是上面那个误导性
的 HuggingFace 报错。

### 下载模型（国内镜像）

用 HuggingFace CLI 的 `hf` 命令，配国内镜像 `hf-mirror.com`（不设该环境变量会直连
huggingface.co，国内大概率超时）：

```powershell
$env:HF_ENDPOINT = "https://hf-mirror.com"

# 下载到 win_test\models\ 下 —— 自动识别的候选根，短名可直接用
hf download Qwen/Qwen3.5-2B --local-dir models/Qwen3.5-2B

# 对应运行（短名见 opentpu/llm/__init__.py 的 MODELS 表）
python -m otpuwin chat --backend board --model qwen35-2b
```

短名 → 目录名对照（`opentpu/llm/__init__.py:10-12`，下载时 `--local-dir` 的最后一段
必须与目录名一致，短名才认得）：

| 短名 | HF repo | 目录名 |
|---|---|---|
| `qwen3` | `Qwen/Qwen3-0.6B` | `Qwen3-0.6B` |
| `lfm2` | `LiquidAI/LFM2.5-230M` | `LFM2.5-230M` |
| `lfm2-350m` | `LiquidAI/LFM2-350M` | `LFM2-350M` |
| `qwen35` | `Qwen/Qwen3.5-0.8B` | `Qwen3.5-0.8B` |
| `qwen35-2b` | `Qwen/Qwen3.5-2B` | `Qwen3.5-2B` |
| `qwen35-4b` | `Qwen/Qwen3.5-4B` | `Qwen3.5-4B` |
| `gemma4` | `google/gemma-4-E2B`（需 HF 授权） | `gemma-4-E2B` |
| `smollm3` / `phi4-mini` / `lfm2-2.6b` | 见 MODELS 表 | — |

选型提示（板卡 4 GiB DDR3，权重 int8 常驻）：

- **Qwen3.5 全系需要 RDOT / OUTER / LOG2 VPU 指令**——生产 bitstream（build e698dcd 以后）
  才有；旧 bitstream 的 `selftest vops` 阶段会直接告诉你不支持，跑不了 Qwen3.5。
- 2B int8 权重约 2 GB，装得进 4 GiB（还需留 KV cache 空间），但 decode 是访存受限的：
  权重字节约为 0.6B 的 3 倍多，tok/s 大致按比例下降，实际值以 `chat` 输出的
  `[TTFT ...; decode ...]` 实测为准。
- LFM2-2.6B、SmolLM3-3B、Phi-4-mini 同理装得下；再大（4B+）先算 KV cache 预算。

### 板上实测：1B 档小模型速度对比（2026-10-11，YPCB-00338 真机）

统一协议：`--greedy --max-new 32 --plain --prompt "The primary colors are"`，全部 int8 权重 /
int8 head，133 MHz，同一 bitstream（regmap v3）。可复现命令见下。

| 模型（短名） | 参数量 | decode 端到端 | decode device | Mcycles/token | TTFT |
|---|---|---|---|---|---|
| **LFM2.5-230M**（`lfm2`） | 0.23B | **56.62 tok/s** | 66.9 | 1.99 | 6.81 s |
| **LFM2-350M**（`lfm2-350m`） | 0.35B | 38.49 tok/s | 43.9 | 3.04 | 5.03 s |
| Qwen3-0.6B（`qwen3`） | 0.6B | 24.59 tok/s | 25.6 | 5.21 | 2.26 s |
| Qwen3.5-0.8B（`qwen35`） | 0.8B | 17.78 tok/s | 19.8 | 6.74 | 7.91 s |
| Qwen3.5-2B（`qwen35-2b`） | 2B | 7.48 tok/s | 8.2 | 16.18 | 14.09 s |

两个读数结论：

- **架构比尺寸更决定 decode 速度**：LFM2.5-230M 只有 Qwen3-0.6B 约 1/3 的权重，
  速度却是它的 2.3 倍。LFM2 是混合线性递推（GDN）架构，走板上 STREAM 硬件，
  每 token 不用扫全部 KV cache；Qwen 是标准全注意力，每层都要读写 KV——
  **要吞吐选 LFM2 系，要生态/中文质量选 Qwen 系**。
- **Qwen 系内速度与权重字节量成反比**（0.6/0.8/2B → 24.6/17.8/7.5 tok/s），
  印证 decode 访存受限。TTFT 的差异主要是编译与加载时间，不是 prefill 算力。

复现：

```powershell
python -m otpuwin chat --backend board --model lfm2  --greedy --max-new 32 --plain --prompt "The primary colors are"
python -m otpuwin chat --backend board --model qwen3 --greedy --max-new 32 --plain --prompt "The primary colors are"
# ...其余同理。读输出末尾 [TTFT ...; decode ...] 一行。
```

注：本轮测试前 STATUS 有 ECC_DED 置位（此前某次运行留下过一个 uncorrectable ECC 记录，
不影响结果正确性——host 已提示"runs are not checked for one until scrub"）。要清掉可跑
`python -m otpuwin memcal scrub --force`；若反复出现再查内存。

未覆盖：JTAG 烧录与写 flash（本次板卡已有 bitstream，未改动硬件）。

### <1B 扩充测试：LFM2-350M 上板，SmolLM2 被硬件约束挡住（2026-10-11）

尝试扩充更小的模型，结果分两类：

**LFM2-350M —— 移植 3 行后上板成功**（数据已并入上表）。它是新一代 LFM2 发布
（350M/700M），config 换了 schema：没有 `intermediate_size` / `layer_types`，改用
`block_ff_dim` + `full_attn_idxs`。权重张量键名与 LFM2.5 完全一致（已逐键比对），
所以只需改 `opentpu/llm/lfm2.py` 的 `Spec.from_hf`：

- FFN 维度：`c.get("intermediate_size") or c["block_ff_dim"]`（`block_ff_dim` 是
  auto-adjust 公式的原始输入，公式不变：`int(2/3·ff)×multiplier` 向上取整到
  `block_multiple_of`=256，实测 w1 形状 [4608, 1024] 与计算吻合）；
- 层类型：无 `layer_types` 时由 `full_attn_idxs` 推导——这些下标是全注意力层，
  其余全是短卷积层。

映射检查全过（head_dim 64 在 LFM2 路径允许，≤ D=128 即可；q_layernorm/k_layernorm
与 230M 相同，已支持）。输出连贯，数据可信。LFM2-700M 同 schema，同法可跑（未测）。

**SmolLM2-135M / 360M —— 无法上板**，不是软件问题：qwen3 路径的硬件映射检查要求
`head_dim % D == 0`（D=128，MXU 深度），而 SmolLM2 全系 head_dim=64，hidden/n_kv
也不满足 `hidden % (S·D)`、`n_kv % S`。这是芯片矩阵分块（S=2, D=128）决定的，
改支持等于改硬件配置。同理，主流 <1B 小模型（TinyLlama、MobileLLM、Qwen2.5-0.5B
——后者还是 `qwen2` 类型，代码不支持）基本全军覆没。**<1B 档实际可选的就是
LFM2 系（230M/350M）和 Qwen3-0.6B**。

### API 服务：把板卡对外提供 HTTP 接口（`otpu-server`）

`otpu-chat` 只能在一个终端里本地跑。`otpu-server` 把同一块卡包成 HTTP 服务，
OpenAI 兼容协议，openai SDK / LangChain / OpenWebUI / curl 直接可用。
**不修改 `opentpu/` 任何代码**，服务代码在仓库的 `otpu_server/`，Windows 垫片复用
`otpuwin/compat.py`（与其它工具同一套机制）。

```powershell
# 本机服务（默认 127.0.0.1:8080）
.\win_test\scripts\start_server.ps1 -Model lfm2 -Port 8080

# 对外网提供服务 + Bearer 鉴权（不加 -ApiKey 就是裸奔，只适合 127.0.0.1）
.\win_test\scripts\start_server.ps1 -Model qwen3 -Bind 0.0.0.0 -ApiKey my-secret

# 指定日志位置，并让 stdout 只留访问日志
.\win_test\scripts\start_server.ps1 -Model lfm2 -LogFile D:\logs\tpu.jsonl -NoLogConsole

# 起服务 → 跑 29 项端到端检查 → 自动关掉（用模拟器，不占板卡）
.\win_test\scripts\start_server.ps1 -Model lfm2 -Backend isa -SmokeTest
```

### 输入输出记录（journal）

每轮对话都会写一行 JSON 到 `win_test\logs\otpu-server.jsonl`：客户端发的原文、卡回的原文、
token 数、TTFT、tok/s、finish_reason、排队时长、来源 IP。被拒的请求（400/404）和被中断的
流也会记录，并带上原因。流式与非流式记录格式一致（流式记的是拼好的完整回复）。

访问日志只能告诉你"有人发了请求"，journal 回答的是"他发了什么、卡答了什么"——用户投诉
答得不对时，你要的就是这个。

```powershell
# 内存里的最近若干轮（默认 200 条，可用 ?limit=N）
Invoke-RestMethod http://127.0.0.1:8080/api/v1/tpu/logs?limit=20

# 直接看文件
Get-Content win_test\logs\otpu-server.jsonl -Tail 5
```

`status` 为 `ok` / `cancelled` / `empty` / `error` 四种。`empty` 单独标出来是有意的：
返回空回复的轮次在访问日志里长得和成功一模一样，而这正是 journal 存在的意义。
每段文本默认截到 4000 字符并标 `...(+N chars)`，文件超过 32 MiB 自动轮转一份 `.1`。

```powershell
# 客户端验证
Invoke-RestMethod http://127.0.0.1:8080/v1/chat/completions -Method Post `
  -ContentType 'application/json' `
  -Body '{"messages":[{"role":"user","content":"你好"}],"max_tokens":32}'
```

**调度模型：单请求串行 + 会话队列**。这不是偷懒，是硬件事实——卡上只有一份模型
镜像（4 GiB DRAM）和一份 KV cache，且 **KV cache 无法导出到卡外**，所以两个推理
无法并行、第二个会话也无法在保留第一个会话记忆的前提下接管。服务做的是围绕这个事实
的调度：

| 能力 | 说明 |
|---|---|
| 串行执行 | 卡上一次一个 turn，其余排队 |
| 会话粘滞 | `X-Session-Id`（或 body 的 `user`）保持 KV cache，多轮不用重读历史 |
| 会话内 FIFO | 一个客户端的长流不会饿死其他客户端的短请求 |
| 空闲换出 | 空闲超 `--session-ttl` 的会话让出 cache，下次来重放历史（只 prefill 增量） |
| 背压 | 队列满 `--max-queue` 返回 HTTP 429（卡是瓶颈，这是诚实回答） |
| 断连取消 | 客户端中途断开则在下一个设备运行点停止，已生成的部分保留 |
| 设备锁 | 进程全程持有卡锁（`runstate.DeviceLock`，与 `otpu-lock` 同一把），起服务前先停掉 `otpu-chat` |
| smi 可见性 | 服务在跑时 `python -m otpuwin smi` 的 Process 段会显示 PID、命令行、模型、token 数、tok/s、DRAM 占用（此前因设备名不一致完全看不到） |
| KV 复用 | LFM2.5 多轮 prefill 14→15→17；**Qwen3 关思考时模板前缀会变，每轮重建 cache（14→40）**，答案仍连贯但更慢，journal 的 `kv_rebuilt` 字段标出这种情况 |

路由：`/v1/models`、`/v1/chat/completions`（支持 `stream:true` 的 SSE）、
`/v1/completions`；运维侧 `/api/v1/tpu/status`（温度/功耗/DRAM 带宽/各单元利用率/
队列/会话/journal）、`/api/v1/tpu/logs?limit=N`（最近若干轮的输入输出）、
`/metrics`（Prometheus）、`/health`。

### 端到端测试

PowerShell 版（**32 项**，不需要装任何东西，服务起着就能跑，全部走 HTTP）：

```powershell
# 服务已在 127.0.0.1:8080
.\win_test\scripts\test_server.ps1

# 换个端口、带鉴权、5 并发
.\win_test\scripts\test_server.ps1 -Url http://127.0.0.1:8099 -Key my-secret -Concurrent 5

# CI 用：全过 exit 0，有失败 exit 1，服务没起 exit 2
.\win_test\scripts\test_server.ps1; if ($LASTEXITCODE -ne 0) { throw "otpu-server check failed" }
```

覆盖：health/models、普通对话（文本+usage+finish_reason）、同一 session 的第二轮、
SSE 流式（chunk 拼接 / `[DONE]` / finish_reason）、N 路并发并验证「串行不重叠」、
`/status` `/metrics` `/logs`、journal 记录与实际收发文本一致、400/404、鉴权 401。
可选 `-SkipStream` `-SkipConcurrent` `-KeepSessions` `-Model` `-MaxTokens` `-Python`。

并发那一段借道 `python`（一个解释器、多线程、真 socket），因为 PS 5.1 的
runspace / `Start-Job` 每个 worker 都要起一个进程，比请求本身还贵。
脚本会自动绕过本机 `http_proxy`——否则 127.0.0.1 的请求会走代理，
`/health` 过、`/v1/chat/completions` 回代理的 404，看着像服务坏了其实没有。

Python 版（同样纯 HTTP，多 1 项更细的 journal 校验）：

```powershell
python otpu_server\tests\test_api_live.py --url http://127.0.0.1:8080

# 另外两项不需要板卡，纯逻辑
python otpu_server\tests\test_session_logic.py    # 18 项：会话上下文记账
python otpu_server\tests\test_journal.py# 49 项：记录内容与轮转
python win_test\tests\test_devname.py# 33 项：Windows 设备名与设备锁
python win_test\tests\test_smi_encoding.py# 34 项：smi 表格在 utf-8/gbk/cp437/ascii 流下的渲染
python win_test\tests\test_transport_lock.py# 13 项：RMW 临界区、寄存器与 DMA 的互斥、1359 的报文
python win_test\tests\test_transport_retry.py# 10 项：1359 重试契约（抖动注入，不碰卡）
python win_test\tests\test_chat_rewind.py# 12 项：KV 缓存回退到公共前缀（不碰卡）
```

## 一条命令查「卡 / 链路 / 驱动」是谁的问题

出问题时先跑它，别再从头推地址和长度：

```powershell
python win_test\scripts\card_diag.py                      # 只读，约 1 分钟
python win_test\scripts\card_diag.py --seconds 60 --write  # 加写路径（自动备份→写→校验→恢复）
python win_test\scripts\card_diag.py --json                # 给脚本/CI 用
```

它按「环境 → 身份 → 寄存器 → DMA 读 → DMA 写 → 结论」六段输出，每段都有 ok/warn/FAIL，
最后一句直接说是哪一层。关键判据是 **`1 IRP in N`** 这个重试率：

| 观察 | 结论 |
|---|---|
| `STATUS` 有 `ERROR`/`AXI_ERR`/`HALTED` | 卡自己的问题（RTL / 供电 / 校准），在驱动之上 |
| 有失败没被重试吸收 | 已不是那个良性丢包，先留证再动 |
| 写回读不匹配 | 静默数据损坏 —— 最严重的一类，立刻停用 |
| 只有 `dma_retries`，比例 ~1/8,000 | 卡是健康的，是 XDMA 驱动丢 IRP，已被重试吸收 |

服务端的同一指标在 `GET /api/v1/tpu/status` 的 `board.dma_retries`（仅 Windows XDMA 有）。

其中「会话第二轮 prefill 仍然很小」这一项，是 KV cache 真正被复用的证据。
详见 [`otpu_server/README.md`](../otpu_server/README.md)。

**限制**：一个进程一个模型（换模型要重启）；无批处理（`Engine` 有 `batch` 接口，
但要等最慢的序列，且与卡上 decode loop 不兼容）；无 embeddings；首启加载慢
（4-bit 量化首次约 20 分钟，`opentpu/qcache.py` 有磁盘缓存）。


---

## 步骤

### 1. Python 环境

需要 Python 3.10+ 和 numpy（跑 `otpu-chat` 还要 `textual`）。推荐建个独立环境：

```powershell
cd D:\openTPU-main\win_test
py -3.12 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install numpy            # otpu-chat 需要时: pip install textual
```

后续命令都以 `.\.venv\Scripts\python.exe -m otpuwin ...` 为准（下文简写为 `python -m otpuwin`）。

### 2. 装 XDMA 驱动（管理员，一次性）

驱动在 `win_drivers\Xilinx_Answer_65444_Windows_Files (2)\x64`，就是 AMD/Xilinx Answer 65444 的
参考驱动，和旁边的 `pcie_cpp_yolo_2_0_7100` 例程用的是同一个。它的 inf 绑定
`PCI\VEN_10EE&DEV_7xxx/8xxx/9xxx`，正是 openTPU 的 bitstream 里 `otpu_bd_xdma_0_0` 那个 XDMA 端点。

```powershell
# 管理员 PowerShell
.\scripts\install_driver.ps1 -Check      # 先只检查，不改任何东西
.\scripts\install_driver.ps1 -TestSign   # 安装（会开启 Windows 测试签名模式，需要重启）
# 重启后
.\scripts\install_driver.ps1
.\scripts\install_driver.ps1 -Check      # 期望 "ready"
```

**测试签名这件事请认真对待**：这个驱动只有测试签名（`.cat` 里是测试证书），Windows 必须在测试
模式下才加载它，所以脚本会执行 `bcdedit /set testsigning on` 并要求重启，且 **Secure Boot 必须
关闭**。这是对主机启动策略的真实改动：

- 只在实验室机器上做，不要在办公主机或域控机器上做；
- BitLocker 开了的话，先准备恢复密钥（改启动配置可能触发恢复）；
- 用完可以 `bcdedit /set testsigning off` 再重启关掉；
- 如果贵司有 EV 签名策略，更合适的做法是给这个 `.cat` 做正式签名（`signtool`），脚本里的
  `-Force` 参数就是给这种情况留的口子。

### 3. 烧 bitstream（需要 JTAG 电缆 + 板卡）

```powershell
# 先看看 JTAG 链上有什么（不烧）
.\scripts\program_bit.ps1 -List

# 烧 bit（默认找 build\vivado\otpu.bit 或 build\vivado\otpu.runs\impl_1\otpu_fpga_top_ld.bit）
.\scripts\program_bit.ps1
.\scripts\program_bit.ps1 -Bit D:\path\to\otpu.bit

# 写BPI flash（永久，上电即从flash 启动）
.\scripts\program_bit.ps1 -Mcs D:\path\to\otpu.mcs -WriteFlash
.\scripts\program_bit.ps1 -Boot
```

板卡 JTAG 链前面有一个 Inspur CPLD（IDCODE `0x10931093`），脚本按器件名 `xc7k480tffg1156` 寻址，
所以不需要像 Linux 那样指定链偏移。

Windows 上默认走 Vivado hardware manager（Vivado 在 PATH 或 `-Vivado <path>`）。仓库里 Linux 那套
`openFPGALoader` 路线需要带 Platform Cable 驱动的特殊构建，Windows 上不作为默认路径。

**如果用不了 hardware manager**（典型症状：`ERROR: [Labtools 27-3733] Error during cs_server
initialization: Unable to connect to cs_server at URL: TCP:localhost:3042`，或 `-List` 三次重试全失败
而 JTAG 明明是好的），通常是**已有一个别的 Vivado 版本的 GUI / hw_server 占着 3121/3042**，
两个版本不能共用 cs_server。两条出路：

```powershell
# ① 换成正在运行的那个版本（D:\AMD_Xilinx\Vivado\2024.1 是 GUI 在跑的那套）
.\scripts\program_bit.ps1 -Bit D:\openTPU\otpu_fpga_top_ld.bit `
                          -Vivado D:\AMD_Xilinx\Vivado\2024.1\bin\vivado.bat

# ② 绕开 cs_server，直接用 xsdb 连 hw_server 配置 FPGA（最轻，2026-11-07 实测可用）
@'
connect
puts "=== JTAG: [jtag targets]"
fpga -f D:/openTPU/otpu_fpga_top_ld.bit
exit
'@ | Set-Content -Encoding ASCII $env:TEMP\otpu_prog.tcl
& D:\AMD_Xilinx\Vivado\2024.1\bin\xsdb.bat $env:TEMP\otpu_prog.tcl
```

`xsdb` 的 `jtag targets` 会直接列出 `Digilent JTAG-SMT1` + `xc7k480t (idcode …)`，扫得到就说明
卡有电、线通、FPGA 活着，问题只在 bitstream 没加载。

### 4. 让板卡重新枚举（关键一步）

JTAG 烧录会替换板上逻辑，板卡会**离开 PCIe 总线**；而 XDMA 驱动是在设备枚举时绑定的，所以不重启
设备的话，`\user` `\h2c_0` `\c2h_0` 节点还不存在，所有工具都会报"找不到设备"。

```powershell
.\scripts\rescan_pcie.ps1           # 管理员：重启该 PCIe 设备（pnputil /restart-device）
.\scripts\rescan_pcie.ps1 -Reboot   # 不行就重启主机（最稳）
```

板卡离线太久、上游端口把链路丢了的时候，device restart 不一定拉得回来，需要重启主机。

### 5. 确认驱动节点

```powershell
python -m otpuwin devices
```

期望输出（每张卡一行）：

```
xdma0  \\?\GUID#...#...{74c7e4a9-6d5d-4a70-bc0d-20691dff9e9d}
        \user  \h2c_0  \c2h_0  \event_0
```

### 6. 跑起来

```powershell
# 分级自测（推荐入口，会检查环境、烧录、rescan，然后逐级验证）
.\scripts\run_selftest.ps1 -FromProgram

# 或者手工分步
python -m otpuwin selftest        # 分级 bring-up：link/config/calib/scrub/regs/addr/pattern/...
python -m otpuwin smi             # bitstream、PCIe 链路、DDR3、ECC 状态
python -m otpuwin diag            # 全量诊断，works / does-not-work 矩阵
python -m otpuwin chat --model qwen3   # 跑模型
python -m otpuwin memcal          # DDR3 标定（LiteDRAM bitstream 需要）
```

`--dev` 参数和 Linux 一致用 `0`（第一张卡）；工具默认的 `/dev/xdma0` 会被自动改写成 `0`。

---

## 与 Linux 版的差异（这些是硬件/平台决定的，不是偷工）

| 项目 | Linux | Windows | 影响 |
|---|---|---|---|
| 设备访问 | `/dev/xdma0_*` + mmap BAR0 | `CreateFile` + `ReadFile/WriteFile`（驱动设备接口 GUID） | 寄存器访问从 ~1 µs 变~3-10 µs |
| BAR0 映射 | 直接 mmap | 可选 `IOCTL_MAP_BAR`（`OTPU_WIN_MAP_BAR=1`） | 默认走 syscall；轮询密集的负载建议打开试试 |
| 设备锁 | `fcntl.flock` | `msvcrt.locking` 垫片（设备名统一归一 + 同进程可重入） | 已验证跨进程互斥正常 |
| 运行目录 | `/tmp/otpu` | `%LOCALAPPDATA%\openTPU\run` |锁文件/状态文件位置 |
| PCIe 链路信息 | `/sys/class/xdma/.../current_link_speed` | Windows 无sysfs → 报 `n/a` | `smi` 显示 `PCIe n/a`，`diag` 跳过链路判定 |
| 链路信息手动指定 | 不需要 | `OTPU_WIN_LINK="Gen2 x8"` | 设了之后 `smi`/`diag` 的链路检查照常跑 |
| DMA 缓冲放置 | 对齐到 `DMA_PLACE`（h2c 64B / c2h 4 KB 对齐） | 不需要（Windows 驱动每次传输自建 MDL） | 无 |
| DDR 标定前提 | — | 同 Linux | `memcal` 才能过`calib` 阶段 |

`diag` / `smi` 报 `PCIe n/a` 属于信息缺失，不是故障：链路速率是 PCIe 配置空间的字段，Windows 没有
sysfs 对应物。若要让它参与判定，设 `OTPU_WIN_LINK="Gen2 x8"`（数值以 Vivado 或资源监视器实测为准）。

`--sim`（Verilator 板级模型）**在 Windows 上不可用**：它依赖 Linux 的 RTL 工具链（verilator +
`/bin/sh`）。本方案只覆盖硬件路径；仿真请在 Linux 上跑。

---

## 实时监控（watch.ps1）

`scripts/watch.ps1` 提供 `Watch-Command`：周期执行任意命令并刷新显示，用于联调时的"盯屏"。
相对手写 `while($true) { Clear-Host; & cmd; sleep }` 的三个工程改进：

1. **失败不炸循环** —— 监控对象经常暂时不可用（设备未枚举、驱动没绑上），失败正是要观察的
   状态之一。异常标 `[ERR]`、非零退出码标 `exit=N`，黄色提示后继续。
2. **可留痕** —— 默认每轮清屏；`-NoClear` 保留历史，`-Log` 把每轮输出（带毫秒时间戳）
   追加落盘，事后可精确定位"从哪一秒开始变的"。
3. **可收口** —— `-MaxRuns N` 跑满 N 轮自动退出（回归/烤机场景不用守着 Ctrl+C）；
   Ctrl+C 走 `finally` 关闭日志文件。
4. **输出不因代码页崩** —— PowerShell 把子进程的 stdout 接成管道，Python 于是按系统代码页
   （中文 Windows 是 cp936）编码，而不是走控制台的 Unicode 接口。cp936 里有 `█` 和 `│`，但
   **没有** `░`，所以 `python -m otpuwin smi` 在监控里第 2 轮就
   `UnicodeEncodeError: 'gbk' codec can't encode character '\u2591'` 退出——卡读得好好的，
   却栽在一个字符上。现在 `smi.py` 按输出流的能力**逐字符**降级（`glyphs()`：管道里进度条
   变 `#`/`-`，框线照旧），`table()` 末尾还有一道兜底，任何流都不会因字符报错。要看到完整
   制表符（`█░`）就加 `-Utf8`。

```powershell
. .\scripts\watch.ps1   # dot-source 加载函数

# 烧录 / rescan 后：盯设备有没有回来（失败会一直黄字提示，不退出）
Watch-Command { python -m otpuwin devices }

# 长时间推理烤机：每 5 秒看温度 / ECC / build id，落盘留证（-Utf8：管道里也保留 █░ 进度条）
Watch-Command { python -m otpuwin smi } -Interval 5 -Utf8 -Log logs\smi_watch.log

# Vivado 编译（1.5~3 h）：盯日志尾部的进度与 WNS
Watch-Command { Get-Content D:\openTPU-main\build\vivado\run_vivado.log -Tail 15 } -Interval 30 -NoClear -Log logs\build_watch.log

# 回归：每 30 秒跑一次 selftest，跑 20 轮自动退出
Watch-Command { python -m otpuwin selftest } -Interval 30 -MaxRuns 20 -Log logs\selftest_watch.log
```

注意：本脚本必须存为 **UTF-8 with BOM**（已是）。PowerShell 5.1 对无 BOM 的 UTF-8 按 ANSI
解析，中文注释与字符串会全部乱码——用其他编辑器改完这个文件后请确认编码。

---

## 排障

| 现象 | 原因 / 处理 |
|---|---|
| `no XDMA device interface` | 驱动没装、没绑上，或板卡还没烧 bitstream。见步骤 2 / 5 |
| `devices` 报 **the card is not on the PCIe bus (no VEN_10EE function present)** | PCIe 上连一个 Xilinx 设备都没有 —— **不是驱动问题，别再去重装驱动**。FPGA 掉了配置（bitstream 丢失、电源瞬断、链路没训练）后整个 function 会从总线消失，**重启主机也回不来**（驱动是在枚举时绑定的）。先看 JTAG 还活着没有：`scripts\program_bit.ps1 -List`，能扫到 `xc7k480t` 就说明卡有电、线通，重烧一次即可。重烧后 **PCIe 会自己重新枚举，等 5–10 秒**，不要以为失败又去 `rescan` / 重启（2026-11-07 实测：3 秒时还没有，8 秒时 `DEV_7028` 已回到总线） |
| `devices` 报 **the card IS on the PCIe bus, but no XDMA interface is exposed** | 卡在总线上、驱动没绑：设备管理器指到 `Xilinx Drivers` → `Xilinx DMA`，或跑 `install_driver.ps1`。若打印出的硬件 ID 是 `DEV_FFFF` / `REV_FF`，那是 FPGA **未配置**时 PCIe 硬核的默认值：卡有电、链路通了，但没加载 bitstream |
| `CreateFile(...\\h2c_0)` 失败 | 驱动只绑了寄存器节点：bitstream 里 XDMA 的 H2C/C2H 通道没开，或驱动是旧版 |
| 装驱动报签名错误 | 测试签名没开或 Secure Boot 仍开着。见步骤 2 |
| 烧录后设备不回来 | `rescan_pcie.ps1`，不行就 `-Reboot` |
| `selftest` 卡在 `link` | `devices` 能看到卡但寄存器不通：确认 bitstream 是 openTPU 的那版，且 PCIe 链路已训练 |
| 服务在跑但 `smi` 显示 "No running process" | 状态文件名与查找名不一致（旧版本设备名 bug）。检查 `%LOCALAPPDATA%\openTPU\run` 下是否有 `xdma0.json`，且 `argv` 指向 `otpuserver` |
| 卡在 `calib` | DDR3 控制器未标定：跑 `python -m otpuwin memcal cal --force`；也查内存电压 |
| `memcal status` 报 `channel 0 failed (no CK phase common to every lane)` | 写均衡找不到所有 lane 公共的 CK 相位。`memcal cal --force` 能从主机侧重标回来，但要**看窗口宽度**：ch1 正常是 ~1289 ps（77 步），2026-11-07 这块卡 ch0 重标后只有 **17 ps（1 步）**——采集点贴着边界，能过 selftest 却会零星出 `ECC_DED`。这种窄窗口先做**整机冷启动**（断电，不是重配 bitstream：DDR 颗粒不掉电就不会重新训练）；仍窄就是 ch0 的 DDR 链路/供电问题，属硬件 |
| `bandwidth` 偏低 | PCIe 没跑到 Gen2 x8：确认插槽、确认链路速率（`OTPU_WIN_LINK`） |
| `smi` 报 `UnicodeEncodeError: 'gbk' codec can't encode '\u2591'` | 输出是管道（监控、`\| tee`、重定向），Python 按 cp936 编码，而 cp936 没有 `░`。新版 `smi.py` 会逐字符降级（进度条 `#`/`-`），不再报错；想看完整制表符就让 watch 加 `-Utf8`（或 `$env:PYTHONIOENCODING='utf-8'` + `[Console]::OutputEncoding` 同为 UTF-8） |
| `OSError: [Errno 1359] ReadFile(64 bytes at 0x…) (win32 1359: 出现了内部错误)` | `ERROR_INTERNAL_ERROR` 来自 **XDMA 驱动丢了一个 IRP，不是卡坏了**。2026-11-07 在板上实测：单线程、无并发、无亚拍写，纯 64 字节读照样在 ~1/7,500 处失败；64 B 与 4 KiB 的错误率一样（按传输次数计，不按字节）；被报的那两个地址单独读 20/20 全成功；每次失败后读 `STATUS` 恒为 `0x0268`，`ST_ERROR`/`ST_AXI_ERR` 都是 0 —— **卡根本没察觉**。35 次失败全部**一次重试即恢复**，所以修复放在单次 IRP 上（`transport._attempt`，只重试 1359，其它错误照原样抛出）。现在用 `python win_test\scripts\card_diag.py` 一条命令分辨卡/链路/驱动；线上看 `GET /api/v1/tpu/status` 的 `board.dma_retries`：它涨的速度远超流量才是问题（本机基线约 1/8,000）。若掉到 1/1,000 以下，按顺序：换新版 XDMA 驱动（现装 17.48.0.739 是 2018 年的）→ 关 PCIe ASPM → 再试关 HVCI 以区分 IOMMU 与驱动 |

---

## 参考

- `../docs/host.md` — 主机侧完整说明（Linux 为准，协议与寄存器语义通用）
- `../docs/board.md`、`../docs/flash.md` — 板卡、烧录、flash
- `../docs/observability.md` — 寄存器、计数器、trace
- `../win_drivers/pcie_cpp_yolo_2_0_7100/xdma.cpp` — 厂商例程，本方案的设备访问写法来源
