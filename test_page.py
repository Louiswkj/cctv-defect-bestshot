#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""前端页面端到端测试（Playwright + 本机 Chrome）。

用法：
  1) 确保服务已启动：python server.py --port 8766
  2) 安装依赖：pip install playwright pillow（首次使用无需下载浏览器，脚本直接调用本机 Chrome）
  3) 运行：python test_page.py [--url http://127.0.0.1:8766/]

测试内容：
  - 页面加载与关键控件存在
  - 上传连续帧，默认过滤模式运行，校验结果卡片 / 统计 / 剔除明细
  - 勾选「不过滤（直接返回原图）」运行，校验逐张输出、评分为 0、无剔除
  - 校验请求表单确实携带 no_filter 字段
"""

from __future__ import annotations

import argparse
import os
import shutil
import tempfile

from PIL import Image, ImageDraw
from playwright.sync_api import sync_playwright

CHROME_CANDIDATES = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/usr/bin/google-chrome",
    "/usr/bin/chromium",
]


def make_test_images(d: str) -> list[str]:
    """生成 5 张测试图：4 张连续相似帧 + 1 张完全重复帧。"""
    paths = []
    for i in range(4):
        im = Image.new("RGB", (320, 240), (40 + i * 5, 80, 120))
        ImageDraw.Draw(im).rectangle([100 + i, 80, 160 + i, 140],
                                     outline=(255, 230, 0), width=3)
        p = os.path.join(d, f"f_{i:03d}.jpg")
        im.save(p)
        paths.append(p)
    dup = os.path.join(d, "f_004.jpg")
    shutil.copy2(paths[0], dup)
    paths.append(dup)
    return paths


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", default="http://127.0.0.1:8766/")
    ap.add_argument("--headless", action="store_true", default=True)
    ap.add_argument("--show", action="store_true", help="显示浏览器窗口")
    args = ap.parse_args()

    chrome = next((p for p in CHROME_CANDIDATES if os.path.exists(p)), None)
    tmp = tempfile.mkdtemp(prefix="bestshot_pagetest_")
    images = make_test_images(tmp)
    requests: list[dict] = []

    try:
        with sync_playwright() as pw:
            launch = {"headless": not args.show}
            if chrome:
                launch["executable_path"] = chrome
            browser = pw.chromium.launch(**launch)
            page = browser.new_page(viewport={"width": 1440, "height": 900})
            page.on("request", lambda req: requests.append(
                {"url": req.url, "post": req.post_data or ""})
                if "/v1/images/dedup" in req.url else None)

            # 1) 页面加载与控件
            page.goto(args.url, wait_until="networkidle")
            assert "Best-Shot" in page.title(), "页面标题不符"
            for sel in ("#fileInput", "#useOsd", "#noFilter", "#maxDelta",
                        "#maxAppear", "#dedupMad", "#btnRun", "#btnClear", "#btnZip"):
                assert page.locator(sel).count() == 1, f"缺少控件 {sel}"
            print("1) 页面加载与关键控件 OK")

            # 关闭 OSD 以加速测试，上传图片
            page.locator("#useOsd").uncheck()
            page.locator("#fileInput").set_input_files(images)
            assert page.locator("#btnRun").is_enabled(), "上传后运行按钮未启用"
            print(f"2) 上传 {len(images)} 张图片 OK")

            # 3) 默认过滤模式
            requests.clear()
            fd_default = page.evaluate("() => Object.fromEntries(buildFormData(false).entries())")
            assert fd_default.get("no_filter") == "false", "表单未携带 no_filter=false"
            page.locator("#btnRun").click()
            page.locator("#resultCard").wait_for(state="visible", timeout=60000)
            page.wait_for_function("() => !document.querySelector('#btnRun').disabled", timeout=60000)
            cards = page.locator("#gallery .cluster").count()
            assert cards < len(images), f"过滤模式应压缩，实际卡片 {cards}"
            assert requests, "未发起 /v1/images/dedup 请求"
            print(f"3) 默认过滤模式 OK：{len(images)} 张 → {cards} 张代表图")

            # 4) 不过滤直通模式
            page.locator("#noFilter").check()
            requests.clear()
            fd_nf = page.evaluate("() => Object.fromEntries(buildFormData(false).entries())")
            assert fd_nf.get("no_filter") == "true", "表单未携带 no_filter=true"
            page.locator("#btnRun").click()
            page.wait_for_function(
                "() => document.querySelector('#runHint').textContent.includes('上次运行耗时')",
                timeout=60000)
            page.wait_for_function("() => !document.querySelector('#btnRun').disabled", timeout=60000)
            cards_nf = page.locator("#gallery .cluster").count()
            assert cards_nf == len(images), f"不过滤应逐张输出，实际 {cards_nf}"
            drop_cnt = page.locator("#dropCount").inner_text()
            assert "（0 张）" in drop_cnt, f"不过滤不应有剔除，实际 {drop_cnt}"
            scores = (page.locator("#gallery .scoreline span:nth-child(1) b").all_inner_texts()
                      + page.locator("#gallery .scoreline span:nth-child(2) b").all_inner_texts())
            assert all(float(s) == 0 for s in scores), f"不过滤评分应为 0，实际 {scores[:4]}"
            print(f"4) 不过滤直通模式 OK：{len(images)} 张 → {cards_nf} 张，剔除 0，评分全 0")

            browser.close()
        print("\n全部页面测试通过 ✓")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    main()
