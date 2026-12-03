#!/bin/zsh
# 自举：在 skill 的 scripts/ 目录建 venv，装齐依赖与 Chromium 内核。
# 只需运行一次。之后所有 Python 脚本都用 .venv/bin/python 执行。
set -e
cd "$(dirname "$0")"
echo "== 建虚拟环境 =="
uv venv 2>/dev/null || true
echo "== 安装 Python 依赖 =="
uv pip install playwright yt-dlp imageio-ffmpeg
echo "== 安装 Chromium 内核（约 200MB，需联网）=="
uv run playwright install chromium || echo "!! playwright install 报错（可能只是残留锁文件清理被限制），下面实际验证内核是否可用..."
echo "== 验证 Chromium 内核 =="
if uv run python - << 'PYEOF'
from playwright.sync_api import sync_playwright
p = sync_playwright().start()
b = p.chromium.launch(headless=True)
print("Chromium 可用:", b.version)
b.close()
p.stop()
PYEOF
then
  echo "== 完成 =="
  echo "后续用: uv run python <脚本>.py"
else
  echo "错误: Chromium 内核不可用。请在你的终端手动执行: uv run playwright install chromium"
  exit 1
fi
