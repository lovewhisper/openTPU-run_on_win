#!/bin/bash
cd /d/openTPU/win_test/logs/article
J=$(cat "$1")
for i in 1 2 3 4 5; do
  bsk cooperate wait --session ckxu >/dev/null 2>&1
  sleep 1
  CTX=$(bsk cooperate sync --session ckxu --json 2>/dev/null | python -c "import sys,json;print(json.load(sys.stdin)['context_id'])" 2>/dev/null)
  if [ -z "$CTX" ]; then sleep 2; continue; fi
  echo "$CTX" > .ctx
  OUT=$(bsk evaluate --session ckxu --context "$CTX" "$J" 2>&1)
  if echo "$OUT" | grep -q "cooperate\|shared page control"; then sleep 2; continue; fi
  echo "$OUT"; exit 0
done
echo "$OUT"
