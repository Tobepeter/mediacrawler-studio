"""弹验证之后：窗口移到中间、通知人来滑，滑完把冷却缩短，窗口放回角落

滑块只由人过，这里只看它还在不在。接口方式的验证不会显示在页面上，没有滑块可滑，照旧等冷却"""
import asyncio
import json
import subprocess
import time

from mediacrawler_cli import chrome

NAMES = {'dy': '抖音', 'xhs': '小红书', 'bili': 'B 站', 'zhihu': '知乎', 'wb': '微博', 'tieba': '贴吧', 'ks': '快手'}


async def look(state):
    from playwright.async_api import async_playwright
    from desktop.health import verification
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{state["port"]}', timeout=5000)
        try:
            pages = browser.contexts[0].pages
            found = [(await verification(page))['status'] for page in pages]
        finally:
            await browser.close()
    if 'detected' in found:
        return True
    return False if found and 'unknown' not in found else None


def showing(state):
    """页面上有没有滑块；看不了返回 None"""
    try:
        return asyncio.run(asyncio.wait_for(look(state), 15))
    except Exception:
        return None


def notify(text):
    script = f'display notification {json.dumps(text, ensure_ascii=False)} with title "MediaCrawler" sound name "Glass"'
    try:
        subprocess.run(['osascript', '-e', script], capture_output=True, timeout=10)
    except (subprocess.SubprocessError, OSError):
        pass


def call_human(path, state):
    """命令因验证停下后调用：页面上真有滑块才打扰人"""
    if not showing(state):
        return
    chrome.update(path, waiting=True, clear=0)
    if not state.get('hold'):
        chrome.place(state, chrome.middle(state['window']))
    notify(f'{NAMES.get(state["platform"], state["platform"])}要求验证，请到采集窗口里滑一下，滑完会自动接着能用')


def watch(path, state):
    """看门进程每轮调用：连着两次没看到滑块，才算人已经滑完"""
    seen = showing(state)
    if seen is None:
        return
    clear = 0 if seen else state.get('clear', 0) + 1
    if clear < 2:
        chrome.update(path, clear=clear)
        return
    from desktop.pacing import ease_cooldown
    seconds = ease_cooldown(state['platform'])
    chrome.update(path, waiting=False, verification=False, clear=0, last_active=time.time())
    if not state.get('hold'):
        chrome.place(state, chrome.corner(state['window']))
    notify(f'验证已经过了，约 {max(1, round(seconds / 60))} 分钟后可以接着用')
