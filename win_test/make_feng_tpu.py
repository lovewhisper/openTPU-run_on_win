# -*- coding: utf-8 -*-
"""feng-30m -> feng-30m-tpu: 数学等价的形状改造（448/64 -> 512/128）。

为什么可行（全部推导见对话记录）：
- hidden 448 -> 512: 尾部 64 个零通道。residual 流中零通道恒为零
  （embedding pad 列 = 0，o_proj/down_proj pad 输出行 = 0），对点积无贡献。
  RMSNorm 均值分母从 448 变 512，除数缩小 sqrt(512/448)，norm 权重乘
  sqrt(448/512) 补偿（含 eps 的近似，fp32 噪声级）。
- head_dim 64 -> 128: q/k 头内通道置换。rotate-half RoPE 的 pair (i, i+d/2)
  频率 theta^(-2i/d)。映射 原始通道 j -> 位置 2j，j+32 -> 位置 2j+64 后，
  改造 pair (2j, 2j+64) 的频率 theta^(-4j/128) = theta^(-j/32) 与原始
  pair (j, j+32) 的 theta^(-2j/64) = theta^(-j/32) 完全一致；
  奇数位置全零自成零 pair，点积严格不变。
  q/k 的头 RMSNorm 权重乘 1/sqrt(2) 补偿（64 -> 128 均值分母）。
- v/o 不参与 RoPE，尾部填充即可（两端口径一致）。
- 全零 128 块量化安全：fp32.quantize 对 amax==0 给 scale=0, code=0。

验证：numpy 双前向（原始 d=64 vs 改造 d=128，同一套数学），比较 logits。
"""
import json
import math
import shutil
from pathlib import Path

import numpy as np
from safetensors.numpy import load_file, save_file

SRC = Path(r"D:\openTPU\win_test\models\jiaheng0815\feng-30m")
DST = Path(r"D:\openTPU\win_test\models\feng-30m-tpu")

H0, H = 448, 512          # hidden
D0, D = 64, 128           # head_dim
NQ = NKV = 8              # MHA（第 8 头为全零头，兼容 S=2 的 n_kv % 2）
FFN0, FFN = 896, 1024    # ffn 补 128 个零神经元（兼容 S=2 的 ffn % 256）
V = 16384
L = 11
EPS = 1e-6
THETA = 1.0e6

# ---------------------------------------------------------------------------
# 头内通道置换：位置 p 的来源（-1 = 零）
#   偶位置 2j     <- 原始通道 j      (j < 32)
#   偶位置 2j+64  <- 原始通道 j+32   (j < 32)
PERM = np.full(D, -1, dtype=np.int64)
for j in range(D0 // 2):
    PERM[2 * j] = j
    PERM[2 * j + D // 2] = j + D0 // 2
assert (PERM[::2] >= 0).all() and (PERM[1::2] < 0).all()

SQ_H = math.sqrt(H0 / H)     # hidden norm 补偿 0.9354
# q/k_norm 乘 2^(-1/4)：pad 使头 RMSNorm 分母缩 1/sqrt(2)（q、k 各放大 sqrt(2)，
# 点积 x2），attention 分母又从 sqrt(64) 变 sqrt(128)（再除 sqrt(2)），净放大 sqrt(2)；
# 权重平方须乘 1/sqrt(2) 抵消 -> 每个权重乘 2^(-1/4)。
# qk_smooth 的 sigma = sqrt(km/qm) 对 gq=gk 同乘不变，设备路径等效。
SQ_D = (D0 / D) ** 0.25


def pad_hidden_w(w, f32=True):
    """(out, 448) -> (out, 512)：输入列尾 pad 零。"""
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

        # q/k_proj: (448,448) -> (896,512)，行按头内置换，列尾 pad
        for nm in ("q_proj", "k_proj"):
            w = np.asarray(src[p + f"self_attn.{nm}.weight"], np.float32)  # (7*64, 448)
            out = np.zeros((NQ * D, H), dtype=np.float32)
            for h in range(7):                       # 第 8 头全零
                for pos in range(D):
                    j = PERM[pos]
                    if j >= 0:
                        out[h * D + pos, :H0] = w[h * D0 + j]
            new[p + f"self_attn.{nm}.weight"] = out

        # v_proj: (448,448) -> (896,512)，行尾 pad（不参与 RoPE）
        wv = np.asarray(src[p + "self_attn.v_proj.weight"], np.float32)
        out = np.zeros((NKV * D, H), dtype=np.float32)
        for h in range(7):                           # 第 8 头全零
            out[h * D:h * D + D0, :H0] = wv[h * D0:(h + 1) * D0]
        new[p + "self_attn.v_proj.weight"] = out

        # o_proj: (448,448) -> (512,896)，列按 v 的布局（尾 pad），行尾 pad
        wo = np.asarray(src[p + "self_attn.o_proj.weight"], np.float32)  # (448, 7*64)
        out = np.zeros((H, NQ * D), dtype=np.float32)
        for h in range(7):                           # 第 8 头的列全零
            out[:H0, h * D:h * D + D0] = wo[:, h * D0:(h + 1) * D0]
        new[p + "self_attn.o_proj.weight"] = out

        # q/k_norm: (64,) -> (128,)，偶位置放真实值 * 1/sqrt(2)
        for nm in ("q_norm", "k_norm"):
            g = np.asarray(src[p + f"self_attn.{nm}.weight"], np.float32) * SQ_D
            out = np.zeros(D, dtype=np.float32)
            for pos in range(D):
                j = PERM[pos]
                if j >= 0:
                    out[pos] = g[j]
            new[p + f"self_attn.{nm}.weight"] = out

        def pad_ffn_rows(t):
            w = np.asarray(src[p + f"mlp.{t}.weight"], np.float32)      # (896, 448)
            out = np.zeros((FFN, H), dtype=np.float32)
            out[:FFN0, :H0] = w
            return out
        new[p + "mlp.gate_proj.weight"] = pad_ffn_rows("gate_proj")
        new[p + "mlp.up_proj.weight"] = pad_ffn_rows("up_proj")
        # down_proj: (448,896) -> (512,1024)，行尾 + 列尾 pad
        wd = np.asarray(src[p + "mlp.down_proj.weight"], np.float32)
        out = np.zeros((H, FFN), dtype=np.float32)
        out[:H0, :FFN0] = wd
        new[p + "mlp.down_proj.weight"] = out

    new["model.norm.weight"] = layernorm("model.norm.weight")
    return new


# ---------------------------------------------------------------------------
# numpy Qwen3 前向（fp32，rotate-half RoPE，MHA），w 是权重 dict，
# hd = head_dim（64 原始 / 128 改造），其余形状从权重推断。
def rmsnorm(x, w, eps=EPS):
    return x / np.sqrt(np.mean(x * x, -1, keepdims=True) + eps) * w


def head_norm(x, g, hd, eps=EPS):
    # x: (T, heads, hd)
    return x / np.sqrt(np.mean(x * x, -1, keepdims=True) + eps) * g


def rope_tables(T, hd, theta=THETA):
    half = hd // 2
    inv = 1.0 / (theta ** (np.arange(half, dtype=np.float64) * 2 / hd))
    ang = np.arange(T, dtype=np.float64)[:, None] * inv[None, :]
    return (np.cos(ang).astype(np.float32), np.sin(ang).astype(np.float32))


def apply_rope(x, cos, sin):
    # x: (T, heads, hd) — HF rotate-half
    half = x.shape[-1] // 2
    x1, x2 = x[..., :half], x[..., half:]
    return np.concatenate([x1 * cos[:, None] - x2 * sin[:, None],
                           x2 * cos[:, None] + x1 * sin[:, None]], axis=-1)


def forward(w, hd, tokens):
    T = len(tokens)
    nq = w["model.layers.0.self_attn.q_proj.weight"].shape[0] // hd
    H_ = w["model.embed_tokens.weight"].shape[1]
    x = w["model.embed_tokens.weight"][tokens]                      # (T, H)
    cos, sin = rope_tables(T, hd)
    for l in range(L):
        p = f"model.layers.{l}."
        h = rmsnorm(x, w[p + "input_layernorm.weight"])
        q = (h @ w[p + "self_attn.q_proj.weight"].T).reshape(T, nq, hd)
        k = (h @ w[p + "self_attn.k_proj.weight"].T).reshape(T, nq, hd)
        v = (h @ w[p + "self_attn.v_proj.weight"].T).reshape(T, nq, hd)
        q = head_norm(q, w[p + "self_attn.q_norm.weight"], hd)
        k = head_norm(k, w[p + "self_attn.k_norm.weight"], hd)
        q, k = apply_rope(q, cos, sin), apply_rope(k, cos, sin)
        # MHA + causal
        att = np.einsum("thd,shd->hts", q, k) / np.sqrt(hd)
        mask = np.triu(np.full((T, T), -np.inf, np.float32), 1)
        att = att + mask[None]
        att = np.exp(att - att.max(-1, keepdims=True))
        att = att / att.sum(-1, keepdims=True)
        o = np.einsum("hts,shd->thd", att, v).reshape(T, nq * hd)
        x = x + o @ w[p + "self_attn.o_proj.weight"].T
        h2 = rmsnorm(x, w[p + "post_attention_layernorm.weight"])
        g = h2 @ w[p + "mlp.gate_proj.weight"].T
        u = h2 @ w[p + "mlp.up_proj.weight"].T
        silu = g / (1 + np.exp(-g))
        x = x + (silu * u) @ w[p + "mlp.down_proj.weight"].T
    x = rmsnorm(x, w["model.norm.weight"])
    return x @ w["model.embed_tokens.weight"].T                     # (T, V)


def main():
    src = load_file(str(SRC / "model.safetensors"))
    print("loaded", len(src), "tensors")

    # --- 转换 ---
    new = convert(src)

    # --- 双前向等价验证 ---
    rng = np.random.default_rng(0)
    tokens = [1, 4, 512, 100, 9999, 321, 7777, 8]
    lo = forward(src, D0, tokens)
    ln = forward(new, D, tokens)
    diff = np.abs(lo - ln)
    scale = np.abs(lo).max()
    print(f"logits 形状 {lo.shape}  amax={scale:.3f}")
    print(f"max|diff| = {diff.max():.3e}   相对 = {diff.max()/scale:.3e}")
    top_o = lo.argmax(-1)
    top_n = ln.argmax(-1)
    print("argmax 一致:", (top_o == top_n).all(), top_o, top_n)
    # top-5 重合度
    ok5 = all(set(np.argsort(-lo[t])[:5]) == set(np.argsort(-ln[t])[:5]) for t in range(len(tokens)))
    print("top-5 全部重合:", ok5)
    if diff.max() / scale > 1e-4:
        print("!! 等价性验证失败")
        return 1

    # --- 写出 checkpoint ---
    DST.mkdir(parents=True, exist_ok=True)
    save_file(new, str(DST / "model.safetensors"))

    cfg = json.loads((SRC / "config.json").read_text(encoding="utf-8"))
    cfg.update(hidden_size=H, head_dim=D, num_attention_heads=NQ,
               num_key_value_heads=NKV, intermediate_size=FFN, vocab_size=V,
               num_hidden_layers=L, tie_word_embeddings=True, dtype="float32")
    (DST / "config.json").write_text(json.dumps(cfg, indent=2, ensure_ascii=False),
                                     encoding="utf-8")
    for f in ("tokenizer.json", "tokenizer_config.json", "chat_template.jinja",
              "generation_config.json"):
        if (SRC / f).exists():
            shutil.copy(SRC / f, DST / f)
    print("写出:", DST)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
