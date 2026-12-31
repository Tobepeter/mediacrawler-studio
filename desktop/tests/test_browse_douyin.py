"""用真的 Chromium 打开假的抖音页面：页面自己请求数据，动作只负责滑和点"""
import asyncio
import json
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlparse

import pytest

from desktop import pacing
from desktop.browse import client
from desktop.browse.douyin import client as douyin
from desktop.browse.interaction import hand
from desktop.browse.douyin import DouyinBrowser
from desktop.browse.interaction import CannotClick
from desktop.browse.interaction.motion import plan
from desktop.browse.stroll import Stroll
from desktop.paging import CreatorError
from mediacrawler_cli.browser import options

PAGE = '''<!doctype html><meta charset="utf-8"><style>
body{margin:0;height:100vh;overflow:hidden} .area{height:100vh;overflow-y:auto;margin-left:160px} button{display:block} .line{display:inline-block;width:90px;height:14px} nav{position:fixed;left:0;top:0;width:160px;height:100vh} .card{min-height:220px;border:1px solid #ddd}
#captcha_container{position:fixed;inset:0;background:#fff}</style><nav></nav><input data-e2e="searchbar-input" style="display:none"><input data-e2e="searchbar-input" value="旧词" style="position:fixed;top:8px;left:400px;width:300px;height:32px"><div class="area"><div id="list"></div></div><script>
const area = document.querySelector('.area'), list = document.querySelector('#list')
const get = (path, query, method) => fetch('/aweme/' + path + '/?' + new URLSearchParams(query), {method}).then(r => r.json())
const card = (html) => { const e = document.createElement('div'); e.className = 'card'; e.innerHTML = html; list.append(e); return e }
const [, kind, id] = location.pathname.split('/')
let next = 0, more = 1, busy = false
window.moves = 0; addEventListener('mousemove', () => window.moves++)
document.querySelectorAll('input')[1].addEventListener('keydown', event => event.key === 'Enter' && get('v1/web/general/search/single', {keyword: event.target.value}))
async function load() {
  if (busy || !more) return
  busy = true
  let data
  if (kind === 'video' || kind === 'note') {
    data = await get('v1/web/comment/list', {aweme_id: id, cursor: next})
    for (const c of data.comments) {
      const e = card(`<div id="tooltip_${c.cid}">${c.text}</div><i data-e2e="comment-digg">赞</i>` + (c.replies ? `<button class="comment-reply-expand-btn"><i class="line"></i><span>展开${c.replies}条回复</span></button>` : '')
        + (c.reply_comment || []).map(x => `<div data-e2e="comment-item"><div id="tooltip_${x.cid}">回复</div></div>`).join(''))
      e.dataset.e2e = 'comment-item'
      let at = 0
      const expand = async event => {
        const button = event.target.closest('button'), r = await get('v1/web/comment/list/reply', {item_id: id, comment_id: c.cid, cursor: at})
        at = r.cursor
        r.comments.forEach(x => e.insertAdjacentHTML('beforeend', `<div data-e2e="comment-item"><div id="tooltip_${x.cid}">回复</div></div>`))
        button.remove()
        // 和真实页面一样：点过一次后换成另一种按钮，旁边还有“收起”
        if (r.has_more && !window.stuck) {
          e.insertAdjacentHTML('beforeend', '<button class="more"><i class="line"></i><span>展开更多</span></button><button>收起</button>')
          e.querySelector('.more span').addEventListener('click', expand)
        }
      }
      e.querySelector('button span')?.addEventListener('click', expand)
    }
    next = data.cursor
  } else if (kind === 'user') {
    data = await get('v1/web/aweme/post', {sec_user_id: id, max_cursor: next})
    data.aweme_list.forEach(a => card(a.aweme_id))
    next = data.max_cursor
  } else {
    data = await get('v2/web/module/feed', {refresh_index: ++next}, 'POST')
    data.aweme_list.forEach(a => card(a.aweme_id))
  }
  more = data.has_more; busy = false
}
if (kind === 'video') get('v1/web/aweme/detail', {aweme_id: id})
if (kind === 'user') get('v1/web/user/profile/other', {sec_user_id: id})
load().then(() => list.children.length && load && 0)
area.addEventListener('scroll', () => area.scrollTop + area.clientHeight > area.scrollHeight - 300 && load())
if (location.search.includes('verify') || window.verify) document.body.insertAdjacentHTML('beforeend', '<div id="captcha_container">请完成安全验证</div>')
</script>'''


class Douyin:
    """假平台：记下页面发了哪些请求"""

    def __init__(self):
        self.requests, self.verify, self.blank = [], False, False

    def answer(self, path, query):
        cursor = int(query.get('cursor') or query.get('max_cursor') or 0)
        if path.endswith('/search/single'):
            self.searched = query['keyword']
            return {'data': [{'type': 1, 'aweme_info': {'aweme_id': '1'}}], 'has_more': 1, 'status_code': 0}
        if path.endswith('/comment/list'):
            rows = [{'cid': str(100 + i), 'text': f'评论{i}', 'replies': 5 if i == 12 else 0,
                     'reply_comment_total': {12: 5, 3: 1}.get(i, 0), 'reply_comment': [{'cid': '800'}] if i == 3 else None} for i in range(cursor, min(cursor + 5, 23))]
            return {'comments': rows, 'cursor': cursor + 5, 'has_more': int(cursor + 5 < 23), 'status_code': 0}
        if path.endswith('/comment/list/reply'):
            return {'comments': [{'cid': str(900 + i)} for i in range(cursor, min(cursor + 3, 5))], 'cursor': cursor + 3, 'has_more': int(cursor + 3 < 5)}
        if path.endswith('/aweme/detail'):
            if query['aweme_id'] == '404':
                return {'aweme_detail': None, 'filter_detail': {'filter_reason': 'core_dep'}}
            return {'aweme_detail': {'aweme_id': query['aweme_id'], 'desc': '标题'}}
        if path.endswith('/profile/other'):
            return {'user': {'nickname': '小狗', 'sec_uid': query['sec_user_id']}, 'status_code': 0}
        if path.endswith('/aweme/post'):
            page = {0: 1, 500: 2, 400: 3}[cursor]
            return {'aweme_list': [{'aweme_id': f'{page}{i}'} for i in range(6)], 'max_cursor': 600 - page * 100, 'has_more': int(page < 3), 'status_code': 0}
        start = int(query['refresh_index']) * 100
        return {'aweme_list': [{'aweme_id': str(start + i)} for i in range(6)], 'has_more': 1, 'status_code': 0}

    async def handle(self, route):
        url = urlparse(route.request.url)
        if route.request.resource_type == 'document':
            html = '<!doctype html>' if self.blank else PAGE.replace('window.verify', 'true') if self.verify else PAGE
            return await route.fulfill(content_type='text/html', body=html)
        if '/aweme/' not in url.path:
            return await route.fulfill(status=204)
        query = {key: value[0] for key, value in parse_qs(url.query).items()}
        path = url.path.rstrip('/')
        self.requests.append((path.split('/web/')[1], query.get('cursor') or query.get('max_cursor') or query.get('refresh_index')))
        await route.fulfill(content_type='application/json', body=json.dumps(self.answer(path, query)))


@pytest.fixture
async def world(tmp_path, monkeypatch):
    from playwright.async_api import async_playwright
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))
    # 排队间隔单独测过，这里只看动作
    turns = []
    monkeypatch.setattr(pacing, 'take_turn', lambda platform, group, *args, **kwargs: turns.append(group) or 0)
    quick = lambda low, high: asyncio.sleep(0.15)
    monkeypatch.setattr(douyin, 'pause', quick)
    # 停留多久单独测过；需要时用例自己改
    for name in ('work', 'comments', 'cards'):
        monkeypatch.setattr(douyin.look, name, lambda value: 0)
    # 手上的动作照做，只是快十倍
    monkeypatch.setattr(hand, 'asyncio', SimpleNamespace(sleep=lambda seconds: asyncio.sleep(seconds / 10)))
    monkeypatch.setattr(douyin, 'GLANCE_CHANCE', 0)
    fake = Douyin()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, **options(playwright))
        page = await browser.new_page(viewport={'width': 1200, 'height': 700})
        await page.route('**/*', fake.handle)
        events = []
        runner = SimpleNamespace(page=page, request={}, events=events, emit=lambda kind, **detail: events.append((kind, detail)))
        api = SimpleNamespace(**{name: AsyncMock() for name in douyin.FROM_API})

        def visit():
            """像新的一条命令那样重新接上同一个页面"""
            if runner.douyin:
                runner.douyin.close()
                runner.request['mouse'] = runner.douyin.hand.at
            runner.douyin = DouyinBrowser(runner, api)
            return runner.douyin
        runner.douyin = None
        yield SimpleNamespace(page=page, fake=fake, turns=turns, events=events, api=api, visit=visit)
        runner.douyin.close()
        await page.unroute_all(behavior='ignoreErrors')
        await browser.close()


async def test_work_and_first_comments_come_from_one_opening(world):
    browser = world.visit()
    assert (await browser.get_video_by_id('77'))['desc'] == '标题'
    page = await browser.get_aweme_comments('77')
    assert [c['cid'] for c in page['comments']][:5] == ['100', '101', '102', '103', '104'] and page['has_more']
    assert world.turns == ['detail'] and world.fake.requests.count(('aweme/detail', None)) == 1


async def test_comments_continue_across_commands_without_reopening(world):
    first = await world.visit().get_aweme_comments('77')
    second = await world.visit().get_aweme_comments('77', first['cursor'])
    seen = [c['cid'] for c in first['comments'] + second['comments']]
    assert len(seen) > 5 and seen == [str(100 + i) for i in range(len(seen))]
    assert world.turns.count('detail') == 1
    # 位置已经滑过去了：重新打开，从头滑到那里，不漏
    again = await world.visit().get_aweme_comments('77', first['cursor'])
    assert again['comments'][0]['cid'] == second['comments'][0]['cid'] and world.turns.count('detail') == 2


async def test_replies_expand_the_right_comment_and_continue(world):
    first = await world.visit().get_sub_comments('77', '112')
    assert [c['cid'] for c in first['comments']] == ['900', '901', '902'] and first['has_more']
    second = await world.visit().get_sub_comments('77', '112', first['cursor'])
    assert [c['cid'] for c in second['comments']] == ['903', '904'] and not second['has_more']
    # 都展开过了再要第一段：重新打开一次
    again = await world.visit().get_sub_comments('77', '112')
    assert [c['cid'] for c in again['comments']] == ['900', '901', '902']
    assert (await world.visit().get_sub_comments('77', '101'))['comments'] == []


async def test_replies_shown_without_a_button_are_kept(world):
    await world.visit().get_aweme_comments('77')
    page = await world.visit().get_sub_comments('77', '103')
    assert [c['cid'] for c in page['comments']] == ['800'] and not page['has_more']


async def test_missing_reply_button_is_not_reported_as_the_end(world):
    await world.page.add_init_script('window.stuck = true')
    with pytest.raises(CreatorError) as error:
        await world.visit().get_sub_comments('77', '112', 3)
    assert error.value.code == 'PAGE_CHANGED'


async def test_reaches_a_target_far_above_and_gives_up_when_stuck(world):
    """翻了很多评论再回头看前面的一条，隔得再远也要滑到"""
    page, hand = world.page, world.visit().hand
    await page.set_content('<style>body{margin:0}</style><button id="top" style="margin-top:900px">上面</button><div style="height:16000px"></div>'
                           '<div id="fixed" style="position:fixed;top:-500px">够不着</div>')
    await page.evaluate('scrollTo(0, 14000)')
    await hand.reach(page.locator('#top'))
    assert (await page.locator('#top').bounding_box())['y'] > 0
    flicks, flick = [], hand.flick

    async def count(distance):
        flicks.append(distance)
        await flick(distance)
    hand.flick = count
    with pytest.raises(CannotClick, match=r'滑了 4 下，还差 \d+ 像素'):
        await hand.reach(page.locator('#fixed'))
    # 贴着页面边、滑不到中段，但看得见，照样能点
    await page.set_content('<button id="edge" style="position:fixed;top:2px">边上</button>')
    await hand.reach(page.locator('#edge'))


async def test_scroll_says_why_it_stopped(world):
    """滑不动、认不出数据，都不能当成到底了"""
    browser = world.visit()
    await browser.get_home_feed()
    kinds, browser.site.kinds = browser.site.kinds, {'feed': '/renamed'}
    with pytest.raises(CreatorError, match='认不出数据，格式可能变了；收到过 feed') as error:
        await browser.get_home_feed(page=2)
    assert error.value.code == 'PAGE_CHANGED'
    browser.site.kinds = kinds
    await browser.get_home_feed()
    await world.page.evaluate("addEventListener('wheel', event => event.preventDefault(), {passive: false})")
    with pytest.raises(CreatorError, match=r'停在 \d+/\d+ 像素，没到底却滑不动'):
        await browser.get_home_feed(page=2)


async def test_far_comment_is_not_reported_as_deleted(world, monkeypatch):
    monkeypatch.setattr(douyin, 'FIND_PAGES', 1)
    codes = []
    for _ in range(6):
        try:
            assert (await world.visit().get_sub_comments('77', '122'))['comments'] == []
            break
        except CreatorError as error:
            codes.append(error.code)
    # 每次接着上次的位置往下找，最后找到
    assert codes and set(codes) == {'NOT_REACHED'} and len(codes) < 6
    assert [name for name, _ in world.fake.requests].count('aweme/detail') == 1  # 一直用同一个页面，没有重开
    monkeypatch.setattr(douyin, 'FIND_PAGES', 12)
    with pytest.raises(CreatorError, match='翻到底也没有') as error:
        await world.visit().get_sub_comments('77', '999')
    assert error.value.code == 'NOT_FOUND'


async def test_open_survives_the_page_leaving_by_itself(world):
    """作品不存在的页面过几秒自己跳回首页，正好撞上也要能打开"""
    from playwright.async_api import Error
    browser, goto, calls = world.visit(), world.page.goto, []

    async def interrupted(url, **options):
        calls.append(url)
        if len(calls) == 1:
            raise Error('Page.goto: Navigation to "x" is interrupted by another navigation to "y"')
        return await goto(url, **options)
    world.page.goto = interrupted
    try:
        assert (await browser.get_video_by_id('77'))['aweme_id'] == '77' and len(calls) == 2
    finally:
        world.page.goto = goto


async def test_creator_pages_keep_positions(world):
    browser = world.visit()
    assert (await browser.get_user_info('MS4w'))['user']['nickname'] == '小狗'
    first = await browser.get_user_aweme_posts('MS4w', '')
    second = await browser.get_user_aweme_posts('MS4w', str(first['max_cursor']))
    assert [a['aweme_id'][0] for a in (first['aweme_list'][0], second['aweme_list'][0])] == ['1', '2']
    third = await world.visit().get_user_aweme_posts('MS4w', str(second['max_cursor']))
    assert third['aweme_list'][0]['aweme_id'] == '30' and not third['has_more']
    assert world.turns.count('creator') == 1


async def test_next_action_waits_until_the_work_is_watched(world, monkeypatch):
    waits = []

    async def linger(platform, until, report=None):
        waits.append(round(until - time.time()))
    monkeypatch.setattr(client, 'linger', linger)
    monkeypatch.setattr(douyin.look, 'work', lambda detail: 20)
    browser = world.visit()
    await browser.get_video_by_id('77')
    await browser.get_aweme_comments('77')  # 已经在手里，不算新动作
    await browser.get_video_by_id('78')
    assert waits[0] <= 0 and waits[1:] == [20]
    assert Stroll('dy').status()['today'] == 2


async def test_resting_stops_before_touching_the_page(world, monkeypatch):
    monkeypatch.setattr('desktop.browse.stroll.DAILY', 0)
    Stroll('dy').turn(0)
    monkeypatch.setattr(Stroll, 'refusal', lambda self, stroll, now: self.resting('歇一会儿', 60))
    with pytest.raises(CreatorError) as error:
        await world.visit().get_video_by_id('77')
    assert error.value.code == 'RESTING' and not world.fake.requests and not world.turns


async def test_unknown_position_is_refused_only_at_the_real_end(world, monkeypatch):
    with pytest.raises(CreatorError) as error:
        await world.visit().get_user_aweme_posts('MS4w', '12345')
    assert error.value.code == 'INVALID_CURSOR'
    browser = world.visit()
    monkeypatch.setattr(browser.site, 'scroll', AsyncMock(return_value=None))
    with pytest.raises(CreatorError, match='页面说还有') as error:
        await browser.get_user_aweme_posts('MS4w', '12345')
    assert error.value.code == 'PAGE_CHANGED'


async def test_feed_scrolls_on_and_starts_over(world):
    first = await world.visit().get_home_feed()
    second = await world.visit().get_home_feed(2)
    assert first['aweme_list'][0]['aweme_id'] == '100' and second['aweme_list'][0]['aweme_id'] >= '200'
    assert world.turns == ['feed', 'feed_page']
    await world.visit().get_video_by_id('77')
    await world.visit().get_home_feed(3)  # 已经离开首页，只能重新打开
    assert world.turns[-1] == 'feed'


async def test_verification_stops_and_starts_cooldown(world):
    world.fake.verify = True
    with pytest.raises(CreatorError) as error:
        await world.visit().get_video_by_id('77')
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED' and error.value.retry_after == 1800
    with pytest.raises(CreatorError, match='冷却|暂停'):
        pacing.recheck('dy')


async def test_missing_data_is_reported_not_fetched_from_api(world, monkeypatch):
    browser = world.visit()
    wait = browser.site.wait
    monkeypatch.setattr(browser.site, 'wait', lambda match, timeout: wait(match, 0.6))
    assert await browser.get_video_by_id('404') == {}
    world.fake.blank = True
    with pytest.raises(CreatorError) as error:
        await browser.get_video_by_id('78')
    assert error.value.code == 'PAGE_CHANGED' and '没收到任何认识的数据' in str(error.value)
    assert not any(getattr(world.api, name).await_count for name in douyin.FROM_API)


async def test_hand_refuses_covered_or_account_changing_targets(world):
    browser = world.visit()
    await browser.get_video_by_id('77')
    await world.page.locator('.comment-reply-expand-btn, [data-e2e="comment-item"]').first.wait_for()
    with pytest.raises(CannotClick, match='会改动账号'):
        await browser.hand.click(world.page.locator('[data-e2e="comment-digg"]').first)
    await world.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div style=\"position:fixed;inset:0\"></div>')")
    with pytest.raises(CannotClick, match='盖住'):
        await browser.hand.click(world.page.locator('[data-e2e="comment-item"]').first)


async def test_new_connection_puts_the_mouse_where_it_was_left(world):
    first = world.visit()
    await first.get_home_feed()
    await first.hand.rest()
    # 换成新命令：页面对象不知道鼠标在哪，滚轮和点击都不能落到左上角
    await world.page.mouse.move(0, 0)
    second = world.visit()
    await second.hand.rest()
    await second.hand.flick(300)
    await world.page.wait_for_function("document.querySelector('.area').scrollTop > 0")
    await world.page.mouse.move(0, 0)
    third = world.visit()
    await third.hand.move(*third.hand.at)
    assert await world.page.evaluate("document.querySelector('nav').matches(':hover')") is False


async def test_search_moves_to_the_box_and_replaces_the_old_word(world, monkeypatch):
    from desktop.browse.douyin import search as dy_browse
    monkeypatch.setattr(dy_browse, 'pause', douyin.pause)
    browser = world.visit()
    await browser.get_home_feed()
    before = await world.page.evaluate('moves')
    with dy_browse.Responses(world.page) as responses:
        await dy_browse.type_query(browser, '大理 a')
        page = await responses.next(5)
    assert page['data'] and world.fake.searched == '大理 a'
    assert await world.page.evaluate('moves') - before > 10  # 一路移过去，不是直接跳到搜索框
    await world.page.evaluate("document.querySelectorAll('input').forEach(input => input.remove())")
    monkeypatch.setattr(dy_browse, 'BOX_WAIT', 200)
    with pytest.raises(CreatorError) as error:
        await dy_browse.type_query(browser, '大理')
    assert error.value.code == 'PAGE_CHANGED'


async def test_glance_is_optional(world, monkeypatch):
    monkeypatch.setattr(douyin, 'GLANCE_CHANCE', 1)
    browser = world.visit()
    await browser.get_home_feed()
    world.turns.clear()
    monkeypatch.setattr(douyin, 'has_spare_time', lambda seconds: False)
    await browser.glance()
    assert world.turns == []
    monkeypatch.setattr(douyin, 'has_spare_time', lambda seconds: True)
    await browser.get_video_by_id('77')
    assert world.turns == ['feed_page', 'detail']


async def test_record_only_needs_the_link(world):
    browser = world.visit()
    for link in ('https://www.douyin.com/video/77', 'https://www.douyin.com/note/77?x=1', 'https://www.douyin.com/user/a?modal_id=77'):
        assert (await browser.record(link))['id'] == 'dy:77'
    world.api.resolve_short_url.return_value = 'https://www.douyin.com/video/78?a=1'
    assert (await browser.record('https://v.douyin.com/abc/'))['id'] == 'dy:78'


def test_motion_is_smooth_and_matches_the_original_timing():
    points = plan((100, 100), (600, 420), 40)
    times = [point[0] for point in points]
    steps = [abs(b[1] - a[1]) for a, b in zip(points, points[1:])]
    assert times == sorted(times) and 180 <= times[-1] <= 1400 and points[-1][1:] == (600, 420)
    assert max(steps) == max(steps[len(steps) // 4:-len(steps) // 4]) and steps[0] < 1 and steps[-1] < 1


@pytest.mark.parametrize('browse,expected', [('human', True), ('api', False), (None, False)])
async def test_crawler_swaps_in_the_browser_only_when_asked(monkeypatch, browse, expected):
    from desktop.crawler import DesktopCrawler
    api = SimpleNamespace(**{name: AsyncMock() for name in ('request', *douyin.FROM_API)})
    native = SimpleNamespace(index_url='https://www.douyin.com', create=AsyncMock(return_value=api))
    monkeypatch.setattr('desktop.crawler.create_native', lambda *args: (native, 'create', 'dy_client'))
    monkeypatch.setattr('desktop.crawler.use_browser', lambda page: None)
    page = SimpleNamespace(url='https://www.douyin.com/', on=lambda *args: None, evaluate=AsyncMock(return_value='ua'),
                           context=SimpleNamespace(new_cdp_session=AsyncMock()))
    crawler = DesktopCrawler({'platform': 'dy', 'action': 'feed', 'mode': 'search', 'query': '', 'limit': 5, 'reusePage': True, 'browse': browse}, page, lambda *args, **kwargs: None)
    await crawler.setup()
    assert isinstance(crawler.client, DouyinBrowser) == expected and native.dy_client is crawler.client


async def test_search_never_submits_after_focus_or_value_change(world, monkeypatch):
    from desktop.browse.douyin import search as dy_browse
    monkeypatch.setattr(dy_browse, 'pause', douyin.pause)
    browser = world.visit()
    await browser.get_home_feed()
    await world.page.evaluate("""() => {
        const other = document.createElement('input')
        other.id = 'other'
        document.body.appendChild(other)
        document.querySelectorAll('input')[1].oninput = e => { if (e.target.value) other.focus() }
    }""")
    with pytest.raises(CreatorError, match='焦点'):
        await dy_browse.type_query(browser, '不要误输入')
    assert not await world.page.locator('#other').input_value()
    await world.page.evaluate("() => {document.querySelectorAll('input')[1].oninput = e => {e.target.value = '变化'}}")
    with pytest.raises(CreatorError, match='不符'):
        await dy_browse.type_query(browser, '大理')
    assert not hasattr(world.fake, 'searched')


async def test_hand_checks_nested_and_disabled_controls(world):
    browser = world.visit()
    await world.page.set_content('<button data-e2e="follow"><span data-e2e="icon">图标</span></button><button disabled>确定</button>')
    with pytest.raises(CannotClick, match='改动账号'):
        await browser.hand.click(world.page.locator('span'))
    with pytest.raises(CannotClick, match='不可操作'):
        await browser.hand.click(world.page.locator('button').last)


async def test_work_stops_if_verification_is_already_visible(world):
    browser = world.visit()
    await browser.get_home_feed()
    await world.page.evaluate("document.body.insertAdjacentHTML('beforeend', '<div id=captcha_container>请完成安全验证</div>')")
    with pytest.raises(CreatorError) as error:
        await browser.get_video_by_id('77')
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED'
    assert world.page.url == douyin.HOME


async def test_creator_cached_pages_survive_a_new_command_only_in_same_document(world, tmp_path):
    browser = world.visit()
    browser.runner.request.update(cdp={'session': str(tmp_path / 'dy-default.json')})
    browser = world.visit()
    await browser.get_user_info('MS4w')
    await world.page.evaluate('load()')
    first = await browser.get_user_aweme_posts('MS4w')
    browser.runner.request.update(cursor='continuing')
    calls = world.turns.copy()
    assert await world.visit().get_user_aweme_posts('MS4w') == first
    assert (await world.visit().get_user_aweme_posts('MS4w', '500'))['aweme_list'][0]['aweme_id'] == '20'
    assert world.turns == calls
    await world.page.reload()
    assert not await world.visit().cache.read('posts')


async def test_creator_pauses_if_user_takes_over_while_waiting(world, tmp_path, monkeypatch):
    browser = world.visit()
    browser.runner.request.update(cdp={'session': str(tmp_path / 'dy-default.json')})
    monkeypatch.setattr('mediacrawler_cli.chrome.in_use', lambda state: True)
    with pytest.raises(CreatorError) as error:
        await world.visit().get_user_info('MS4w')
    assert error.value.code == 'WINDOW_IN_USE' and not world.fake.requests


@pytest.mark.parametrize('opened', ['100', '101'])
async def test_work_card_returns_to_list_only_for_correct_video(world, tmp_path, opened):
    browser = world.visit()
    browser.runner.request.update(cdp={'session': str(tmp_path / 'dy-default.json')})
    browser = world.visit()
    await browser.get_home_feed()
    row = {'aweme_id': '100', 'video': {'duration': 5000}, 'author': {'nickname': '甲'}}
    await browser.cache.save('feed', {'items': [row]})
    await world.page.evaluate("""id => {
        const card = document.querySelector('.card')
        card.classList.add('discover-video-card-item')
        card.dataset.e2eVid = '100'
        card.onclick = () => {
            history.pushState({}, '', '?modal_id=' + id)
            document.body.insertAdjacentHTML('beforeend', '<div style="position:fixed;inset:0" data-e2e="feed-active-video" data-e2e-vid="' + id + '"></div>')
        }
        document.onkeydown = e => { if (e.key === 'Escape') {
            document.querySelector('[data-e2e=feed-active-video]').remove()
            history.back()
        }}
    }""", opened)
    browser = world.visit()
    if opened == '100':
        assert await browser.get_video_by_id('100') == row
        assert world.page.url == douyin.HOME
    else:
        with pytest.raises(CreatorError) as error:
            await browser.get_video_by_id('100')
        assert error.value.code == 'PAGE_CHANGED' and world.page.url.endswith('modal_id=101')
    assert not any(name == 'aweme/detail' for name, _ in world.fake.requests)


async def test_scroll_stops_on_verification_before_next_wheel(world):
    browser = world.visit()
    await browser.get_home_feed()
    await world.page.evaluate("""() => {
      window.wheels = 0
      addEventListener('wheel', () => {
        if (!window.wheels++) document.body.insertAdjacentHTML('beforeend', '<div id=captcha_container>请完成安全验证</div>')
      })
    }""")
    with pytest.raises(CreatorError) as error:
        await browser.get_home_feed(2)
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED'
    assert world.turns == ['feed', 'feed_page']
