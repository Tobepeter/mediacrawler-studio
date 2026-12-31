"""B 站推荐、关键词、投稿和视频详情。首屏可能由服务端直接渲染。"""
import re

from desktop.paging import CreatorError, invalid_cursor
from ..pages import Pages
from . import search

HOST = 'www.bilibili.com'
HOME = f'https://{HOST}/'
KINDS = {'feed': '/index/top/feed/rcmd', 'search': '/wbi/search/type', 'posts': '/space/wbi/arc/search',
         'comments': '/reply/wbi/main', 'replies': '/reply/reply'}
FEED = """()=>{const d=window.__pinia?.feed?.data;return (d?.value??d)?.recommend?.item || null}"""
VIEW = '()=>window.__INITIAL_STATE__?.videoData || null'


class BilibiliBrowser(Pages):
    first, rows, row_id = 0, 'replies', 'rpid'

    def __init__(self, runner, api):
        super().__init__(runner, api, KINDS)
        # 登录、博主名片与按需媒体信息沿用已有客户端，列表和正文不作接口回退。
        self.get, self.get_video_play_url = api.get, api.get_video_play_url
        self.search_user_by_keyword = api.search_user_by_keyword
        self.videos = {}
        self.selected = False

    def remember(self, rows):
        for row in rows:
            if row.get('aid') and row.get('bvid'):
                self.videos[str(row['aid'])] = row['bvid']

    async def click_next(self):
        button = self.page.get_by_role('button', name='下一页', exact=True)
        await button.wait_for(timeout=7000)
        await self.hand.reach(button)
        await self.guard()
        await self.hand.click(button)

    async def get_home_feed(self, page=1):
        async def fetch(more):
            async with self.step('feed_page' if more else 'feed'):
                if more:
                    data = await self.advance('feed')
                else:
                    await self.site.open(HOME)
                    await self.page.locator('.bili-video-card a[href*="/video/BV"]').first.wait_for(timeout=12000)
                    rows = await self.page.evaluate(FEED)
                    data = {'item': rows} if rows else await self.response('feed')
                if not data.get('item'):
                    await self.missing('首页', '没有推荐内容')
                return data, page + 1
        return await self.listing('feed', '', page, fetch)

    async def search_video_by_keyword(self, keyword, page=1, **options):
        if not self.selected:
            await search.select(self, keyword)
            self.selected = True
        data = await self.listing('search', keyword, page, lambda more: search.fetch(self, keyword, page, more))
        self.remember(data['result'])
        return data

    async def get_creator_videos(self, identity, page, page_size):
        if not str(identity).isascii() or not str(identity).isdigit():
            raise invalid_cursor()

        async def fetch(more):
            async with self.step('creator_page' if more else 'creator'):
                if more:
                    await self.click_next()
                else:
                    await self.site.open(f'https://space.bilibili.com/{identity}/upload/video')
                data = await self.response('posts', lambda r: r.query.get('mid') == str(identity)
                                           and r.query.get('pn', '1') == str(page))
                if not isinstance((data.get('list') or {}).get('vlist'), list):
                    await self.missing('投稿', '缺少作品列表')
                return data, page + 1

        data = await self.listing('posts', str(identity), page, fetch)
        self.remember(data['list']['vlist'])
        return data

    async def visible_link(self, code):
        if self.runner.request.get('mode') == 'link':
            return None
        links = self.page.locator(f'a[target="_blank"][href*="/video/{code}"]')
        index = await links.evaluate_all("""(els,code)=>els.findIndex(a=>{
          const r=a.getBoundingClientRect()
          return a.origin==='https://www.bilibili.com' && a.pathname.split('/')[2]===code &&
            r.top>0 && r.bottom<innerHeight && r.width>0 && r.height>0 &&
            !a.querySelector('button,input,[role="button"]') &&
            a.contains(document.elementFromPoint(r.x+r.width/2,r.y+r.height/2))
        })""", code)
        return links.nth(index) if index >= 0 else None

    async def get_video_info(self, aid=None, bvid=None):
        code = bvid or self.videos.get(str(aid)) or f'av{aid}'
        if not re.fullmatch(r'BV[a-zA-Z0-9]+|av[0-9]+', code):
            raise CreatorError('NOT_FOUND', '请使用完整的视频链接')
        url = f'{HOME}video/{code}/'
        async with self.step('detail'):
            async with self.detail_site(url, HOST, await self.visible_link(code)) as site:
                await site.page.wait_for_function(VIEW, timeout=13000)
                view = await site.page.evaluate(VIEW)
                if (not view or not view.get('aid') or not view.get('bvid')
                        or aid and str(view['aid']) != str(aid) or bvid and view['bvid'] != bvid):
                    raise self.page_error('视频', '视频编号不一致')
                identity = str(view['aid'])
                self.sources[identity] = url
                if site is self.site:
                    self.work, self.threads = identity, {}
                return {'View': view}

    async def open_comments(self, identity):
        async with self.step('detail'):
            await self.site.open(self.sources[identity])
            await self.page.wait_for_function(VIEW, timeout=13000)
            if str((await self.page.evaluate(VIEW)).get('aid')) != identity:
                await self.missing('评论', '视频编号不一致')
            self.work, self.threads = identity, {}

    def next_comment(self, data):
        info = data.get('cursor') or {}
        return None if info.get('is_end') else info.get('next')

    async def more_comments(self, identity, cursor):
        data = await self.advance('comments', match=lambda r: r.query.get('oid') == identity)
        if 'replies' not in data or 'cursor' not in data:
            await self.missing('评论', '没有有效的评论页')
        # 新版页面的旧 next 可能一直为 0，用末条编号标识这一批，下一次只在原文档续读。
        if not data['cursor'].get('is_end'):
            rows = data['replies'] or []
            if not rows or not rows[-1].get('rpid'):
                await self.missing('评论', '无法确定下一页位置')
            data['cursor']['next'] = str(rows[-1]['rpid'])
        return data

    async def get_video_comments(self, identity, next=0):
        return await self.find_comment(str(identity), next)

    async def get_video_level_two_comments(self, identity, parent, number, size, order):
        identity, parent = str(identity), str(parent)
        if not isinstance(number, int) or number < 1 or not parent.isdecimal():
            raise invalid_cursor()
        root = await self.find_comment(identity, 0, parent)
        self.root = root
        shown = root.get('replies') or []
        if len(shown) >= int(root.get('rcount') or 0):
            return {'replies': shown, 'page': {'count': len(shown), 'size': len(shown)}}
        threads = self.page.locator('bili-comment-thread-renderer')
        match = 'e => String(e.data?.rpid_str || e.data?.rpid || e.dataset.id)'
        await threads.first.wait_for(timeout=7000)
        ids = await threads.evaluate_all(f'els=>els.map({match})')
        if ids.count(parent) != 1:
            await self.missing('评论楼层', '无法定位对应的主评论')
        thread = threads.nth(ids.index(parent))
        async with self.step('comment'):
            area = thread.locator('bili-comment-replies-renderer')
            button = area.locator('bili-text-button').filter(has_text='点击查看') if number == 1 else area.get_by_text('下一页', exact=True)
            await button.wait_for(timeout=5500)
            await self.hand.reach(button)
            await self.guard()
            if await thread.evaluate(match) != parent:
                await self.missing('评论楼层', '目标楼层发生变化')
            await self.hand.click(button)
            data = await self.response('replies', lambda r: r.query.get('oid') == identity
                                       and r.query.get('root') == parent and r.query.get('pn','1') == str(number))
        return data
