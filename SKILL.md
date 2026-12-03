---
name: xiaoe-video-downloader
display_name: 小鹅通视频下载器
display_name_en: Xiaoe Video Downloader
description: 下载小鹅通（xet.citv.cn / h5.xet.pomoho.com / xiaoeknow.com）课程为本地文件，视频课输出 MP4，音频课直接下载 mp3/m4a。支持单集、并行加速（5-7倍）、整个专栏批量下载（自动处理下滑翻页与断点续传）、直播回放（混淆 m3u8 的两种真实媒体形式）。当用户想下载/备份小鹅通课程、抓取 m3u8、批量下载某个专栏或课程列表、把已购课程存到本地离线观看时应使用本技能。仅用于下载用户本人有权访问的课程作个人离线备份。
description_zh: 下载小鹅通课程为本地文件：视频课输出 MP4、音频课输出 mp3/m4a；单集下载、8连接并行加速（5-7倍）、整个专栏批量（自动下滑翻页、逐节抓新鲜签名、断点续传）。用 Playwright 驱动真实浏览器登录，网络层监听带签名的 m3u8 与音频直链，Python 多线程直取 AES-128 加密分片，ffmpeg 本地解密封装。适合备份本人已购课程供离线学习。
description_en: Download Xiaoe-tech (小鹅通) course videos to local MP4. Supports single lessons, 8-connection parallel acceleration (5-7x), and whole-column batch download with auto scroll-pagination and resume. Drives a real browser via Playwright for login, intercepts signed m3u8 at the network layer, fetches AES-128 encrypted fragments in parallel, and muxes locally with ffmpeg. For personal offline backup of courses you are entitled to access.
version: 1.1.0
agent_created: true
---

# 小鹅通视频下载器

## 用途

把小鹅通平台上用户**已购买/有权访问**的课程下载为本地文件（视频课 → MP4，音频课 → mp3/m4a），供个人离线备份。解决的核心问题：小鹅通 PC 网页端播放地址是**带签名的临时 m3u8**，由 JS 动态注入 / MSE(blob) 加载，夸克/浏览器的"资源嗅探"插件看不到真实地址。本技能用 Playwright 驱动真实浏览器（用户扫码登录），在网络层监听 m3u8 请求，拿到带签名的直链 + 请求头/Cookie，再高速下载并解密封装为 MP4。

**合规前提**：仅下载用户本人有权访问的课程，个人离线使用，不得传播。执行前默认遵守此约束，不做越权访问。

**技术定位**：本技能复刻的是「浏览器/手机 App 正常播放并缓存视频」的链路——用户登录后，浏览器为播放该视频本身就会请求带签名的 m3u8 和 AES-128 解密 key；技能只是把这条**合法播放链路**里的分片缓存到本地并用标准 HLS 解密（与手机夸克的资源嗅探缓存同源），不涉及破解付费墙、绕过鉴权或访问未授权内容。无有效登录态时无法获取任何内容。

## 免责声明

本技能为技术工具，仅供用户在合法合规前提下使用。使用前请务必阅读并同意以下条款：

1. **用途限制**：仅可下载您本人已购买或已获合法授权访问的课程内容，且仅限个人离线学习与备份使用。
2. **禁止行为**：严禁对下载内容进行传播、分享、转售、出租、商用或任何形式的二次分发，不得以任何方式侵犯著作权人及平台的合法权益。
3. **版权归属**：所有课程内容的著作权及相关权益归原作者与平台所有；本技能不提供、不拥有、不转让任何内容版权。
4. **技术中立**：本技能仅复刻浏览器 / App 正常播放时的缓存链路，不破解付费墙、不绕过鉴权、不访问未授权内容；无有效登录态时无法获取任何内容。
5. **责任自负**：使用者应对自身使用行为独立承担责任。因不当使用（包括但不限于传播、商用、侵犯他人权益）引发的任何法律责任与纠纷，由使用者自行承担，与本技能作者及发布方无关。
6. **合规提示**：使用前请自行确认所在地法律法规及平台服务条款；如本技能的使用与相关规定冲突，请勿使用。

## 环境准备（首次使用，必做）

脚本依赖 Python 包 `playwright` / `yt-dlp` / `imageio-ffmpeg` 和 Playwright 的 Chromium 内核。用技能自带自举脚本一次装齐：

```bash
cd <skill目录>/scripts && zsh bootstrap.sh
```

它会建 `.venv`、装依赖、下载 Chromium（约 200MB）。之后所有脚本都在此目录用 `uv run python <脚本>.py` 执行。

**数据目录约定**：所有脚本读环境变量 `XET_DATA_DIR` 作为数据根目录（登录态、下载文件、临时分片都落这里）。**执行前必须设置**，指向用户工作区里的一个目录，例如：

```bash
export XET_DATA_DIR="/Users/xxx/我的课程/xet-data"
```

未设置时回退到脚本所在目录（会弄脏 skill 目录，不推荐）。三种产物固定为：`$XET_DATA_DIR/downloads/`（成片）、`$XET_DATA_DIR/browser_session/`（登录态）、`$XET_DATA_DIR/parallel_work/`（临时分片，可清理）。

## 三种场景（按需选择）

### 场景 A：单个/少量课程页 URL —— 并行加速下载（首选）

用户给出一个或多个 `/p/course/video/v_xxx` 链接时，用 `xet_parallel.py` 的 guided 模式（交互和老版一致，浏览器全程开、可连续粘网址、崩溃自动重连）。guided 是**智能分流**的：粘贴课程页自动并行下载、音频课自动下 mp3/m4a、粘贴专栏目录页 `/p/course/column/` 自动进入批量模式（抓清单→确认→逐节下载），场景 C 也可由它一步完成：

```bash
export XET_DATA_DIR="..."
cd <skill目录>/scripts
uv run python xet_parallel.py guided
```

浏览器弹出 → 用户登录 → 打开课程页播放几秒 → 回终端粘贴网址 → 自动并行下载 → 可继续粘下一个 → 输入 `q` 退出。速度约为单连接的 5–7 倍。

已有**新鲜的** m3u8 直链时（绕过抓取），可无界面直接下：
```bash
uv run python xet_parallel.py download "<课程页URL>" --workers 8
```
注意：m3u8 签名有时效，**必须现抓现用**；旧链接会 403。

### 场景 B：老版单集下载（兼容性备份，速度慢）

`xet_downloader.py` 是最早的 yt-dlp 版，速度慢（单连接），仅在并行版出问题时作为备份：
```bash
uv run python xet_downloader.py login            # 首次登录
uv run python xet_downloader.py capture --urls urls.txt --show   # 先诊断
uv run python xet_downloader.py download
```

### 场景 C：整个专栏批量下载（下滑翻页 + 自动逐个下）

用户给出专栏目录页 `/p/course/column/p_xxx` 链接、要"全部下载"时，两步走：

**第 1 步：抓清单给用户确认（不要跳过）**
```bash
uv run python probe_column.py "<专栏URL>"
```
弹出浏览器 → 用户登录 → 脚本自动下滑加载全部条目 → 读出标题+类型 → 存到 `$XET_DATA_DIR/column_links.json`，并打印清单。**先把清单展示给用户确认范围**（有些是"图文"无视频，会跳过；用户可能只要其中几节）。

**第 2 步：批量下载**
```bash
uv run python xet_column.py --url "<专栏URL>"              # 全部视频
uv run python xet_column.py --url "<专栏URL>" --start 20   # 从第 20 节开始（断点续传时常用）
uv run python xet_column.py --url "<专栏URL>" --only 1,3,5 # 只下指定序号
uv run python xet_column.py --url "<专栏URL>" --out 我的专栏  # 自定义输出子文件夹
```
也可设 `XET_COLUMN_URL` 环境变量，则第 2 步可省略 `--url`。第 1 步生成的清单和第 2 步下载用的是同一个 `$XET_DATA_DIR/column_links.json`。
脚本在**一个持续浏览器会话**里：滚动加载目录 → 按序号逐个点进课程 → 现抓新鲜签名 m3u8 → 复用并行版下载 → 回目录 → 下一个。进度存 `column_progress.json`，中断后重跑自动跳过已完成项。

## 关键知识（务必遵守，都是实测踩过的坑）

1. **登录态是短期且绑定商品**：不同 `product_id` 的商品登录态不通用；每次重开浏览器常需**重新扫码**。无头模式（headless）对未登录商品会被踢到 auth 页抓不到——批量/专栏场景一律用有界面浏览器（`headless=False`）。

2. **签名时效**：m3u8 URL 带 `sign=`，短期有效。**不能一次性抓完全部再慢慢下**，必须"点进去→现抓→立刻下"。这是场景 C 用持续会话的原因。

3. **m3u8 是清单不是视频**：它只是几 KB 的分片索引，真正数据在几百上千个 `.ts` 分片里。加速的关键是"多连接并行拉分片"，不是"m3u8 本身下载快"。

4. **源站按连接限速**：单连接约 560 KiB/s，8 连接并行约 4 MB/s（5–7x）。所以并行有效。分片带 AES-128 加密，但 key 在清单头部声明，切段后各自能解密。

5. **并行版架构（xet_parallel.py）**：Python 多线程 HTTP 直取加密分片落盘（断点续传：已存在分片跳过）→ 预取 AES key 到本地 → 生成指向本地分片的清单 → ffmpeg 本地解密 + 无损封装 mp4。**不要改回 yt-dlp 处理本地子清单**：yt-dlp 会把本地 m3u8 误判为主清单，把 `.ts` 当子播放列表解析导致全部 404。ffmpeg 的 crypto 协议走网络会丢自定义 headers，所以 HTTP 与解密必须分离；key 是 `.bin` 扩展名时要加 `-allowed_extensions ALL`。

6. **目录页是 Vue 卡片渲染**：没有 `<a href>`、HTML 里没有 `v_` ID。课程卡片选择器是 `.content-box`，标题 `.content-title`，类型 `.course-tag`（"视频"/"图文"）。下滑每次加载约 8 条，滚 5 次到 47 条；滚动到底部 + 连续 3 轮无新增判定加载完。点卡片会跳转到 `/p/course/video/v_xxx`，此时监听网络能抓到 m3u8。

7. **标题抓取要等 SPA 渲染完**：课程页是 SPA，`domcontentloaded` 时 `page.title()` 还是占位的 `Loading <网址>`，直接拿来当文件名会生成 `001_Loading https___...mp4`。脚本里 `is_placeholder_title()` + `extract_real_title()` 处理了这点（轮询真实标题 → DOM 兜底 → 视频 ID 兜底）。**批量场景优先用目录页读到的标题**（更准）。

8. **浏览器崩溃自动重连**：持久化会话容易残留孤儿进程 + `SingletonLock` 锁文件，导致下次 `Target page, context or browser has been closed`。`xet_downloader.py` 的 `clean_stale_session()` 和 guided 模式里的 `is_page_alive()`/`ensure_alive()` 已处理自动重连。不要移除。

9. **标题去重/排序**：`dedup_and_sort()` 高清优先并按课程 ID / 标题去重，避免同一节课抓到多条。

10. **macOS 双击入口的 PATH**：`.command` 双击时环境精简，`uv` 在 `~/.local/bin` 可能不在 PATH——入口脚本已显式补 PATH + 退出保护（出错窗口不闪退）。

11. **沙箱/权限注意**：在受限执行环境（如 WorkBuddy 沙箱）里 `ps`/`pgrep` 可能被拦、`mkdir` 已存在目录报 EEXIST、`shutil.rmtree` 批量删除触发保护——脚本里已改为先 exists 判断、按课程 ID 分工作目录、结束后用 Finder 移废纸篓。用户自己终端运行不受这些限制。

12. **音频课要单独适配（v1.0.1 踩坑）**：`/p/course/audio/` 页面属于**另一个商品**，登录态不通用，可能需重新扫码；播放器常无显眼按钮，`try_click_play` 已加 `<audio>` / xgplayer 选择器 + JS `media.play()` 兜底；`install_hook` 同时抓 m3u8 与 mp3/m4a/aac 直链（kind 字段区分），抓到音频直链时 `parallel_download` 分流到单流直接下载（不走 HLS 解密）。「没抓到」时脚本会自动打印页面发过的媒体请求清单，先看这个再定位。

13. **直播回放是「假 m3u8」（v1.1.0 关键修复）**：`/p/course/ecourse/` 里标着「直播｜支持回放」的小节，抓到的是 `confusion_index/xxx.m3u8`，正文是 `[xiaoe]...` 混淆串（约 47KB），不是播放列表。播放器在 JS/WASM 里解密，解密结果**不再走网络**，所以单纯抓包拿不到真清单。实测浏览器最终按两种形式请求真实媒体：① `playlist.f3_0.ts?start=..&end=..` —— 整个 TS 文件的**字节区间**，服务端支持标准 `Range`，直接按 8MiB 一段并行拉完、顺序拼接即可（275MB 实测 18 秒）；② 编号 TS `1942946328_<随机串>_<序号>.ts` —— 文件名随机无法推算，需拖动 `video.currentTime` 按 40 秒一跳扫全片，把所有分片请求逼出来，再按序号排序并行下载。`install_hook` 记录所有 `.ts` 请求 URL 和请求头，`grab_one` 据此分流到 `range_download` / `segment_list_download`。**注意**：判断「截获的是 m3u8」必须以 `#EXTM3U` 开头，只判断「包含」会把 hls.js 源码包当成清单。
14. **ecourse 目录的三个坑**：① 小节真实 DOM 是 `#catalogue_scroll_item.sections_list_item`，早期用 `[class*='section'] [class*='item']` 会把底部导航「店铺/分享」混进清单（9 条变 13 条）；② 小节列表会滚到吸顶章节头 `.chapter_info--sticky` 下面，Playwright 判定「被遮挡」拒绝点击，必须先 JS `el.click()`、失败再 force click；③ 回到目录页章节会重新折叠，不能死记卡片序号，要按标题重新定位。章节头判定也要兼容「神经心理学概论」+「8小节」两个节点拼起来的写法（不一定有括号）。
15. **引导模式支持 `reload`**：改完脚本不用重开浏览器，输入 `reload` 会重新加载三个模块并给当前页面重装钩子（本文件以 `__main__` 运行，不能直接 reload 自己，需导入一份正常模块名的实例再按函数绑定）。

## 资源

- `scripts/xet_downloader.py` — 基础模块：浏览器会话、登录、媒体请求监听（含直播回放的 TS 请求与请求头）、自动重连
- `scripts/xet_parallel.py` — 并行加速版：8 连接直取 HLS 分片 / TS 字节区间 / 编号 TS 分片 + ffmpeg 封装；`guided` / `download` / `test` 三个子命令
- `scripts/xet_column.py` — 专栏批量：读清单 → 逐节点进去现抓现下 → 断点续传
- `scripts/probe_column.py` — 专栏目录探测：下滑加载全部 → 生成标题清单
- `scripts/bootstrap.sh` — 一次性装齐依赖与 Chromium 内核
