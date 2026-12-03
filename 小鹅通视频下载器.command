#!/bin/zsh
# 小鹅通视频下载器 · 统一入口（双击运行）· v1.1.0
# 粘贴什么网址自动干什么，无需选菜单：
#   · 课程页(/course/video/)   → 并行加速下载 MP4（5-7 倍速）
#   · 音频课(/course/audio/)   → 直接下载 mp3/m4a
#   · 课程详情页(/course/ecourse/) → 自动展开章节、逐节下载（含直播回放）
#   · 专栏目录页(/course/column/)  → 抓清单确认后整包批量下载
# 直播回放（「直播｜支持回放」小节）已支持：播放器加密混淆的清单会自动接管。
#
# 历史专栏网址（粘贴这个可直接批量续传坐禅操作练习）：
#   https://apporrfwkpb5562.h5.xet.pomoho.com/p/course/column/p_626b5c4fe4b09dda1261e1bb?product_id=p_61cb17e6e4b04e6a2eb1ba19

# 双击启动时 PATH 很精简，手动补全（uv 可能在 ~/.local/bin 或 homebrew）
export PATH="$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

# 无论正常退出还是中途报错，窗口都保持打开并显示原因，绝不闪退
on_exit() {
  echo ""
  echo ">>> 脚本已结束。按回车关闭窗口 ..."
  read _
}
trap on_exit EXIT

cd "$(dirname "$0")" || { echo "无法进入脚本所在目录"; exit 1 }

# 环境自检：uv 不在就提前说清楚，而不是等到下载才报错
if ! command -v uv >/dev/null 2>&1; then
  echo ""
  echo "! 未找到 uv（本工具依赖它运行）。"
  echo "  请在终端手动运行一次: source ~/.zshrc"
  echo "  或把 uv 所在目录（默认 ~/.local/bin）加入 PATH 后重试。"
  exit 1
fi

echo "============================================================"
echo "      小鹅通视频下载器 v1.1.0"
echo "      （并行加速 · 目录批量 · 音频 · 直播回放）"
echo "============================================================"
echo "  马上会自动打开浏览器，请先在里面登录小鹅通账号。"
echo "  然后把网址粘贴到这个窗口（粘贴什么自动干什么）："
echo "    · 课程页网址   → 并行加速下载，5-7 倍速"
echo "    · 音频课网址   → 直接下载 mp3/m4a"
echo "    · 课程详情/ecourse → 自动展开章节、逐节下载"
echo "    · 专栏目录网址 → 先列清单给你确认，确认后整包自动下完"
echo "    · 直播回放小节 → 自动接管加密清单并下载（实测 275MB/18 秒）"
echo "  可以连续粘贴多个（粘重了会自动拆开）；浏览器全程不关。"
echo "  输入 q 退出；改了脚本后输入 reload 可热重载，不用重开浏览器。"
echo "------------------------------------------------------------"

uv run python xet_parallel.py guided
