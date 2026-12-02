#!/bin/bash
cd /d/openTPU/win_test/logs/article
bsk cooperate wait --session ckxu >/dev/null 2>&1
CTX=$(bsk cooperate sync --session ckxu --json 2>/dev/null | python -c "import sys,json;print(json.load(sys.stdin)['context_id'])" 2>/dev/null)
bsk press "$1" --session ckxu --context "$CTX" 2>&1 | tail -1
