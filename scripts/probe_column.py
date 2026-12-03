#!/usr/bin/env python3
"""抓专栏目录清单：弹浏览器→等登录→滚动加载全部→读标题+类型→存 column_links.json"""
import os
import sys
import json
import time
import xet_downloader as xd

# 专栏 URL：命令行第一个参数优先，其次 XET_COLUMN_URL 环境变量
if len(sys.argv) > 1 and sys.argv[1] in ("-h", "--help", "help"):
    print("用法: probe_column.py <专栏URL>  或设置 XET_COLUMN_URL 环境变量")
    print("功能: 弹浏览器→等登录→自动下滑加载全部条目→输出标题清单并存 column_links.json")
    sys.exit(0)
COLUMN_URL = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("XET_COLUMN_URL", "")
if not COLUMN_URL:
    print("! 用法: probe_column.py <专栏URL>  或设置 XET_COLUMN_URL 环境变量", flush=True)
    sys.exit(1)

with xd.sync_playwright() as p:
    ctx = xd.launch_context(p, headless=False)
    page = ctx.new_page()
    page.goto(COLUMN_URL, wait_until="domcontentloaded", timeout=60000)

    print("=" * 60, flush=True)
    print("  请在弹出的浏览器里登录（微信扫码或手机号）", flush=True)
    print("  登录后脚本会自动下滑加载全部课程，无需回来操作。", flush=True)
    print("=" * 60, flush=True)

    # 等目录卡片出现（比 URL 判断可靠）
    logged_in = False
    for i in range(150):  # 最多 5 分钟
        try:
            if page.locator(".content-box").count() > 0:
                print(f"[{i*2}s] 目录已加载，开始下滑 ...", flush=True)
                logged_in = True
                break
        except Exception:
            pass
        time.sleep(2)
    if not logged_in:
        print("等待登录/加载超时。请重跑并先登录。", flush=True)
        ctx.close()
        sys.exit(1)

    # 滚动加载全部
    def scroll_all():
        cards = page.locator(".content-box")
        stall = 0
        for i in range(30):
            n = cards.count()
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            for fr in page.frames:
                try:
                    fr.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                except Exception:
                    pass
            page.wait_for_timeout(1000)
            now = cards.count()
            print(f"  下滑 {i+1}: {n} -> {now}", flush=True)
            if now == n:
                stall += 1
                if stall >= 3:
                    break
            else:
                stall = 0
        return cards.count()

    total = scroll_all()
    print(f"\n共加载 {total} 条", flush=True)

    # 读标题 + 类型
    items = page.evaluate("""() => {
        const boxes = Array.from(document.querySelectorAll('.content-box'));
        return boxes.map((b, i) => {
            const t = b.querySelector('.content-title');
            const tag = b.querySelector('.course-tag');
            return {
                index: i,
                title: (t ? t.innerText : '').trim(),
                type: (tag ? tag.innerText : '').trim()
            };
        });
    }""")

    print("\n" + "=" * 60, flush=True)
    print("  课程清单", flush=True)
    print("=" * 60, flush=True)
    video_n = 0
    for it in items:
        mark = "视频" if it["type"] == "视频" else ("图文" if it["type"] == "图文" else it["type"] or "?")
        if it["type"] == "视频":
            video_n += 1
        print(f"{it['index']+1:3d}. [{mark}] {it['title'][:50]}", flush=True)
    print(f"\n合计 {len(items)} 条，其中视频 {video_n} 条（图文会跳过）", flush=True)

    out_path = xd.BASE / "column_links.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=2)
    print(f"已保存 {out_path}", flush=True)

    ctx.close()
