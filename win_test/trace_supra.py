# -*- coding: utf-8 -*-
"""逐层 trace 原始 vs 改造前向，定位等价性误差来源。"""
import numpy as np
import make_supra_tpu as M
from safetensors.numpy import load_file

src = load_file(str(M.SRC / "model.safetensors"))
new = M.convert(src)
tokens = [1, 4, 512, 100, 999, 321, 777, 8]


def forward_trace(w, hd, theta, nq, nkv, tokens):
    T = len(tokens)
    G = nq // nkv
    reps = np.arange(nq) // G
    x = w["model.embed_tokens.weight"][tokens]
    cos, sin = M.rope_tables(T, hd, theta)
    traces = {}
    for l in range(M.L):
        p = f"model.layers.{l}."
        h = M.rmsnorm(x, w[p + "input_layernorm.weight"])
        q = (h @ w[p + "self_attn.q_proj.weight"].T).reshape(T, nq, hd)
        k = (h @ w[p + "self_attn.k_proj.weight"].T).reshape(T, nkv, hd)
        v = (h @ w[p + "self_attn.v_proj.weight"].T).reshape(T, nkv, hd)
        qn = M.rmsnorm(q, w[p + "self_attn.q_norm.weight"])
        kn = M.rmsnorm(k, w[p + "self_attn.k_norm.weight"])
        qr = M.apply_rope(qn, cos, sin)
        kr = M.apply_rope(kn, cos, sin)[:, reps]        # (T, nq, hd)
        att = np.einsum("thd,shd->hts", qr, kr) / np.sqrt(hd)
        mask = np.triu(np.full((T, T), -np.inf, np.float32), 1)
        att = att + mask[None]
        att = np.exp(att - att.max(-1, keepdims=True))
        att = att / att.sum(-1, keepdims=True)
        vh = v[:, reps].transpose(1, 0, 2)              # (nq, T, hd)
        o = np.einsum("hts,hsd->thd", att, vh)
        x = x + o.reshape(T, nq * hd) @ w[p + "self_attn.o_proj.weight"].T
        traces[f"attn{l}"] = x.copy()
        h2 = M.rmsnorm(x, w[p + "post_attention_layernorm.weight"])
        g = h2 @ w[p + "mlp.gate_proj.weight"].T
        u = h2 @ w[p + "mlp.up_proj.weight"].T
        x = x + (g / (1 + np.exp(-g)) * u) @ w[p + "mlp.down_proj.weight"].T
        traces[f"mlp{l}"] = x.copy()
    return traces


tr_o = forward_trace(src, M.D0, M.THETA0, M.NQ, M.NKV, tokens)
tr_n = forward_trace(new, M.D, M.THETA, M.NQ, M.NKV, tokens)
for k in tr_o:
    a, b = tr_o[k], tr_n[k]
    d = np.abs(a[:, :96] - b[:, :96]).max()
    s = np.abs(a).max()
    print(f"{k}: max|diff|(前96通道)={d:.3e}  amax={s:.3e}  rel={d/s:.2e}")
