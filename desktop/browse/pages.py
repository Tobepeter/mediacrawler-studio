"""列表、临时详情页与评论。页面只产生数据，沿用平台原有的存储和分页格式。"""
import re
from contextlib import asynccontextmanager
from copy import copy
from urllib.parse import urlparse

from playwright.async_api import Error as PlaywrightError

from desktop.health import verification
from desktop.paging import CreatorError, invalid_cursor
from .client import BrowserClient
from .interaction import CannotClick, CannotInput, CannotScroll, Site

FIND_PAGES = 12


class Pages(BrowserClient):
    def __init__(self, runner, api, kinds):
        super().__init__(runner, runner.platform, kinds)
        self.update_cookies, self.pong = api.update_cookies, api.pong
        self.page_token = runner.request.get('pageToken')
        self.resume = None
        self.work = None
        self.sources = {}

    async def check_page(self, page):
        if page.is_closed():
            raise self.page_error('内容', '标签页已关闭')
        state = await verification(page)
        if (state['status'] == 'detected' or '/captcha' in urlparse(page.url).path
                or await page.locator('.geetest_panel:visible,iframe[src*="captcha"]:visible,.captcha-container:visible').count()
                or await page.get_by_text(re.compile('^(访问频次过高|访问频繁|请完成验证|拖动滑块|网络环境存在风险)')).first.is_visible()):
            self.require_verification()
        if state['status'] != 'not_detected':
            raise self.page_error('内容', '无法确认页面状态')
        login = ('img.qrcode-img:visible,button:text-is("登录"):visible' if self.platform == 'xhs'
                 else '.bili-login-panel:visible,.bili-mini-mask:visible')
        if await page.locator(login).count():
            raise CreatorError('AUTH_REQUIRED', '请先在采集窗口登录')

    async def check(self):
        await self.check_page(self.page)

    @asynccontextmanager
    async def step(self, group, limit=None):
        try:
            async with super().step(group, limit):
                yield
        except (CannotClick, CannotInput, CannotScroll, PlaywrightError) as error:
            await self.missing('内容', '控件没有就绪' if isinstance(error, PlaywrightError) else str(error))

    def unpack(self, load):
        code = load.data.get('code')
        if code in (-412, -352, 300012, 300013) or load.data.get('success') is False and '验证' in str(load.data.get('msg')):
            self.require_verification()
        if code != 0 or not isinstance(load.data.get('data'), dict):
            raise self.page_error(load.kind, '页面未返回有效数据')
        return load.data['data']

    async def response(self, kind, match=lambda load: True, site=None):
        site = site or self.site
        load = await site.wait(lambda x: x.kind == kind and match(x), 12)
        await self.check_page(site.page)
        if not load:
            raise self.page_error(kind, '未收到匹配的页面数据')
        return self.unpack(load)

    async def listing(self, kind, key, position, fetch):
        """第一页新开，页内续取原快照，下一批必须紧接上一批。缓存绑定原文档及其地址。"""
        previous = {}
        if self.page_token:
            previous = await self.cache.read(kind, self.page_token)
            if not previous or previous['key'] != key or previous['url'] != self.page.url:
                raise invalid_cursor()
            if previous['position'] == position:
                return previous['data']
            if previous['following'] != position:
                raise invalid_cursor()
        try:
            data, following = await fetch(bool(previous))
        except PlaywrightError:
            await self.missing('列表', '页面未就绪')
        content = dict(key=key, url=self.page.url, position=position, following=following, data=data)
        self.page_token = await self.cache.save(kind, content)
        if not self.page_token:
            raise self.page_error('列表', '无法记录续采位置')
        return data

    async def advance(self, kind, area='html', match=lambda load: True, *, inset=0, site=None):
        """在实际可见区域内滚动。列表右侧可以是另一个独立滚动的面板。"""
        site = site or self.site
        target = site.page.locator(area)
        test = lambda x: x.kind == kind and match(x)
        load = site.take(test)
        while not load:
            await self.guard()
            await self.check_page(site.page)
            box = await target.evaluate("""(e,inset) => {
              const r=e.getBoundingClientRect(), top=Math.max(0,r.top), bottom=Math.min(innerHeight,r.bottom)
              const x=r.left+(inset || Math.min(225,r.width/3)), y=top+(bottom-top)*.58
              if (bottom<=top || !e.contains(document.elementFromPoint(x,y))) return null
              return [x,y,e.scrollTop,e.clientHeight,e.scrollHeight]
            }""", inset)
            if not box:
                raise self.page_error(kind, '滚动区不在视口内或被遮挡')
            x, y, start, height, total = box
            if start + height >= total - 2:
                load = await site.wait(test, 4)
                break
            await site.hand.move(x, y)
            await site.hand.flick(round(height * .81))
            load = await site.wait(test, 1.4)
            if not load and await target.evaluate('e=>e.scrollTop') <= start:
                raise self.page_error(kind, '滚动无进展')
        await self.check_page(site.page)
        if not load:
            raise self.page_error(kind, '列表没有加载下一批')
        return self.unpack(load)

    @asynccontextmanager
    async def detail_site(self, url, host, link=None):
        """单个链接留在主页面，列表里无法直接点击的作品用临时页，避免丢失列表位置。"""
        if self.runner.request.get('mode') == 'link':
            await self.site.open(url)
            await self.check()
            yield self.site
            return
        if link:
            async with self.page.expect_popup(timeout=10000) as popup:
                await self.hand.click(link)
            tab = await popup.value
        else:
            tab = await self.page.context.new_page()
        site = Site(tab, self.site.kinds)
        try:
            if link:
                await tab.wait_for_load_state('domcontentloaded', timeout=15000)
            else:
                await site.open(url)
            await self.check_page(tab)
            if urlparse(tab.url).hostname != host:
                raise self.page_error('详情', '目标站点发生变化')
            opened = tab.url
            yield site
            await self.guard()
            await self.check_page(tab)
            if tab.url == opened:
                await tab.close()
        finally:
            site.close()

    async def collect_comments(self, collector, item):
        """批量采集时，评论只在独立标签里读，不能把还要续采的列表导航走。"""
        if self.runner.request.get('mode') == 'link':
            return await collector.fetch(item)
        await self.guard()
        tab = await self.page.context.new_page()
        reader = copy(self)
        reader.page = tab
        reader.site = Site(tab, self.site.kinds, before_scroll=reader.guard)
        reader.hand = reader.site.hand
        separate = copy(collector)
        separate.client = reader
        try:
            await separate.fetch(item)
            await reader.guard()
            await tab.close()
        finally:
            reader.close()

    async def comment_record(self, source, parent, cursor):
        """评论页排序可能改变。只在同一文档接着翻，不重开作品寻找旧楼层。"""
        if not self.page_token:
            await self.runner.detail()
            return next(iter(self.runner.store.items.values()), None)
        old = await self.cache.read('comments', self.page_token)
        if (not old or old['source'] != source or old['url'] != self.page.url
                or old['parent'] != parent or old['next'] != cursor):
            raise invalid_cursor()
        self.work = old['record']['id'].split(':', 1)[1]
        self.threads = {}
        self.resume = old
        return old['record']

    async def remember_comments(self, record, source, parent, following):
        minimal = {k: record[k] for k in ('id', 'url')}
        content = dict(record=minimal, url=self.page.url, source=source, parent=parent, next=following)
        if parent:
            content['root'] = self.root
        self.page_token = await self.cache.save('comments', content)
        if not self.page_token:
            raise self.page_error('评论', '无法记录续采位置')

    async def find_comment(self, identity, wanted, parent=None):
        if self.resume:
            if parent:
                return self.resume['root']
            async with self.step('comment'):
                return await self.more_comments(identity, wanted)
        if self.work != identity:
            await self.open_comments(identity)
        pos, visited = self.first, set()
        while True:
            if pos not in self.threads:
                if parent and len(visited) >= FIND_PAGES:
                    raise CreatorError('NOT_REACHED', f'已查看 {FIND_PAGES} 页评论，仍未找到目标楼层，未继续翻页')
                async with self.step('comment'):
                    self.threads[pos] = await self.more_comments(identity, pos)
            data = self.threads[pos]
            if parent is None and pos == wanted:
                return data
            for row in data.get(self.rows) or []:
                if parent and str(row.get(self.row_id)) == parent:
                    return row
            following = self.next_comment(data)
            if following is None:
                if parent:
                    raise CreatorError('NOT_FOUND', '没有找到指定的主评论')
                raise invalid_cursor()
            visited.add(pos)
            if following in visited:
                raise self.page_error('评论', '网站重复返回同一个翻页位置')
            pos = following
