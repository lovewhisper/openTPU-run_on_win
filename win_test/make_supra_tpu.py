# -*- coding: utf-8 -*-
"""Supra2-Nano -> Supra2-Nano-tpu: 数学等价的形状改造（96/24 -> 512/128）。

与 feng（448/64 -> 512/128，整数倍 2 倍，通道置换）不同，24 -> 128 是 16/3 倍，
通道置换无法匹配 RoPE 频率。改用 theta 变换：

  原始 d=24：pair j = 通道 (j, j+12)，频率 theta^(-2j/24) = theta^(-j/12)
  改造 d=128：pair p = 位置 (p, p+64)，频率 theta'^(-2p/128) = theta'^(-p/64)
  恒等映射 p=j，要求 theta'^(-j/64) = theta^(-j/12)，即
      theta' = theta^(64/12) = theta^(16/3) = 10000^(16/3)
  原始 pair j 原样放到位置 (j, j+64)，其余 pair 全零自成零对，点积严格不变。
  opentpu 读 config 的 rope_parameters.rope_theta（qwen3.py:104），支持任意值。

其余与 feng 配方相同（全部推导已在上次会话验证）：
- hidden 96 -> 512：尾部 416 个零通道（embedding pad 列 = 0，o_proj/down_proj
  pad 输出行 = 0），residual 流零通道恒为零。layernorm 权重乘 sqrt(96/512)
  补偿 RMS 均值分母（含 eps 的近似，fp32 噪声级）。
- q/k 的头 RMSNorm 权重乘 (24/128)^0.25：pad 使分母缩 sqrt(24/128)（q、k 各
  放大 sqrt(128/24)，点积 x 128/24），attention 分母从 sqrt(24) 变 sqrt(128)
  （再除 sqrt(128/24)），两者抵消；权重平方须乘 (24/128)^0.5 -> 每权重乘
  (24/128)^0.25。
- GQA 4:2 保持：n_q=4 x 128 = 512 = hidden，n_kv=2（%S==0 ✓），query group
  4//2=2 <= MCOLS ✓。q 头 hq 用 kv 头 hq//2，映射关系不变。
- v/o 不参与 RoPE，尾部填充即可。
- ffn 256 已满足 % (S*D)==0，不动。
- rms_norm_eps 1e-6 -> 1.875e-7（= 1e-6 * 96/512 = 1e-6 * 24/128，两个
  比例同为 3/16）：padding 使各 norm 的 mean-square 缩到 3/16，eps 相对变大
  5.33 倍（feng 448/512 只差 1/8 可忽略，这里必须修）。eps 同乘 3/16 后
  x/sqrt(r*ms + r*eps)*(g*sqrt(r)) = x/sqrt(ms+eps)*g 严格成立。
- 全零 128 块量化安全：fp32.quantize 对 amax==0 给 scale=0, code=0。

验证：numpy 双前向（原始 d=24/theta=1e4 vs 改造 d=128/theta'=1e4^(16/3)，
同一套 GQA 数学），比较 logits 与 greedy 生成。
"""
import json
import math
import shutil
from pathlib import Path

import numpy as np
from safetensors.numpy import load_file, save_file

SRC = Path(r"D:\openTPU\win_test\models\SupraLabs\Supra2-Nano")
DST = Path(r"D:\openTPU\win_test\models\Supra2-Nano-tpu")

H0, H = 96, 512            # hidden（n_q 4 x 128）
D0, D = 24, 128            # head_dim
NQ, NKV = 4, 2             # GQA 4:2（组大小 2 <= MCOLS）
FFN = 256                  # 已满足 % 256 == 0，不动
V = 4096
L = 4
EPS = 1e-6                 # 原始 rms_norm_eps
EPS_NEW = EPS * (H0 / H)   # 1.875e-7（= 1e-6 * 3/16，hidden 与 head_dim 比例相同）
THETA0 = 1.0e4             # 原始 rope_theta
THETA = THETA0 ** (16.0 / 3.0)   # 10000^(16/3) ~= 2.15e21

# 头内通道映射：新位置 p 的来源（-1 = 零）
#   位置 j (j<12)     <- 原始通道 j      （pair 前半）
#   位置 j+64 (j<12)  <- 原始通道 j+12   （pair 后半）
#   其余位置全零
PERM = np.full(D, -1, dtype=np.int64)
for j in range(D0 // 2):
    PERM[j] = j
    PERM[j + D // 2] = j + D0 // 2
assert sorted(PERM[PERM >= 0]) == list(range(D0))

SQ_H = math.sqrt(H0 / H)     # hidden norm 补偿 sqrt(96/512)
SQ_D = (D0 / D) ** 0.25      # q/k_norm 补偿 (24/128)^0.25


def pad_hidden_w(w):
    """(out, 96) -> (out, 512)：输入列尾 pad 零。"""
    out = np.zeros((w.shape[0], H), dtype=np.float32)
    out[:, :H0] = w
    return out


def convert(src: dict) -> dict:
    new = {}
    new["model.embed_tokens.weight"] = pad_hidden_w(src["model.embed_tokens.weight"])

    def layernorm(name):
        w = np.asarray(src[name], np.float32) * SQ_H
        out = np.zeros(H, dtype=np.float32)
        out[:H0] = w
        return out

    for l in range(L):
        p = f"model.layers.{l}."
        new[p + "input_layernorm.weight"] = layernorm(p + "input_layernorm.weight")
        new[p + "post_attention_layernorm.weight"] = layernorm(
            p + "post_attention_layernorm.weight")

        # q_proj (96,96)->(512,512) / k_proj (48,96)->(256,512)：
        # 行按头内 PERM 置换（RoPE 位置对齐），列尾 pad 零
        for nm, heads in (("q_proj", NQ), ("k_proj", NKV)):
            w = np.asarray(src[p + f"self_attn.{nm}.weight"], np.float32)  # (heads*24, 96)
            assert w.shape == (heads * D0, H0)
            out = np.zeros((heads * D, H), dtype=np.float32)
            for h in range(heads):
                for pos in range(D):
                    j = PERM[pos]
                    if j >= 0:
                        out[h * D + pos, :H0] = w[h * D0 + j]
            new[p + f"self_attn.{nm}.weight"] = out

        # v_proj (48,96)->(256,512)：行尾 pad（不参与 RoPE），列尾 pad
        wv = np.asarray(src[p + "self_attn.v_proj.weight"], np.float32)
        out = np.zeros((NKV * D, H), dtype=np.float32)
        for h in range(NKV):
            out[h * D:h * D + D0, :H0] = wv[h * D0:(h + 1) * D0]
        new[p + "self_attn.v_proj.weight"] = out

        # o_proj (96,96)->(512,512)：列按 v 的布局（头内尾 pad），行尾 pad
        wo = np.asarray(src[p + "self_attn.o_proj.weight"], np.float32)
        out = np.zeros((H, NQ * D), dtype=np.float32)
        for h in range(NQ):
            out[:H0, h * D:h * D + D0] = wo[:, h * D0:(h + 1) * D0]
        new[p + "self_attn.o_proj.weight"] = out

        # q/k_norm (24,)->(128,)：按 PERM 放置（乘 SQ_D），零位置保持零
        for nm in ("q_norm", "k_norm"):
            g = np.asarray(src[p + f"self_attn.{nm}.weight"], np.float32) * SQ_D
            out = np.zeros(D, dtype=np.float32)
            for pos in range(D):
                j = PERM[pos]
                if j >= 0:
                    out[pos] = g[j]
            new[p + f"self_attn.{nm}.weight"] = out

        # MLP：ffn 256 不动，只做 hidden 维 pad
        def pad_ffn(t):
            w = np.asarray(src[p + f"mlp.{t}.weight"], np.float32)      # (256, 96)
            out = np.zeros((FFN, H), dtype=np.float32)
            out[:FFN, :H0] = w
            return out
        new[p + "mlp.gate_proj.weight"] = pad_ffn("gate_proj")
        new[p + "mlp.up_proj.weight"] = pad_ffn("up_proj")
        wd = np.asarray(src[p + "mlp.down_proj.weight"], np.float32)    # (96, 256)
        out = np.zeros((H, FFN), dtype=np.float32)
        out[:H0, :FFN] = wd
        new[p + "mlp.down_proj.weight"] = out

    new["model.norm.weight"] = layernorm("model.norm.weight")
    return new


# ---------------------------------------------------------------------------
# numpy Qwen3 前向（fp32，rotate-half RoPE，GQA），w 是权重 dict，
# hd/theta/nq/nkv 从参数给出。
def rmsnorm(x, w, eps=EPS):
    return x / np.sqrt(np.mean(x * x, -1, keepdims=True) + eps) * w


def rope_tables(T, hd, theta):
    half = hd // 2
    inv = 1.0 / (theta ** (np.arange(half, dtype=np.float64) * 2 / hd))
    ang = np.arange(T, dtype=np.float64)[:, None] * inv[None, :]
    return (np.cos(ang).astype(np.float32), np.sin(ang).astype(np.float32))


def apply_rope(x, cos, sin):
    half = x.shape[-1] // 2
    x1, x2 = x[..., :half], x[..., half:]
    return np.concatenate([x1 * cos[:, None] - x2 * sin[:, None],
                           x2 * cos[:, None] + x1 * sin[:, None]], axis=-1)


def forward(w, hd, theta, nq, nkv, tokens, eps=EPS):
    T = len(tokens)
    H_ = w["model.embed_tokens.weight"].shape[1]
    G = nq // nkv
    x = w["model.embed_tokens.weight"][tokens]                      # (T, H)
    cos, sin = rope_tables(T, hd, theta)
    for l in range(L):
        p = f"model.layers.{l}."
        h = rmsnorm(x, w[p + "input_layernorm.weight"], eps)
        q = (h @ w[p + "self_attn.q_proj.weight"].T).reshape(T, nq, hd)
        k = (h @ w[p + "self_attn.k_proj.weight"].T).reshape(T, nkv, hd)
        v = (h @ w[p + "self_attn.v_proj.weight"].T).reshape(T, nkv, hd)
        q = rmsnorm(q, w[p + "self_attn.q_norm.weight"], eps)
        k = rmsnorm(k, w[p + "self_attn.k_norm.weight"], eps)
        q, k = apply_rope(q, cos, sin), apply_rope(k, cos, sin)
        # GQA + causal：kh/vh 按 q 头取对应 kv 头（hq // G）
        kh = k[:, np.arange(nq) // G]                                  # (s, h, d)
        att = np.einsum("thd,shd->hts", q, kh)
        att = att / np.sqrt(hd)
        mask = np.triu(np.full((T, T), -np.inf, np.float32), 1)
        att = att + mask[None]
        att = np.exp(att - att.max(-1, keepdims=True))
        att = att / att.sum(-1, keepdims=True)
        vh = v[:, np.arange(nq) // G].transpose(1, 0, 2)             # (nq, T, d) 按 q 头取
        o = np.einsum("hts,hsd->thd", att, vh)
        x = x + o.reshape(T, nq * hd) @ w[p + "self_attn.o_proj.weight"].T
        h2 = rmsnorm(x, w[p + "post_attention_layernorm.weight"], eps)
        g = h2 @ w[p + "mlp.gate_proj.weight"].T
        u = h2 @ w[p + "mlp.up_proj.weight"].T
        silu = g / (1 + np.exp(-g))
        x = x + (silu * u) @ w[p + "mlp.down_proj.weight"].T
    x = rmsnorm(x, w["model.norm.weight"], eps)
    return x @ w["model.embed_tokens.weight"].T                     # (T, V)


def main():
    src = load_file(str(SRC / "model.safetensors"))
    print("loaded", len(src), "tensors")

    # --- 转换 ---
    new = convert(src)

    # --- 双前向等价验证 ---
    tokens = [1, 4, 512, 100, 999, 321, 777, 8]
    lo = forward(src, D0, THETA0, NQ, NKV, tokens)
    ln = forward(new, D, THETA, NQ, NKV, tokens, eps=EPS_NEW)
    diff = np.abs(lo - ln)
    scale = np.abs(lo).max()
    print(f"logits 形状 {lo.shape}  amax={scale:.3f}")
    print(f"max|diff| = {diff.max():.3e}   相对 = {diff.max()/scale:.3e}")
    top_o = lo.argmax(-1)
    top_n = ln.argmax(-1)
    print("argmax 一致:", (top_o == top_n).all(), top_o, top_n)
    ok5 = all(set(np.argsort(-lo[t])[:5]) == set(np.argsort(-ln[t])[:5]) for t in range(len(tokens)))
    print("top-5 全部重合:", ok5)
    if diff.max() / scale > 1e-4:
        print("!! 等价性验证失败")
        return 1

    # --- greedy 生成逐 token 对比 ---
    np.random.seed(0)
    gen_o, gen_n = [], []
    toks = [1, 500, 2000]           # bos + 两个词
    for _ in range(24):
        lg_o = forward(src, D0, THETA0, NQ, NKV, toks + gen_o)[-1]
        lg_n = forward(new, D, THETA, NQ, NKV, toks + gen_n, eps=EPS_NEW)[-1]
        gen_o.append(int(lg_o.argmax()))
        gen_n.append(int(lg_n.argmax()))
        if gen_o[-1] == 2:          # eos
            break
    print("greedy 原始:", gen_o)
    print("greedy 改造:", gen_n)
    print("greedy 一致:", gen_o == gen_n)

    # --- 写出 checkpoint ---
    DST.mkdir(parents=True, exist_ok=True)
    save_file(new, str(DST / "model.safetensors"))

    cfg = json.loads((SRC / "config.json").read_text(encoding="utf-8"))
    cfg.update(hidden_size=H, head_dim=D, num_attention_heads=NQ,
               num_key_value_heads=NKV, intermediate_size=FFN, vocab_size=V,
               num_hidden_layers=L, tie_word_embeddings=True, dtype="float32",
               rms_norm_eps=EPS_NEW, rope_theta=THETA)
    cfg["rope_parameters"] = {"rope_theta": THETA, "rope_type": "default"}
    (DST / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    for f in ("tokenizer.json", "tokenizer_config.json", "chat_template.jinja",
              "generation_config.json"):
        if (SRC / f).exists():
            shutil.copy(SRC / f, DST / f)
    print("写出:", DST)
    print(f"theta: {THETA0:g} -> {THETA:.6e}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
