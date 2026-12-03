#!/usr/bin/env python3
"""
小鹅通视频下载器 · 并行加速版（实验性，v2）
==========================================

原理：原版走单条 ffmpeg 流式拉取，速度被源站「每连接限速」卡在 ~5-6x。
实测（2026-12-02）：串行单连接 ~561 KiB/s，6 连接并行 ~3048 KiB/s，
加速比 5.4x —— 源站按连接限速，并行有效。

流程：① 浏览器抓新鲜 m3u8（复用原版会话）→ ② Python 多线程并行 HTTP
直取全部分片（AES 加密态落盘，支持断点续传）→ ③ 生成指向本地分片/key
的清单 → ④ ffmpeg 只做本地解密 + 无损封装 mp4。
注意：不用 yt-dlp 下分片（它把本地子清单误判为主清单）、不用 ffmpeg 走
网络（crypto 协议嵌套 https 会丢失自定义 headers）——HTTP 与解密彻底分离。

复用原版 xet_downloader.py 的登录会话 / 抓取 / 命名逻辑（只 import，不修改）。

用法
----
  # 1) 先测并行是否有用（约 1 分钟，给出加速比结论）:
  python3 xet_parallel.py test "课程视频页URL"

  # 2) 并行下载（默认 8 个连接）:
  python3 xet_parallel.py download "课程视频页URL"

  # 3) 冒烟测试：只下前 60 个分片验证全流程:
  python3 xet_parallel.py download "URL" --max-fragments 60

  # 可选: --workers 12（并行连接数，默认 8）
"""

import argparse
import json
import math
import re
import shutil
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent   # 脚本所在目录，用于找同目录模块
sys.path.insert(0, str(SCRIPT_DIR))
import xet_downloader as xd  # noqa: E402  只复用，不修改

# 数据目录与 xet_downloader 保持一致（都读 XET_DATA_DIR）
BASE = xd.BASE
WORK = BASE / "parallel_work"
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/159.0.0.0 Safari/537.36"
)


def log(msg):
    print(msg, flush=True)


def resolve_ffmpeg():
    cmd = shutil.which("ffmpeg")
    if not cmd:
        try:
            import imageio_ffmpeg

            cmd = imageio_ffmpeg.get_ffmpeg_exe()
        except Exception:
            cmd = None
    if not cmd:
        log("! 找不到 ffmpeg，请先: uv pip install imageio-ffmpeg")
        sys.exit(1)
    return cmd


def is_placeholder_title(t):
    """判断是否是浏览器的占位标题（页面还没加载完时的 Loading <网址>）。"""
    if not t:
        return True
    low = t.strip().lower()
    return (
        low.startswith("loading")
        or low.startswith("正在加载")
        or "http://" in low
        or "https://" in low
        or len(t.strip()) < 2
    )


def extract_real_title(page, url="", max_wait=12):
    """等待并提取课程真实标题。

    课程页是 SPA，domcontentloaded 时 page.title() 常是占位的 'Loading <网址>'。
    这里轮询等待真实标题，再从 DOM / og:title 兜底，最后才用视频 ID。
    """
    title = ""
    deadline = time.time() + max_wait
    while time.time() < deadline:
        try:
            t = (page.title() or "").strip()
        except Exception:
            t = ""
        if not is_placeholder_title(t):
            title = t
            break
        page.wait_for_timeout(1000)

    # DOM 兜底：从常见课程标题元素/og:title 里找
    if is_placeholder_title(title):
        for js in [
            "() => document.querySelector('h1')?.innerText?.trim() || ''",
            "() => document.querySelector('meta[property=\"og:title\"]')?.content?.trim() || ''",
            "() => document.querySelector('[class*=\"course-title\"],[class*=\"course-name\"],[class*=\"lesson-title\"]')?.innerText?.trim() || ''",
        ]:
            try:
                t = (page.evaluate(js) or "").strip()
                if not is_placeholder_title(t):
                    title = t
                    break
            except Exception:
                pass

    # 最后兜底：视频 ID（绝不再用 Loading <网址> 当文件名）
    if is_placeholder_title(title):
        vid = xd.extract_id(url)
        title = f"课程视频 {vid}" if vid else "未命名课程"
        log(f"  ! 未取到真实标题，暂用: {title}")
    return title


def capture_fresh(course_url):
    """用原版的无头抓取拿一条新鲜的（带签名）高清 m3u8 + 标题 + cookies。"""
    seen, diag = [], []
    with xd.sync_playwright() as p:
        ctx = xd.launch_context(p, headless=True)
        page = ctx.new_page()
        xd.install_hook(page, seen, diag)
        page.goto(course_url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(8000)
        if xd.try_click_play(page):
            page.wait_for_timeout(8000)
        title = extract_real_title(page, course_url)
        for r in seen:
            # 强制覆盖占位标题（原来只填空，Loading 文本会残留）
            if is_placeholder_title(r["title"]):
                r["title"] = title
        cookies = ctx.cookies()
        ctx.close()

    recs = xd.dedup_and_sort(seen)
    if not recs:
        log("! 没抓到 m3u8/音频（可能未登录或播放未触发）。先运行原版 login/guided 确认。")
        sys.exit(1)
    best = recs[0]
    log(f"✓ 抓到高清 m3u8（标题: {best['title'][:40]}）")
    return best, cookies


def http_get(url, referer, cookie_header, timeout=30, extra_headers=None):
    headers = {
        "User-Agent": UA,
        "Referer": referer,
        **({"Cookie": cookie_header} if cookie_header else {}),
    }
    if extra_headers:
        # 直播回放的分片会校验 Referer/Origin/X-*，把浏览器实发的头带过去
        headers.update(extra_headers)
    req = urllib.request.Request(url, headers=headers)
    return urllib.request.urlopen(req, timeout=timeout).read()


def clean_seg_headers(h):
    """复用浏览器请求头，但去掉会导致二次请求失败的 hop-by-hop / 条件头。"""
    drop = {
        "range", "accept-encoding", "content-length", "connection", "host",
        "if-none-match", "if-modified-since", "if-range", "te", "trailer",
        "sec-fetch-mode", "sec-fetch-site", "sec-fetch-dest", "sec-fetch-user",
    }
    return {k: v for k, v in (h or {}).items() if k.lower() not in drop}


def parse_media_playlist(body_text, base_url):
    """解析媒体清单，返回 (key_line 绝对化或 None, [(duration, 绝对分片URL), ...])。"""
    lines = body_text.splitlines()
    key_line = None
    frags = []
    pending = None
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        if ln.startswith("#EXT-X-KEY") and key_line is None:
            m = re.search(r'URI="([^"]+)"', ln)
            if m:
                abs_uri = urllib.parse.urljoin(base_url, m.group(1))
                key_line = ln.replace(m.group(1), abs_uri)
        elif ln.startswith("#EXTINF"):
            m = re.search(r":([\d.]+)", ln)
            pending = float(m.group(1)) if m else 0.0
        elif not ln.startswith("#"):
            frags.append((pending or 0.0, urllib.parse.urljoin(base_url, ln)))
            pending = None
    return key_line, frags


def get_media_playlist(m3u8_url, referer, cookie_header, extra_headers=None):
    """取媒体清单；若给的是主清单则选最高带宽的子清单。"""
    body = http_get(m3u8_url, referer, cookie_header, extra_headers=extra_headers).decode("utf-8", "ignore")
    if "#EXT-X-STREAM-INF" in body:
        best_bw, best_uri = -1, None
        prev = None
        for ln in body.splitlines():
            ln = ln.strip()
            if ln.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", ln)
                prev = int(m.group(1)) if m else 0
            elif ln and not ln.startswith("#") and prev is not None:
                if prev >= best_bw:
                    best_bw, best_uri = prev, ln
                prev = None
        if best_uri:
            child = urllib.parse.urljoin(m3u8_url, best_uri)
            log(f"  主清单 → 选最高带宽子清单 ({best_bw//1000}kbps)")
            return get_media_playlist(child, referer, cookie_header, extra_headers=extra_headers)
    return body


def cookie_header_from(cookies):
    return "; ".join(f"{c['name']}={c['value']}" for c in cookies if c.get("value"))


# ---------------------------------------------------------------- 基准测试

def cmd_test(args):
    rec, cookies = capture_fresh(args.url)
    origin = urllib.parse.urljoin(rec["page"], "/")
    ch = cookie_header_from(cookies)
    m3u8_url = rec["url"]

    log("\n[1/3] 拉取播放清单 ...")
    body = get_media_playlist(m3u8_url, origin, ch)
    _, frags = parse_media_playlist(body, m3u8_url)
    log(f"  共 {len(frags)} 个分片，取前 {args.n} 个测速")

    sample = [u for _, u in frags[: args.n]]

    def fetch(u):
        return len(http_get(u, origin, ch))

    log("[2/3] 串行测速（1 个连接）...")
    t0 = time.time()
    b1 = sum(fetch(u) for u in sample[: 10])
    t1 = time.time() - t0
    seq_bps = b1 / t1
    log(f"  {b1/1024:.0f} KiB / {t1:.1f}s = {seq_bps/1024:.0f} KiB/s")

    log(f"[3/3] 并行测速（{args.workers} 个连接）...")
    t0 = time.time()
    with ThreadPoolExecutor(args.workers) as ex:
        b2 = sum(ex.map(fetch, sample))
    t2 = time.time() - t0
    par_bps = b2 / t2
    per_conn = par_bps / args.workers
    ratio = par_bps / seq_bps if seq_bps else 0

    log(f"  {b2/1024:.0f} KiB / {t2:.1f}s = {par_bps/1024:.0f} KiB/s "
        f"（每连接 {per_conn/1024:.0f} KiB/s）")

    log("\n" + "=" * 52)
    if ratio >= 2.5:
        verdict = f"✓ 加速比 {ratio:.1f}x —— 并行有效，值得做！"
    elif ratio >= 1.5:
        verdict = f"△ 加速比 {ratio:.1f}x —— 有收益但有限，可以做"
    else:
        verdict = f"✗ 加速比仅 {ratio:.1f}x —— 源站按账号限总带宽，并行无效"
    log(verdict)
    log("=" * 52)
    return 0


# ---------------------------------------------------------------- 并行下载

def direct_audio_download(rec, cookies, name_prefix="001"):
    """音频直链（mp3/m4a/aac 等）单流下载，落盘到 downloads/。"""
    ch = cookie_header_from(cookies)
    url = rec["url"]
    origin = urllib.parse.urljoin(rec["page"], "/")
    title = xd.sanitize(rec["title"]) or "audio"
    ext = url.lower().split("?")[0].rsplit(".", 1)[-1] or "mp3"
    if not xd.DOWNLOAD_DIR.exists():
        xd.DOWNLOAD_DIR.mkdir()
    final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}.{ext}"
    i = 2
    while final.exists():
        final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}_{i}.{ext}"
        i += 1
    log(f"\n[音频直链] 单流下载 {ext.upper()} ...")
    t0 = time.time()
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Referer": origin,
            **({"Cookie": ch} if ch else {}),
        },
    )
    n = 0
    with urllib.request.urlopen(req, timeout=60) as resp, open(final, "wb") as f:
        while True:
            chunk = resp.read(1024 * 256)
            if not chunk:
                break
            f.write(chunk)
            n += len(chunk)
    log(f"✓ 完成: {final}  ({n/1024/1024:.1f} MiB, 耗时 {time.time()-t0:.1f}s)")
    return str(final)


def range_download(rec, cookies, args, name_prefix="001"):
    """直播回放专用：播放器按字节区间请求一个完整 TS 文件，这里并行按区间整文件拉取。

    小鹅通直播回放的 m3u8 是 [xiaoe] 混淆串，但浏览器实际发出的是
    `playlist.f3_0.ts?start=...&end=...` 这种字节区间请求。
    实测该文件支持标准 HTTP Range，且是未加密的标准 MPEG-TS，
    所以直接 8MiB 一段并行拉完、顺序拼接、ffmpeg 无损封装 MP4 即可。
    """
    import urllib.error

    url = rec["url"]
    headers = clean_seg_headers(rec.get("seg_headers"))
    headers.setdefault("User-Agent", UA)
    if rec.get("page"):
        headers.setdefault("Referer", urllib.parse.urljoin(rec["page"], "/"))

    log("\n[直播回放] 按字节区间直取 TS 文件 ...")
    try:
        req = urllib.request.Request(url, headers={**headers, "Range": "bytes=0-0"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            cr = resp.headers.get("Content-Range", "")
            if cr and "/" in cr:
                total = int(cr.rsplit("/", 1)[1])
            else:
                total = int(resp.headers.get("Content-Length", "0"))
    except Exception as e:
        log(f"! 无法取得 TS 文件总大小: {e}")
        return 1
    if total <= 0:
        log("! TS 文件总大小为 0，放弃")
        return 1
    log(f"  文件总大小 {total/1048576:.0f} MiB")

    chunk_size = 8 * 1024 * 1024
    chunks = []
    for i, start in enumerate(range(0, total, chunk_size)):
        end = min(start + chunk_size, total) - 1
        chunks.append((i, start, end))

    course_key = xd.extract_id(rec["page"]) or xd.sanitize(rec["title"])[:30] or "course"
    work = WORK / course_key
    chunk_dir = work / "ts_chunks"
    chunk_dir.mkdir(parents=True, exist_ok=True)

    def fetch_chunk(item):
        i, start, end = item
        dest = chunk_dir / f"chunk_{i:05d}.bin"
        want = end - start + 1
        if dest.exists() and dest.stat().st_size == want:
            return i, 0, None
        try:
            req = urllib.request.Request(url, headers={**headers, "Range": f"bytes={start}-{end}"})
            data = urllib.request.urlopen(req, timeout=120).read()
            if len(data) != want:
                return i, 0, f"长度不符 {len(data)} != {want}"
            dest.write_bytes(data)
            return i, len(data), None
        except Exception as e:
            try:
                if dest.exists():
                    dest.unlink()
            except Exception:
                pass
            return i, 0, f"{type(e).__name__}: {e}"

    workers = max(2, args.workers)
    log(f"  并行拉取 {len(chunks)} 个区间（{workers} 连接）...")
    t0 = time.time()
    fails = []
    for round_no in (1, 2):
        todo = chunks if round_no == 1 else [chunks[i] for i in fails]
        if round_no == 2:
            if not fails:
                break
            log(f"  第 1 轮有 {len(fails)} 段失败，重试 ...")
        fails = []
        got = skipped = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for idx, size, err in ex.map(fetch_chunk, todo):
                if err:
                    fails.append(idx)
                    log(f"  ! 区间 {idx} 失败: {err}")
                elif size == 0:
                    skipped += 1
                else:
                    got += 1
        if not fails:
            break
    if fails:
        log(f"! {len(fails)} 个区间两次尝试均失败，重跑可续传")
        return 1
    log(f"  区间下载完成: 新取 {got} 段 / 续传跳过 {skipped} 段，"
        f"耗时 {(time.time()-t0)/60:.1f} 分钟")

    ts_path = work / "video.ts"
    if not ts_path.exists() or ts_path.stat().st_size != total:
        log("  顺序拼接为完整 TS ...")
        with ts_path.open("wb") as out:
            for i, _, _ in chunks:
                out.write((chunk_dir / f"chunk_{i:05d}.bin").read_bytes())

    title = xd.sanitize(rec["title"])[:60] or xd.extract_id(rec["page"])
    if not xd.DOWNLOAD_DIR.exists():
        xd.DOWNLOAD_DIR.mkdir()
    final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}.mp4"
    if final.exists():
        final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}_parallel.mp4"

    log("  ffmpeg 无损封装为 mp4 ...")
    ffmpeg = resolve_ffmpeg()
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-i", str(ts_path), "-c", "copy", "-bsf:a", "aac_adtstoasc",
        "-movflags", "+faststart", str(final),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        cmd = [c for c in cmd if c != "-bsf:a" and c != "aac_adtstoasc"]
        res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log("! 封装失败:\n" + (res.stderr or "")[-1200:])
        return 1
    log(f"\n✓ 完成: {final}  ({final.stat().st_size/1048576:.0f} MiB)")
    if not args.keep_work:
        try:
            subprocess.run(
                ["osascript", "-e",
                 f'tell application "Finder" to delete (POSIX file "{work}" as alias)'],
                capture_output=True, text=True, timeout=30,
            )
        except Exception:
            pass
    return 0


def segment_list_download(rec, cookies, args, name_prefix="001"):
    """直播回放的另一种形式：编号 TS 分片（文件名里带随机串，无法推算，只能用抓到的列表）。"""
    urls = list(dict.fromkeys(rec.get("segments") or []))
    if not urls:
        log("! 编号 TS 分片列表为空")
        return 1

    def seg_index(u):
        m = re.search(r"_(\d+)\.ts(?:[?#]|$)", u)
        return int(m.group(1)) if m else 0
    urls.sort(key=seg_index)

    headers = clean_seg_headers(rec.get("seg_headers"))
    headers.setdefault("User-Agent", UA)
    origin = urllib.parse.urljoin(rec["page"], "/") if rec.get("page") else ""
    if origin:
        headers.setdefault("Referer", origin)
    ch = cookie_header_from(cookies)

    log(f"\n[直播回放] 编号 TS 分片，共 {len(urls)} 个（{urls[0][:100]}）")
    course_key = xd.extract_id(rec["page"]) or xd.sanitize(rec["title"])[:30] or "course"
    work = WORK / course_key
    seg_dir = work / "ts_segments"
    seg_dir.mkdir(parents=True, exist_ok=True)

    def fetch_one(pair):
        i, u = pair
        dest = seg_dir / f"seg_{i:06d}.ts"
        if dest.exists() and dest.stat().st_size > 0:
            return i, 0, None
        try:
            data = http_get(u, origin, ch, timeout=90, extra_headers=headers)
            dest.write_bytes(data)
            return i, len(data), None
        except Exception as e:
            try:
                if dest.exists():
                    dest.unlink()
            except Exception:
                pass
            return i, 0, f"{type(e).__name__}: {e}"

    items = list(enumerate(urls))
    t0 = time.time()
    fails = []
    for round_no in (1, 2):
        todo = items if round_no == 1 else [items[i] for i in fails]
        if round_no == 2:
            if not fails:
                break
            log(f"  第 1 轮有 {len(fails)} 片失败，重试 ...")
        fails = []
        got = skipped = 0
        with ThreadPoolExecutor(max_workers=max(2, args.workers)) as ex:
            for idx, size, err in ex.map(fetch_one, todo):
                if err:
                    fails.append(idx)
                    log(f"  ! seg_{idx:06d} 失败: {err}")
                elif size == 0:
                    skipped += 1
                else:
                    got += 1
        if not fails:
            break
    if fails:
        log(f"! {len(fails)} 个分片两次尝试均失败，重跑可续传")
        return 1
    log(f"  分片下载完成: 新取 {got} / 跳过 {skipped}，耗时 {(time.time()-t0)/60:.1f} 分钟")

    ts_path = work / "video.ts"
    log("  顺序拼接为完整 TS ...")
    with ts_path.open("wb") as out:
        for i in range(len(urls)):
            out.write((seg_dir / f"seg_{i:06d}.ts").read_bytes())

    title = xd.sanitize(rec["title"])[:60] or xd.extract_id(rec["page"])
    if not xd.DOWNLOAD_DIR.exists():
        xd.DOWNLOAD_DIR.mkdir()
    final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}.mp4"
    if final.exists():
        final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}_parallel.mp4"
    log("  ffmpeg 无损封装为 mp4 ...")
    ffmpeg = resolve_ffmpeg()
    cmd = [ffmpeg, "-y", "-hide_banner", "-loglevel", "error", "-i", str(ts_path),
           "-c", "copy", "-bsf:a", "aac_adtstoasc", "-movflags", "+faststart", str(final)]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        cmd = [c for c in cmd if c not in ("-bsf:a", "aac_adtstoasc")]
        res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log("! 封装失败:\n" + (res.stderr or "")[-1200:])
        return 1
    log(f"\n✓ 完成: {final}  ({final.stat().st_size/1048576:.0f} MiB)")
    if not args.keep_work:
        try:
            subprocess.run(
                ["osascript", "-e",
                 f'tell application "Finder" to delete (POSIX file "{work}" as alias)'],
                capture_output=True, text=True, timeout=30,
            )
        except Exception:
            pass
    return 0


def parallel_download(rec, cookies, args, name_prefix="001"):
    """对一条已抓到的 m3u8 记录执行并行下载。rec/cookies 由抓取阶段提供。

    name_prefix：文件名前缀。单集下载用默认 "001"；批量下载传入真实序号（如 "03"），
    否则每一节都会被命名成 001_ 互相覆盖，进度也无法按序号识别。
    """
    # 直播回放：抓到的是播放器按字节区间请求 TS 的痕迹，走专用整文件直取
    if rec.get("kind") == "ts-range":
        return range_download(rec, cookies, args, name_prefix)
    if rec.get("kind") == "ts-list":
        return segment_list_download(rec, cookies, args, name_prefix)

    # 音频直链课程：不走 HLS 流程，直接单流下载
    low_url = rec["url"].lower().split("?")[0]
    if rec.get("kind", "").startswith("audio-") or low_url.endswith(
        (".mp3", ".m4a", ".aac", ".wav", ".mka")
    ):
        return direct_audio_download(rec, cookies, name_prefix)
    origin = urllib.parse.urljoin(rec["page"], "/")
    ch = cookie_header_from(cookies)
    m3u8_url = rec["url"]
    ffmpeg = resolve_ffmpeg()

    log("\n[1/5] 拉取播放清单 ...")
    seg_headers = clean_seg_headers(rec.get("seg_headers"))
    body = rec.get("playlist_body") or ""
    if body:
        log("  (使用浏览器解密出的真实播放清单)")
        if "#EXT-X-STREAM-INF" in body:
            best_bw, best_uri, prev = -1, None, None
            for ln in body.splitlines():
                ln = ln.strip()
                if ln.startswith("#EXT-X-STREAM-INF"):
                    m = re.search(r"BANDWIDTH=(\d+)", ln)
                    prev = int(m.group(1)) if m else 0
                elif ln and not ln.startswith("#") and prev is not None:
                    if prev >= best_bw:
                        best_bw, best_uri = prev, ln
                    prev = None
            if best_uri:
                child = urllib.parse.urljoin(rec.get("seg_base") or m3u8_url, best_uri)
                log(f"  主清单 → 选最高带宽子清单 ({best_bw//1000}kbps)")
                body = get_media_playlist(child, origin, ch, extra_headers=seg_headers)
    else:
        body = get_media_playlist(m3u8_url, origin, ch)
    base_for_seg = rec.get("seg_base") or m3u8_url
    key_line, frags = parse_media_playlist(body, base_for_seg)
    if args.max_fragments:
        frags = frags[: args.max_fragments]
    n = len(frags)
    total_sec = sum(d for d, _ in frags)
    log(f"  {n} 个分片 / {int(total_sec//60)} 分钟内容")

    # 工作目录按课程 ID 分开：同课程重跑可续传，互不污染，无需预先删除
    course_key = xd.extract_id(rec["page"]) or xd.sanitize(rec["title"])[:30] or "course"
    WORK.mkdir(parents=True, exist_ok=True)
    work = WORK / course_key

    # 预取 AES 解密 key 存本地（只请求一次；ffmpeg 直接打开远程 key 会报错）
    if key_line:
        m = re.search(r'URI="([^"]+)"', key_line)
        key_data = http_get(m.group(1), origin, ch, extra_headers=seg_headers)
        if len(key_data) != 16:
            log(f"! AES key 异常: 拿到 {len(key_data)} 字节（应为 16）。响应前 120 字节:")
            log("  " + key_data[:120].decode("utf-8", "ignore"))
            return 1
        key_file = work / "key.bin"
        key_file.parent.mkdir(parents=True, exist_ok=True)
        key_file.write_bytes(key_data)
        key_line = key_line.replace(m.group(1), str(key_file.resolve()))
        log("  ✓ AES key 已预取到本地（16 字节）")

    # [2/5] 多线程并行 HTTP 直取全部分片（已存在且非空的分片自动跳过 = 断点续传）
    seg_dir = work / "segs"
    seg_dir.mkdir(parents=True, exist_ok=True)
    workers = max(2, args.workers)

    def fetch_one(item):
        idx, u = item
        dest = seg_dir / f"seg_{idx:06d}.ts"
        if dest.exists() and dest.stat().st_size > 0:
            return idx, 0, None
        try:
            data = http_get(u, origin, ch, timeout=60, extra_headers=seg_headers)
            dest.write_bytes(data)
            return idx, len(data), None
        except Exception as e:
            try:
                if dest.exists():
                    dest.unlink()
            except Exception:
                pass
            return idx, 0, f"{type(e).__name__}: {e}"

    log(f"[2/5] 并行下载 {n} 个分片（{workers} 个连接，已完成的不重下）...")
    items = list(enumerate(u for _, u in frags))
    t0 = time.time()
    got = skipped = 0
    fails = []
    for round_no in (1, 2):  # 失败分片第二轮重试一次
        todo = items if round_no == 1 else [items[i] for i in fails]
        if round_no == 2 and not fails:
            break
        if round_no == 2:
            log(f"  第 1 轮有 {len(fails)} 片失败，重试 ...")
            fails = []
        fails = []
        done_ct = 0
        with ThreadPoolExecutor(max_workers=workers) as ex:
            for idx, size, err in ex.map(fetch_one, todo):
                done_ct += 1
                if err:
                    fails.append(idx)
                    log(f"  ! seg_{idx:06d} 失败: {err}")
                elif size == 0:
                    skipped += 1
                else:
                    got += 1
                if done_ct % 200 == 0:
                    log(f"  ... {done_ct}/{len(todo)}")
        if not fails:
            break
    dt = time.time() - t0
    if fails:
        log(f"! {len(fails)} 个分片两次尝试均失败（如 {fails[:5]}）。"
            f"可直接重跑本命令续传（已完成的分片不会重下）。")
        return 1
    total_mb = sum(p.stat().st_size for p in seg_dir.glob("seg_*.ts")) / 1048576
    log(f"  下载完成: 新取 {got} 片 / 续传跳过 {skipped} 片，"
        f"共 {total_mb:.0f} MiB，耗时 {dt/60:.1f} 分钟"
        f"（吞吐 {total_mb*1024/max(dt,0.001):.0f} KiB/s）")

    # [3/5] 生成本地清单（指向本地分片与本地 key）
    local_pl = work / "local.m3u8"
    lines = [
        "#EXTM3U",
        "#EXT-X-VERSION:3",
        f"#EXT-X-TARGETDURATION:{math.ceil(max(d for d, _ in frags))}",
        "#EXT-X-MEDIA-SEQUENCE:0",
    ]
    if key_line:
        lines.append(key_line)
    for idx, (d, _) in enumerate(frags):
        lines.append(f"#EXTINF:{d:.3f},")
        lines.append(str((seg_dir / f"seg_{idx:06d}.ts").resolve()))
    lines.append("#EXT-X-ENDLIST")
    local_pl.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # [4/5] ffmpeg 本地解密 + 无损封装为 mp4
    log("[4/5] ffmpeg 解密并封装为 mp4 ...")
    title = xd.sanitize(rec["title"])[:60] or xd.extract_id(rec["page"])
    if not xd.DOWNLOAD_DIR.exists():
        xd.DOWNLOAD_DIR.mkdir()
    final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}.mp4"
    if final.exists():
        final = xd.DOWNLOAD_DIR / f"{name_prefix}_{title}_parallel.mp4"
    cmd = [
        ffmpeg, "-y", "-hide_banner", "-loglevel", "error",
        "-protocol_whitelist", "file,crypto",
        "-allowed_extensions", "ALL",
        "-i", str(local_pl),
        "-c", "copy", "-movflags", "+faststart", str(final),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        # TS→MP4 时 AAC 需要码流过滤，自动补一次
        cmd = [c for c in cmd]
        cmd[cmd.index("-c") + 2] = "copy"
        cmd += ["-bsf:a", "aac_adtstoasc"]
        res = subprocess.run(cmd, capture_output=True, text=True)
    if res.returncode != 0:
        log("! 解密/封装失败:\n" + (res.stderr or "")[-1500:])
        return 1

    # [5/5] 收尾：临时文件移入废纸篓（可恢复；沙箱拦截批量硬删除，故不走 rm）
    log(f"\n✓ 完成: {final}  ({final.stat().st_size/1048576:.0f} MiB, 下载耗时 {dt/60:.1f} 分钟)")
    if not args.keep_work:
        try:
            res = subprocess.run(
                ["osascript", "-e",
                 f'tell application "Finder" to delete (POSIX file "{work}" as alias)'],
                capture_output=True, text=True, timeout=30,
            )
            if res.returncode == 0:
                log("  （临时分片已移入废纸篓）")
            else:
                log(f"  （临时分片保留在 {work}，可手动清理）")
        except Exception:
            log(f"  （临时分片保留在 {work}，可手动清理）")
    return 0


def cmd_download(args):
    """无界面抓取 + 并行下载（适合已登录、直接给链接的场景）。"""
    rec, cookies = capture_fresh(args.url)
    return parallel_download(rec, cookies, args)


def run_column_batch(page, ctx, url, args, seen_holder):
    """粘贴的是目录页（column/ecourse）：抓清单 → 用户确认 → 自动逐节下载。

    复用 xet_column 的核心函数（scroll_all / grab_one / progress），但直接跑在
    guided 模式已打开的浏览器会话里，无需重新登录。

    seen_holder 必须传 guided 里 install_hook 装好的那个列表（holder["seen"]），
    否则 grab_one 读到空列表会误判「没抓到媒体」——新装一个空列表是无效的空转。
    """
    import xet_column as xcol  # 惰性导入：xet_column 顶层 import 了本模块，避免循环依赖

    # 同时把日志写到文件：终端窗口一关就看不到，排查"哪节为什么没下到"全靠它。
    _logf = xd.BASE / "batch_run.log"
    def log(msg):
        globals()["log"](msg)
        try:
            with _logf.open("a", encoding="utf-8") as f:
                f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
        except Exception:
            pass

    is_ecourse = "/ecourse/" in url
    log(">>> 检测到课程目录页，自动进入批量模式 ..." if is_ecourse else ">>> 检测到专栏目录页，自动进入批量模式 ...")
    try:
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
    except Exception as e:
        log(f"  ! 打开目录页失败: {e}")
        return

    # 卡片选择器：专栏是 .content-box；ecourse 是「章节(chapter) > 小节」两级结构，
    # 小节条目在 catalog/item 一类容器里。**绝不能把 [class*='chapter'] 当卡片**——
    # 它是章节容器，innerText 是「开班仪式(1小节)」这种标题，会把 2 个章节误当小节。
    # 顺序很重要：页面刚打开时底部导航也会命中 [class*='section'] [class*='item']，
    # 曾因此把「店铺/分享」当成小节，清单从 9 条变成 13 条。
    # 这里用日志里确认过的真实 DOM：小节是 #catalogue_scroll_item.sections_list_item。
    CARD_SELS = (["#catalogue_scroll_item", ".sections_list_item",
                  "[class*='catalog'] [class*='item']"]
                 if is_ecourse else
                 [".content-box", "[class*='catalog'] [class*='item']", "[class*='lesson']"])

    def expand_chapters():
        """展开 ecourse 里折叠的章节。

        踩过的坑：早期版本要求章节文本里出现「(8小节)」这种带括号的写法才点击，
        但真实 DOM 常常是「神经心理学概论」+「8小节」两个节点拼起来的，括号根本不出现，
        于是一个章节都展不开、只看到默认展开的第一章 → 清单里只剩 1 条。
        现在放宽：文本里只要有「N小节/N节/N课时/N讲/N个内容」就算章节头；
        已展开的靠「是否存在 01. 这样的节目录行」判断，避免把展开的又点回去。
        """
        try:
            n = page.evaluate(
                """() => {
                    let clicked = 0;
                    const countRe = /\\d+\\s*(小节|节|课时|讲|个内容|个视频)/;
                    const lessonRe = /^(?:\\d+[.、]|第\\s*\\d+\\s*(?:节|课|讲))/;
                    document.querySelectorAll(
                        '[class*="chapter"], [class*="section"], [class*="catalog"], [class*="dir"], [class*="menu"]'
                    ).forEach(el => {
                        // aria-label 明确写着"收起"说明已经展开，点了反而会收回去
                        if (/收起|collapse/i.test(el.getAttribute('aria-label') || '')) return;
                        if (el.__xetClicked) return;          // 同一轮内别重复点
                        const raw = el.innerText || '';
                        const t = raw.replace(/\\s+/g, ' ').trim();
                        if (!t || t.length > 300) return;
                        if (!countRe.test(t)) return;
                        const lines = raw.split('\\n').map(s => s.trim()).filter(Boolean);
                        if (lines.some(l => lessonRe.test(l))) return;  // 已展开，点了会收起
                        // 点最内层那个"标题"节点，避免点到大容器没反应
                        let target = el;
                        el.querySelectorAll('*').forEach(k => {
                            const kt = (k.innerText || '').trim();
                            if (kt && kt.length < t.length && kt.length <= 40 && k.childElementCount <= 2) target = k;
                        });
                        el.__xetClicked = true;
                        try { target.click(); clicked++; } catch (e) {}
                    });
                    // 「展开全部 / 查看全部」这类按钮（只扫按钮和少量可疑节点，避免遍历整页 span/div 卡住）
                    document.querySelectorAll('button, a, [class*="expand"], [class*="more"], [class*="unfold"]').forEach(el => {
                        if (el.__xetClicked) return;
                        const t = (el.innerText || '').trim();
                        if (t && t.length <= 8 && /^(展开全部|全部展开|查看全部|展开更多|展开)$/.test(t)) {
                            el.__xetClicked = true;
                            try { el.click(); clicked++; } catch (e) {}
                        }
                    });
                    return clicked;
                }"""
            )
            if n:
                log(f"  (展开 {n} 个折叠章节)")
                page.wait_for_timeout(2000)
        except Exception:
            pass

    def deep_load(sel):
        """把目录彻底加载出来。

        踩过的坑：早期只做 window.scrollTo(0, document.body.scrollHeight)，
        但 ecourse 的目录常在右侧独立的滚动容器里（页面本身不滚），
        window 滚动等于没滚 → 只有首屏那几条被渲染出来。
        现在改成：反复把"最后一张卡片"scrollIntoView，并把它的所有可滚动祖先滚到底。
        """
        last_n, stall = -1, 0
        for i in range(24):
            try:
                n = page.locator(sel).count()
            except Exception:
                n = 0
            if n == last_n:
                stall += 1
                if stall >= 3:
                    break
            else:
                stall = 0
            last_n = n
            try:
                page.evaluate(
                    """(sel) => {
                        const els = document.querySelectorAll(sel);
                        if (!els.length) return;
                        const last = els[els.length - 1];
                        try { last.scrollIntoView({block: 'center'}); } catch (e) {}
                        let p = last.parentElement;
                        while (p) {
                            if (p.scrollHeight > p.clientHeight + 20) p.scrollTop = p.scrollHeight;
                            p = p.parentElement;
                        }
                        window.scrollTo(0, document.body.scrollHeight);
                    }""",
                    sel,
                )
            except Exception:
                pass
            page.wait_for_timeout(1000)
            if is_ecourse and i in (1, 3, 6, 9):
                expand_chapters()
        return last_n

    def dump_catalog(tag):
        """抓不到内容时把目录区 HTML 存下来，方便下次精确定位选择器。"""
        try:
            html = page.evaluate(
                """() => {
                    const els = Array.from(document.querySelectorAll(
                        '[class*="catalog"], [class*="chapter"], [class*="dir"]'
                    )).filter(e => (e.innerText || '').trim().length > 0);
                    if (!els.length) return document.body.outerHTML.slice(0, 400000);
                    let outer = els[0];
                    for (const e of els) { if (e.contains(outer)) outer = e; }
                    return outer.outerHTML.slice(0, 400000);
                }"""
            )
            p = xd.BASE / f"catalog_dump_{tag}.html"
            p.write_text(html, encoding="utf-8")
            log(f"  （已存页面结构 {p.name}，用于排错）")
        except Exception:
            pass

    def locate_card(title):
        """按标题在目录里找对应卡片的 DOM 序号（取"包含该标题的最小元素"，
        避免匹配到包着整章的大容器）。找不到返回 -1。"""
        try:
            return page.evaluate(
                """([sel, title]) => {
                    const norm = s => (s || '').replace(/\\s+/g, '');
                    const want = norm(title);
                    if (!want) return -1;
                    const els = Array.from(document.querySelectorAll(sel));
                    let best = -1, bestLen = 1e9;
                    els.forEach((e, i) => {
                        const t = norm(e.innerText);
                        if (!t || !t.includes(want)) return;
                        if (t.length < bestLen) { bestLen = t.length; best = i; }
                    });
                    return best;
                }""",
                [card_sel, title],
            )
        except Exception:
            return -1

    if is_ecourse:
        expand_chapters()

    min_n = 1 if is_ecourse else 2  # ecourse 单章节可能只有 1 小节
    card_sel = CARD_SELS[0]
    ok = False
    for i in range(150):
        for sel in CARD_SELS:
            try:
                n = page.locator(sel).count()
                if n >= min_n:
                    card_sel = sel
                    log(f"  [{i*2}s] 目录已加载（{sel}，{n} 个）")
                    ok = True
                    break
            except Exception:
                pass
        if ok:
            break
        if is_ecourse and i in (5, 15):   # 10s/30s 还没出来，再试一次展开
            expand_chapters()
        time.sleep(2)
    if not ok:
        log("  ! 等待目录加载超时。请在弹出的浏览器里登录后，重新粘贴目录网址。")
        log("  ! 若是多章节课程，请在浏览器里把每个章节标题点开（让小节显示出来）再重粘。")
        return

    # 展开折叠章节 + 深度滚动（目录可能在自己的滚动容器里，滚 window 无效）
    total = deep_load(card_sel)

    # 兜底：ecourse 若还是只有 1 条，换其它候选选择器各试一遍，取条数最多的
    if is_ecourse and total < 2:
        for sel in CARD_SELS:
            if sel == card_sel:
                continue
            try:
                n = page.locator(sel).count()
            except Exception:
                n = 0
            if n > total:
                log(f"  (换用选择器 {sel}，{n} 个)")
                card_sel, total = sel, n
                total = deep_load(card_sel)
        if total < 2:
            dump_catalog("ecourse")
    # 重新抽取（下滑后可能加载出更多卡片）
    items = page.evaluate(
        """(sel) => {
            const boxes = Array.from(document.querySelectorAll(sel));
            return boxes.map((b, i) => {
                let t = b.querySelector('.content-title, [class*="title"], h3, h4');
                let title = (t ? t.innerText : b.innerText || '').trim().replace(/\\s+/g,' ').slice(0,80);
                let tagEl = b.querySelector('.course-tag, [class*="tag"]');
                let tag = (tagEl ? tagEl.innerText : '').trim();
                return { index: i, title: title, type: tag };
            });
        }""",
        card_sel,
    )
    # 清洗标题 + 剔除章节头噪音（「xxx(8小节)」这种不是小节）
    cleaned = []
    for it in items:
        raw_t = (it.get("title") or "").strip()
        # 章节头判定：以「N小节/N课时/N个内容」结尾，且开头不是「01.」这种小节序号。
        # 早期只认带括号的写法，导致「神经心理学概论 8小节」被当成一个小节混进清单。
        is_head = (re.search(r"\d+\s*(小节|课时|个内容|讲)\s*[)）]?\s*$", raw_t)
                   and not re.match(r"^\d+[\.、]", raw_t))
        t = raw_t
        t = re.split(r"\s*(?:直播|视频|音频)\s*\|", t)[0]       # 去状态尾巴
        t = re.sub(r"\|\s*(?:已学完|支持回放).*$", "", t)        # 兼容状态在前
        t = re.sub(r"^\d+[\.、]\s*", "", t).strip()              # 去开头课程序号（no 已经有）
        # 底部导航/页签兜底：早期一次误把「店铺/分享」混进清单，清单从 9 条变 13 条
        junk_ui = {"店铺", "分享", "详情", "目录", "个人中心", "店铺主页", "关注我们",
                   "店铺信息", "意见反馈", "课程互动", "出座感官", "返回", "首页"}
        if is_head or not t \
                or (is_ecourse and (len(t) <= 3 or t in junk_ui)) \
                or re.fullmatch(r"(已学完|未开始|学习中|未命名|无|直播|视频|音频)", t):
            continue                                            # 章节头/导航/状态词/空标题丢弃
        it["title"] = t
        it["index"] = len(cleaned)                              # 重排序号，保证与卡片位置对齐
        cleaned.append(it)
    if cleaned:
        items = cleaned

    log(f"  下滑加载完成，共 {len(items)} 条")
    if is_ecourse and len(items) < 2:
        log("  ! 只识别到 1 个小节，章节可能没展开。若课程有更多小节，"
            "请在浏览器里点开章节标题（让小节显示出来）后重新粘贴网址。")
        if total < 2:
            dump_catalog("ecourse")

    xcol.LINKS_JSON.write_text(
        json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    # 专栏按 "视频" 标签过滤；ecourse 详情页标签不一定标准，全部当视频试
    if is_ecourse:
        videos = items
        log(f"\n清单共 {len(items)} 条（课程详情页，逐节尝试）:")
    else:
        videos = [it for it in items if it.get("type") == "视频"]
        log(f"\n清单共 {len(items)} 条，其中视频 {len(videos)} 条（图文自动跳过）:")
    for it in videos:
        log(f"  {it['index'] + 1:3d}. {it['title'][:50]}")

    raw = input(
        "\n>>> 确认下载输入 y；可顺便指定文件夹名，如「y 我的专栏」（回车/其他键取消）: "
    ).strip()
    parts = raw.split()
    if not parts or parts[0].lower() != "y":
        log("已取消，返回粘贴。")
        return
    out_name = parts[1] if len(parts) > 1 else "专栏课程"

    out_dir = xd.DOWNLOAD_DIR / out_name
    if not out_dir.exists():
        out_dir.mkdir(parents=True, exist_ok=True)
    old_dd = xd.DOWNLOAD_DIR
    xd.DOWNLOAD_DIR = out_dir
    log(f"\n输出目录: {out_dir}")

    # 进度按「输出文件夹」隔离，不再读全局 column_progress.json
    # （否则坐禅专栏的 46 节进度会被 ecourse 误读，导致大批小节被当成已完成跳过）
    batch_progress = out_dir / ".progress.json"

    def load_batch_progress():
        if batch_progress.exists():
            try:
                return set(json.loads(batch_progress.read_text(encoding="utf-8")))
            except Exception:
                pass
        return set()

    def save_batch_progress(d):
        batch_progress.write_text(json.dumps(sorted(d), ensure_ascii=False, indent=2), encoding="utf-8")

    done = load_batch_progress()
    for f in out_dir.glob("*.mp4"):
        m = re.match(r"(\d+)_", f.name)
        if m:
            done.add(int(m.group(1)))
    # 直接用刚抓到的清单构建待下载列表（不依赖 column_links.json，兼容 ecourse）
    todos = [{"no": it["index"] + 1, "title": it["title"]} for it in videos if it["index"] + 1 not in done]
    log(f"待下载: {len(todos)} 节（已完成 {len(done)} 节自动跳过）")

    class BatchArgs:
        workers = args.workers
        max_fragments = 0
        keep_work = False

    try:
        for k, c in enumerate(todos, 1):
            log("\n" + "=" * 60)
            log(f"[{k}/{len(todos)}] 第 {c['no']} 节: {c['title']}")
            log("=" * 60)

            # 点进小节会离开目录页；回来时章节会重新折叠，所以不能死记"第几张卡片"，
            # 一律按标题重新定位（否则会点到章节标题上，或者干脆点错一节）。
            if page.url.rstrip("/") != url.rstrip("/"):
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(2500)
                except Exception as e:
                    log(f"  ! 回目录失败: {e}")

            di = locate_card(c["title"])
            if di < 0:
                if is_ecourse:
                    expand_chapters()
                deep_load(card_sel)
                di = locate_card(c["title"])
            if di < 0:
                log("  ! 目录里找不到这一节，跳过（重跑会再试）")
                continue

            card_text = ""
            try:
                card_text = page.locator(card_sel).nth(di).evaluate(
                    "el => (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 80)"
                )
            except Exception:
                pass
            log(f"  · 点击卡片 #{di}: {card_text}")

            rec = xcol.grab_one(page, di, seen_holder, card_sel)
            if not rec:
                log(f"  ! 没抓到媒体（卡片#{di}；当前网址 {page.url[:120]}；"
                    f"hook 记录 {len(seen_holder)} 条），跳过，重跑可重试本节")
                # 失败不记入 done，重跑时才会重试；只清 hook 记录避免污染下一节
                seen_holder.clear()
                continue
            rec["title"] = c["title"]  # 目录标题更准
            try:
                rc = parallel_download(rec, rec.get("cookies", []), BatchArgs(), f"{c['no']:02d}")
                if rc == 0:
                    done.add(c["no"])
                    save_batch_progress(done)
                    log(f"  ✓ 第 {c['no']} 节完成")
                else:
                    log(f"  ! 第 {c['no']} 节下载返回 {rc}，重跑可续传")
            except Exception as e:
                log(f"  ! 第 {c['no']} 节下载异常: {e}")
    finally:
        xd.DOWNLOAD_DIR = old_dd  # 恢复全局输出目录，不影响后续单集下载

    n_mp4 = len(list(out_dir.glob("*.mp4")))
    log("\n" + "=" * 60)
    log(f"批量结束。本目录成片 {n_mp4} 节（本次完成 {len(done)} 节记录），位置: {out_dir}")
    log("=" * 60)


def cmd_guided(args):
    """引导模式（和老版一样）：打开浏览器 → 用户登录/打开课程页 → 粘贴网址 → 并行下载。
    浏览器全程保持打开，可反复粘贴多个网址；输入 q 退出。浏览器意外断开会自动重连。
    """
    if not xd.SESSION_DIR.exists():
        xd.SESSION_DIR.mkdir()

    with xd.sync_playwright() as p:
        holder = {"ctx": None, "page": None, "seen": [], "diag": []}

        def open_browser(announce=False):
            if holder["ctx"] is not None:
                try:
                    holder["ctx"].close()
                except Exception:
                    pass
            xd.clean_stale_session()
            holder["ctx"] = xd.launch_context(p, headless=False)
            holder["page"] = holder["ctx"].new_page()
            holder["seen"], holder["diag"] = [], []
            xd.install_hook(holder["page"], holder["seen"], holder["diag"])
            try:
                holder["page"].goto(
                    "https://www.xiaoe-tech.com/", wait_until="domcontentloaded", timeout=60000
                )
            except Exception:
                pass
            if announce:
                log("  ✓ 浏览器已重新打开，登录态已恢复。")

        def ensure_alive():
            if xd.is_page_alive(holder["page"]):
                return
            log("\n! 浏览器已断开，正在自动重连（无需重启脚本）...")
            open_browser(announce=True)

        open_browser()

        log("\n" + "=" * 56)
        log("  浏览器已打开。请先在里面登录你的小鹅通账号，")
        log("  然后把网址粘贴到这里——粘贴什么自动干什么：")
        log("    · 课程页网址(/course/video/) → 并行加速下载")
        log("    · 音频课网址(/course/audio/) → 直接下载 mp3/m4a")
        log("    · 课程详情页(/course/ecourse/) → 自动点进小节播放再下载")
        log("    · 专栏目录页(/course/column/) → 抓清单确认后整包批量下载")
        log("  可连续粘贴多个（粘重了会自动拆开）；浏览器全程不关；输入 q 退出。")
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
            if raw.lower() in ("reload", "r", "重载"):
                # 改完脚本不用重开浏览器：把三个模块的顶层代码重新执行一遍。
                # 注意本文件是以 __main__ 运行的，不能直接 reload 自己（会触发 main 递归），
                # 所以导入一份正常模块名的实例，再按需把函数绑定到当前命名空间。
                try:
                    import importlib
                    importlib.reload(xd)
                    importlib.reload(xcol) if "xcol" in globals() else None
                    mod = importlib.import_module("xet_parallel")
                    importlib.reload(mod)
                    for _k in ("run_column_batch", "parallel_download", "get_media_playlist",
                               "parse_media_playlist", "http_get", "clean_seg_headers",
                               "direct_audio_download", "cmd_download"):
                        if hasattr(mod, _k):
                            globals()[_k] = getattr(mod, _k)
                    xd.install_hook(holder["page"], holder["seen"], holder["diag"])
                    log("✓ 已重载脚本代码，浏览器不用重开。")
                except Exception as e:
                    log(f"! 重载失败: {e}（请按 q 退出后重新双击）")
                continue
            if not raw:
                continue
            # 修复「两个网址粘在一起」：...mode=0https://... 中间没有分隔符时切开
            # 若 http(s):// 前面紧挨着非空白字符，说明是粘连的第二个网址，在其前插入换行
            raw = re.sub(r"([^\s,，])(https?://)", r"\1\n\2", raw)
            urls = [u for u in re.split(r"[\s,，]+", raw) if u.startswith("http")]
            if not urls:
                log("没识别到 http 开头的网址，请重新粘贴。")
                continue
            if len(urls) > 1:
                log(f"  (已自动拆出 {len(urls)} 个网址，逐个处理)")

            for url in urls:
                # 目录页（专栏 column / 课程详情 ecourse）：自动批量模式（先出清单确认再下）
                if "/p/course/column/" in url or "/p/course/ecourse/" in url:
                    ensure_alive()
                    run_column_batch(holder["page"], holder["ctx"], url, args, holder["seen"])
                    log("\n>>> 本节处理完毕，浏览器仍开着，可继续粘贴下一个网址。")
                    continue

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
                        if xd.try_click_play(page):
                            page.wait_for_timeout(8000)
                        title = extract_real_title(page, url)
                        for r in holder["seen"]:
                            # 强制覆盖占位标题（Loading <网址> 不能当文件名）
                            if is_placeholder_title(r["title"]):
                                r["title"] = title
                        page.wait_for_timeout(3000)
                        break
                    except Exception as e:
                        msg = str(e)
                        if "closed" in msg.lower() and attempt == 0:
                            log("  ! 浏览器在操作中断开，正在重连后重试 ...")
                            ensure_alive()
                            continue
                        log(f"  ! 打开页面失败: {msg}")
                        break

                records = xd.dedup_and_sort(holder["seen"])
                if not records:
                    log("\n没抓到媒体。排查提示：")
                    if holder["diag"]:
                        log("  页面发出过的媒体相关请求（说明走的是哪种格式）：")
                        for u in holder["diag"][:15]:
                            log(f"    - {u[:170]}")
                    else:
                        log("  页面连媒体请求都没发：多半是这个商品登录态失效，")
                        log("  请在浏览器里手动点一下播放或重新登录后重试。")
                    continue
                try:
                    cookies = holder["ctx"].cookies()
                except Exception:
                    cookies = []
                # 并行下载（浏览器保持打开）
                parallel_download(records[0], cookies, args)

            log("\n>>> 本节处理完毕，浏览器仍开着，可继续粘贴下一个网址。")

        if holder["ctx"] is not None:
            try:
                xd.export_cookies(holder["ctx"])
                holder["ctx"].close()
            except Exception:
                pass
    return 0


def main():
    ap = argparse.ArgumentParser(description="小鹅通并行下载器 v2（实验性）")
    sub = ap.add_subparsers(dest="cmd", required=True)

    t = sub.add_parser("test", help="测试并行是否有效（加速比）")
    t.add_argument("url", help="课程视频页 URL")
    t.add_argument("--workers", type=int, default=6)
    t.add_argument("--n", type=int, default=30, help="测速用的分片数")

    # 下载相关子命令共享的参数
    def add_dl_opts(parser):
        parser.add_argument("--workers", type=int, default=8, help="并行连接数（默认 8）")
        parser.add_argument("--max-fragments", type=int, default=0, help="只下前 N 个分片（冒烟测试用）")
        parser.add_argument("--keep-work", action="store_true", help="保留中间分片文件")

    g = sub.add_parser("guided", help="引导模式（推荐）：打开浏览器，用户登录后粘贴网址，全程不关")
    add_dl_opts(g)

    d = sub.add_parser("download", help="直接给链接的无界面下载")
    d.add_argument("url", help="课程视频页 URL")
    add_dl_opts(d)

    args = ap.parse_args()
    if args.cmd == "test":
        sys.exit(cmd_test(args))
    elif args.cmd == "guided":
        sys.exit(cmd_guided(args))
    elif args.cmd == "download":
        sys.exit(cmd_download(args))


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        log("\n已中断")
        sys.exit(0)
