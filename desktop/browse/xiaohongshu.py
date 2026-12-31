"""小红书。首页使用文档滚动，搜索只滚左侧列表，评论只滚笔记右栏。"""
import re
from urllib.parse import parse_qs, unquote, urlencode, urlparse

import humps

from desktop.paging import CreatorError, invalid_cursor
from .pages import Pages

HOST = 'www.xiaohongshu.com'
ROOT = f'https://{HOST}'
HOME = ROOT + '/explore'
RESULTS = '.search-layout-wrapper'
COLUMN = '#noteContainer .note-scroller'
KINDS = {'feed': '/homefeed', 'search': '/search/notes', 'posts': '/user_posted',
         'note': '/v1/feed', 'comments': '/comment/page', 'replies': '/comment/sub/page'}
FEED = """()=> {
  const feed = window.__INITIAL_STATE__?.feed
  const rows = feed?.feeds?.value ?? feed?.feeds
  const query = feed?.query?.value ?? feed?.query
  if (!rows?.length) return null
  return {items:rows.map(({id,modelType,noteCard,xsecToken})=>({id,modelType,noteCard,xsecToken})),
          cursorScore: query?.cursorScore || rows.at(-1).id}
}"""
POSTS = """identity => {
  const user = window.__INITIAL_STATE__?.user
  const group = (user?.notes?.value ?? user?.notes)?.[0]
  const info = (user?.noteQueries?.value ?? user?.noteQueries)?.[0]
  if (!Array.isArray(group) || info?.userId !== identity || typeof info.hasMore !== 'boolean') return null
  if (!group.length && info.hasMore) return null
  return {notes:group.map(r=>({...r.noteCard,noteId:r.noteCard?.noteId||r.id,xsecToken:r.xsecToken||r.noteCard?.xsecToken})),
          cursor:info.cursor,has_more:info.hasMore}
}"""
HIT = """e => {
    const b=e.getBoundingClientRect()
    return b.width>0 && b.height>0 && e.contains(document.elementFromPoint(b.x+b.width/2,b.y+b.height/2))
}"""


def identifier(value):
    if not re.fullmatch('[0-9a-f]{24}', str(value)):
        raise CreatorError('NOT_FOUND', '没有识别出小红书编号，请复制完整链接')
    return str(value)


def target(path, identity, token, source):
    query = urlencode({'xsec_token': token, 'xsec_source': source}) if token else ''
    return f'{ROOT}/{path}/{identifier(identity)}' + ('?' + query if query else '')


def matches(url, query):
    parts = urlparse(url)
    values = parse_qs(parts.query).get('keyword', [])
    return (parts.hostname == HOST and parts.path in ('/search_result_ai', '/search_result')
            and len(values) == 1 and query in (values[0], unquote(values[0])))


class XiaohongshuBrowser(Pages):
    first, rows, row_id = '', 'comments', 'id'

    def __init__(self, runner, api):
        super().__init__(runner, api, KINDS)

    async def get_home_feed(self, cursor='', index=0):
        async def fetch(more):
            async with self.step('feed_page' if more else 'feed'):
                if more:
                    data = await self.advance('feed')
                else:
                    await self.site.open(HOME)
                    await self.page.locator('section.note-item a.cover').first.wait_for(timeout=10000)
                    initial = await self.page.evaluate(FEED)
                    data = humps.decamelize(initial) if initial else await self.response('feed')
                    self.site.reset()
                if 'items' not in data:
                    await self.missing('首页', '没有笔记列表')
                return data, str(data.get('cursor_score') or '')
        return await self.listing('feed', '', cursor, fetch)

    async def search_field(self):
        boxes = self.page.locator('#search-input-ai,#search-input-in-feeds,#search-input')
        active = [box for box in await boxes.all() if await box.evaluate(HIT)]
        if len(active) == 1:
            return active[0]
        await self.missing('搜索框', '无法确认唯一输入位置')

    async def get_note_by_keyword(self, keyword, page=1, **options):
        async def fetch(more):
            async with self.step('search_page' if more else 'search'):
                if more:
                    if not matches(self.page.url, keyword):
                        raise invalid_cursor()
                    data = await self.advance('search', RESULTS)
                else:
                    if urlparse(self.page.url).path not in ('/explore', '/search_result_ai', '/search_result'):
                        await self.site.open(HOME)
                    await self.page.locator('#search-input-ai:visible,#search-input-in-feeds:visible,#search-input:visible').first.wait_for()
                    box = await self.search_field()
                    await self.site.text.fill(box, keyword)
                    await self.guard()
                    self.site.reset()
                    await self.site.text.submit(box, keyword)
                    data = await self.response('search')
                field = await self.search_field()
                if not matches(self.page.url, keyword) or await field.input_value() != keyword:
                    await self.missing('搜索结果', '关键词不一致')
                if 'items' not in data:
                    await self.missing('搜索结果', '未识别列表')
                data['items'] = [r for r in data['items'] if r.get('id') and r.get('note_card')]
                if data['items']:
                    await self.page.locator(RESULTS+' section.note-item a.cover').first.wait_for()
                return data, page + 1
        return await self.listing('search', keyword, page, fetch)

    async def get_notes_by_creator(self, identity, cursor, xsec_token, xsec_source):
        async def fetch(more):
            mine = lambda r: r.query.get('user_id') == identity and r.query.get('cursor', '') == cursor
            async with self.step('creator_page' if more else 'creator'):
                if more:
                    data = await self.advance('posts', match=mine)
                else:
                    await self.site.open(target('user/profile', identity, xsec_token, xsec_source))
                    await self.check()
                    initial = await self.page.evaluate(POSTS, identity)
                    data = humps.decamelize(initial) if initial else await self.response('posts', mine)
                if 'notes' not in data or urlparse(self.page.url).path != '/user/profile/' + identity:
                    await self.missing('博主笔记', '主页不一致')
                return data, str(data.get('cursor') or '')
        return await self.listing('posts', identity, cursor, fetch)

    async def card(self, identity):
        if self.runner.request.get('mode') == 'link':
            return None
        cards = self.page.locator(f'section.note-item a.cover[target="_self"][href*="{identity}"]')
        if await cards.count() == 1 and await cards.evaluate(HIT):
            url = urlparse(await cards.evaluate('e=>e.href'))
            if url.hostname == HOST and url.path.rstrip('/').split('/')[-1] == identity:
                return cards

    async def get_note_by_id(self, note_id, xsec_source, xsec_token):
        url = target('explore', note_id, xsec_token, xsec_source or 'pc_search')
        self.sources[note_id] = url
        async with self.step('detail'):
            card = await self.card(note_id)
            if card:
                original = self.page.url
                self.site.reset()
                await self.hand.click(card, cover=True)
                note = await self.read_note(self.site, note_id, False)
                await self.guard()
                if urlparse(self.page.url).path.split('/')[-1] != note_id:
                    await self.missing('笔记', '作品已切换')
                await self.page.keyboard.press('Escape')
                await self.page.locator('#noteContainer').wait_for(state='hidden')
                if self.page.url != original:
                    await self.missing('原列表', '退出后页面发生变化')
                return note
            async with self.detail_site(url, HOST) as site:
                note = await self.read_note(site, note_id, True)
                if site is self.site:
                    self.work, self.threads = note_id, {}
                return note

    async def read_note(self, site, identity, direct):
        await site.page.locator('#noteContainer').wait_for(timeout=12000)
        await self.check_page(site.page)
        note = None
        if direct:
            raw = await site.page.evaluate('id => window.__INITIAL_STATE__?.note?.noteDetailMap?.[id]?.note', identity)
            if raw:
                note = humps.decamelize(raw)
        if not note:
            data = await self.response('note', site=site)
            note = next((r.get('note_card') for r in data.get('items', []) if r.get('id') == identity), None)
        if not note or note.get('note_id') != identity or urlparse(site.page.url).path.split('/')[-1] != identity:
            raise self.page_error('笔记', '目标编号不一致')
        return note

    async def open_comments(self, identity):
        async with self.step('detail'):
            await self.site.open(self.sources[identity])
            await self.read_note(self.site, identity, True)
            self.work, self.threads = identity, {}

    def next_comment(self, data):
        return data.get('cursor') if data.get('has_more') else None

    async def more_comments(self, identity, cursor):
        mine = lambda x: x.query.get('note_id') == identity and x.query.get('cursor', '') == cursor
        if not cursor:
            return await self.response('comments', mine)
        return await self.advance('comments', COLUMN, mine, inset=12)

    async def get_note_comments(self, identity, token, cursor=''):
        return await self.find_comment(identity, cursor)

    async def get_note_sub_comments(self, identity, parent, token, cursor=''):
        row = await self.find_comment(identity, '', identifier(parent))
        self.root = row
        shown = row.get('sub_comments') or []
        more = row.get('sub_comment_has_more') or int(row.get('sub_comment_count') or 0) > len(shown)
        if not cursor and not more:
            return {'comments': shown, 'has_more': False}
        button = self.page.locator('.parent-comment').filter(has=self.page.locator(f'#comment-{parent}')).locator('.reply-container .show-more')
        wanted = lambda r: r.query.get('root_comment_id') == parent and r.query.get('note_id') == identity
        if cursor:
            shown = []
        async with self.step('comment'):
            await button.wait_for(timeout=4000)
            area = self.page.locator(COLUMN)
            positions = set()
            while not await button.evaluate(HIT):
                before = await area.evaluate('e=>e.scrollTop')
                if before in positions:
                    await self.missing('回复', '无法靠近对应楼层')
                positions.add(before)
                b = await area.bounding_box()
                await self.hand.move(b['x'] + 12, b['y'] + b['height']/2)
                distance = (await button.bounding_box())['y'] - (b['y'] + b['height'] / 2)
                await self.hand.flick(max(-420, min(420, distance)))
                await self.guard()
                if await area.evaluate('e=>e.scrollTop') == before:
                    await self.missing('回复', '无法滚到展开按钮')
            await self.hand.click(button)
            data = await self.response('replies', wanted)
        all_rows = {r['id']: r for r in shown + (data.get('comments') or [])}
        return {**data, 'comments': list(all_rows.values())}
