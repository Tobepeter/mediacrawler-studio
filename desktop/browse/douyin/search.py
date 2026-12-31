"""抖音拟人搜索：在搜索框里打字、回车，结果出来后慢慢往下滑，滑到底页面自己加载下一页；
数据从页面自己发出的搜索接口响应里读，不额外发请求。每次回车、每次滑出新的一页各算一个访问动作，
照常经 desktop.pacing 排队；页面上弹出验证就停，窗口留在验证页。鼠标、滚动和验证检查用 desktop.browse 的那一套"""
import asyncio
import json
from urllib.parse import parse_qs, unquote, urlparse

from desktop.pacing import acting
from desktop.paging import CreatorError, decode_cursor, encode_cursor, invalid_cursor, is_index

from ..interaction import BOTTOM_WAIT, CannotInput, CannotScroll, pause
from . import look

SEARCH_PATHS = ('/aweme/v1/web/general/search/stream/', '/aweme/v1/web/general/search/single/', '/aweme/v1/web/search/item/')
FIRST_WAIT, BOX_WAIT = 20, 5000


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


def is_search(url, query=None):
    parsed = urlparse(url)
    keyword = parse_qs(parsed.query).get('keyword')
    return (parsed.hostname in ('www.douyin.com', 'douyin.com') and parsed.path in SEARCH_PATHS
            and (not keyword or not query or keyword == [query]))


# 从首页、精选、推荐里搜，结果页地址的前半段各不相同
SEARCH_PLACES = ('', '/jingxuan', '/root')


def on_results(url, query):
    parsed = urlparse(url)
    return parsed.hostname in ('www.douyin.com', 'douyin.com') and unquote(parsed.path) in tuple(f'{place}/search/{query}' for place in SEARCH_PLACES)


class Responses:
    """收集页面自己加载的搜索结果，一次取一页"""

    def __init__(self, page, query=None):
        self.page, self.queue = page, asyncio.Queue()
        self.query, self.reading = query, set()
        self.listener = self.handler

    def handler(self, response):
        if is_search(response.url, self.query):
            task = asyncio.create_task(self.take(response))
            self.reading.add(task)
            task.add_done_callback(self.reading.discard)

    async def take(self, response):
        try:
            text = await response.text()
        except Exception:
            return
        parts = parse_body(text)
        if parts:
            await self.queue.put(merge_pages(parts))

    def __enter__(self):
        self.page.on('response', self.listener)
        return self

    def __exit__(self, *_):
        self.page.remove_listener('response', self.listener)
        for task in self.reading:
            task.cancel()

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


async def type_query(browser, query):
    """页面可能同时保留隐藏的旧搜索框。"""
    box = browser.page.locator('[data-e2e="searchbar-input"]').filter(visible=True).first
    try:
        await browser.site.text.fill(box, query, sequential=True, timeout=BOX_WAIT)
        await pause(0.4, 1.2)
        await browser.guard()
        await browser.site.text.submit(box, query, timeout=BOX_WAIT)
    except CannotInput as error:
        await browser.missing('搜索框', error)


async def scroll_for_more(browser, responses):
    """往下滑到页面加载出新的一页；到底也没有就如实报，不当成搜完了"""
    try:
        found = await browser.site.roll(responses.next)
    except CannotScroll as error:
        await browser.missing('下一页结果', error)
    return found or await browser.missing('下一页结果', f'滑到底了，上一页说还有，等了 {BOTTOM_WAIT} 秒没加载出来')


async def check_page(runner, response):
    """页面上弹出验证、或接口说要验证：进冷却、报验证，窗口留在验证页给人处理"""
    await runner.browser.check()
    if (response.get('search_nil_info') or {}).get('search_nil_type') == 'verify_check':
        runner.browser.require_verification()
    if response.get('status_code') == 8:
        raise CreatorError('AUTH_REQUIRED', '登录已失效，请重新扫码')


async def human_search(runner, query, cursor, save):
    """按页面和页内偏移续采。只读了一部分时，先消费同一份响应，不能直接滑到下一页"""
    state = decode_cursor(cursor, 'search')
    if state and (not state.get('h') or not isinstance(state.get('q'), str) or not is_index(state.get('n'), 1)
                  or query and query != state['q']):
        raise invalid_cursor()
    query = state.get('q') or query
    seen, skip = state.get('n', 0), state.get('s', 0)
    browser, store = runner.browser, runner.store
    requested = runner.request.get('max_pages')
    pages = requested if isinstance(requested, int) and requested > 0 else 1

    def publish(more, **extra):
        cursor = encode_cursor('search', q=query, h=1, n=seen, **extra) if more else None
        runner.emit('page', has_more=more, next_cursor=cursor)

    continuing = bool(state) and on_results(runner.page.url, query)
    cached = None
    if continuing and 'modal_id' in parse_qs(urlparse(runner.page.url).query):
        await browser.check()
        raise CreatorError('PAGE_CHANGED', '搜索结果上还开着作品，请先回到列表再续采')
    if skip:
        await browser.check()
        content = await browser.cache.read('search', state['token']) if continuing and state.get('token') else {}
        if not content or content.get('query') != query:
            raise CreatorError('INVALID_CURSOR', '这页搜索结果已更新或过期，请从第一页重新开始')
        cached = content['response']
        if skip >= len(cached['data']):
            raise invalid_cursor()
    elif state and not continuing:
        runner.emit('log', level='info', event='browse-restart', detail={'reason': 'page-moved'})
        seen = 0

    with Responses(runner.page, query) as responses:
        for index in range(pages):
            with acting():
                if index == 0 and cached:
                    response = cached
                else:
                    response = await load_results(runner, responses, query, index == 0 and not continuing)
                    seen += 1
                    browser.look(look.cards(len(response['data'])))
                for offset in range(skip, len(response['data'])):
                    if len(store.ids) >= store.limit:
                        token = await browser.cache.save('search', {'query': query, 'response': response})
                        if not token:
                            raise CreatorError('STORAGE_ERROR', '无法暂存这一页剩余的搜索结果')
                        publish(True, s=offset, token=token)
                        return
                    await save(response['data'][offset])
                skip = 0
                more = response.get('has_more') not in (False, 0)
                publish(more)
                if not more or len(store.ids) >= store.limit:
                    return


async def load_results(runner, responses, query, first):
    browser = runner.browser
    if first:
        async with browser.step('search'):
            await type_query(browser, query)
            response = await responses.next(FIRST_WAIT)
        if response is None:
            await browser.missing('搜索结果', f'回车后等了 {FIRST_WAIT} 秒')
    else:
        async with browser.step('search_page'):
            response = await scroll_for_more(browser, responses)
    await check_page(runner, response)
    # 同一次滚动可能带回多份响应，任何一份要求验证或登录都必须停
    await asyncio.sleep(1.5)
    for extra in responses.drain():
        await check_page(runner, extra)
        response['data'] += extra.get('data') or []
        response.update({k: extra[k] for k in ('has_more', 'cursor', 'search_nil_info') if k in extra})
    await browser.check()
    return response
