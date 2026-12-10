# -*- coding: utf-8 -*-
"""Alpha Lab 页面验证 + 截图（真实浏览器 + 真实后端）。

流程：打开页面 → 截图实验室首屏 → 翻开课题详情 → 打开预注册向导 →
点「让 agent 开跑」跑一轮真实自主研究（约 60~120s）→ 截图进度与完成态。

输出：docs/screenshots/alpha/lab_*.png
"""
from __future__ import annotations

import os
import sys

from playwright.sync_api import sync_playwright

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OUT = os.path.join(ROOT, "docs", "screenshots", "alpha")
URL = os.environ.get("ALPHA_URL", "http://localhost:5173/#/alpha?tab=research")
RUN_AGENT = os.environ.get("RUN_AGENT", "1") == "1"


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
        page.wait_for_selector(".lab-agent", timeout=30000)
        # 等注册表/详情真正渲染出来（避免截到骨架屏）
        page.wait_for_selector(".study-item, .lab-empty", timeout=30000)
        page.wait_for_timeout(3500)

        def shot(name: str, full: bool = False) -> None:
            p = os.path.join(OUT, f"{name}.png")
            page.screenshot(path=p, full_page=full)
            print(f"  ✓ {name}")

        shot("lab_0_top")

        # 滚到详情/审计
        page.evaluate("document.querySelector('main.content').scrollTop = 620")
        page.wait_for_timeout(900)
        shot("lab_1_detail")
        page.evaluate("document.querySelector('main.content').scrollTop = 1300")
        page.wait_for_timeout(900)
        shot("lab_2_audit")

        # 引擎 + 自动研究
        page.evaluate("document.querySelector('main.content').scrollTop = 640")
        page.wait_for_timeout(900)
        shot('lab_6_engines_schedule')

        # 报告抽屉
        rep = page.locator('.lab-report').first
        if rep.count() > 0:
            rep.click()
            page.wait_for_timeout(1200)
            shot('lab_7_report')
            page.keyboard.press('Escape')
            page.wait_for_timeout(400)

        # 预注册向导
        page.evaluate("document.querySelector('main.content').scrollTop = 0")
        page.wait_for_timeout(400)
        page.locator("button", has_text="预注册").first.click()
        page.wait_for_timeout(1200)
        shot("lab_3_wizard")
        page.keyboard.press("Escape")
        page.wait_for_timeout(500)

        if RUN_AGENT:
            # 让 agent 真跑一轮
            page.locator("input[placeholder*='研究目标']").fill(
                "验证 GA 搜索相对同预算随机是否有增量（小预算即可）")
            page.locator("button", has_text="让 agent 开跑").first.click()
            page.wait_for_timeout(6000)
            shot("lab_4_agent_running")
            # 等完成（最多 240s）
            done = False
            for _ in range(48):
                page.wait_for_timeout(5000)
                txt = page.inner_text("body")
                if "已完成" in txt and "让 agent 开跑" in txt:
                    # 任务结束后进度条消失；用任务中心状态判断
                    done = True
                    break
                if "失败" in txt:
                    break
            page.wait_for_timeout(4000)
            page.evaluate("document.querySelector('main.content').scrollTop = 0")
            page.wait_for_timeout(800)
            shot("lab_5_agent_done")
            print(f"  agent done={done}")

        b.close()

    print()
    if errors:
        print(f"❌ 错误 {len(errors)}：")
        for e in errors[:12]:
            print("   ", e)
        return 1
    print("✅ 无控制台错误")
    return 0


if __name__ == "__main__":
    sys.exit(main())
