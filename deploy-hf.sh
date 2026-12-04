#!/usr/bin/env bash
set -euo pipefail

cd "$(dirname "$0")"
export PATH="/Users/khangnguyen/.local/bin:/opt/homebrew/bin:$PATH"

echo "=========================================================="
echo "  Triển khai OmniGrab iOS chạy 24/7 miễn phí (16GB RAM)"
echo "  Nền tảng: Hugging Face Spaces (Docker)"
echo "=========================================================="
echo ""

if [[ -z "${HF_TOKEN:-}" ]]; then
  echo "Bước 1: Đăng nhập https://huggingface.co (miễn phí, không cần thẻ)"
  echo "Bước 2: Mở https://huggingface.co/settings/tokens"
  echo "        -> Bấm 'Create new token' -> Chọn quyền 'Write' -> Copy mã hf_..."
  echo ""
  read -r -s -p "Dán mã HF Token (hf_...) vào đây rồi bấm Enter: " HF_TOKEN
  echo ""
fi

if [[ -z "${HF_TOKEN:-}" ]]; then
  echo "Lỗi: Chưa nhập HF Token."
  exit 1
fi

export HF_TOKEN

uv run --with huggingface_hub --with fastapi --with uvicorn --with yt-dlp --with httpx --with imageio-ffmpeg python3 - <<'PY'
import os
from pathlib import Path
from huggingface_hub import HfApi
import server

token = os.environ["HF_TOKEN"].strip()
api = HfApi(token=token)

user_info = api.whoami()
username = user_info["name"]
space_name = "omnigrab"
repo_id = f"{username}/{space_name}"

# Hugging Face Spaces public URL format: https://<user>-<space>.hf.space
subdomain = f"{username}-{space_name}".lower().replace("_", "-").replace(".", "-")
public_url = f"https://{subdomain}.hf.space"

print(f"\n==> Tài khoản: {username}")
print(f"==> Đang ký chứng chỉ Apple cho Phím tắt iPhone khớp với tên miền: {public_url} ...")
signed_bytes, is_signed = server.build_signed_ios_shortcut(public_url)
Path("prebuilt_signed.shortcut").write_bytes(signed_bytes)
print(f"==> Đã đóng gói Phím tắt Apple (Signed={is_signed}, {len(signed_bytes)} bytes)")

print(f"==> Đang khởi tạo Space Docker 24/7 tại {repo_id} ...")
api.create_repo(
    repo_id=repo_id,
    repo_type="space",
    space_sdk="docker",
    private=False,
    exist_ok=True,
)

api.add_space_variable(repo_id=repo_id, key="PUBLIC_BASE_URL", value=public_url)

print("==> Đang tải mã nguồn + bộ giải mã lên Cloud...")
api.upload_folder(
    folder_path=".",
    repo_id=repo_id,
    repo_type="space",
    ignore_patterns=[".git*", "__pycache__*", "*.pyc", ".DS_Store"],
)

print("\n==========================================================")
print("  HOÀN TẤT! Đợi khoảng 1-2 phút để Cloud khởi động lần đầu.")
print(f"  Link dùng 24/7 gửi cho bạn iPhone: {public_url}")
print(f"  Trang theo dõi trạng thái: https://huggingface.co/spaces/{repo_id}")
print("==========================================================")
PY
