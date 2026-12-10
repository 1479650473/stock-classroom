# -*- coding: utf-8 -*-
"""Alpha 页截图（分段滚动 + 明暗主题），并收集控制台错误。

前置：后端 5001 + vite 5173（SC_API_TARGET=http://127.0.0.1:5001）
输出：docs/screenshots/alpha/seg_*.png
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "screenshots", "alpha")
URL = os.environ.get("ALPHA_URL", "http://localhost:5173/#/alpha")


def scroll_main(page, y: int) -> None:
    page.evaluate("(y) => { const m = document.querySelector('main.content'); if (m) m.scrollTop = y; }", y)
    page.wait_for_timeout(700)


def main() -> int:
    os.makedirs(OUT, exist_ok=True)
    errors: list[str] = []
    with sync_playwright() as pw:
        b = pw.chromium.launch(headless=True)
        page = b.new_page(viewport={"width": 1680, "height": 1050}, device_scale_factor=1.2)
        page.on("console", lambda m: errors.append(f"[{m.type}] {m.text}") if m.type == "error" else None)
        page.on("pageerror", lambda e: errors.append(f"[pageerror] {e}"))
        page.on("requestfailed", lambda r: errors.append(f"[requestfailed] {r.url}"))

        page.goto(URL, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_selector(".alp-hero", timeout=30000)
        page.wait_for_timeout(1800)

        def shot(name: str) -> None:
            p = os.path.join(OUT, f"{name}.png")
            page.screenshot(path=p)
            print(f"  ✓ {name}")

        def tab(label: str) -> None:
            page.locator(".page-toolbar__tab", has_text=label).first.click()
            page.wait_for_timeout(1500)
            scroll_main(page, 0)

        # 概览（暗色 + 亮色）
        shot("seg_overview_0")
        scroll_main(page, 760); shot("seg_overview_1")
        page.evaluate("document.documentElement.setAttribute('data-theme','graphite')")
        page.wait_for_timeout(1000)
        scroll_main(page, 0); shot("seg_overview_dark")
        page.evaluate("document.documentElement.setAttribute('data-theme','ivory')")
        page.wait_for_timeout(800)

        # 因子库
        tab("因子库"); shot("seg_elites_0")
        scroll_main(page, 700); shot("seg_elites_1")

        # 搜索与对照
        tab("搜索与对照"); shot("seg_search_0")
        scroll_main(page, 720); shot("seg_search_1")
        scroll_main(page, 1440); shot("seg_search_2")

        # 持有期
        tab("持有期"); shot("seg_horizon_0")
        scroll_main(page, 760); shot("seg_horizon_1")
        scroll_main(page, 1520); shot("seg_horizon_2")
        # H20 子视图
        page.locator(".seg__item", has_text="H20 组合").first.click()
        page.wait_for_timeout(1800)
        scroll_main(page, 0); shot("seg_h20_0")
        scroll_main(page, 700); shot("seg_h20_1")

        # 数据审计
        tab("数据审计"); shot("seg_audit_0")
        scroll_main(page, 700); shot("seg_audit_1")
        scroll_main(page, 1400); shot("seg_audit_2")

        # 本地挖掘
        tab("本地挖掘"); shot("seg_lab_0")

        b.close()

    print()
    if errors:
        print(f"❌ 错误 {len(errors)}：")
        for e in errors[:15]:
            print("   ", e)
        return 1
    print("✅ 无控制台错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
