import asyncio
import json
import os
import re
import sys
import time
from pathlib import Path

from mediacrawler_cli.state import atomic_json


def listen_for_stop():
    """SIGINT：做完手上这一步再停；SIGTERM：马上停"""
    import signal
    from desktop.pacing import request_stop
    loop, task = asyncio.get_running_loop(), asyncio.current_task()
    for sig, handler in ((signal.SIGTERM, task.cancel), (signal.SIGINT, lambda: request_stop(task))):
        try:
            loop.add_signal_handler(sig, handler)
        except (NotImplementedError, RuntimeError):
            pass


async def execute(request, emit):
    listen_for_stop()
    run_dir = Path(request['run_dir'])
    # 节流策略和动作预算在最前面配好：transcribe/ocr --input 走下载快路径，不经过 crawler.setup
    from desktop.pacing import configure_cli
    configure_cli(request.get('max_wait'), bool(request.get('no_throttle')), request.get('action_budget'), reset_usage=True, deadline=request.get('stop_at'))

    async def heartbeat():
        while True:
            atomic_json(run_dir / 'heartbeat.json', {'time': time.time()})
            await asyncio.sleep(10)

    beat = asyncio.create_task(heartbeat())
    try:
        if request['action'] == 'network-check':
            from desktop.health_network import diagnose_network
            emit('initialized')
            return [await diagnose_network(request.get('probe_urls', []), request.get('speed', True))]
        if request['action'] == 'download' and request.get('records'):
            from mediacrawler_cli.download import download_records
            emit('initialized')
            return await download_records(request, request['records'], emit)

        from playwright.async_api import async_playwright
        from mediacrawler_cli.browser import options
        from desktop.crawler import DesktopCrawler
        from mediacrawler_cli.auth import login
        async with async_playwright() as playwright:
            cdp = request.get('cdp')
            attached = {}

            async def launch(headless=True):
                if cdp:
                    return await attach()
                return await playwright.chromium.launch_persistent_context(
                    request['profile_dir'], headless=headless,
                    args=['--mute-audio'], timeout=30000, **options(playwright),
                )

            async def attach():
                """连上常驻的 Chrome，找回上次用的标签页；第一次就把窗口摆到屏幕角落"""
                from mediacrawler_cli import chrome
                browser = await playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{cdp["port"]}', timeout=15000)
                context = browser.contexts[0]
                page = None
                for candidate in context.pages:
                    session = await context.new_cdp_session(candidate)
                    target = (await session.send('Target.getTargetInfo'))['targetInfo']['targetId']
                    if target == cdp.get('target') or (page is None and not cdp.get('target')):
                        page, attached['target'] = candidate, target
                    await session.detach()
                if page is None:
                    page = await context.new_page()
                    session = await context.new_cdp_session(page)
                    attached['target'] = (await session.send('Target.getTargetInfo'))['targetInfo']['targetId']
                    await session.detach()
                attached.update(browser=browser, page=page)
                chrome.update(cdp['session'], target=attached['target'])
                if cdp.get('fresh'):
                    await place(chrome.corner(cdp['window']))
                return context

            async def place(bounds):
                if not bounds:
                    return
                session = await attached['page'].context.new_cdp_session(attached['page'])
                window = await session.send('Browser.getWindowForTarget')
                await session.send('Browser.setWindowBounds', {'windowId': window['windowId'], 'bounds': bounds})
                await session.detach()

            async def release(context):
                browser = crawler and crawler.browser
                if browser:
                    browser.close()
                    if cdp:
                        # 记下鼠标停在哪、眼前的看到几点，下一条命令从这里接着
                        from mediacrawler_cli import chrome
                        chrome.update(cdp['session'], mouse=browser.hand.at, look_until=browser.look_until)
                # 常驻浏览器只断开连接，不关；自己拉起的才关
                if cdp:
                    await attached['browser'].close()
                else:
                    await context.close()

            def create_crawler(context):
                page = attached.get('page') or context.pages[0]
                # 常驻浏览器上次已经停在平台网站上，就不再回首页重开
                crawler = DesktopCrawler({**request, '_defer_enrichment': True, 'reusePage': bool(cdp),
                                          **({'mouse': cdp.get('mouse'), 'lookUntil': cdp.get('look_until')} if cdp else {})}, page, emit)
                from mediacrawler_cli.results import CLIResultStore
                crawler.store = CLIResultStore(request['platform'], request['limit'], emit,
                                               request.get('comments', False), request.get('include_source', False))
                return crawler

            crawler = None
            context = await launch()
            try:
                if not context.pages:
                    await context.new_page()
                crawler = create_crawler(context)
                if request['action'] == 'logout':
                    from desktop.logout import logout
                    outcome = await logout(crawler)
                    await context.clear_cookies()
                    return [outcome]
                if request['action'] == 'check':
                    from desktop.health import check_page
                    emit('initialized')
                    return [await check_page(crawler.page, request['platform'], request.get('qr_timeout_ms'))]
                await crawler.setup()
                emit('initialized')
                # 可见窗口只用于显式选择的登录，不把整个采集任务变成有头模式
                browser_login = (request.get('qr') == 'browser' and not request.get('non_interactive')
                                 and request['action'] != 'status' and not await crawler.check_login())
                if browser_login and cdp:
                    # 常驻浏览器本来就有窗口：挪到屏幕中间拿到前台，登录完放回角落
                    from mediacrawler_cli import chrome
                    width, height = cdp['window']
                    await place({'left': 200, 'top': 120, 'width': width, 'height': height})
                    state = chrome.read(cdp['session']) or {}
                    chrome.activate((state.get('chrome') or {}).get('pid'))
                    await login(crawler, request, run_dir)
                    await place(chrome.corner(cdp['window']))
                elif browser_login:
                    await context.close()
                    context = await launch(headless=False)
                    if not context.pages:
                        await context.new_page()
                    crawler = create_crawler(context)
                    await crawler.setup()
                    await login(crawler, request, run_dir)
                else:
                    await login(crawler, request, run_dir)
                if browser_login and not cdp and request['action'] not in ('login', 'status'):
                    # 先关闭可见实例，落盘登录态，再以同一 profile 在后台继续
                    await context.close()
                    context = await launch()
                    if not context.pages:
                        await context.new_page()
                    crawler = create_crawler(context)
                    await crawler.setup()
                    if not await crawler.check_login():
                        raise RuntimeError('AUTH_REQUIRED')
                if request['action'] in ('login', 'status'):
                    return [{'platform': request['platform'], 'authenticated': True}]
                # setup 和登录已完成，直接复用采集实现及评论逻辑
                async def ready():
                    return None
                crawler.setup = ready
                crawler.authenticate = ready
                if request['action'] == 'comments':
                    from desktop.comments import CommentCollector, comment_page
                    from desktop.paging import CreatorError, decode_cursor, page_cursor
                    # 只为拿到作品 ID，不把作品当结果输出
                    crawler.store.emit = lambda *args, **kwargs: None
                    state = decode_cursor(request.get('cursor'), 'comments')
                    source, parent, cursor = request['query'], request.get('parent'), state.get('c')
                    on_page = crawler.browser and request['platform'] in ('bili', 'xhs')
                    if on_page:
                        record = await crawler.browser.comment_record(source, parent, cursor)
                    elif crawler.browser:
                        record = await crawler.browser.record(source)
                    else:
                        await crawler.detail()
                        record = next(iter(crawler.store.items.values()), None)
                    if not record:
                        raise CreatorError('NOT_FOUND', '没有找到这条作品')
                    page = await comment_page(CommentCollector(request['platform'], crawler.client, crawler.store), record, cursor, parent)
                    if on_page and page['hasMore']:
                        await crawler.browser.remember_comments(record, source, parent, page['nextCursor'])
                    emit('page', next_cursor=page_cursor(crawler, 'comments', c=page['nextCursor']) if page['hasMore'] else None, has_more=page['hasMore'])
                    return page['comments']
                if request['action'] == 'feed':
                    from desktop.creators import load_feed
                    page = await load_feed(crawler, request.get('cursor'))
                    emit('page', next_cursor=page['next_cursor'], has_more=page['has_more'])
                    return page['items']
                if request['action'] == 'creator-search':
                    from desktop.creators import search_creators
                    page = await search_creators(crawler, request['query'], request['limit'], request.get('cursor'))
                    emit('page', next_cursor=page['next_cursor'], has_more=page['has_more'])
                    return page['items']
                if request['action'] == 'download':
                    crawler.request['action'] = 'collect'
                await crawler.run()
                if request.get('media', True):
                    from mediacrawler_cli.media import enrich
                    for index, item in enumerate(crawler.store.items.values(), 1):
                        if request.get('verbose'):
                            emit('diagnostic', stage='media', index=index, total=len(crawler.store.items))
                        await enrich(crawler, item, request.get('quality', 'best'))
                        emit('item-update', item=item)
                else:
                    for item in crawler.store.items.values():
                        item['media'] = {'status': 'not_requested', 'variants': [], 'selection': None}
                if request['action'] == 'download':
                    from mediacrawler_cli.download import download_records
                    return await download_records(request, list(crawler.store.items.values()), emit, crawler)
                return list(crawler.store.items.values())
            finally:
                await release(context)
    finally:
        beat.cancel()
        await asyncio.gather(beat, return_exceptions=True)


def report_usage(emit):
    from desktop.pacing import cli_policy, usage
    if cli_policy['expired']:
        emit('deadline')
    if cli_policy['stopped']:
        emit('stopped')
    emit('usage', **usage())


def place_of(error):
    """没料到的错误：只说类型和出在自己代码的哪一行，不带原文，原文里可能有签名链接和令牌"""
    import traceback
    own = [frame for frame in traceback.extract_tb(error.__traceback__) if re.search(r'(^|/)(desktop|mediacrawler_cli|media_platform)/', frame.filename) and 'site-packages' not in frame.filename]
    place = ''
    if own:
        name = re.search(r'(desktop|mediacrawler_cli|media_platform)/.*', own[-1].filename).group(0)
        place = f'，在 {name}:{own[-1].lineno}'
    return f'程序没料到的错误：{type(error).__name__}{place}'


def main(path):
    import logging
    logging.disable(logging.CRITICAL)
    output = sys.stdout
    sys.stdout = sys.stderr
    request = json.loads(Path(path).read_text())
    # 上游签名 JS 使用相对路径；冻结包和源码均固定资源根目录
    os.chdir(getattr(sys, '_MEIPASS', Path(__file__).resolve().parents[1]))
    def emit(kind, **payload):
        output.write(json.dumps({'type': kind, **payload}, ensure_ascii=False) + '\n')
        output.flush()
    from filelock import FileLock
    from mediacrawler_cli.state import alive, identity, stop
    import psutil
    import threading
    def watch_parent():
        while alive(request['supervisor']):
            time.sleep(2)
        # supervisor 意外退出后，本 worker 自行清理其浏览器子进程
        try:
            stop([identity(p.pid) for p in psutil.Process().children(recursive=True)])
        finally:
            os._exit(1)
    threading.Thread(target=watch_parent, daemon=True).start()
    try:
        with FileLock(request['worker_lock'], timeout=0):
            items = asyncio.run(execute(request, emit))
        report_usage(emit)
        emit('complete', items=items)
    except (Exception, asyncio.CancelledError) as error:
        if os.environ.get('MEDIACRAWLER_TRACE_ERRORS'):
            # 调试用：完整堆栈写到 stderr，可能带链接参数，不要贴到公开地方
            import traceback
            traceback.print_exc()
        report_usage(emit)
        from desktop.paging import CreatorError
        code = error.code if isinstance(error, CreatorError) else 'CANCELLED' if isinstance(error, asyncio.CancelledError) else str(error)
        if not code.isupper() or len(code) > 60:
            code = 'PLATFORM_ERROR'
        # 只透传自己写的说明
        message = str(error)[:300] if type(error) in (CreatorError, RuntimeError) else None if isinstance(error, asyncio.CancelledError) else place_of(error)
        emit('failure', code=code, message=message, candidates=getattr(error, 'candidates', []), retry_after=getattr(error, 'retry_after', None))
        raise SystemExit(1)
