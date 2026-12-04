#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="/Users/khangnguyen/.local/bin:/opt/homebrew/bin:$PATH"

PORT="${PORT:-8787}"
STARTED_SERVER=0

if lsof -iTCP:"$PORT" -sTCP:LISTEN -t >/dev/null 2>&1; then
  echo "==> Phát hiện OmniGrab Server đã chạy sẵn trên cổng $PORT!"
else
  echo "==> Khởi động OmniGrab iOS/Web Server trên cổng $PORT..."
  uv run --with fastapi --with uvicorn --with yt-dlp --with httpx --with imageio-ffmpeg \
    uvicorn server:app --host 0.0.0.0 --port "$PORT" &
  SERVER_PID=$!
  STARTED_SERVER=1
  sleep 2
fi

cleanup() {
  if [[ "$STARTED_SERVER" == "1" ]]; then
    kill "${SERVER_PID:-}" 2>/dev/null || true
  fi
}
trap cleanup EXIT INT TERM

echo "==> Đang mở đường hầm HTTPS công khai cho iPhone (dùng 4G hay Wi-Fi ở đâu cũng vào được)..."
echo "==> Copy dòng link https://....trycloudflare.com hiện bên dưới gửi cho bạn của bro nhé!"
echo ""
cloudflared tunnel --url "http://127.0.0.1:$PORT" --no-autoupdate
