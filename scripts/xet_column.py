#!/usr/bin/env python3
"""
小鹅通专栏批量下载器
====================
一次登录，连续跑完整个专栏：滚动加载目录 → 逐个点进课程 → 抓新鲜签名 m3u8
→ 复用并行版高速下载 → 下一个。带断点续传（已下过的自动跳过）。

用法：
  uv run python xet_column.py                # 弹浏览器，登录后自动全下
  uv run python xet_column.py --start 20     # 从第20节开始下
  uv run python xet_column.py --only 1,3,5   # 只下指定序号
  uv run python xet_column.py --dry-run      # 只列清单不下载
  uv run python xet_column.py --out 自定义文件夹名
"""
import argparse
import json
import re
import sys
import time
import urllib.parse
from pathlib import Path

import xet_downloader as xd
import xet_parallel as xp

# 专栏 URL 从命令行 --url 传入；也接受 XET_COLUMN_URL 环境变量。
import os
COLUMN_URL = os.environ.get("XET_COLUMN_URL", "")
LINKS_JSON = xd.BASE / "column_links.json"
PROGRESS_JSON = xd.BASE / "column_progress.json"


def log(msg):
    print(msg, flush=True)


def load_courses():
    """读 probe_column.py 生成的清单，过滤掉图文，只留视频。"""
    items = json.loads(LINKS_JSON.read_text(encoding="utf-8"))
    out = []
    for it in items:
        if it.get("type") != "视频":
            continue
        out.append({
            "no": it["index"] + 1,       # 原始序号（含图文）
            "title": it["title"].strip(),
        })
    return out


def load_progress():
    if PROGRESS_JSON.exists():
        try:
            return set(json.loads(PROGRESS_JSON.read_text(encoding="utf-8")))
        except Exception:
            pass
    return set()


def save_progress(done):
    PROGRESS_JSON.write_text(json.dumps(sorted(done), ensure_ascii=False, indent=2), encoding="utf-8")


def safe_name(title, no):
    """文件名：两位序号 + 干净标题。"""
    s = xd.sanitize(title)
    s = re.sub(r"[\\/:*?\"<>|]", "_", s).strip()
    return f"{no:02d}_{s[:60]}"


def scroll_all(page, selector=".content-box"):
    cards = page.locator(selector)
    stall = 0
    for i in range(30):
        n = cards.count()
        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
        for fr in page.frames:
            try:
                fr.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            except Exception:
                pass
        page.wait_for_timeout(900)
        now = cards.count()
        if now == n:
            stall += 1
            if stall >= 3:
                break
        else:
            stall = 0
    return cards.count()


def click_card(loc):
    """点目录卡片（小节）。

    踩过的坑：ecourse 的目录列表会滚到"吸顶的章节标题"底下
    （.chapter_info--sticky / #chapter_scroll_box 覆盖在小节上方），
    Playwright 的可点击性检查会判定 "div ... intercepts pointer events"，
    于是一直重试到 8 秒超时，一节课都点不进去。
    对策：先用 JS 直接触发 click（不做遮挡检测），不行再 force click，最后才普通点击。
    """
    for how in ("js", "force"):
        try:
            if how == "js":
                loc.evaluate("el => el.click()")
            else:
                loc.click(timeout=5000, force=True)
            return how
        except Exception:
            continue
    try:
        loc.click(timeout=6000)
        return "normal"
    except Exception:
        return ""


def grab_one(page, card_index, seen_holder, selector=".content-box"):
    """点第 card_index 张卡片，等视频页加载，从 hook 里取一条 m3u8 + 标题 + cookies。"""
    cards = page.locator(selector)
    if cards.count() <= card_index:
        return None
    seen_holder.clear()
    xd.LAST_MEDIA_HEADERS.clear()
    xd.SEGMENT_URLS.clear()
    before = page.url
    try:
        how = click_card(cards.nth(card_index))
        if not how:
            log("  ! 卡片点不动（被吸顶章节头遮挡）")
        # 等跳转：专栏是 /video/v_xxx，ecourse 小节的路径不一定是这个，
        # 所以只要「网址变了」或「已经抓到媒体地址」就认为进去了，别死等固定路径。
        moved = False
        for _ in range(14):
            page.wait_for_timeout(700)
            if page.url != before or seen_holder:
                moved = True
                break
        if not moved and how == "js":
            # JS click 有时点不中 Vue 绑的事件，换真实鼠标事件（强制）再试一次
            try:
                cards.nth(card_index).click(timeout=6000, force=True)
            except Exception:
                pass
            for _ in range(10):
                page.wait_for_timeout(700)
                if page.url != before or seen_holder:
                    moved = True
                    break
        page.wait_for_timeout(5000)
        # 尝试点播放
        try:
            if xd.try_click_play(page):
                page.wait_for_timeout(6000)
        except Exception:
            pass
    except Exception as e:
        log(f"  ! 点击/跳转失败: {e}")

    # 直播回放的字节区间请求可能在点播放后几秒才发出来，多给一点时间
    if not xd.SEGMENT_URLS:
        page.wait_for_timeout(6000)

    # 直播回放：抓到的 m3u8 可能是 [xiaoe] 混淆串，真清单由播放器 JS 解密。
    # 从所有 frame 里捞钩子截获的解密结果。
    plays = []
    for fr in page.frames:
        try:
            plays += fr.evaluate("() => window.__xetPlaylists || []")
        except Exception:
            pass

    # 编号 TS 分片模式：URL 里没有 start/end，播放器逐片请求随机文件名的 TS。
    # 这种只能靠拖动进度条把全部分片请求逼出来（时长 172 分钟，按 40 秒一跳）。
    if xd.SEGMENT_URLS and not plays:
        first_q = urllib.parse.parse_qs(urllib.parse.urlsplit(xd.SEGMENT_URLS[0]).query)
        if "start" not in first_q and "end" not in first_q:
            try:
                dur = page.evaluate(
                    "() => { const v=document.querySelector('video'); "
                    "return v && isFinite(v.duration) ? v.duration : 0; }"
                )
            except Exception:
                dur = 0
            if dur and dur < 100000:
                before_n = len(xd.SEGMENT_URLS)
                for t in range(0, int(dur), 40):
                    try:
                        page.evaluate(
                            "(t) => { const v=document.querySelector('video'); "
                            "if (v) v.currentTime = t; }", t
                        )
                    except Exception:
                        pass
                    page.wait_for_timeout(550)
                    if len(xd.SEGMENT_URLS) > 2000:
                        break
                log(f"  (拖动进度条：{before_n} → {len(xd.SEGMENT_URLS)} 个分片)")

    records = xd.dedup_and_sort(seen_holder) if seen_holder else []
    if not records:
        return None
    rec = dict(records[0])
    if plays:
        # 可能同时截到主清单和子清单：选分片最多的那份（子清单）
        best = max(plays, key=lambda t: t.count("#EXTINF"))
        rec["playlist_body"] = best
        log(f"  (截获 {len(plays)} 份播放清单，选用 {best.count('#EXTINF')} 个分片的那份，"
            f"{len(best)} 字节)")
        log(f"  (清单开头: {best[:160]!r})")
        try:
            dump = "\n\n===== PLAYLIST =====\n\n".join(plays)
            (xd.BASE / "decrypted_playlist.txt").write_text(dump, encoding="utf-8")
        except Exception:
            pass
    if xd.LAST_MEDIA_HEADERS:
        rec["seg_headers"] = dict(xd.LAST_MEDIA_HEADERS)
    if xd.SEGMENT_URLS:
        log(f"  (抓到 {len(xd.SEGMENT_URLS)} 条真实分片请求，例: {xd.SEGMENT_URLS[0][:110]})")
        if not plays:
            # 直播回放：没有可解析的 m3u8，但播放器在按字节区间请求同一个 TS 文件。
            # 去掉 start/end 参数，得到整文件 URL，交给 range_download 并行拉取。
            u = xd.SEGMENT_URLS[0]
            parts = urllib.parse.urlsplit(u)
            pairs = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
            if any(k.lower() in ("start", "end") for k, _ in pairs):
                query = [(k, v) for k, v in pairs if k.lower() not in ("start", "end")]
                base_ts = urllib.parse.urlunsplit(
                    (parts.scheme, parts.netloc, parts.path,
                     urllib.parse.urlencode(query), parts.fragment)
                )
                rec["kind"] = "ts-range"
                rec["url"] = base_ts
                log("  (直播回放：改用 TS 字节区间直取)")
            else:
                # 编号 TS 分片：随机文件名，无法推算，只能用抓到的完整列表
                rec["kind"] = "ts-list"
                rec["url"] = u
                rec["segments"] = list(xd.SEGMENT_URLS)
                log(f"  (直播回放：编号 TS 分片，共 {len(rec['segments'])} 个)")
    if not rec.get("title") or xp.is_placeholder_title(rec["title"]):
        real = xp.extract_real_title(page, page.url, max_wait=8)
        if real:
            rec["title"] = real
    try:
        rec["cookies"] = page.context.cookies()
    except Exception:
        rec["cookies"] = []
    return rec


def main():
    ap = argparse.ArgumentParser(description="小鹅通专栏批量下载器")
    ap.add_argument("--url", default=COLUMN_URL, help="专栏目录页 URL（也可设 XET_COLUMN_URL 环境变量）")
    ap.add_argument("--start", type=int, default=1, help="从第几节（原始序号）开始")
    ap.add_argument("--only", default="", help="只下指定序号，逗号分隔，如 1,3,5")
    ap.add_argument("--out", default="专栏课程", help="输出子文件夹名")
    ap.add_argument("--workers", type=int, default=8, help="并行连接数")
    ap.add_argument("--dry-run", action="store_true", help="只列清单不下载")
    args = ap.parse_args()

    column_url = args.url or COLUMN_URL
    if not column_url:
        log("! 缺少专栏 URL：请用 --url 传入，或设置 XET_COLUMN_URL 环境变量")
        return

    courses = load_courses()
    log(f"清单共 {len(courses)} 个视频（已剔除图文）")

    # 筛选范围
    if args.only:
        wanted = {int(x) for x in re.findall(r"\d+", args.only)}
        courses = [c for c in courses if c["no"] in wanted]
    courses = [c for c in courses if c["no"] >= args.start]

    log(f"本次要下 {len(courses)} 节:")
    for c in courses:
        log(f"  {c['no']:2d}. {c['title']}")

    if args.dry_run:
        log("\n(dry-run，不下载)")
        return

    # 输出目录：临时把全局 DOWNLOAD_DIR 指向子文件夹，parallel_download 原样复用
    out_dir = xd.DOWNLOAD_DIR / args.out
    if not out_dir.exists():
        out_dir.mkdir(parents=True, exist_ok=True)
    xd.DOWNLOAD_DIR = out_dir
    log(f"\n输出目录: {out_dir}")

    done = load_progress()
    # 目录里已存在的完整 mp4 也算完成（按序号前缀匹配）
    existing = set()
    for f in out_dir.glob("*.mp4"):
        m = re.match(r"(\d+)_", f.name)
        if m:
            existing.add(int(m.group(1)))
    done |= existing
    log(f"已是完成状态: {len(done)} 节（跳过）")

    todos = [c for c in courses if c["no"] not in done]
    log(f"待下载: {len(todos)} 节\n")

    if not todos:
        log("没有需要下载的，结束。")
        return

    # 一个持续浏览器会话
    with xd.sync_playwright() as p:
        ctx = xd.launch_context(p, headless=False)
        page = ctx.new_page()
        seen_holder, diag = [], []
        xd.install_hook(page, seen_holder, diag)

        page.goto(column_url, wait_until="domcontentloaded", timeout=60000)

        # 等目录加载（登录态短期，可能需要用户重新登录）
        log("=" * 60)
        log("  如弹出登录页，请先登录（微信扫码/手机号）")
        log("  登录后会自动开始批量下载，全程不用再操作。")
        log("=" * 60)
        ok = False
        for i in range(150):
            try:
                if page.locator(".content-box").count() > 0:
                    log(f"[{i*2}s] 目录已加载")
                    ok = True
                    break
            except Exception:
                pass
            time.sleep(2)
        if not ok:
            log("等待超时。请重跑并先登录。")
            ctx.close()
            return

        total = scroll_all(page)
        log(f"目录加载完成: {total} 条")

        # 建立"原始序号 -> 卡片DOM索引"映射（清单里 index 是含图文的位置）
        all_items = json.loads(LINKS_JSON.read_text(encoding="utf-8"))
        dom_index = {}
        for pos, it in enumerate(all_items):
            dom_index[it["index"] + 1] = pos

        class Args:
            workers = args.workers
            max_fragments = 0
            keep_work = False

        for k, c in enumerate(todos, 1):
            log("\n" + "=" * 60)
            log(f"[{k}/{len(todos)}] 第 {c['no']} 节: {c['title']}")
            log("=" * 60)
            di = dom_index.get(c["no"])
            if di is None:
                log("  ! 找不到对应卡片，跳过")
                continue

            # 回到目录页（可能在视频页）
            if "/video/" in page.url or "/column/" not in page.url:
                try:
                    page.goto(column_url, wait_until="domcontentloaded", timeout=60000)
                    page.wait_for_timeout(2500)
                    scroll_all(page)
                except Exception as e:
                    log(f"  ! 回目录失败: {e}")

            rec = grab_one(page, di, seen_holder)
            if not rec:
                log("  ! 没抓到 m3u8，跳过（可稍后重跑本脚本续传）")
                done.add(c["no"])
                save_progress(done)
                continue

            # 用清单里的标题（目录标题更准）
            rec["title"] = c["title"]
            log(f"  抓到 m3u8: {rec['url'][:80]}...")

            try:
                rc = xp.parallel_download(rec, rec.get("cookies", []), Args())
                if rc == 0:
                    done.add(c["no"])
                    save_progress(done)
                    log(f"  ✓ 第 {c['no']} 节完成")
                else:
                    log(f"  ! 第 {c['no']} 节下载返回 {rc}，下次重跑可续传")
            except Exception as e:
                log(f"  ! 第 {c['no']} 节下载异常: {e}")
            # 每节结束回到目录，保持登录态
            try:
                page.goto(column_url, wait_until="domcontentloaded", timeout=60000)
                page.wait_for_timeout(2000)
                scroll_all(page)
            except Exception:
                pass

        ctx.close()

    log("\n" + "=" * 60)
    log(f"批量下载结束。完成 {len(done)}/{len(courses)} 节")
    log(f"视频在: {out_dir}")
    log("=" * 60)


if __name__ == "__main__":
    main()
