#!/usr/bin/env python3
"""检查能不能启动浏览器 (安装脚本会调用)。

    python check_env.py          # 先试本机 Google Chrome, 再试 Playwright 自带的 Chromium
    python check_env.py chrome   # 只试 Google Chrome

能用时打印 chrome / chromium 并返回 0, 都不能用返回 1。
"""

import sys

from playwright.sync_api import sync_playwright


def can_launch(p, channel):
    try:
        browser = p.chromium.launch(channel=channel, headless=True) if channel else p.chromium.launch(headless=True)
        browser.close()
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  ({channel or 'chromium'} 启动失败: {str(e).splitlines()[0][:160]})", file=sys.stderr)
        return False


def main() -> int:
    only_chrome = len(sys.argv) > 1 and sys.argv[1] == "chrome"
    with sync_playwright() as p:
        if can_launch(p, "chrome"):
            print("chrome")
            return 0
        if not only_chrome and can_launch(p, None):
            print("chromium")
            return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
