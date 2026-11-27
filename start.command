#!/bin/bash
# 双击启动：采集行情 + 打开观测页
cd "$(dirname "$0")" || exit 1

PORT="${PORT:-8765}"
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "端口 $PORT 已被占用，直接打开页面。"
  open "http://127.0.0.1:$PORT"
  exit 0
fi

python3 server.py --port "$PORT" &
SERVER_PID=$!
sleep 1.2
open "http://127.0.0.1:$PORT"

echo "金价观测台已启动（PID $SERVER_PID）。关闭此终端窗口即停止采集。"
wait $SERVER_PID