"""平台接口改由页面里的 fetch 发出：UA、Cookie、TLS、HTTP/2、Referer 都是浏览器自己的

httpx 照常拼地址、编码参数、带签名头，只有最后“发出去”这一步换成页面里的 fetch，
返回仍是 httpx.Response，上层解析不用改。只接管平台接口的域名，CDN 下载等照旧直连
"""
import contextvars
import os
import sys

import httpx

# 当前任务绑定的平台页面；DesktopCrawler.setup 打开页面后设置，子任务自动继承
BROWSER_PAGE = contextvars.ContextVar('browser_page', default=None)

# 浏览器自己决定、页面脚本不能也不该设置的头：交给浏览器按真实情况填
BROWSER_OWNED = {
    'cookie', 'user-agent', 'host', 'origin', 'referer', 'content-length', 'accept-encoding', 'connection',
    'accept-language', 'cache-control', 'pragma', 'priority', 'te', 'keep-alive', 'transfer-encoding',
}

# 只接管这些站点的接口；媒体 CDN（douyinvod、xhscdn、bilivideo 等）不在里面
API_SUFFIXES = ('douyin.com', 'xiaohongshu.com', 'bilibili.com')

FETCH = """async ({url, method, headers, body, timeout}) => {
  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeout)
  try {
    const response = await fetch(url, {method, headers, body, credentials: 'include', signal: controller.signal})
    return {status: response.status, headers: [...response.headers], text: await response.text()}
  } catch (error) {
    return {error: String(error && error.name === 'AbortError' ? 'timeout' : error)}
  } finally {
    clearTimeout(timer)
  }
}"""


def browser_headers(headers):
    return {key: value for key, value in headers.items()
            if key.lower() not in BROWSER_OWNED and not key.lower().startswith(('sec-', 'proxy-'))}


def routed(url, page):
    host = url.host or ''
    page_url = getattr(page, 'url', '') or ''
    # 页面还没打开平台网站时 fetch 会变成跨站请求，不如不接管
    return page_url.startswith('https://') and any(host == s or host.endswith('.' + s) for s in API_SUFFIXES)


class BrowserTransport(httpx.AsyncBaseTransport):
    def __init__(self, page, fallback=None):
        self.page = page
        self.fallback = fallback or httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request):
        if not routed(request.url, self.page):
            return await self.fallback.handle_async_request(request)
        body = await request.aread()
        timeout = (request.extensions.get('timeout') or {}).get('read') or 30
        result = await self.page.evaluate(FETCH, {
            'url': str(request.url), 'method': request.method, 'headers': browser_headers(request.headers),
            'body': body.decode('utf-8') if body else None, 'timeout': int(timeout * 1000),
        })
        if result.get('error'):
            if result['error'] == 'timeout':
                raise httpx.ReadTimeout('浏览器请求超时', request=request)
            raise httpx.ConnectError(f'浏览器请求失败：{result["error"]}', request=request)
        if os.environ.get('MEDIACRAWLER_TRACE_FETCH'):  # 调试用：确认哪些请求经浏览器发出
            print(f'fetch-trace {request.method} {request.url.host}{request.url.path} {result["status"]}', file=sys.stderr)
        headers = [(key, value) for key, value in result['headers'] if key.lower() not in ('content-encoding', 'content-length')]
        return httpx.Response(result['status'], headers=headers, content=result['text'].encode('utf-8'), request=request)

    async def aclose(self):
        await self.fallback.aclose()


def use_browser(page):
    """之后这个任务里平台客户端建的 httpx 客户端都经页面发请求"""
    BROWSER_PAGE.set(page)


def transport_for(kwargs):
    page = BROWSER_PAGE.get()
    if page is None or 'transport' in kwargs or kwargs.get('proxy'):
        return None
    return BrowserTransport(page, httpx.AsyncHTTPTransport(verify=kwargs.get('verify', True)))
