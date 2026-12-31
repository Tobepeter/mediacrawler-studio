"""抖音拟人搜索：在搜索框里打字、回车，结果出来后慢慢往下滑，滑到底页面自己加载下一页；
数据从页面自己发出的搜索接口响应里读，不额外发请求。每次回车、每次滑出新的一页各算一个访问动作，
照常经 desktop.pacing 排队；页面上弹出验证就停，窗口留在验证页"""
import asyncio
import json
import random
from urllib.parse import quote, unquote, urlparse

from desktop.pacing import acting, reporter, start_cooldown, visit
from desktop.paging import CreatorError, decode_cursor, encode_cursor

SEARCH_PATHS = ('/aweme/v1/web/general/search/stream/', '/aweme/v1/web/general/search/single/', '/aweme/v1/web/search/item/')
SEARCH_URL = 'https://www.douyin.com/search/{}?type=general'
FIRST_WAIT, SCROLL_SECONDS = 20, 75
VERIFYING = '''() => [...document.querySelectorAll('#captcha_container, .captcha_verify_container')]
  .some(el => getComputedStyle(el).display !== 'none' && el.getBoundingClientRect().width > 0)'''
AT_BOTTOM = '() => innerHeight + scrollY >= document.scrollingElement.scrollHeight - 40'


def parse_body(text):
    """搜索接口的响应：普通接口是一个 JSON；流式接口可能是多段 JSON 拼在一起或带 data: 前缀，逐段取"""
    text = (text or '').strip()
    try:
        value = json.loads(text)
        return [value] if isinstance(value, dict) else []
    except ValueError:
        pass
    decoder, found, index = json.JSONDecoder(), [], 0
    while index < len(text):
        start = text.find('{', index)
        if start < 0:
            break
        try:
            value, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(value, dict):
            found.append(value)
        index = end
    return found


def merge_pages(parts):
    """流式响应的几段合成一页：data 依次拼起来，has_more、cursor、search_nil_info 取最后出现的"""
    page = {'data': []}
    for part in parts:
        page['data'] += [row for row in part.get('data') or [] if isinstance(row, dict)]
        for key in ('has_more', 'cursor', 'extra', 'search_nil_info', 'status_code'):
            if key in part:
                page[key] = part[key]
    return page


def is_search(url):
    return urlparse(url).path in SEARCH_PATHS


# 从首页、精选、推荐里搜，结果页地址的前半段各不相同
SEARCH_PLACES = ('', '/jingxuan', '/root')


def on_results(url, query):
    parsed = urlparse(url)
    return parsed.hostname in ('www.douyin.com', 'douyin.com') and unquote(parsed.path) in tuple(f'{place}/search/{query}' for place in SEARCH_PLACES)


class Responses:
    """收集页面自己加载的搜索结果，一次取一页"""

    def __init__(self, page):
        self.page, self.queue = page, asyncio.Queue()
        self.handler = lambda response: asyncio.ensure_future(self.take(response)) if is_search(response.url) else None

    async def take(self, response):
        try:
            text = await response.text()
        except Exception:
            return
        parts = parse_body(text)
        if parts:
            await self.queue.put(merge_pages(parts))

    def __enter__(self):
        self.page.on('response', self.handler)
        return self

    def __exit__(self, *_):
        self.page.remove_listener('response', self.handler)

    async def next(self, timeout):
        try:
            return await asyncio.wait_for(self.queue.get(), timeout)
        except asyncio.TimeoutError:
            return None

    def drain(self):
        pages = []
        while not self.queue.empty():
            pages.append(self.queue.get_nowait())
        return pages


async def pause(low, high):
    await asyncio.sleep(random.uniform(low, high))


async def wander(page):
    """鼠标挪到结果区里一个随机位置，分几步走过去"""
    size = page.viewport_size or await page.evaluate('() => ({width: innerWidth, height: innerHeight})')
    await page.mouse.move(size['width'] * random.uniform(0.35, 0.75), size['height'] * random.uniform(0.35, 0.7), steps=random.randint(8, 20))


async def type_query(page, query):
    """点搜索框、全选、一个字一个字打进去、回车；找不到搜索框就直接打开搜索页"""
    box = page.locator('[data-e2e="searchbar-input"]').first
    try:
        await box.wait_for(state='visible', timeout=5000)
        await box.click(delay=random.randint(40, 120))
        await pause(0.3, 0.9)
        await page.keyboard.press('Meta+A')
        await page.keyboard.press('Backspace')
        for char in query:
            await page.keyboard.type(char, delay=random.randint(70, 180))
            if char == ' ' or random.random() < 0.1:
                await pause(0.2, 0.7)
        await pause(0.4, 1.2)
        await page.keyboard.press('Enter')
        return 'typed'
    except Exception:
        await page.goto(SEARCH_URL.format(quote(query)), wait_until='domcontentloaded', timeout=20000)
        return 'opened'


async def scroll_for_more(page, responses, seconds=None):
    """像看列表一样往下滑：一次滑几百像素，停一停，偶尔停久一点或往回滑一点；页面加载出新的一页就停"""
    await wander(page)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + (seconds or SCROLL_SECONDS)
    while loop.time() < deadline:
        roll = random.random()
        if roll < 0.08:
            await page.mouse.wheel(0, -random.randint(120, 300))
        else:
            for _ in range(random.randint(2, 5)):
                await page.mouse.wheel(0, random.randint(60, 140))
                await asyncio.sleep(random.uniform(0.03, 0.09))
        found = await responses.next(random.uniform(0.6, 1.6) if roll < 0.8 else random.uniform(2.5, 5))
        if found:
            return found
        if await page.evaluate(AT_BOTTOM):
            # 到底了还没加载：再等一会儿，页面可能还在请求
            found = await responses.next(6)
            if found or await page.evaluate(AT_BOTTOM):
                return found
    return None


async def check_page(runner, response):
    """页面上弹出验证、或接口说要验证：进冷却、报验证，窗口留在验证页给人处理"""
    blocked = await runner.page.evaluate(VERIFYING)
    if not blocked and response is not None:
        blocked = (response.get('search_nil_info') or {}).get('search_nil_type') == 'verify_check'
    if blocked:
        seconds = start_cooldown('dy')
        runner.emit('log', level='warn', event='browse-verification', detail={'url': runner.page.url})
        raise CreatorError('SEARCH_VERIFICATION_REQUIRED', f'抖音要求验证，访问暂停约 {-(-seconds // 60)} 分钟', retry_after=seconds)
    if response is not None and response.get('status_code') == 8:
        raise CreatorError('AUTH_REQUIRED', '登录已失效，请重新扫码')


async def human_search(runner, query, cursor, save):
    """--browse human 的关键词搜索：第一页在搜索框里打字，之后在同一个页面里往下滑；
    游标只记关键词和滑到第几页，续页时页面还停在这个搜索结果上就接着滑，不在就重新搜"""
    state = decode_cursor(cursor, 'search')
    if state and (not state.get('h') or not isinstance(state.get('q'), str)):
        raise CreatorError('INVALID_CURSOR', '这个游标不是拟人浏览给的，请从第一页重新开始')
    query = state.get('q') or query
    seen = int(state.get('n') or 0)
    store, report, wait = runner.store, reporter(runner.emit), runner.request.get('waitLimit')
    requested = runner.request.get('max_pages')
    pages = requested if isinstance(requested, int) and requested > 0 else 1

    def publish(more):
        runner.emit('page', has_more=more, next_cursor=encode_cursor('search', q=query, h=1, n=seen) if more else None)

    with Responses(runner.page) as responses:
        continuing = bool(state) and on_results(runner.page.url, query)
        if state and not continuing:
            runner.emit('log', level='info', event='browse-restart', detail={'reason': 'page-moved'})
        for index in range(pages):
            # 从回车或开始滑，到这一页读完存好，算一个动作，中途要求停下也先做完
            with acting():
                if index == 0 and not continuing:
                    async with visit('dy', 'search', report, wait):
                        how = await type_query(runner.page, query)
                        response = await responses.next(FIRST_WAIT)
                    runner.emit('log', level='info', event='browse-search', detail={'how': how})
                else:
                    async with visit('dy', 'search_page', report, wait):
                        response = await scroll_for_more(runner.page, responses)
                await check_page(runner, response)
                if response is None:
                    # 滑到底也没有新的一页：到头了，或者页面没反应
                    publish(False)
                    return
                # 流式结果可能分几次到，稍等把同一页的剩余部分收齐
                await asyncio.sleep(1.5)
                for extra in responses.drain():
                    response['data'] += extra.get('data') or []
                    response.update({k: extra[k] for k in ('has_more', 'cursor', 'search_nil_info') if k in extra})
                await check_page(runner, response)
                seen += 1
                for row in response.get('data') or []:
                    if len(store.ids) >= store.limit:
                        break
                    await save(row)
                more = response.get('has_more') not in (False, 0)
                if not more or len(store.ids) >= store.limit:
                    publish(more)
                    return
            # 每页都记下位置：后面被拦下或停下时，从这里接着滑，不用重新搜
            publish(True)
            if index + 1 < pages:
                await pause(2, 6)
