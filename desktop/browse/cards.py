"""精选页可见的作品卡片。只关自己打开、且仍是同一条作品的弹层"""
import re
from urllib.parse import parse_qs, urlparse

from playwright.async_api import TimeoutError as PlaywrightTimeout

from desktop.browse.hand import CannotClick
from desktop.paging import CreatorError

# 锁定明确指向作品的封面，排除直播、作者链接和会开新标签的链接
COVER = """el => {
  const r = el.getBoundingClientRect()
  const hit = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2)
  return r.width > 0 && r.height > 0 && el.contains(hit) && !el.closest('a[target="_blank"]')
}"""
ACTIVE = """id => {
  const visible = [...document.querySelectorAll('[data-e2e="feed-active-video"][data-e2e-vid]')].filter(el => {
    const r = el.getBoundingClientRect()
    return r.width && r.height && el.contains(document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2))
  })
  return visible.length === 1 && visible[0].getAttribute('data-e2e-vid') === id
}"""


async def visible_card(browser, identity):
    if not re.fullmatch(r'\d+', identity) or browser.runner.request.get('comments'):
        return None
    data = await browser.cache.read('feed')
    detail = next((row for row in data.get('items', []) if row.get('aweme_id') == identity), None)
    if not detail or detail.get('cell_room') or detail.get('images') or not detail.get('video') or not detail.get('author'):
        return None
    # 不用卡片顺序或标题猜编号
    card = browser.page.locator(f'.discover-video-card-item[data-e2e-vid="{identity}"], '
                                f'.discover-video-card-item a[href="/video/{identity}"], '
                                f'a.discover-video-card-item[href="/video/{identity}"]').filter(visible=True)
    if await card.count() != 1 or not await card.evaluate(COVER):
        return None
    return card, detail, browser.page.url


async def from_card(browser, identity, card, detail, original):
    page = browser.page
    try:
        if page.url != original or not await card.evaluate(COVER, timeout=2000):
            raise CreatorError('PAGE_CHANGED', '等待期间列表发生了变化，未点击作品')
        await browser.hand.click(card, cover=True)
    except CannotClick as error:
        await browser.missing('作品卡片', error)
    except PlaywrightTimeout:
        await browser.missing('作品卡片', '等待期间目标卡片消失')
    try:
        await page.wait_for_function(ACTIVE, arg=identity, timeout=5000)
    except PlaywrightTimeout:
        await browser.missing('作品卡片', '没有确认打开目标作品，已停在现场')
    await browser.guard()
    url = urlparse(page.url)
    before = urlparse(original)
    if ((url.netloc, url.path) != (before.netloc, before.path) or parse_qs(url.query).get('modal_id') != [identity]
            or not await page.evaluate(ACTIVE, identity)):
        raise CreatorError('PAGE_CHANGED', '当前作品已变化，未关闭页面')
    await page.keyboard.press('Escape')
    try:
        await page.wait_for_url(original, timeout=3000)
    except PlaywrightTimeout:
        await browser.missing('原来的列表', '已按一次返回，仍停在详情层')
    return detail
