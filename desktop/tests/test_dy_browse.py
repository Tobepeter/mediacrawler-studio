"""抖音拟人搜索：打字回车拿第一页，往下滑拿下一页，游标续滑，弹验证就停"""
import asyncio
import json
from types import SimpleNamespace

import pytest

from desktop import dy_browse
from desktop.paging import CreatorError, decode_cursor


def body(ids, more=True, nil=None):
    value = {'status_code': 0, 'data': [{'type': 1, 'aweme_info': {'aweme_id': str(i)}} for i in ids], 'has_more': int(more)}
    if nil:
        value['search_nil_info'] = {'search_nil_type': nil}
    return json.dumps(value)


class Response:
    def __init__(self, url, text):
        self.url, self._text = url, text

    async def text(self):
        return self._text


class FakePage:
    """搜索框回车出第一页，往下滑到一定次数出下一页；记录键盘和滚轮动作"""

    def __init__(self, pages, captcha=False, url='https://www.douyin.com/jingxuan'):
        self.pages, self.captcha, self.url = list(pages), captcha, url
        self.handlers, self.typed, self.wheels, self.clicks, self.looks = [], [], 0, 0, []
        page = self

        class Keyboard:
            async def press(self, key):
                if key == 'Enter':
                    page.url = 'https://www.douyin.com/search/' + ''.join(page.typed) + '?type=general'
                    page.emit('/aweme/v1/web/general/search/stream/')

            async def type(self, char, delay=0):
                page.typed.append(char)

        class Hand:
            async def rest(self):
                pass

            async def click(self, target):
                page.clicks += 1

            async def flick(self, distance):
                page.wheels += 1
                if page.wheels % 6 == 0:
                    page.emit('/aweme/v1/web/general/search/single/')

        class Box:
            @property
            def first(self):
                return self

            async def wait_for(self, **kwargs):
                pass

            def filter(self, **kwargs):
                return self

            async def input_value(self):
                return ''.join(page.typed)

        self.keyboard, self.hand, self.box = Keyboard(), Hand(), Box()

    def emit(self, path):
        if self.pages:
            response = Response('https://www.douyin.com' + path + '?aid=6383', self.pages.pop(0))
            for handler in list(self.handlers):
                handler(response)

    def locator(self, selector):
        return self.box

    def on(self, event, handler):
        self.handlers.append(handler)

    def remove_listener(self, event, handler):
        self.handlers.remove(handler)

    async def roll(self, ready):
        while self.pages:
            await self.hand.flick(300)
            found = await ready(0.01)
            if found:
                return found
        return None

    async def check(self):
        if self.captcha:
            raise CreatorError('SEARCH_VERIFICATION_REQUIRED', '要求验证', retry_after=1800)

    async def missing(self, name, why):
        await self.check()
        raise CreatorError('PAGE_CHANGED', f'{name}：{why}')


def runner(page, limit=50, max_pages=1):
    events = []
    store = SimpleNamespace(ids=set(), limit=limit)
    browser = SimpleNamespace(page=page, hand=page.hand, site=page, check=page.check, missing=page.missing, step=page.step, look=page.looks.append)
    return SimpleNamespace(page=page, browser=browser, store=store, request={'max_pages': max_pages}, events=events,
                           emit=lambda kind, **detail: events.append((kind, detail)))


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    real = asyncio.sleep
    monkeypatch.setattr(dy_browse.asyncio, 'sleep', lambda seconds: real(0))
    monkeypatch.setattr(dy_browse, 'start_cooldown', lambda platform: 1800)
    monkeypatch.setattr(dy_browse.random, 'uniform', lambda low, high: low / 50)

    class Visit:
        def __init__(self, *args):
            self.args = args

        async def __aenter__(self):
            visits.append(self.args[1])

        async def __aexit__(self, *exc):
            return False
    visits = []
    monkeypatch.setattr(FakePage, 'step', lambda self, group: Visit('dy', group), raising=False)
    return visits


def run(runner_, cursor=None, query='大理 喜洲'):
    saved = []

    async def save(row):
        saved.append(row['aweme_info']['aweme_id'])
        runner_.store.ids.add(row['aweme_info']['aweme_id'])
    asyncio.run(dy_browse.human_search(runner_, query, cursor, save))
    return saved, [d for kind, d in runner_.events if kind == 'page'][-1]


def test_parse_body_reads_plain_and_streamed_json():
    assert dy_browse.parse_body('{"data": [1]}') == [{'data': [1]}]
    streamed = 'data: {"data": [{"a": 1}], "has_more": 1}\n\ndata: {"data": [{"a": 2}], "has_more": 0}\n'
    merged = dy_browse.merge_pages(dy_browse.parse_body(streamed))
    assert merged['data'] == [{'a': 1}, {'a': 2}] and merged['has_more'] == 0
    assert dy_browse.parse_body('<html>') == []


def test_types_query_then_scrolls_for_each_more_page(quick):
    page = FakePage([body([1, 2]), body([3, 4]), body([5], more=True)])
    saved, last = run(runner(page, max_pages=3))
    assert ''.join(page.typed) == '大理 喜洲' and page.clicks == 1
    assert saved == ['1', '2', '3', '4', '5'] and page.wheels >= 12
    assert len(page.looks) == 3  # 每页都要看一会儿
    assert quick == ['search', 'search_page', 'search_page']  # 回车和每次滑出新的一页各排一次队
    assert last['has_more'] and decode_cursor(last['next_cursor'], 'search') == {'v': 1, 'k': 'search', 'q': '大理 喜洲', 'h': 1, 'n': 3}


def test_cursor_keeps_scrolling_the_same_results_or_searches_again(quick):
    page = FakePage([body([1]), body([2], more=False)])
    _, first = run(runner(page))
    saved, last = run(runner(page), first['next_cursor'], query='')
    assert saved == ['2'] and len(page.typed) == len('大理 喜洲') and last == {'has_more': False, 'next_cursor': None}
    # 页面已经离开这个搜索结果：重新在搜索框里搜
    moved = FakePage([body([7])])
    saved, _ = run(runner(moved), first['next_cursor'], query='')
    assert saved == ['7'] and ''.join(moved.typed) == '大理 喜洲'


def test_stops_on_visible_captcha_or_verify_response(quick):
    with pytest.raises(CreatorError) as error:
        run(runner(FakePage([body([1])], captcha=True)))
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED' and error.value.retry_after == 1800
    with pytest.raises(CreatorError) as error:
        run(runner(FakePage([body([], nil='verify_check')])))
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED'


def test_no_results_after_enter_is_an_error_not_the_end(quick, monkeypatch):
    monkeypatch.setattr(dy_browse, 'FIRST_WAIT', 0.05)
    with pytest.raises(CreatorError) as error:
        run(runner(FakePage([])))
    assert error.value.code == 'PAGE_CHANGED'


def test_bottom_without_the_promised_page_is_not_the_end(quick):
    job = runner(FakePage([body([1])]), max_pages=2)
    with pytest.raises(CreatorError, match='上一页说还有') as error:
        run(job)
    # 已经拿到的和续页位置都在，下次接着来
    assert error.value.code == 'PAGE_CHANGED' and job.store.ids == {'1'}
    assert [detail for kind, detail in job.events if kind == 'page'][-1]['has_more']


def test_respects_limit_inside_a_page(quick):
    saved, last = run(runner(FakePage([body([1, 2, 3])]), limit=2))
    assert saved == ['1', '2'] and last['has_more']


def test_recognizes_results_opened_from_any_entry():
    for place in ('', '/jingxuan', '/root'):
        assert dy_browse.on_results(f'https://www.douyin.com{place}/search/%E5%A4%A7%E7%90%86?type=general', '大理')
    assert not dy_browse.on_results('https://www.douyin.com/user/search/%E5%A4%A7%E7%90%86', '大理')


def test_keeps_the_cursor_of_finished_pages_when_blocked_later(quick, monkeypatch):
    page = FakePage([body([1]), body([], nil='verify_check')])
    task = runner(page, max_pages=2)
    with pytest.raises(CreatorError):
        run(task)
    last = [d for kind, d in task.events if kind == 'page'][-1]
    assert decode_cursor(last['next_cursor'], 'search')['n'] == 1
