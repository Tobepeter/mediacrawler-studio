"""像人一样用抖音网页：刷精选、看作品、翻评论、看博主

方法名、参数和返回值与接口客户端（media_platform.douyin.client）一致，上层的解析、游标和保存照用；
区别是数据来自页面自己加载的响应，不另外发请求。所有动作先在 desktop.pacing 排队"""
import asyncio
import random
import re
import time
from contextlib import asynccontextmanager
from urllib.parse import parse_qs, urlparse

from desktop.browse import cards, look
from desktop.browse.hand import CannotClick, Hand
from desktop.browse.list_cache import ListCache
from desktop.browse.site import BOTTOM_WAIT, CannotScroll, Site, pause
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
# 找一条评论一次最多往下翻几页；到了会说明，再运行一次接着找
FIND_PAGES = 12


def gone(load):
    """页面明说这条作品没有了：不存在、已删除或不可见"""
    return load.kind == 'detail' and not load.data.get('aweme_detail') and bool((load.data.get('filter_detail') or {}).get('filter_reason'))


def merge(load, rest, rows):
    """一次滑动常常连着加载几页，合成一页交出去，不丢"""
    pages = [load]
    if rows == 'comments':
        # 响应可能重复或乱序，不能越过没收到的游标
        pending = {item.query.get('cursor', '0'): item for item in rest}
        pending.pop(load.query.get('cursor', '0'), None)
        while pages[-1].data.get('has_more'):
            following = pending.pop(str(pages[-1].data.get('cursor')), None)
            if not following:
                break
            pages.append(following)
    else:
        pages.extend(rest)
    result = {**load.data, **{key: pages[-1].data.get(key) for key in ('cursor', 'has_more')}, rows: []}
    key = 'cid' if rows == 'comments' else 'aweme_id'
    seen = set()
    for page in pages:
        for row in page.data.get(rows) or []:
            identity = row.get(key)
            if identity and identity in seen:
                continue
            seen.add(identity)
            result[rows].append(row)
    return result


class DouyinBrowser:
    def __init__(self, runner, api):
        self.runner, self.page = runner, runner.page
        self.report, self.limit = reporter(runner.emit), runner.request.get('waitLimit')
        self.hand = Hand(self.page, runner.request.get('mouse'))
        self.comments = {}  # 见过的评论，有的回复直接随评论给出
        self.site = Site(self.page, self.hand, KINDS, self.note, self.check)
        self.session = (runner.request.get('cdp') or {}).get('session')
        self.cache = ListCache(self.page, self.session)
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
                load = await self.scroll(wanted, '推荐') or await self.missing('推荐', '滑到底也没有新的')
        else:
            async with self.step('feed'):
                await self.site.open(HOME)
                load = await self.expect(wanted, 15, '推荐')
        page = merge(load, await self.following(wanted), 'aweme_list')
        await self.cache.save('feed', {'items': [row for row in page['aweme_list'] if row.get('aweme_id') and not row.get('cell_room')]})
        self.look(look.cards(len(page['aweme_list'])))
        return page

    # 作品

    async def get_video_by_id(self, aweme_id):
        """打开作品页，和点开别人发来的链接一样"""
        if self.at(HOME):
            target = await cards.visible_card(self, aweme_id)
            if target:
                async with self.step('detail'):
                    detail = await cards.from_card(self, aweme_id, *target)
                self.look(look.work(detail))
                return detail
        await self.glance()
        mine = lambda load: load.kind == 'detail' and load.query.get('aweme_id') == aweme_id
        async with self.step('detail'):
            await self.open(self.work_url(aweme_id))
            found = lambda load: mine(load) and (load.data.get('aweme_detail') or {}).get('aweme_id') == aweme_id
            load = await self.site.wait(lambda load: found(load) or mine(load) and gone(load), 15)
            if load and gone(load):
                # 页面会重复请求几次，再等等有没有带内容的
                load = await self.site.wait(found, 3)
                if not load:
                    return {}
            if not load:
                await self.missing('作品', f'等了 15 秒，{self.site.received()}')
            detail = load.data['aweme_detail']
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
        mine = lambda load: load.kind == 'replies' and load.query.get('comment_id') == str(comment_id) and load.query.get('item_id', aweme_id) == aweme_id
        comments = lambda load: load.kind == 'comments' and load.query.get('aweme_id') == aweme_id
        item = self.page.locator('[data-e2e="comment-item"]').filter(has=self.page.locator(f'#tooltip_{comment_id}:visible'), visible=True).last
        # 按钮左边有段横线，点上去没反应，所以只认文字；点过一次后文字从“展开 N 条回复”变成“展开更多”
        more = item.locator('button').get_by_text(EXPAND).last
        load = None
        # 页面已经停在这条作品上就接着用，找不到要的那段再重新打开一次
        for reuse in (True, False) if self.at(url) else (False,):
            if not reuse:
                async with self.step('detail'):
                    await self.open(url)
                    await self.expect(comments, 12, '评论')
            await self.find(item, comments)
            row = self.comments.get(str(comment_id))
            if row and not row.get('reply_comment_total') and not await more.count():
                # 标着没有回复，不用重新打开再找
                return {'comments': [], 'has_more': 0, 'cursor': cursor}
            row = row or {}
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
            return await self.missing('回复', f'评论标着 {total} 条回复，却没有找到展开按钮')
        return {'comments': [], 'has_more': 0, 'cursor': cursor}

    async def find(self, item, comments):
        """往下翻评论，直到出现这一条；翻到底才说没有"""
        more = False
        for _ in range(FIND_PAGES):
            if await item.count():
                return
            async with self.step('comment'):
                load = await self.scroll(comments, '评论')
            if not load:
                if more:
                    await self.missing('评论', f'滑到底了，页面说还有，等了 {BOTTOM_WAIT} 秒没加载出来')
                raise CreatorError('NOT_FOUND', '评论翻到底也没有这一条，可能已删除')
            more = load.data.get('has_more')
            await pause(0.5, 1.2)
        if not await item.count():
            raise CreatorError('NOT_REACHED', f'往下翻了 {FIND_PAGES} 页还没看到这条评论，不代表没有；再运行一次会从这里接着找')

    async def expand(self, button, mine):
        try:
            await self.hand.reach(button)
            await self.hand.click(button)
        except CannotClick as error:
            await self.missing('回复', error)
        return await self.expect(mine, 10, '回复')

    # 博主

    async def get_user_info(self, sec_user_id):
        await self.glance()
        async with self.step('creator'):
            await self.open(self.creator_url(sec_user_id))
            load = await self.expect(lambda load: load.kind == 'profile' and load.query.get('sec_user_id') == sec_user_id, 15, '博主资料')
            return load.data

    async def get_user_aweme_posts(self, sec_user_id, max_cursor=''):
        url, wanted = self.creator_url(sec_user_id), str(max_cursor or 0)
        mine = lambda load: load.kind == 'posts' and load.query.get('sec_user_id') == sec_user_id
        # 只有带游标续采才消费上一条命令的缓存，新采第一页始终取新数据
        if self.runner.request.get('cursor') and self.at(url) and not self.opened:
            saved = await self.cache.read('posts')
            if saved.get('creator') == sec_user_id and wanted in saved.get('pages', {}):
                await self.guard()
                return saved['pages'][wanted]
        load = await self.listing(url, 'creator', 'creator_page', mine, 'max_cursor', wanted, '作品列表')
        if self.at(url) and load.data.get('aweme_list') and not load.data.get('status_code'):
            # 这一页可能只取了前几条。另把已经收到的后续页按各自请求游标记下
            await pause(0.3, 0.6)
            pages = {row.query.get('max_cursor', '0'): row.data for row in self.site.loads
                     if mine(row) and row.data.get('aweme_list') and not row.data.get('status_code')}
            pages[wanted] = load.data
            await self.cache.save('posts', {'creator': sec_user_id, 'pages': pages})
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
            load = await self.scroll_on(paging, mine, name)
        if load and exact(load):
            return load
        async with self.step(opening):
            await self.open(url)
            load = await self.expect(mine, 15, name)
        while not exact(load):
            if not load.data.get('has_more'):
                raise CreatorError('INVALID_CURSOR', '页面里找不到上次的位置，请从第一页重新开始')
            load = await self.scroll_on(paging, mine, name) or await self.missing(name, f'滑到底了，页面说还有，等了 {BOTTOM_WAIT} 秒没加载出来')
        return load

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
        await self.check()
        await linger('dy', self.look_until, self.report)
        async with visit('dy', group, self.report, self.limit if limit is None else limit):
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
        await self.site.check('dy', '抖音', self.runner.emit)

    async def missing(self, name, why):
        """该有的数据没出来：先看是不是弹了验证，不是就如实说卡在哪，不退回接口"""
        await self.check()
        if self.site.take(gone):
            raise CreatorError('NOT_FOUND', '这条作品不存在、已删除或不可见')
        raise CreatorError('PAGE_CHANGED', f'抖音页面没有加载出{name}（{why}），可以稍后再试；急用可以加 --browse api')

    async def open(self, url):
        self.comments.clear()
        await self.site.open(url)
        self.opened = url

    def at(self, *urls):
        """页面现在是不是停在这里；图文会从 /video/ 跳到 /note/，按编号认"""
        current = urlparse(self.page.url)
        if current.hostname not in ('www.douyin.com', 'douyin.com') or 'modal_id' in parse_qs(current.query):
            return False
        path = current.path.rstrip('/')
        found = WORK_ID.search(path)
        works = [WORK_ID.search(url) for url in urls]
        return any(urlparse(url).path.rstrip('/') == path or (found and work and found.group(1) == work.group(1)) for url, work in zip(urls, works))

    @staticmethod
    def work_url(aweme_id):
        return f'https://www.douyin.com/video/{aweme_id}'

    @staticmethod
    def creator_url(sec_user_id):
        return f'https://www.douyin.com/user/{sec_user_id}'
