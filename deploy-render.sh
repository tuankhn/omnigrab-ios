#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="/Users/khangnguyen/.local/bin:/opt/homebrew/bin:$PATH"

SERVICE_NAME="${1:-omnigrab-mmihash}"
RENDER_URL="https://${SERVICE_NAME}.onrender.com"

echo "==> 1. Ký chứng chỉ Apple cho Phím tắt iPhone với tên miền: $RENDER_URL"
uv run --with fastapi --with uvicorn --with yt-dlp --with httpx --with imageio-ffmpeg python3 - <<PY
from pathlib import Path
import server
data, signed = server.build_signed_ios_shortcut("${RENDER_URL}")
Path("prebuilt_signed.shortcut").write_bytes(data)
print(f"    Đã ký thành công: Signed={signed}, Size={len(data)} bytes")
PY

GH_USER=$(gh api user --jq .login)
REPO_NAME="omnigrab-ios"

echo "==> 2. Đẩy mã nguồn lên GitHub ($GH_USER/$REPO_NAME)..."
rm -rf .git
git init -b main
cat > .gitignore <<'EOF'
__pycache__/
*.pyc
.DS_Store
EOF
git add .
git commit -m "Deploy OmniGrab iOS 24/7 for Render"

if ! gh repo view "$GH_USER/$REPO_NAME" >/dev/null 2>&1; then
  gh repo create "$REPO_NAME" --public --source=. --remote=origin --push
else
  git remote add origin "https://github.com/$GH_USER/$REPO_NAME.git"
  git push -u origin main --force
fi

BLUEPRINT_URL="https://dashboard.render.com/blueprint/new?repo=https://github.com/$GH_USER/$REPO_NAME"
echo ""
echo "=========================================================="
echo "  XONG PHẦN CODE! Mở trang kích hoạt 1-Click trên Render..."
echo "  Link kích hoạt: $BLUEPRINT_URL"
echo "  Sau khi bấm 'Apply' trên Render (~2 phút):"
echo "  Link 24/7 chính thức sẽ là: $RENDER_URL"
echo "=========================================================="
open "$BLUEPRINT_URL" 2>/dev/null || true
