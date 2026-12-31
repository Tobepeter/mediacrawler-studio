"""把单页交互接到 MediaCrawler 的访问额度、窗口占用、验证和会话缓存。"""
import asyncio
import time
from contextlib import asynccontextmanager

from desktop.pacing import PLATFORMS, linger, reporter, start_cooldown, visit
from desktop.paging import CreatorError

from .interaction import CannotScroll, Site
from .list_cache import ListCache
from .stroll import Stroll


class BrowserClient:
    """每个页面客户端只管理自己的监听器，借用 runner 的页面。"""

    def __init__(self, runner, platform, kinds=None, *, note=None):
        self.platform, self.name = platform, PLATFORMS[platform].name
        self.runner, self.page = runner, runner.page
        self.report, self.limit = reporter(runner.emit), runner.request.get('waitLimit')
        self.session = (runner.request.get('cdp') or {}).get('session')
        self.cache = ListCache(self.page, self.session)
        self.stroll = Stroll(platform)
        self.look_until = runner.request.get('lookUntil') or 0
        self.site = Site(self.page, kinds, at=runner.request.get('mouse'), note=note, before_scroll=self.check)
        self.hand = self.site.hand

    def close(self):
        self.site.close()

    @asynccontextmanager
    async def step(self, group, limit=None):
        """一个访问动作：看完手上的、确认还没逛太久，再排队去做；做完看一眼有没有弹验证"""
        self.stroll.check()
        await self.check()
        await linger(self.platform, self.look_until, self.report)
        async with visit(self.platform, group, self.report, self.limit if limit is None else limit):
            await self.guard()
            self.stroll.turn()
            yield
            await self.check()

    def look(self, seconds):
        self.look_until = max(self.look_until, time.time() + seconds)

    async def guard(self):
        """排队、等待期间人可能接手，或页面可能已经弹出验证"""
        await self.check()
        if self.session:
            from mediacrawler_cli import chrome
            if await asyncio.to_thread(chrome.in_use, chrome.read(self.session)):
                raise CreatorError('WINDOW_IN_USE', '你正在使用采集窗口，已暂停操作', retry_after=chrome.USING_SECONDS)

    async def check(self):
        """弹出验证就暂停，窗口留给人处理。"""
        from desktop.health import verification
        if (await verification(self.page))['status'] == 'detected':
            self.require_verification()

    def require_verification(self):
        seconds = start_cooldown(self.platform)
        self.runner.emit('log', level='warn', event='browse-verification', detail={'url': self.page.url.split('?')[0]})
        raise CreatorError('SEARCH_VERIFICATION_REQUIRED', f'{self.name}要求验证，访问暂停约 {-(-seconds // 60)} 分钟', retry_after=seconds)

    def page_error(self, name, why):
        return CreatorError('PAGE_CHANGED', f'{self.name}页面没有加载出{name}（{why}），可以稍后再试；急用可以加 --browse api')

    async def missing(self, name, why):
        await self.check()
        raise self.page_error(name, why)

    async def scroll_on(self, group, mine, name):
        load = self.site.take(mine)
        if load:
            return load
        async with self.step(group):
            return await self.scroll(mine, name)

    async def scroll(self, match, name):
        try:
            return await self.site.scroll(match)
        except CannotScroll as error:
            await self.missing(name, error)

    async def expect(self, match, seconds, name):
        return await self.site.wait(match, seconds) or await self.missing(name, f'等了 {seconds} 秒，{self.site.received()}')
