"""通用交互层的独立验收，使用本地 HTML，不登录或请求任何平台。"""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from playwright.async_api import async_playwright

from desktop.browse.client import BrowserClient
from desktop.browse.interaction import CannotClick, CannotInput, Site
from desktop.paging import CreatorError
from mediacrawler_cli.browser import options


@pytest.fixture
async def site():
    async with async_playwright() as playwright:
        browser = await playwright.chromium.launch(headless=True, **options(playwright))
        page = await browser.new_page()
        ui = Site(page)
        try:
            yield ui
        finally:
            ui.close()
            await browser.close()


async def test_shadow_controls_and_inner_scroll_position(site):
    await site.page.set_content("""<section></section><script>
      const outer = document.querySelector('section').attachShadow({mode:'open'})
      outer.innerHTML = '<div style="overflow:auto;height:130px"><article></article><aside style="height:900px"></aside></div>'
      const inner = outer.querySelector('article').attachShadow({mode:'open'})
      inner.innerHTML = '<button onclick="window.used=true">展开</button><input id="query">'
    </script>""")
    await site.hand.click(site.page.get_by_text('展开'), look=(0, 0))
    assert await site.page.evaluate('window.used')
    top, view, height = await site.position()
    assert top == 0 and view == 130 and height > 900
    box = site.page.locator('#query')
    await site.text.fill(box, '大理')
    assert await box.input_value() == '大理'
    await box.evaluate('el => el.blur()')
    with pytest.raises(CannotInput, match='焦点'):
        await site.text.submit(box, '大理')


async def test_navigation_links_and_disabled_controls(site):
    await site.page.set_content("""<a href="#posts" disabled="0" onclick="window.posts=true; return false">投稿</a>
      <button disabled="0">提交</button><a href="#x" aria-disabled="true">停用</a>
      <section data-e2e="follow"></section><script>
        document.querySelector('section').attachShadow({mode:'open'}).innerHTML = '<button>图标</button>'
      </script>""")
    await site.hand.click(site.page.get_by_text('投稿'), look=(0, 0))
    assert await site.page.evaluate('window.posts')
    for text in ('提交', '停用', '图标'):
        with pytest.raises(CannotClick, match='不可操作|改动账号'):
            await site.hand.click(site.page.get_by_text(text), look=(0, 0))


async def test_text_submission_is_separate_from_filling(site):
    await site.page.set_content("""<input value="旧词"><script>
      window.submits=0
      document.onkeydown = e => { if (e.key === 'Enter') window.submits++ }
    </script>""")
    box = site.page.locator('input')
    await site.text.fill(box, '洱海骑行')
    assert await site.page.evaluate('window.submits') == 0
    with pytest.raises(CannotInput, match='不符'):
        await site.text.submit(box, '其他词')
    await site.text.submit(box, '洱海骑行')
    assert await site.page.evaluate('window.submits') == 1


async def test_only_own_response_handlers_are_removed():
    page = Mock()
    ui = Site(page, {'items': '/items'})
    ui.receive(SimpleNamespace(url='https://example.org/items?page=2', json=AsyncMock(return_value={'rows': [1]})))
    found = await ui.wait(lambda response: response.kind == 'items', 1)
    assert found.query == {'page': '2'} and found.data == {'rows': [1]}
    waiting = asyncio.Event()
    ui.receive(SimpleNamespace(url='https://example.org/items', json=waiting.wait))
    await asyncio.sleep(0)
    pending = list(ui.reading)
    ui.close()
    ui.close()
    await asyncio.gather(*pending, return_exceptions=True)
    assert pending and all(task.cancelled() for task in pending)
    page.remove_listener.assert_called_once_with('response', ui.receive)
    page.close.assert_not_called()


async def test_client_uses_its_own_platform_for_visits_and_cooldown(tmp_path, monkeypatch):
    from desktop import pacing
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))
    monkeypatch.setattr('desktop.health.verification', AsyncMock(return_value={'status': 'not_detected'}))
    turn = Mock(return_value=0)
    monkeypatch.setattr(pacing, 'take_turn', turn)
    runner = SimpleNamespace(page=Mock(url='https://example.org/'), request={}, emit=Mock())
    client = BrowserClient(runner, 'bili')
    async with client.step('feed'):
        assert client.hand is client.site.hand
    assert turn.call_args.args[:2] == ('bili', 'feed')
    with pytest.raises(CreatorError) as error:
        client.require_verification()
    assert error.value.code == 'SEARCH_VERIFICATION_REQUIRED'
    assert pacing.quota('bili')['cooldown_seconds'] > 0
    assert pacing.quota('dy')['cooldown_seconds'] == 0
    client.close()
