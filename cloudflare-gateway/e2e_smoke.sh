#!/bin/bash
LOG=/tmp/e2e_gateway.log
lsof -ti :8797 | xargs kill -9 2>/dev/null
uv run --group deploy pywrangler dev --port 8797 > "$LOG" 2>&1 &
PID=$!
for i in $(seq 1 60); do
  grep -q "Ready on" "$LOG" && break
  if ! kill -0 $PID 2>/dev/null; then echo "E2E_DEAD(bundle)"; grep -i error "$LOG" | tail -5; exit 1; fi
  sleep 2
done
echo "--- 1. health (冷启动可能 60s+)"
curl -s -m 150 http://127.0.0.1:8797/health || { echo "E2E_FAIL(health)"; grep -iA3 error "$LOG" | tail -12; kill $PID; exit 1; }
echo
echo "--- 2. 投递 TG 喊单 webhook"
curl -s -m 60 -X POST http://127.0.0.1:8797/webhook/telegram \
  -H 'content-type: application/json' \
  -d '{"update_id":1,"message":{"message_id":42,"date":'"$(date +%s)"',"chat":{"id":-100123,"title":"信号群"},"from":{"id":777,"first_name":"张三"},"text":"现在多 4500"}}'
echo
echo "--- 3. SSE 流收信号 (last_seq=0 应回放 seq=1)"
curl -s -m 20 -N "http://127.0.0.1:8797/worker/stream?api_key=testkey&worker_id=w1&last_seq=0" | head -c 900
echo
echo
echo "--- 4. WebSocket 直推（replay + 实时 push）"
(cd .. && uv run --extra dev python cloudflare-gateway/ws_probe.py 8797) || { echo "E2E_FAIL(ws)"; kill $PID; exit 1; }
echo
echo "--- 5. Lark 加密事件（WebCrypto 解密 + 验签）"
(cd .. && uv run --extra dev python cloudflare-gateway/lark_probe.py 8797) || { echo "E2E_FAIL(lark)"; kill $PID; exit 1; }
kill $PID 2>/dev/null; wait $PID 2>/dev/null
lsof -ti :8797 | xargs kill -9 2>/dev/null
echo "E2E_DONE"
