"""B 站与小红书的页面协议。在隔离的 Chromium 内提供本地页面，不访问真实平台。"""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import quote

import pytest
from playwright.async_api import async_playwright

from desktop import pacing
from desktop.browse import create_browser
from desktop.browse.bilibili import search
from desktop.browse.interaction import Load
from desktop.browse.xiaohongshu import matches
from desktop.comments import CommentCollector
from desktop.paging import CreatorError, decode_cursor, page_cursor
from mediacrawler_cli.browser import options
from mediacrawler_cli.runtime import CLIError, browse_mode


@pytest.mark.parametrize('platform', ['bili', 'xhs'])
@pytest.mark.parametrize('action,mode,kind', [
    ('feed', 'search', 'feed'), ('collect', 'creator', 'posts'), ('collect', 'search', 'search'), ('comments', 'link', 'comments'),
])
def test_routes_and_partial_pages(platform, action, mode, kind):
    spec = dict(platform=platform, action=action, mode=mode)
    assert browse_mode(spec, True) == 'human'
    assert browse_mode(spec, False) == 'api'
    assert browse_mode(dict(spec, browse='api'), True) == 'api'
    kind = kind if action == 'comments' else f'{platform}-{kind}'
    api = SimpleNamespace(browser=None)
    old = dict(spec, cursor=page_cursor(api, kind, s=3))
    assert browse_mode(old, True) == 'api'
    ui = SimpleNamespace(browser=SimpleNamespace(page_token='snapshot'))
    new = dict(spec, cursor=page_cursor(ui, kind, s=3))
    assert browse_mode(new, True) == 'human'
    assert new['pageToken'] == 'snapshot'
    assert decode_cursor(new['cursor'], kind)['s'] == 3
    for request, resident in [(new, False), (dict(new, browse='api'), True), (dict(old, browse='human'), True)]:
        with pytest.raises(CLIError, match='INVALID_CURSOR'):
            browse_mode(request, resident)


def test_search_identity():
    keyword = '杭州 西湖'
    prefix = 'https://www.xiaohongshu.com/search_result_ai?keyword='
    assert matches(prefix + quote(keyword), keyword)
    assert matches(prefix + quote(quote(keyword)), keyword)
    assert not matches(prefix + quote(keyword), '西湖')
    assert not matches(prefix.replace('www.', 'other.') + quote(keyword), keyword)
    tab = SimpleNamespace(url='https://search.bilibili.com/all?keyword=a&page=2')
    assert search.matches(tab, 'a', 2)
    assert not search.matches(tab, 'a', 1)


@pytest.fixture
async def world(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))
    monkeypatch.setattr(pacing, 'take_turn', lambda *args, **kwargs: 0)
    api = SimpleNamespace(**{k: AsyncMock() for k in ('pong', 'get', 'update_cookies', 'get_video_play_url', 'search_user_by_keyword')})
    async with async_playwright() as pw:
        chrome = await pw.chromium.launch(headless=True, **options(pw))
        page = await chrome.new_page()
        await page.context.route('**/*', lambda route: route.fulfill(content_type='text/html', body='<body></body>'))
        clients = []
        def make(platform='xhs'):
            runner = SimpleNamespace(request={}, page=page, emit=lambda *a, **k: None, platform=platform)
            client = create_browser(runner, api)
            clients.append(client)
            return client
        yield make
        for client in clients:
            client.close()
        await chrome.close()


async def test_page_snapshot_binds_to_list_word_token_and_document(world):
    c = world()
    get = AsyncMock(return_value=({'items': [1, 2]}, 2))
    await c.listing('search', 'q', 1, get)
    token = c.page_token
    assert (await c.listing('search', 'q', 1, get))['items'] == [1, 2]
    get.assert_awaited_once_with(False)
    for word, index in [('wrong', 1), ('q', 3)]:
        with pytest.raises(CreatorError, match='游标'):
            await c.listing('search', word, index, get)
    await c.listing('search', 'q', 2, get)
    get.assert_awaited_with(True)
    assert c.page_token != token
    await c.page.goto('https://www.xiaohongshu.com/explore')
    with pytest.raises(CreatorError, match='游标'):
        await c.listing('search', 'q', 2, get)


async def test_bili_initial_search_filters_ad_and_duplicate(world):
    c = world('bili')
    await c.page.goto('https://search.bilibili.com/all?keyword=abc')
    await c.page.evaluate("""() => {
      const v={aid:7,bvid:'BVabc',title:'a',type:'video'}
      window.__pinia={searchResponse:{searchAllResponse:{numPages:2,page:1,
        result:[{result_type:'tips',data:[]},{result_type:'video',data:[v,v,{...v,aid:8,is_ad:true}]}]}}}
    }""")
    data, following = await search.fetch(c, 'abc', 1, False)
    assert [r['aid'] for r in data['result']] == [7] and following == 2


async def test_xhs_server_rendered_feed_and_posts(world):
    c = world()
    c.site.open = AsyncMock()
    await c.page.set_content("""<section class="note-item"><a class="cover">a</a></section><script>
      const r={id:'n',modelType:'note',noteCard:{displayTitle:'笔记'},xsecToken:'t'}
      window.__INITIAL_STATE__={feed:{feeds:{value:[r]},query:{value:{cursorScore:''}}},
        user:{notes:{value:[[r]]},noteQueries:{value:[{userId:'a'.repeat(24),hasMore:false,cursor:''}]}}}
      </script>""")
    data = await c.get_home_feed()
    assert data['cursor_score'] == 'n'
    assert data['items'][0]['note_card']['display_title'] == '笔记'
    c.page_token = None
    await c.page.goto('https://www.xiaohongshu.com/user/profile/' + 'a'*24)
    await c.page.evaluate("""() => {window.__INITIAL_STATE__={user:{notes:[[{id:'n',noteCard:{},xsecToken:'t'}]],
      noteQueries:[{userId:'a'.repeat(24),hasMore:false,cursor:''}]}}}""")
    posts = await c.get_notes_by_creator('a'*24, '', 't', 'pc_feed')
    assert posts['notes'][0] == {'note_id': 'n', 'xsec_token': 't'}


async def test_comment_continuation_never_reopens(world):
    c = world('bili')
    c.advance = AsyncMock(return_value={'cursor': {'is_end': False, 'next': 0}, 'replies': [{'rpid': 15}]})
    c.work, c.threads = '7', {}
    data = await c.get_video_comments('7')
    assert data['cursor']['next'] == '15'
    record = {'id': 'bili:7', 'url': 'example'}
    await c.remember_comments(record, 'example', None, '15')
    with pytest.raises(CreatorError, match='游标'):
        await c.comment_record('other', None, '15')
    assert await c.comment_record('example', None, '15') == record
    c.advance.return_value = {'cursor': {'is_end': True}, 'replies': [{'rpid': 24}]}
    assert (await c.get_video_comments('7', '15'))['replies'][0]['rpid'] == 24
    assert c.advance.await_count == 2


async def test_bili_reply_size_follows_real_page():
    api = SimpleNamespace(get_video_level_two_comments=AsyncMock(return_value={
        'page': {'size': 10, 'count': 13}, 'replies': [{'rpid': 1}]}))
    collector = CommentCollector('bili', api, None)
    assert (await collector.page('7', '', 1, '15'))[1:] == (True, 2)
    assert not (await collector.page('7', '', 2, '15'))[1]


async def test_page_error_and_verification_do_not_fall_back(world):
    c = world()
    with pytest.raises(CreatorError) as failure:
        c.unpack(Load('search', {}, {'code': -1}))
    assert failure.value.code == 'PAGE_CHANGED'
    await c.page.set_content('<div id="captcha_container" style="height:10px">验证</div>')
    with pytest.raises(CreatorError) as verify:
        await c.check()
    assert verify.value.code == 'SEARCH_VERIFICATION_REQUIRED'
