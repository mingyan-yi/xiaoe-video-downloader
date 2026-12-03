#!/usr/bin/env python3
"""
小鹅通视频下载器
================

为什么需要它
------------
小鹅通 PC 网页端的播放地址是「带签名的临时 m3u8」，且播放器用 JS 动态注入 /
MSE(blob) 方式加载，普通「资源嗅探」插件（本质是挂在浏览器内核上的协议探针）
看不到它。手机夸克能抓到，是因为移动端 H5 走的是更标准的 HLS 请求。

本脚本用 Playwright 驱动一个真实浏览器（你自己扫码登录），在网络层监听
m3u8 请求，拿到带签名的直链 + 完整请求头 / Cookie，再交给 yt-dlp 下载并转 mp4。

用法
----
  1) 首次登录（打开浏览器窗口，扫码后按回车）:
       python3 xet_downloader.py login

  2) 先抓地址、只看不下载（强烈建议先跑这步做诊断）:
       python3 xet_downloader.py capture --urls urls.txt --show

  3) 下载:
       python3 xet_downloader.py download

  或一步到位:
       python3 xet_downloader.py run --urls urls.txt

urls.txt 每行一个课程视频页 URL，例如:
  https://xxxx.h5.xet.citv.cn/p/course/video/v_xxxxxxxx

说明：仅用于下载自己已购买/有权访问的课程，供个人离线学习备份。
"""

import argparse
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

# 数据目录：优先读 XET_DATA_DIR（skill 里指向用户工作区），否则用脚本所在目录。
# 这样 skill 本体保持干净，登录态/下载/临时文件都落到用户指定位置。
_DATA_DIR = os.environ.get("XET_DATA_DIR")
BASE = Path(_DATA_DIR).expanduser().resolve() if _DATA_DIR else Path(__file__).resolve().parent
SESSION_DIR = BASE / "browser_session"          # 持久化会话目录（登录态存这里）
CAPTURE_JSON = BASE / "captured.json"
COOKIE_FILE = BASE / "cookies.txt"
DOWNLOAD_DIR = BASE / "downloads"

# 直播回放专用：播放器在前端把「[xiaoe] 混淆串」解密成真 m3u8，
# 钩子截获后放这里，供并行下载器直接消费。
LAST_MEDIA_HEADERS = {}     # 实际分片请求带过去的头（Referer/Origin 等校验用）
SEGMENT_URLS = []           # 实际分片 URL（用于推断相对地址基准 / 诊断）


def log(msg):
    print(msg, flush=True)


def clean_stale_session():
    """清理上次异常退出残留的浏览器进程与锁文件，避免 Target closed 错误。"""
    killed = False
    session_abs = str(SESSION_DIR)
    # 1) 读 SingletonLock 里的 PID
    lock = SESSION_DIR / "SingletonLock"
    pids = set()
    if lock.exists() or lock.is_symlink():
        try:
            target = (os.readlink(lock) if lock.is_symlink() else lock.read_text()).strip()
            pid = int(target.rsplit("-", 1)[-1])
            if pid and pid != os.getpid():
                pids.add(pid)
        except Exception:
            pass
    # 2) 按 user-data-dir 特征扫描所有占用该会话的进程（锁文件丢失时兜底）
    #    优先 pgrep -f（macOS 权限友好），失败再退回 ps
    proc_lines = []
    try:
        out = subprocess.run(
            ["pgrep", "-fl", "user-data-dir=" + session_abs],
            capture_output=True, text=True, timeout=10,
        ).stdout
        proc_lines = out.splitlines()
    except Exception:
        pass
    if not proc_lines:
        try:
            out = subprocess.run(
                ["ps", "axo", "pid=,command="], capture_output=True, text=True, timeout=10
            ).stdout
            proc_lines = [
                ln for ln in out.splitlines() if session_abs in ln and "user-data-dir" in ln
            ]
        except Exception:
            pass
    for line in proc_lines:
        line = line.strip()
        if not line:
            continue
        try:
            pid = int(line.split(None, 1)[0])
            if pid != os.getpid():
                pids.add(pid)
        except (ValueError, IndexError):
            pass
    for pid in pids:
        try:
            os.kill(pid, signal.SIGKILL)
            killed = True
        except (ProcessLookupError, PermissionError):
            pass
    if killed:
        log("  (已清理残留的浏览器进程)")
        time.sleep(1)
    # 3) 删除所有单例锁文件
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
        p = SESSION_DIR / name
        try:
            if p.exists() or p.is_symlink():
                p.unlink()
        except Exception:
            pass


def launch_context(p, headless=False):
    """优先用系统 Chrome 的持久化会话，回退到 Playwright 自带 Chromium。"""
    clean_stale_session()
    kwargs = dict(
        user_data_dir=str(SESSION_DIR),
        headless=headless,
        args=[
            "--no-sandbox",
            "--autoplay-policy=no-user-gesture-required",
        ],
        viewport={"width": 1366, "height": 768},
    )
    last = None
    for channel in ("chrome", None):
        try:
            if channel:
                return p.chromium.launch_persistent_context(channel=channel, **kwargs)
            return p.chromium.launch_persistent_context(**kwargs)
        except Exception as e:
            last = e
    raise last


def export_cookies(ctx):
    """导出 Netscape 格式 cookie，供 yt-dlp 使用。"""
    lines = ["# Netscape HTTP Cookie File"]
    for c in ctx.cookies():
        domain = c["domain"]
        flag = "TRUE" if domain.startswith(".") else "FALSE"
        exp = str(int(c["expires"])) if c.get("expires", 0) > 0 else "0"
        lines.append(
            "\t".join(
                [
                    domain,
                    flag,
                    c["path"],
                    "TRUE" if c["secure"] else "FALSE",
                    exp,
                    c["name"],
                    c["value"],
                ]
            )
        )
    COOKIE_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")
    log(f"  cookie 已导出: {COOKIE_FILE}")


def install_hook(page, seen, diag):
    """监听所有媒体相关请求；m3u8 与音频直链单独留存完整信息。"""

    # 直播回放的 m3u8 是「[xiaoe]...」混淆串，播放器在 JS 里解密，
    # 解密结果不会再次走网络（所以单纯抓包只能抓到混淆串）。
    # 这里在页面里挂钩三种常见入口：Blob URL / fetch / XHR，
    # 只要解密后的文本含 #EXTM3U 就存进 window.__xetPlaylists。
    page.add_init_script(
        """(() => {
            window.__xetPlaylists = window.__xetPlaylists || [];
            const push = t => {
                try {
                    if (!t || typeof t !== 'string') return;
                    // 必须以 #EXTM3U 开头。只判断"包含"会把 hls.js 源码包（里面也有这个字符串）
                    // 当成播放清单，真清单反而被覆盖掉。
                    const s = t.replace(/^\\uFEFF/, '').trimStart();
                    if (s.startsWith('#EXTM3U') && window.__xetPlaylists.indexOf(s) < 0) {
                        window.__xetPlaylists.push(s);
                    }
                } catch (e) {}
            };
            try {
                const co = URL.createObjectURL;
                URL.createObjectURL = function (b) {
                    try { if (b && b.text) b.text().then(push); } catch (e) {}
                    return co.apply(this, arguments);
                };
                const of = window.fetch;
                window.fetch = async function () {
                    const r = await of.apply(this, arguments);
                    try {
                        const ct = (r.headers && r.headers.get && r.headers.get('content-type')) || '';
                        if (/mpegurl|m3u8/i.test(ct)) r.clone().text().then(push);
                    } catch (e) {}
                    return r;
                };
                const os = XMLHttpRequest.prototype.send;
                XMLHttpRequest.prototype.send = function () {
                    this.addEventListener('load', function () {
                        try { push(this.responseText); } catch (e) {}
                    });
                    return os.apply(this, arguments);
                };
            } catch (e) {}
        })();"""
    )

    def on_request(req):
        url = req.url
        low = url.lower()

        # 心跳/上报请求常把 m3u8 塞在 query 参数里，必须排除，否则被当成视频清单
        is_report = "alivereport" in low or "alive_information" in low or "/report/" in low

        if ".m3u8" in low and not is_report:
            if any(r["url"] == url for r in seen):
                return
            seen.append(
                {
                    "url": url,
                    "page": page.url,
                    "title": page.title() or "",
                    "headers": {k.lower(): v for k, v in req.headers.items()},
                    "is_hd": "f421220" in low,
                    "kind": "hls",
                }
            )
            log(f"  [m3u8]{' [高清]' if 'f421220' in low else ''} {url[:170]}")
            return

        # 音频课常见直链：mp3 / m4a / aac（含带 query 的 URL）
        path_low = low.split("?")[0]
        if path_low.endswith((".mp3", ".m4a", ".aac", ".wav", ".mka")):
            if any(r["url"] == url for r in seen):
                return
            ext = path_low.rsplit(".", 1)[-1]
            seen.append(
                {
                    "url": url,
                    "page": page.url,
                    "title": page.title() or "",
                    "headers": {k.lower(): v for k, v in req.headers.items()},
                    "is_hd": False,
                    "kind": f"audio-{ext}",
                }
            )
            log(f"  [音频直链.{ext}] {url[:170]}")
            return

        # 直播回放的真实分片请求：记下 URL 与完整请求头，
        # 后面用同样的 Referer/Origin/Cookie 去直取，避免 CDN 403/400。
        if ".ts?" in low or low.endswith(".ts") or "/ts/" in low:
            if not LAST_MEDIA_HEADERS:
                LAST_MEDIA_HEADERS.update({k.lower(): v for k, v in req.headers.items()})
            if url not in SEGMENT_URLS and len(SEGMENT_URLS) < 5000:
                SEGMENT_URLS.append(url)

        if len(diag) < 40 and any(
            hint in low
            for hint in (".ts?", "/ts/", ".mp4", ".flv", ".mp3", ".m4a", ".aac", "manifest", "video", "audio", "media")
        ):
            if url not in diag:
                diag.append(url)

    page.on("request", on_request)


def try_click_play(page):
    """尝试触发视频/音频真实加载。"""
    selectors = [
        "video",
        "audio",
        "button[class*='play']",
        "div[class*='play-btn']",
        "div[class*='player']",
        "[class*='vjs-big-play']",
        ".xgplayer-start",
        "[class*='xgplayer'] [class*='play']",
        "[class*='audio'] [class*='play']",
    ]
    for sel in selectors:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=1200):
                el.click(timeout=1500)
                log("  (已点击播放按钮)")
                return True
        except Exception:
            pass
    # ecourse/聚合详情页：需先点目录里的第一个小节才会加载播放器
    for sel in [
        ".content-box",
        "[class*='catalog'] [class*='item']",
        "[class*='chapter']",
        "[class*='lesson']",
        "li[class*='list']",
    ]:
        try:
            el = page.locator(sel).first
            if el.is_visible(timeout=1000):
                el.click(timeout=1500)
                log(f"  (已点击目录小节: {sel})")
                return True
        except Exception:
            pass
    # 兜底：JS 直接触发媒体播放（音频课页面常无可见按钮）
    try:
        n = page.evaluate(
            """() => {
                let c = 0;
                document.querySelectorAll('audio,video').forEach(m => {
                    try { m.play(); c++; } catch (e) {}
                });
                document.querySelectorAll("[class*='play']").forEach(el => {
                    if (c === 0) { try { el.click(); c++; } catch (e) {} }
                });
                return c;
            }"""
        )
        if n:
            log(f"  (已通过 JS 触发 {n} 个媒体元素播放)")
            return True
    except Exception:
        pass
    return False


def do_capture(urls, headless=False, wait=10, click_play=True):
    seen, diag = [], []
    with sync_playwright() as p:
        ctx = launch_context(p, headless)
        page = ctx.new_page()
        install_hook(page, seen, diag)

        for src in urls:
            log(f"\n>>> 打开 {src}")
            try:
                page.goto(src, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(wait * 1000)

                start = len(seen)
                if click_play and try_click_play(page):
                    page.wait_for_timeout(wait * 1000)

                title = page.title() or ""
                for r in seen[start:]:
                    if not r["title"]:
                        r["title"] = title

                if "login" in page.url.lower() or "passport" in page.url.lower():
                    log("  ! 当前停在登录页，请先运行 login 子命令")

                log(f"  累计捕获 m3u8: {len(seen)} 条")
            except Exception as e:
                log(f"  ! 打开失败: {e}")

        export_cookies(ctx)
        ctx.close()

    # 高清版本排前面
    seen.sort(key=lambda r: (not r["is_hd"], r["url"]))
    CAPTURE_JSON.write_text(json.dumps(seen, ensure_ascii=False, indent=2), encoding="utf-8")

    log(f"\n捕获结果已保存: {CAPTURE_JSON}  （共 {len(seen)} 条）")
    if diag:
        log("\n其他视频相关请求（用于诊断，说明抓取路径可能需要调整）:")
        for u in diag[:20]:
            log(f"  - {u[:170]}")

    if not seen:
        log("\n没抓到 m3u8。按顺序排查：")
        log("  1. 是否已登录？先跑 login 子命令扫码")
        log("  2. 播放是否真的开始了？把 --wait 调大到 20 秒")
        log("  3. 看上面『其他视频相关请求』里有没有 mp4/ts 直链")
        log("  4. 若 PC 端根本不发 m3u8，说明走的是 blob/MSE，需改抓源接口")
    return seen


def sanitize(s):
    return re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", (s or "")).strip()


def extract_id(page_url):
    m = re.search(r"(v_[A-Za-z0-9]+)", page_url or "")
    return m.group(1) if m else ""


def do_download(records=None, limit=0):
    if records is None:
        if not CAPTURE_JSON.exists():
            log("找不到 captured.json，请先运行 capture")
            return
        records = json.loads(CAPTURE_JSON.read_text(encoding="utf-8"))

    if not records:
        log("没有可下载的记录")
        return

    # ffmpeg：优先 PATH，其次 imageio-ffmpeg 自带的静态二进制
    ffmpeg_cmd = shutil.which("ffmpeg")
    if not ffmpeg_cmd:
        try:
            import imageio_ffmpeg
            ffmpeg_cmd = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            ffmpeg_cmd = None
    has_ffmpeg = bool(ffmpeg_cmd)
    if not has_ffmpeg:
        log("提示: 未检测到 ffmpeg，合并可能失败。可执行: uv pip install imageio-ffmpeg")

    # 解析 yt-dlp 可执行文件：优先当前 venv 的 bin 目录，其次 PATH
    yt_paths = [
        Path(sys.executable).parent / "yt-dlp",
        Path(__file__).resolve().parent / ".venv" / "bin" / "yt-dlp",
    ]
    yt_cmd = next((str(p) for p in yt_paths if p.exists()), None) or shutil.which("yt-dlp")
    if not yt_cmd:
        log("找不到 yt-dlp。请在项目目录执行: uv pip install yt-dlp")
        return

    if not DOWNLOAD_DIR.exists():
        DOWNLOAD_DIR.mkdir(exist_ok=True)
    tasks = records[:limit] if limit else records
    ok = fail = 0

    for i, r in enumerate(tasks, 1):
        headers = r.get("headers", {})
        ident = extract_id(r.get("page", "")) or f"video_{i:03d}"
        title = sanitize(r.get("title", ""))[:60]
        name = f"{i:03d}_{title or ident}"
        out = DOWNLOAD_DIR / f"{name}.%(ext)s"

        cmd = [
            yt_cmd,
            "--concurrent-fragments", "8",
            "--referer", headers.get("referer", r.get("page", "")),
            "--add-header", "User-Agent: " + headers.get("user-agent", ""),
        ]
        if COOKIE_FILE.exists():
            cmd += ["--cookies", str(COOKIE_FILE)]
        if has_ffmpeg:
            cmd += ["--ffmpeg-location", ffmpeg_cmd, "--merge-output-format", "mp4"]
        # 断点续传 + 失败重试（小鹅通签名 URL 易超时）
        cmd += [
            "--continue",
            "--retries", "10",
            "--fragment-retries", "10",
            "--retry-sleep", "3",
        ]
        cmd += ["-o", str(out), r["url"]]

        log(f"\n[{i}/{len(tasks)}] {name}")
        res = subprocess.run(cmd)
        if res.returncode == 0:
            ok += 1
        else:
            fail += 1
            log(f"  ! 下载失败，可重新运行本命令续传: {' '.join(cmd)}")

    log(f"\n完成: 成功 {ok}，失败 {fail}，目录 {DOWNLOAD_DIR}")


def do_login():
    if not SESSION_DIR.exists():
        SESSION_DIR.mkdir(exist_ok=True)
    with sync_playwright() as p:
        ctx = launch_context(p, headless=False)
        page = ctx.new_page()
        log("浏览器已打开。请进入你的小鹅通课程页并完成扫码/登录。")
        log("登录完成后回到这里按回车（会话会保存到 browser_session）。")
        try:
            page.goto("https://www.xiaoe-tech.com/", wait_until="domcontentloaded", timeout=60000)
        except Exception:
            pass
        input("\n>>> 完成后按回车继续 ... ")
        export_cookies(ctx)
        ctx.close()
    log("登录状态已保存，之后可以用 --headless 无头运行。")


def dedup_and_sort(seen):
    """真视频源优先 > 高清优先，并按课程 ID / 标题去重。"""
    def rank(r):
        u = r["url"].lower()
        # 上报/心跳地址永不当视频源
        is_report = "alivereport" in u or "alive_information" in u or "/report/" in u
        # 真视频 CDN 域名优先（v-vod-k / vod / cost 等）
        is_real_video = any(h in u for h in ("v-vod", "vod", "/video/", "m3u8"))
        return (is_report, not is_real_video, not r["is_hd"], u)
    seen = sorted(seen, key=rank)
    uniq = {}
    for r in seen:
        key = extract_id(r.get("page", "")) or sanitize(r.get("title", ""))[:40] or r["url"]
        if key not in uniq:
            uniq[key] = r
    return list(uniq.values())


def is_page_alive(page):
    """判断页面/浏览器是否还活着。"""
    try:
        return page is not None and not page.is_closed()
    except Exception:
        return False


def do_guided():
    """引导模式：浏览器全程保持打开，可反复粘贴网址，逐个抓取+下载，输入 q 退出。

    浏览器若在运行中崩溃（Target closed），会自动清理残留并重建会话、恢复登录态、
    重新打开网址，用户无需重启脚本。
    """
    if not SESSION_DIR.exists():
        SESSION_DIR.mkdir(exist_ok=True)

    with sync_playwright() as p:
        # 用可变容器持有 ctx / page，便于崩溃后整体重建
        holder = {"ctx": None, "page": None, "seen": [], "diag": []}

        def open_browser(announce=False):
            """（重）建浏览器会话，并挂好 m3u8 监听。"""
            if holder["ctx"] is not None:
                try:
                    holder["ctx"].close()
                except Exception:
                    pass
            # 清理上次崩溃残留的进程与锁
            clean_stale_session()
            holder["ctx"] = launch_context(p, headless=False)
            holder["page"] = holder["ctx"].new_page()
            holder["seen"], holder["diag"] = [], []
            install_hook(holder["page"], holder["seen"], holder["diag"])
            try:
                holder["page"].goto(
                    "https://www.xiaoe-tech.com/", wait_until="domcontentloaded", timeout=60000
                )
            except Exception:
                pass
            if announce:
                log("  ✓ 浏览器已重新打开，登录态已恢复。")

        def ensure_alive():
            """确保浏览器可用；不可用则自动重连。返回是否刚刚重连过。"""
            if is_page_alive(holder["page"]):
                return False
            log("\n! 检测到浏览器已断开，正在自动重连（无需重启脚本）...")
            open_browser(announce=True)
            return True

        open_browser()

        log("\n" + "=" * 56)
        log("  浏览器已打开，请先在里面登录你的小鹅通账号。")
        log("  登录好后，把课程视频页的网址粘贴到下面即可下载。")
        log("  可以连续粘贴多个网址；浏览器全程不会关闭。")
        log("  如果浏览器意外断开，脚本会自动重连，你不用管。")
        log("  全部弄好后，输入 q 回车退出。")
        log("=" * 56)

        while True:
            try:
                raw = input("\n>>> 粘贴课程网址（输入 q 退出）: ").strip()
            except EOFError:
                log("\n输入已结束，退出。")
                break
            if raw.lower() in ("q", "quit", "exit", "退出"):
                log("退出。浏览器现在可以关闭了。")
                break
            if not raw:
                continue

            # 支持一次粘贴多个网址（空格/逗号/换行分隔）
            urls = [u for u in re.split(r"[\s,，]+", raw) if u.startswith("http")]
            if not urls:
                log("没识别到 http 开头的网址，请重新粘贴。")
                continue

            for url in urls:
                # 每个网址最多尝试 2 次：第 1 次失败若是浏览器断了，重连后再试 1 次
                for attempt in range(2):
                    ensure_alive()
                    log(f"\n>>> 正在打开: {url}")
                    holder["seen"].clear()
                    holder["diag"].clear()
                    page = holder["page"]
                    try:
                        page.goto(url, wait_until="domcontentloaded", timeout=60000)
                        log(">>> 页面已打开，等待视频加载并尝试点击播放 ...")
                        page.wait_for_timeout(8000)
                        if try_click_play(page):
                            page.wait_for_timeout(8000)
                        title = page.title() or ""
                        for r in holder["seen"]:
                            if not r["title"]:
                                r["title"] = title
                        page.wait_for_timeout(3000)
                        break  # 成功
                    except Exception as e:
                        msg = str(e)
                        if "closed" in msg.lower() and attempt == 0:
                            log("  ! 浏览器在操作中断开，正在重连后重试本条 ...")
                            ensure_alive()
                            continue
                        log(f"  ! 打开页面失败: {msg}")
                        break

                records = dedup_and_sort(holder["seen"])
                if not records:
                    log("\n没抓到 m3u8 / 音频。排查提示：")
                    if holder["diag"]:
                        log("  页面发出过的媒体相关请求（说明走的是哪种格式）：")
                        for u in holder["diag"][:15]:
                            log(f"    - {u[:170]}")
                    else:
                        log("  页面连媒体请求都没发：多半是登录态失效（这个商品需要重新扫码），")
                        log("  或播放根本没开始。请在浏览器里手动点一下播放再试。")
                    continue

                # 累积写入，方便断点续传与复查
                CAPTURE_JSON.write_text(
                    json.dumps(records, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                log(f"\n>>> 捕获 {len(records)} 条 m3u8，开始下载 ...")
                do_download(records)

            log("\n>>> 本节处理完毕，浏览器仍开着，可继续粘贴下一个网址。")

        if holder["ctx"] is not None:
            try:
                export_cookies(holder["ctx"])
            except Exception:
                pass
            try:
                holder["ctx"].close()
            except Exception:
                pass


def load_urls(arg):
    if not arg:
        return []
    path = Path(arg)
    if path.exists():
        return [
            line.strip()
            for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        ]
    return [u.strip() for u in re.split(r"[,\n]+", arg) if u.strip()]


def main():
    ap = argparse.ArgumentParser(description="小鹅通课程视频下载器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("login", help="打开浏览器完成登录并保存会话")
    sub.add_parser("guided", help="引导模式：浏览器保持打开，登录并粘贴网址后抓取+下载")

    c = sub.add_parser("capture", help="抓取 m3u8 地址（不下载）")
    c.add_argument("--urls", help="URL 列表文件或逗号分隔的 URL")
    c.add_argument("--headless", action="store_true")
    c.add_argument("--wait", type=int, default=10)
    c.add_argument("--show", action="store_true", help="打印抓取到的地址")

    d = sub.add_parser("download", help="从 captured.json 下载")
    d.add_argument("--limit", type=int, default=0)

    r = sub.add_parser("run", help="抓取并下载")
    r.add_argument("--urls", required=True)
    r.add_argument("--headless", action="store_true")
    r.add_argument("--wait", type=int, default=10)

    args = ap.parse_args()

    if args.cmd == "login":
        do_login()
    elif args.cmd == "guided":
        do_guided()
    elif args.cmd == "capture":
        urls = load_urls(args.urls)
        if not urls:
            ap.error("请用 --urls 提供 URL 列表文件或 URL")
        recs = do_capture(urls, headless=args.headless, wait=args.wait)
        if args.show:
            for i, x in enumerate(recs, 1):
                log(f"{i}. {'[HD] ' if x['is_hd'] else ''}{x['url']}")
    elif args.cmd == "download":
        do_download(limit=args.limit)
    elif args.cmd == "run":
        urls = load_urls(args.urls)
        if not urls:
            ap.error("请用 --urls 提供 URL 列表文件或 URL")
        recs = do_capture(urls, headless=args.headless, wait=args.wait)
        if recs:
            do_download(recs)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("\n已中断")
        sys.exit(0)
