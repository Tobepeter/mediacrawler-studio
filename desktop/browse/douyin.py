"""像人一样用抖音网页：刷精选、看作品、翻评论、看博主

方法名、参数和返回值与接口客户端（media_platform.douyin.client）一致，上层的解析、游标和保存照用；
区别是数据来自页面自己加载的响应，不另外发请求。所有动作先在 desktop.pacing 排队"""
import random
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import urlparse

from desktop.browse import look
from desktop.browse.hand import CannotClick, Hand
from desktop.browse.site import Site, pause
from desktop.browse.stroll import Stroll
from desktop.pacing import THROTTLE_CODES, has_spare_time, linger, reporter, visit
from desktop.paging import CreatorError

HOME = 'https://www.douyin.com/jingxuan'
WORK_ID = re.compile(r'(?:/video/|/note/|[?&]modal_id=)(\d+)')
EXPAND = re.compile(r'^\s*展开\s*(更多|\d+\s*条回复)\s*$')
KINDS = {
    'feed': '/web/module/feed',
    'detail': '/web/aweme/detail',
    'replies': '/web/comment/list/reply',
    'comments': '/web/comment/list',
    'profile': '/web/user/profile/other',
    'posts': '/web/aweme/post',
}
# 页面里还没走通或一搜就要验证的，明确走接口；其他方法不提供，免得悄悄退回接口
FROM_API = ('search_info_by_keyword', 'resolve_short_url', 'update_cookies', 'pong')
# 随便看看的概率；只是顺手，时间紧或额度不够就不做
GLANCE_CHANCE = 0.35


def gone(load):
    """页面明说这条作品没有了：不存在、已删除或不可见"""
    return load.kind == 'detail' and not load.data.get('aweme_detail') and bool((load.data.get('filter_detail') or {}).get('filter_reason'))


def merge(load, rest, rows):
    """一次滑动常常连着加载几页，合成一页交出去，不丢"""
    pages = [load, *rest]
    return {**load.data, **{key: pages[-1].data.get(key) for key in ('cursor', 'has_more')},
            rows: [row for page in pages for row in page.data.get(rows) or []]}


class DouyinBrowser:
    def __init__(self, runner, api):
        self.runner, self.page = runner, runner.page
        self.report, self.limit = reporter(runner.emit), runner.request.get('waitLimit')
        self.hand = Hand(self.page, runner.request.get('mouse'))
        self.comments = {}  # 见过的评论，有的回复直接随评论给出
        self.site = Site(self.page, self.hand, KINDS, self.note)
        self.stroll = Stroll('dy')
        self.look_until = runner.request.get('lookUntil') or 0  # 眼前这样东西看到几点
        self.opened, self.glanced = '', False
        for name in FROM_API:
            setattr(self, name, getattr(api, name))

    def close(self):
        self.site.close()

    def note(self, load):
        if load.kind == 'comments':
            self.comments.update({str(row.get('cid')): row for row in load.data.get('comments') or []})

    # 推荐

    async def get_home_feed(self, page=1, count=20):
        """精选首页：第一页是打开它，之后接着往下滑"""
        wanted = lambda load: load.kind == 'feed' and load.data.get('aweme_list')
        if page > 1 and self.at(HOME):
            async with self.step('feed_page'):
                load = await self.site.scroll(wanted) or await self.missing('推荐')
        else:
            async with self.step('feed'):
                await self.site.open(HOME)
                load = await self.site.wait(wanted, 15) or await self.missing('推荐')
        page = merge(load, await self.following(wanted), 'aweme_list')
        self.look(look.cards(len(page['aweme_list'])))
        return page

    # 作品

    async def get_video_by_id(self, aweme_id):
        """打开作品页，和点开别人发来的链接一样"""
        await self.glance()
        mine = lambda load: load.kind == 'detail' and load.query.get('aweme_id') == aweme_id
        async with self.step('detail'):
            await self.open(self.work_url(aweme_id))
            found = lambda load: mine(load) and load.data.get('aweme_detail')
            load = await self.site.wait(lambda load: found(load) or mine(load) and gone(load), 15)
            if load and gone(load):
                # 页面会重复请求几次，再等等有没有带内容的
                load = await self.site.wait(found, 3)
                if not load:
                    return {}
            detail = load.data['aweme_detail'] if load else await self.missing('作品')
        self.look(look.work(detail))
        return detail

    async def record(self, url):
        """只看评论时不用取详情，认出是哪条作品就够"""
        if urlparse(url).hostname == 'v.douyin.com':
            url = await self.resolve_short_url(url)
        found = WORK_ID.search(url or '')
        if not found:
            raise CreatorError('NOT_FOUND', '没有找到这条作品，请使用作品页面的完整链接')
        return {'id': f'dy:{found.group(1)}', 'platform': 'dy', 'url': self.work_url(found.group(1))}

    async def get_aweme_comments(self, aweme_id, cursor=0):
        mine = lambda load: load.kind == 'comments' and load.query.get('aweme_id') == aweme_id
        load = await self.listing(self.work_url(aweme_id), 'detail', 'comment', mine, 'cursor', str(cursor or 0), '评论')
        page = merge(load, await self.following(mine), 'comments')
        self.look(look.comments(page['comments']))
        return page

    async def get_sub_comments(self, aweme_id, comment_id, cursor=0):
        """滑到那条评论，点“展开回复”；评论元素上带着编号，不会点错"""
        if not re.fullmatch(r'\d+', str(comment_id)):
            raise CreatorError('NOT_FOUND', '没有找到这条评论')
        url, wanted = self.work_url(aweme_id), str(cursor or 0)
        mine = lambda load: load.kind == 'replies' and load.query.get('comment_id') == str(comment_id)
        item = self.page.locator('[data-e2e="comment-item"]').filter(has=self.page.locator(f'#tooltip_{comment_id}')).first
        # 按钮左边有段横线，点上去没反应，所以只认文字；点过一次后文字从“展开 N 条回复”变成“展开更多”
        more = item.locator('button').get_by_text(EXPAND).last
        load = None
        # 页面已经停在这条作品上就接着用，找不到要的那段再重新打开一次
        for reuse in (True, False) if self.at(url) else (False,):
            if not reuse:
                async with self.step('detail'):
                    await self.open(url)
                    await self.site.wait(lambda load: load.kind == 'comments', 12) or await self.missing('评论')
            if not await self.find(item):
                raise CreatorError('NOT_FOUND', '没有滑到这条评论，可能已删除或排得太靠后')
            row = self.comments.get(str(comment_id), {})
            total, shown = row.get('reply_comment_total') or 0, row.get('reply_comment') or []
            if wanted == '0' and shown and len(shown) >= total:
                # 回复都直接显示在评论下面，没有按钮可点
                return {'comments': shown, 'has_more': 0, 'cursor': len(shown)}
            while await more.count():
                async with self.step('comment'):
                    load = await self.expand(more, mine)
                if load.query.get('cursor', '0') == wanted:
                    self.look(look.comments(load.data.get('comments') or []))
                    return load.data
                if not load.data.get('has_more'):
                    break
        if load and not load.data.get('has_more'):
            raise CreatorError('INVALID_CURSOR', '页面里找不到上次的位置，请从第一页重新开始')
        if load or total:
            # 还有没展开的却找不到按钮，不能当成已经到底
            return await self.missing('回复')
        return {'comments': [], 'has_more': 0, 'cursor': cursor}

    async def find(self, item, pages=12):
        """往下翻评论，直到出现这一条"""
        for _ in range(pages):
            if await item.count():
                return True
            async with self.step('comment'):
                load = await self.site.scroll(lambda load: load.kind == 'comments')
            if not load:
                break
            await pause(0.5, 1.2)
        return bool(await item.count())

    async def expand(self, button, mine):
        try:
            if not await self.hand.reach(button):
                raise CannotClick('滑不到')
            await self.hand.click(button)
        except CannotClick as error:
            self.runner.emit('log', level='warn', event='browse-click', detail={'reason': str(error)})
            return await self.missing('回复')
        return await self.site.wait(mine, 10) or await self.missing('回复')

    # 博主

    async def get_user_info(self, sec_user_id):
        await self.glance()
        async with self.step('creator'):
            await self.open(self.creator_url(sec_user_id))
            load = await self.site.wait(lambda load: load.kind == 'profile' and load.query.get('sec_user_id') == sec_user_id, 15)
            return load.data if load else await self.missing('博主资料')

    async def get_user_aweme_posts(self, sec_user_id, max_cursor=''):
        # 多加载的几页留在手里，下一次直接取，翻页位置不会跳
        mine = lambda load: load.kind == 'posts' and load.query.get('sec_user_id') == sec_user_id
        load = await self.listing(self.creator_url(sec_user_id), 'creator', 'creator_page', mine, 'max_cursor', str(max_cursor or 0), '作品列表')
        self.look(look.cards(len(load.data.get('aweme_list') or [])))
        return load.data

    # 共用

    async def listing(self, url, opening, paging, mine, key, wanted, name):
        """取列表里从 wanted 开始的那一页：手里有就直接用，页面停在前面就接着滑，否则打开它从头滑过去"""
        exact = lambda load: mine(load) and load.query.get(key, '0') == wanted
        load = self.site.take(exact)
        if load:
            return load
        if self.opened == url and wanted == '0':
            # 刚打开，第一页还在路上
            load = await self.site.wait(exact, 8)
        elif self.at(url) and wanted != '0':
            load = await self.scroll_on(paging, mine)
        if load and exact(load):
            return load
        async with self.step(opening):
            await self.open(url)
            load = await self.site.wait(mine, 15) or await self.missing(name)
        while not exact(load):
            load = await self.scroll_on(paging, mine) if load.data.get('has_more') else None
            if not load:
                raise CreatorError('INVALID_CURSOR', '页面里找不到上次的位置，请从第一页重新开始')
        return load

    async def scroll_on(self, group, mine):
        load = self.site.take(mine)
        if load:
            return load
        async with self.step(group):
            return await self.site.scroll(mine)

    async def following(self, mine):
        """同一次滑动里紧跟着加载出来的几页"""
        await pause(0.8, 1.6)
        loads = []
        while load := self.site.take(mine):
            loads.append(load)
        return loads

    async def glance(self):
        """顺手的事：还停在首页时，偶尔先滑两下再去看别的；可以跳过，不影响要做的事"""
        if self.glanced or not self.at(HOME, 'https://www.douyin.com/') or random.random() > GLANCE_CHANCE or not has_spare_time(60):
            return
        self.glanced = True
        try:
            async with self.step('feed_page', 3):
                await self.hand.rest()
                for _ in range(random.randint(1, 3)):
                    await self.hand.flick(random.randint(300, 700))
                    await pause(0.8, 2.4)
        except CreatorError as error:
            if error.code not in THROTTLE_CODES:
                raise

    @asynccontextmanager
    async def step(self, group, limit=None):
        """一个访问动作：看完手上的、确认还没逛太久，再排队去做；做完看一眼有没有弹验证"""
        self.stroll.check()
        await linger('dy', self.look_until, self.report)
        async with visit('dy', group, self.report, self.limit if limit is None else limit):
            self.stroll.turn()
            yield
            await self.check()

    def look(self, seconds):
        self.look_until = max(self.look_until, time.time() + seconds)

    async def check(self):
        await self.site.check('dy', '抖音', self.runner.emit)

    async def missing(self, name):
        """该有的数据没出来：先看是不是弹了验证，不是就如实说页面不对，不退回接口"""
        await self.check()
        if self.site.take(gone):
            raise CreatorError('NOT_FOUND', '这条作品不存在、已删除或不可见')
        raise CreatorError('PAGE_CHANGED', f'抖音页面没有加载出{name}，可以稍后再试；急用可以加 --browse api')

    async def open(self, url):
        await self.site.open(url)
        self.opened = url

    def at(self, *urls):
        """页面现在是不是停在这里；图文会从 /video/ 跳到 /note/，按编号认"""
        path = urlparse(self.page.url).path.rstrip('/')
        found = WORK_ID.search(path)
        works = [WORK_ID.search(url) for url in urls]
        return any(urlparse(url).path.rstrip('/') == path or (found and work and found.group(1) == work.group(1)) for url, work in zip(urls, works))

    @staticmethod
    def work_url(aweme_id):
        return f'https://www.douyin.com/video/{aweme_id}'

    @staticmethod
    def creator_url(sec_user_id):
        return f'https://www.douyin.com/user/{sec_user_id}'
