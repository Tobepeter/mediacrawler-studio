"""只认本次输入产生的结果标签。跨命令按 Chrome 目标、文档和地址复核。"""
from urllib.parse import parse_qs, urlparse

from desktop.paging import invalid_cursor
from mediacrawler_cli import chrome
from ..interaction import Site

FIRST = """() => {
  const response = window.__pinia?.searchResponse?.searchAllResponse
  const rows = response?.result?.find(x=>x.result_type==='video')?.data
  if (!rows && response?.numResults!==0) return null
  return {result:rows||[],numPages:response.numPages,page:response.page}
}"""


def matches(page, word, number):
    url = urlparse(page.url)
    args = parse_qs(url.query)
    return (url.hostname == 'search.bilibili.com' and url.path in ('/all', '/video')
            and args.get('keyword') == [word] and args.get('page', ['1']) == [str(number)])


async def target(tab):
    session = await tab.context.new_cdp_session(tab)
    try:
        return (await session.send('Target.getTargetInfo'))['targetInfo']['targetId']
    finally:
        await session.detach()


async def previous(browser):
    state = chrome.read(browser.session) if browser.session else {}
    saved = (state or {}).get('search_tab')
    if saved:
        for tab in browser.page.context.pages:
            if tab == browser.page or tab.url != saved['url']:
                continue
            if await target(tab) == saved['target'] and await tab.evaluate('performance.timeOrigin') == saved['document']:
                await browser.check_page(tab)
                return tab


async def select(browser, word):
    if browser.page_token:
        tab = await previous(browser)
        if not tab:
            raise invalid_cursor()
    else:
        async with browser.step('search'):
            old = await previous(browser)
            if old:
                await old.close()
            if urlparse(browser.page.url).hostname != 'www.bilibili.com':
                await browser.site.open('https://www.bilibili.com/')
            box = browser.page.locator('.nav-search-input:visible')
            await browser.site.text.fill(box, word)
            await browser.guard()
            async with browser.page.expect_popup(timeout=12000) as popup:
                await browser.site.text.submit(box, word)
            tab = await popup.value
            await tab.wait_for_load_state('domcontentloaded', timeout=16000)
            await browser.check_page(tab)
            if not matches(tab, word, 1):
                await browser.missing('搜索结果', '目标地址或搜索词不一致')
    browser.site.close()
    browser.page = browser.cache.page = tab
    browser.site = Site(tab, browser.site.kinds, before_scroll=browser.guard)
    browser.hand = browser.site.hand


async def fetch(browser, word, number, more):
    page = browser.page
    if more:
        if not matches(page, word, number - 1):
            raise invalid_cursor()
        async with browser.step('search_page'):
            await browser.click_next()
            data = await browser.response('search', lambda r: r.query.get('page') == str(number)
                                          and r.query.get('keyword') == word)
    else:
        await page.wait_for_function(FIRST, timeout=12000)
        data = await page.evaluate(FIRST)
    if not matches(page, word, number) or not data or data.get('page') != number:
        await browser.missing('搜索结果', '页码或关键词变化')
    if not isinstance(data.get('result'), list):
        await browser.missing('搜索结果', '缺少视频列表')
    if browser.session:
        chrome.update(browser.session, search_tab=dict(target=await target(page), url=page.url,
                                                     document=await page.evaluate('performance.timeOrigin')))
    # 综合搜索中还有广告、专题以及同一视频的多处入口。
    videos = {}
    for row in data.get('result') or []:
        if row.get('aid') and row.get('bvid') and not row.get('is_ad') and row.get('type') in (None, 'video'):
            videos.setdefault(row['aid'], row)
    if not videos and data.get('result'):
        await browser.missing('搜索结果', '没有能确认身份的视频')
    return {**data, 'result': list(videos.values())}, number + 1
