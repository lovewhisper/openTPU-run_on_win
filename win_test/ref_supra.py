# -*- coding: utf-8 -*-
"""原始 Supra2-Nano（fp32, 96/24/1e4）与 ISA 输出对比：同一 chatml prompt 下 greedy 生成。"""
import numpy as np
from tokenizers import Tokenizer
import make_supra_tpu as M
from safetensors.numpy import load_file

tok = Tokenizer.from_file(str(M.SRC / "tokenizer.json"))
src = load_file(str(M.SRC / "model.safetensors"))

prompt = ("<|im_start|>user\nThe history of artificial intelligence begins"
          "<|im_end|>\n<|im_start|>assistant\n")
ids = tok.encode(prompt, add_special_tokens=False).ids
print("prompt ids:", ids)

gen = []
for _ in range(16):
    lg = M.forward(src, M.D0, M.THETA0, M.NQ, M.NKV, ids + gen)[-1]
    gen.append(int(lg.argmax()))
    if gen[-1] == 2:
        break
print("greedy ids:", gen)
print("文本:", tok.decode(gen))
print()
print("ISA 输出: The artificial intelligence is a great way to create a new and")
