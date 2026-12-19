import asyncio

import httpx
import pytest

from tools import browser_transport
from tools.browser_transport import BrowserTransport, browser_headers, use_browser
from tools.httpx_util import make_async_client


class FakePage:
    def __init__(self, url='https://www.douyin.com/', result=None):
        self.url = url
        self.calls = []
        self.result = result or {'status': 200, 'headers': [['content-type', 'application/json'], ['content-encoding', 'gzip']],
                                 'text': '{"ok": 1}'}

    async def evaluate(self, script, payload):
        self.calls.append(payload)
        return self.result


class Fallback(httpx.AsyncBaseTransport):
    def __init__(self):
        self.urls = []

    async def handle_async_request(self, request):
        self.urls.append(str(request.url))
        return httpx.Response(200, content=b'cdn', request=request)


def run(coro):
    return asyncio.run(coro)


def test_platform_api_goes_through_page_fetch_with_browser_owned_headers_removed():
    page, fallback = FakePage(), Fallback()

    async def go():
        async with httpx.AsyncClient(transport=BrowserTransport(page, fallback)) as client:
            return await client.get('https://www.douyin.com/aweme/v1/web/general/search/single/', params={'keyword': '大理'},
                                    headers={'User-Agent': 'HeadlessChrome', 'Cookie': 'a=1', 'Referer': 'https://www.douyin.com/',
                                             'sec-ch-ua': '"Windows"', 'X-S': 'sig', 'Accept': 'application/json'})

    response = run(go())
    assert response.json() == {'ok': 1} and response.status_code == 200
    sent = page.calls[0]
    assert sent['method'] == 'GET' and 'keyword=%E5%A4%A7%E7%90%86' in sent['url'] and sent['body'] is None
    names = {key.lower() for key in sent['headers']}
    assert names == {'x-s', 'accept'}  # UA、Cookie、Referer、sec-ch-ua 都交给浏览器
    assert not fallback.urls


def test_post_body_is_forwarded_as_text():
    page = FakePage('https://www.xiaohongshu.com/explore')

    async def go():
        async with httpx.AsyncClient(transport=BrowserTransport(page, Fallback())) as client:
            await client.post('https://edith.xiaohongshu.com/api/sns/web/v1/search/notes', content='{"keyword":"露营"}',
                              headers={'content-type': 'application/json;charset=UTF-8'})

    run(go())
    assert page.calls[0]['body'] == '{"keyword":"露营"}' and page.calls[0]['headers']['content-type'].startswith('application/json')


def test_cdn_and_unopened_page_fall_back_to_direct():
    fallback = Fallback()

    async def go(page, url):
        async with httpx.AsyncClient(transport=BrowserTransport(page, fallback)) as client:
            return (await client.get(url)).content

    page = FakePage()
    assert run(go(page, 'https://v26-web.douyinvod.com/video.mp4')) == b'cdn'
    blank = FakePage('about:blank')
    assert run(go(blank, 'https://www.douyin.com/aweme/v1/web/aweme/detail/')) == b'cdn'
    assert not page.calls and not blank.calls


def test_fetch_errors_become_httpx_errors():
    async def go(result):
        async with httpx.AsyncClient(transport=BrowserTransport(FakePage(result=result), Fallback())) as client:
            await client.get('https://api.bilibili.com/x/web-interface/nav')

    with pytest.raises(httpx.ReadTimeout):
        run(go({'error': 'timeout'}))
    with pytest.raises(httpx.ConnectError):
        run(go({'error': 'TypeError: Failed to fetch'}))


def test_make_async_client_uses_bound_page_only_without_proxy():
    page = FakePage()

    async def go():
        use_browser(page)
        bound = make_async_client()
        proxied = make_async_client(proxy='http://127.0.0.1:9')
        kinds = type(bound._transport).__name__, type(proxied._transport).__name__
        await bound.aclose()
        await proxied.aclose()
        return kinds

    assert run(go()) == ('BrowserTransport', 'AsyncHTTPTransport')
    assert browser_transport.BROWSER_PAGE.get() is None  # 绑定只在那个任务里有效


def test_browser_headers_keeps_signatures():
    kept = browser_headers({'X-S': '1', 'X-T': '2', 'x-S-Common': '3', 'X-B3-Traceid': '4', 'Origin': 'o', 'Host': 'h',
                            'sec-fetch-site': 'same-site', 'priority': 'u=1, i'})
    assert set(kept) == {'X-S', 'X-T', 'x-S-Common', 'X-B3-Traceid'}
