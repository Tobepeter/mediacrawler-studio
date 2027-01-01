import io
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
from filelock import FileLock
from typer.testing import CliRunner

from mediacrawler_cli.__main__ import app
from mediacrawler_cli.auth import terminal_qr
from mediacrawler_cli.runtime import CLIError, recover, run
from mediacrawler_cli.state import paths, identity, alive, atomic_json


def request(tmp_path, **values):
    return dict(data_dir=str(tmp_path), platform='bili', profile='default', action='collect',
                lock_timeout=0, format='jsonl', timeout=10, **values)


def fake_worker(monkeypatch, source):
    import mediacrawler_cli.runtime as runtime
    original = subprocess.Popen
    monkeypatch.setattr(runtime.subprocess, 'Popen', lambda command, **kwargs: original([sys.executable, '-c', source], **kwargs))


def test_help_and_invalid_input():
    runner = CliRunner()
    assert runner.invoke(app, ['--help']).exit_code == 0
    assert runner.invoke(app, ['collect', '--platform', 'bili', '--query', 'a', '--limit', '101']).exit_code == 2
    assert runner.invoke(app, ['collect', '--platform', 'bili', '--query', 'a', '--url', 'b']).exit_code == 2


def test_profile_validation_and_alias(tmp_path):
    with pytest.raises(ValueError):
        paths(tmp_path, 'bili', '../bad')
    assert paths(tmp_path, 'bili', 'default')[2] != paths(tmp_path, 'xhs', 'default')[2]
    alias = tmp_path / 'alias'
    alias.symlink_to(tmp_path, target_is_directory=True)
    assert paths(alias, 'bili', 'default')[2] == paths(tmp_path, 'bili', 'default')[2]


def test_pid_reuse():
    record = identity(os.getpid())
    assert alive(record)
    record['created'] -= 1
    assert not alive(record)


def test_busy_cannot_steal(tmp_path):
    _, _, base = paths(tmp_path, 'bili', 'default')
    with FileLock(str(base) + '.lock'):
        with pytest.raises(CLIError, match='PROFILE_BUSY'):
            run(request(tmp_path))
        with pytest.raises(CLIError, match='PROFILE_BUSY'):
            recover(tmp_path, 'bili', 'default')


def test_native_lock_releases_on_crash(tmp_path):
    path = str(tmp_path / 'lock')
    child = subprocess.Popen([sys.executable, '-c', "from filelock import FileLock; import time; lock=FileLock(__import__('sys').argv[1]); lock.acquire(); print('ready',flush=True); time.sleep(30)", path], stdout=subprocess.PIPE, text=True)
    assert child.stdout.readline().strip() == 'ready'
    child.kill()
    child.wait(timeout=5)
    with FileLock(path, timeout=0):
        assert Path(path).exists()


def test_max_wait_must_fit_inside_timeout():
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app
    result = CliRunner().invoke(app, ['search', '--platform', 'dy', '--query', 'x', '--max-wait', '200', '--timeout', '100'])
    assert result.exit_code == 2 and 'max-wait' in result.output


def test_rate_status_reads_local_state_only(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))
    result = CliRunner().invoke(app, ['rate', 'status', '--platform', 'bili'])
    report = json.loads(result.output)
    assert result.exit_code == 0 and report['platform'] == 'bili' and report['cooldown_seconds'] == 0
    assert {'name': 'detail', 'used': 0, 'limit': 80, 'remaining': 80, 'window_seconds': 600, 'retry_after': 0} in report['quotas']


def test_success_and_output(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"complete","items":[{"id":"a"}]}))')
    run(request(tmp_path, output_dir=str(tmp_path / 'output')))
    assert json.loads(capsys.readouterr().out) == {'id': 'a'}
    output = next((tmp_path / 'output').iterdir())
    assert json.loads((output / 'run.json').read_text())['complete']
    assert not list((tmp_path / 'runs').rglob('request.json'))
    assert not list((tmp_path / 'runs').rglob('heartbeat.json'))
    assert not list((tmp_path / 'runs').rglob('*-login.png'))


def test_deadline_kills_worker_and_preserves_partial(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json,time; print(json.dumps({"type":"item","item":{"id":"a"}}),flush=True); time.sleep(60)')
    value = request(tmp_path, save=True)
    value.update(timeout=0.4, output_dir=str(tmp_path / 'output'))
    with pytest.raises(CLIError, match='TASK_TIMEOUT'):
        run(value)
    assert json.loads(capsys.readouterr().out)['id'] == 'a'
    output = next((tmp_path / 'output').iterdir())
    assert not json.loads((output / 'run.json').read_text())['complete']
    recover(tmp_path, 'bili', 'default')


def test_cooldown_refuses_before_starting_anything(tmp_path, monkeypatch, capsys):
    import mediacrawler_cli.runtime as runtime
    from desktop.pacing import start_cooldown
    start_cooldown('bili')
    monkeypatch.setattr(runtime.chrome, 'ensure', lambda *args, **kwargs: pytest.fail('冷却中不该去开浏览器'))
    monkeypatch.setattr(runtime.subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('冷却中不该启动采集'))
    with pytest.raises(CLIError, match='RATE_COOLDOWN') as error:
        run(request(tmp_path))
    assert 0 < error.value.retry_after <= 900
    summary = json.loads(capsys.readouterr().err.splitlines()[-1])
    assert summary['usage']['total'] == 0 and summary['usage_complete']
    recover(tmp_path, 'bili', 'default')


@pytest.mark.parametrize('values', [{'action': 'status'}, {'no_throttle': True}])
def test_cooldown_still_allows_login_checks_and_bypass(tmp_path, monkeypatch, values):
    from desktop.pacing import start_cooldown
    start_cooldown('bili')
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"complete","items":[{"id":"a"}]}))')
    assert run({**request(tmp_path), **values}) == [{'id': 'a'}]


@pytest.mark.parametrize('stop_at,event,code', [
    (None, {'type': 'failure', 'code': 'DEADLINE_REACHED'}, 'TASK_TIMEOUT'),
    (1, {'type': 'failure', 'code': 'DEADLINE_REACHED'}, 'DEADLINE_REACHED'),
    # 到时间后某一条没取到只记了警告，也要说成时间到了
    (None, {'type': 'deadline'}, 'TASK_TIMEOUT'),
])
def test_working_time_winds_down_before_the_hard_stop(tmp_path, monkeypatch, capsys, stop_at, event, code):
    import mediacrawler_cli.runtime as runtime
    written = []
    original = runtime.atomic_json
    monkeypatch.setattr(runtime, 'atomic_json', lambda path, value: (written.append((Path(path).name, value)), original(path, value)))
    events = [{'type': 'item', 'item': {'id': 'a'}}, event] + ([{'type': 'complete', 'items': [{'id': 'a'}]}] if event['type'] == 'deadline' else [])
    fake_worker(monkeypatch, f'import json; [print(json.dumps(e), flush=True) for e in {events!r}]')
    value = {**request(tmp_path), 'timeout': 100, 'stop_at': stop_at}
    began = runtime.time.time()
    with pytest.raises(CLIError, match=code):
        run(value)
    assert json.loads(capsys.readouterr().out)['id'] == 'a'
    sent = next(v for name, v in written if name == 'request.json')['stop_at']
    assert sent == 1 if stop_at else began + 89 < sent < began + 95


@pytest.mark.parametrize('values,expected', [
    ({'action': 'feed'}, 'human'), ({'action': 'comments', 'mode': 'link'}, 'human'), ({'action': 'collect', 'mode': 'creator'}, 'human'),
    ({'action': 'download', 'mode': 'link'}, 'human'), ({'action': 'collect', 'mode': 'search'}, 'api'), ({'action': 'login'}, 'api'),
    ({'action': 'feed', 'browse': 'api'}, 'api'), ({'action': 'collect', 'mode': 'search', 'browse': 'human'}, 'human'),
    ({'action': 'feed', 'platform': 'bili'}, 'human'), ({'action': 'feed', 'resident': False}, 'api'),
])
def test_browse_mode_follows_the_action(values, expected):
    from mediacrawler_cli.runtime import browse_mode
    values = dict(values)
    assert browse_mode({'platform': 'dy', **values}, values.pop('resident', True)) == expected


def test_search_cursor_keeps_the_browser_on_auto():
    from desktop.paging import encode_cursor
    from mediacrawler_cli.runtime import browse_mode
    request = dict(platform='dy', action='collect', mode='search', cursor=encode_cursor('search', h=1, n=1, q='大理'))
    assert browse_mode(request, True) == 'human'
    with pytest.raises(CLIError, match='INVALID_CURSOR'):
        browse_mode(request, False)
    with pytest.raises(CLIError, match='INVALID_CURSOR'):
        browse_mode({**request, 'browse': 'api'}, True)
    assert browse_mode({**request, 'cursor': encode_cursor('search', q='大理', o=10)}, True) == 'api'


def looking(tmp_path, monkeypatch, lock_timeout=0):
    from mediacrawler_cli import runtime
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path / 'pacing'))
    monkeypatch.setattr(runtime.chrome, 'enabled', lambda request: True)
    monkeypatch.setattr(runtime.chrome, 'ensure', lambda *args, **kwargs: pytest.fail('不该开浏览器'))
    return {'platform': 'dy', 'action': 'feed', 'data_dir': str(tmp_path), 'profile': 'default', 'lock_timeout': lock_timeout,
            'timeout': 60, 'format': 'jsonl', 'browse': 'auto'}


def test_gives_way_when_the_user_is_using_the_window(tmp_path, monkeypatch, capsys):
    from mediacrawler_cli import runtime
    request = looking(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime.chrome, 'in_use', lambda state: True)
    with pytest.raises(CLIError, match='WINDOW_IN_USE') as error:
        runtime.run(dict(request))
    assert '你正在用' in error.value.detail
    # 走接口不动页面，不用让
    monkeypatch.setattr(runtime.chrome, 'ensure', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(CLIError, match='BROWSER_START_FAILED'):
        runtime.run({**request, 'browse': 'api'})
    summaries = [json.loads(line) for line in capsys.readouterr().err.splitlines() if line.startswith('{')]
    assert [item['error'] for item in summaries] == ['WINDOW_IN_USE', 'BROWSER_START_FAILED']
    assert all(item['usage_complete'] and item['usage']['total'] == 0 for item in summaries)


def test_waits_for_the_user_when_asked(tmp_path, monkeypatch):
    from mediacrawler_cli import runtime
    request = looking(tmp_path, monkeypatch, lock_timeout=30)
    using = [True, True, False]
    monkeypatch.setattr(runtime.chrome, 'in_use', lambda state: using.pop(0))
    monkeypatch.setattr(runtime.time, 'sleep', lambda seconds: None)
    monkeypatch.setattr(runtime.chrome, 'ensure', lambda *args, **kwargs: (_ for _ in ()).throw(RuntimeError()))
    with pytest.raises(CLIError, match='BROWSER_START_FAILED'):
        runtime.run(request)
    assert not using


def test_resting_is_refused_before_opening_the_browser(tmp_path, monkeypatch):
    from desktop.browse.stroll import Stroll
    from mediacrawler_cli import runtime
    request = looking(tmp_path, monkeypatch)
    monkeypatch.setattr(runtime.chrome, 'in_use', lambda state: False)
    monkeypatch.setattr(Stroll, 'refusal', lambda self, stroll, now: self.resting('歇一会儿', 60))
    with pytest.raises(CLIError, match='RESTING') as error:
        runtime.run(request)
    assert error.value.retry_after == 60


@pytest.mark.parametrize('args', [['--platform', 'zhihu', '--browse', 'human'], ['--browse', 'human', '--headless'], ['--browse', 'x']])
def test_browse_option_is_checked(monkeypatch, args):
    monkeypatch.setattr('mediacrawler_cli.__main__.run', lambda request: pytest.fail('不该开始'))
    assert CliRunner().invoke(app, ['feed', *args]).exit_code == 2


@pytest.mark.parametrize('command', [
    ['feed'], ['creator', 'posts', '--creator', 'https://www.douyin.com/user/MS4wA'], ['comments', '--source', 'https://www.douyin.com/video/1'], ['download', '--source', 'https://www.douyin.com/video/1'],
    ['transcribe', '--source', 'https://www.douyin.com/video/1'], ['ocr', '--source', 'https://www.douyin.com/video/1'],
])
def test_window_and_browse_options_reach_the_task(monkeypatch, command):
    seen = []
    monkeypatch.setattr('mediacrawler_cli.__main__.run', lambda request: seen.append(request))
    CliRunner().invoke(app, [*command, '--close', '--headless', '--browse', 'api'])
    assert seen and seen[0]['close'] and seen[0]['headless'] and seen[0]['browse'] == 'api'


STOPPABLE = '''
import asyncio, sys
from mediacrawler_cli import worker
from desktop import pacing

async def execute(request, emit):
    worker.listen_for_stop()
    # 间隔偶尔会随机拖长，愿意多等，免得测试偶发被拒
    pacing.configure_cli(request.get('max_wait'), reset_usage=True)
    report = pacing.reporter(emit)

    async def one():
        emit('state', message='访问中')
        await asyncio.sleep({busy})
        emit('item', item={{'id': 'a'}})
        emit('page', next_cursor='next', has_more=True)
        return {{}}
    call = pacing.paced(one, 'dy', pacing.Route('search'), report)
    await call()
    await call()
    return []
worker.execute = execute
worker.main(sys.argv[1])
'''


@pytest.mark.parametrize('sig,busy,after,twice,kept', [
    ('SIGINT', 1.0, '访问中', False, True),     # 正在访问：做完这一步，结果和位置都在
    ('SIGTERM', 0.1, '放慢节奏', False, True),  # 正在排队：马上停
    ('SIGINT', 30, '访问中', True, False),      # 再按一次：不等了
])
def test_interrupt_finishes_the_current_step(tmp_path, sig, busy, after, twice, kept):
    """真的 supervisor 和 worker 两层进程，只把访问平台那一步换成假的"""
    import signal
    import time
    source = tmp_path / 'worker.py'
    source.write_text(STOPPABLE.format(busy=busy))
    code = f'''
import subprocess, sys
import mediacrawler_cli.runtime as runtime
from mediacrawler_cli import __main__ as cli
original = subprocess.Popen
runtime.subprocess.Popen = lambda command, **kwargs: original([sys.executable, {str(source)!r}, command[-1]], **kwargs)
runtime.chrome.enabled = lambda request: False
cli.app(['search', '--platform', 'dy', '--query', 'x', '--max-wait', '300', '--data-dir', {str(tmp_path / 'data')!r}])
'''
    root = Path(__file__).resolve().parents[2]
    process = subprocess.Popen([sys.executable, '-c', code], cwd=root, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                               env={**os.environ, 'PYTHONPATH': str(root)})
    seen = []
    for line in process.stderr:
        seen.append(line)
        if after in line:
            break
    began = time.monotonic()
    process.send_signal(getattr(signal, sig))
    if twice:
        time.sleep(0.5)
        process.send_signal(getattr(signal, sig))
    output, errors = process.communicate(timeout=25)
    assert process.returncode == 130, ''.join(seen) + errors
    assert time.monotonic() - began < 8
    rows = [json.loads(line) for line in output.splitlines()]
    assert ([row.get('id') for row in rows] == ['a', None]) == kept
    assert (rows[-1]['next_cursor'] == 'next') == kept
    assert json.loads(errors.splitlines()[-1])['code'] == 'CANCELLED'


def test_worker_reports_that_time_ran_out():
    from desktop import pacing
    from desktop.paging import CreatorError
    from mediacrawler_cli.worker import report_usage
    kinds = []
    try:
        pacing.configure_cli(deadline=1, reset_usage=True)
        report_usage(lambda kind, **payload: kinds.append(kind))
        with pytest.raises(CreatorError, match='截止时间'):
            pacing.take_turn('bili', 'search')
        report_usage(lambda kind, **payload: kinds.append(kind))
    finally:
        pacing.configure_cli(reset_usage=True)
    assert kinds == ['usage', 'deadline', 'usage']


def test_busy_message_says_what_is_running(tmp_path):
    _, _, base = paths(tmp_path, 'bili', 'default')
    owner = {'supervisor': identity(os.getpid()), 'processes': [], 'action': '搜索', 'started': __import__('time').time() - 42}
    atomic_json(base.with_suffix('.json'), owner)
    args = ['search', '--platform', 'bili', '--query', 'x', '--data-dir', str(tmp_path)]
    with FileLock(str(base) + '.lock'):
        result = CliRunner().invoke(app, args)
        assert result.exit_code == 4 and '正在搜索，已经 4' in result.output
        # 占着的命令已经不在了，就不说它在做什么
        owner['supervisor']['created'] -= 1
        atomic_json(base.with_suffix('.json'), owner)
        assert '正在使用中' in CliRunner().invoke(app, args).output


def test_lock_timeout_is_one_total_wait(tmp_path):
    import threading
    import time
    _, _, base = paths(tmp_path, 'bili', 'default')
    recovery = FileLock(str(base) + '.recovery', thread_local=False)
    recovery.acquire()
    timer = threading.Timer(0.6, recovery.release)
    timer.start()
    with FileLock(str(base) + '.lock'):
        began = time.monotonic()
        with pytest.raises(CLIError, match='PROFILE_BUSY'):
            run({**request(tmp_path), 'lock_timeout': 1})
        assert time.monotonic() - began < 1.4
    timer.join()


def test_recover_never_stops_live_owner(tmp_path):
    _, _, base = paths(tmp_path, 'bili', 'default')
    atomic_json(base.with_suffix('.json'), {'supervisor': identity(os.getpid()), 'processes': []})
    with pytest.raises(CLIError, match='PROFILE_BUSY'):
        recover(tmp_path, 'bili', 'default')


def test_qr_roundtrip(capsys):
    import qrcode
    buffer = io.BytesIO()
    qrcode.make('https://example.invalid/cli-test').save(buffer, format='PNG')
    terminal_qr(buffer.getvalue())
    output = capsys.readouterr()
    assert not output.out
    assert output.err.strip()
    assert 'https://' not in output.err


@pytest.mark.asyncio
async def test_persistent_browser_fixture(tmp_path):
    from playwright.async_api import async_playwright
    from mediacrawler_cli.browser import options
    from mediacrawler_cli.auth import open_login
    async with async_playwright() as p:
        context = await p.chromium.launch_persistent_context(str(tmp_path / 'browser'), headless=True, args=['--mute-audio'], **options(p))
        await context.add_cookies([{'name': 'test', 'value': 'persisted', 'domain': 'example.test', 'path': '/', 'expires': 2000000000}])
        page = context.pages[0]
        await page.set_content('<button class="login-btn" onclick="document.querySelector(\'img\').style.display=\'block\'">登录</button><img class="tang-pass-qrcode-img" style="display:none;width:100px;height:100px">')
        await page.locator('button').evaluate("e => {const wrapper=document.createElement('div');wrapper.className='user-or-login';e.replaceWith(wrapper);wrapper.append(e)}")
        assert await (await open_login(page, 'tieba')).is_visible()
        await context.close()
        context = await p.chromium.launch_persistent_context(str(tmp_path / 'browser'), headless=True, args=['--mute-audio'], **options(p))
        assert (await context.cookies('https://example.test'))[0]['value'] == 'persisted'
        await context.close()


def test_timeout_cleans_browser_child(tmp_path, monkeypatch, capsys):
    pidfile = tmp_path / 'child.json'
    source = f'''import subprocess,sys,time,json,psutil
p=subprocess.Popen([sys.executable,'-c','import time; time.sleep(60)'])
open({str(pidfile)!r},'w').write(json.dumps({{'pid':p.pid,'created':psutil.Process(p.pid).create_time()}}))
time.sleep(60)
'''
    fake_worker(monkeypatch, source)
    value = request(tmp_path)
    value['timeout'] = 0.8
    with pytest.raises(CLIError, match='TASK_TIMEOUT'):
        run(value)
    assert not alive(json.loads(pidfile.read_text()))


def test_worker_lock_prevents_second_browser(tmp_path):
    _, _, base = paths(tmp_path, 'bili', 'default')
    with FileLock(str(base) + '.worker'):
        with pytest.raises(CLIError, match='PROFILE_BUSY'):
            run(request(tmp_path))
    # 失败路径必须释放 supervisor 的锁
    recover(tmp_path, 'bili', 'default')


def test_stale_owner_recovery(tmp_path):
    _, _, base = paths(tmp_path, 'bili', 'default')
    process = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])
    record = identity(process.pid)
    wrong = identity(os.getpid())
    wrong['created'] -= 1
    atomic_json(base.with_suffix('.json'), {'supervisor': wrong, 'processes': [record]})
    try:
        recover(tmp_path, 'bili', 'default')
        assert not alive(record)
    finally:
        process.wait(timeout=5)


@pytest.mark.asyncio
async def test_noninteractive_never_opens_login(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock
    from mediacrawler_cli.auth import login
    page = MagicMock()
    page.locator.return_value.count = AsyncMock(return_value=0)
    crawler = SimpleNamespace(check_login=AsyncMock(return_value=False), page=page)
    with pytest.raises(RuntimeError, match='AUTH_REQUIRED'):
        await login(crawler, {'non_interactive': True}, tmp_path)
    assert not list(tmp_path.iterdir())


@pytest.mark.asyncio
async def test_saved_login_does_not_show_qr(tmp_path):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from mediacrawler_cli.auth import login
    await login(SimpleNamespace(check_login=AsyncMock(return_value=True)), {}, tmp_path)


def test_partial_comments_are_not_success(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"warning"})); print(json.dumps({"type":"complete","items":[{"id":"a"}]}))')
    with pytest.raises(CLIError, match='PARTIAL_RESULT'):
        run(request(tmp_path))
    assert json.loads(capsys.readouterr().out)['id'] == 'a'


def test_all_items_failing_for_one_reason_report_that_reason(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"warning","code":"ffmpeg_required"})); print(json.dumps({"type":"complete","items":[{"id":"a","code":"ffmpeg_required"}]}))')
    with pytest.raises(CLIError, match='ffmpeg_required'):
        run(request(tmp_path))
    assert json.loads(capsys.readouterr().out)['id'] == 'a'


def test_warning_message_reaches_stderr(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"warning","message":"评论没取完"})); print(json.dumps({"type":"complete","items":[{"id":"a"}]}))')
    with pytest.raises(CLIError, match='PARTIAL_RESULT'):
        run(request(tmp_path))
    assert '评论没取完' in capsys.readouterr().err


def test_platform_imports_do_not_initialize_wordcloud():
    result = subprocess.run([sys.executable, '-c', '''import sys
from desktop.native_platforms import create_native
from desktop.result_store import ResultStore
from mediacrawler_cli.state import PLATFORMS
for platform in PLATFORMS:
    create_native(platform, ResultStore(platform, 1, lambda *a, **kw: None))
assert 'tools.words' not in sys.modules
assert 'matplotlib.pyplot' not in sys.modules
'''], text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_logout_reports_unconfirmed_and_clears_only_profile(tmp_path, monkeypatch, capsys):
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"complete","items":[{"platform":"bili","remote":"not_confirmed"}]}))')
    _, profile, _ = paths(tmp_path, 'bili', 'default')
    _, other, _ = paths(tmp_path, 'xhs', 'default')
    profile.mkdir(parents=True)
    other.mkdir(parents=True)
    value = request(tmp_path)
    value['action'] = 'logout'
    with pytest.raises(CLIError, match='REMOTE_LOGOUT_UNCONFIRMED'):
        run(value)
    output = json.loads(capsys.readouterr().out)
    assert output['localCleared']
    assert not profile.exists()
    assert other.exists()


def test_output_directory_failure_is_structured_and_releases_lock(tmp_path):
    blocked = tmp_path / 'not-a-directory'
    blocked.write_text('keep')
    result = CliRunner().invoke(app, ['collect', '--platform', 'bili', '--query', 'test',
        '--data-dir', str(tmp_path / 'data'), '--output-dir', str(blocked), '--non-interactive'])
    assert result.exit_code == 5
    lines = [json.loads(line) for line in result.stderr.splitlines() if line.startswith('{')]
    assert lines[-1]['code'] == 'OUTPUT_ERROR' and lines[0]['type'] == 'run-summary'
    assert 'Traceback' not in result.stderr and blocked.read_text() == 'keep'
    recover(tmp_path / 'data', 'bili', 'default')


@pytest.mark.parametrize('worker_error', [None, 'PLATFORM_ERROR'])
def test_output_write_failure_keeps_stdout_and_original_error(tmp_path, monkeypatch, capsys, worker_error):
    ending = {'type': 'failure', 'code': worker_error} if worker_error else {'type': 'complete', 'items': [{'id': 'a'}]}
    fake_worker(monkeypatch, f'import json; print(json.dumps({{"type":"item","item":{{"id":"a"}}}})); print(json.dumps({ending!r}))')
    original = Path.write_text
    def write(path, *args, **kwargs):
        if path.name == 'results.jsonl':
            raise PermissionError('simulated output failure')
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, 'write_text', write)
    with pytest.raises(CLIError, match=worker_error or 'OUTPUT_ERROR'):
        run(request(tmp_path, output_dir=str(tmp_path / 'output')))
    assert json.loads(capsys.readouterr().out) == {'id': 'a'}
    metadata = json.loads(next((tmp_path / 'output').glob('*/run.json')).read_text())
    assert not metadata['complete'] and metadata['error'] == (worker_error or 'OUTPUT_ERROR')
    recover(tmp_path, 'bili', 'default')


def test_metadata_write_failure_keeps_stdout_and_releases_lock(tmp_path, monkeypatch, capsys):
    import mediacrawler_cli.runtime as runtime
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"complete","items":[{"id":"a"}]}))')
    original = runtime.atomic_json
    def write(path, data):
        if path.name == 'run.json':
            raise OSError('simulated full disk')
        return original(path, data)
    monkeypatch.setattr(runtime, 'atomic_json', write)
    with pytest.raises(CLIError, match='STORAGE_ERROR'):
        run(request(tmp_path))
    assert json.loads(capsys.readouterr().out) == {'id': 'a'}
    recover(tmp_path, 'bili', 'default')


def test_load_records_accepts_search_output(tmp_path):
    from mediacrawler_cli.__main__ import load_records
    item = {'id': 'xhs:1', 'platform': 'xhs', 'url': 'https://www.xiaohongshu.com/explore/1', 'images': []}
    page = {'type': 'page', 'next_cursor': None, 'has_more': False, 'count': 1, 'complete': True}
    jsonl = tmp_path / 'a.jsonl'
    jsonl.write_text(json.dumps(item) + '\n' + json.dumps(page) + '\n')
    wrapped = tmp_path / 'a.json'
    wrapped.write_text(json.dumps({'items': [item], 'page': page}))
    for path in (jsonl, wrapped):
        records, platform = load_records(str(path), None)
        assert [r['id'] for r in records] == ['xhs:1'] and platform == 'xhs'


def test_skill_prints_and_writes_the_bundled_doc(tmp_path):
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app, skill_path
    source = skill_path().read_text(encoding='utf-8')
    assert source.startswith('---\nname: mediacrawler\n')
    printed = CliRunner().invoke(app, ['skill'])
    assert printed.exit_code == 0 and printed.stdout == source
    target = tmp_path / 'skills' / 'mediacrawler' / 'SKILL.md'
    written = CliRunner().invoke(app, ['skill', '--output', str(target)])
    assert written.exit_code == 0 and target.read_text(encoding='utf-8') == source


def test_skill_reports_missing_doc(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from mediacrawler_cli import __main__ as cli
    monkeypatch.setattr(cli, 'skill_path', lambda: tmp_path / 'none.md')
    result = CliRunner().invoke(cli.app, ['skill'])
    assert result.exit_code == 5 and 'SKILL_MISSING' in result.output


def test_run_only_cleans_its_own_platform(tmp_path, monkeypatch, capsys):
    """开跑前只清自己的缓存，不去拿别的平台的锁，并行跑别的平台不受影响"""
    other = tmp_path / 'runs' / 'dy' / 'default' / 'stale'
    other.mkdir(parents=True)
    fake_worker(monkeypatch, 'import json; print(json.dumps({"type":"complete","items":[]}))')
    run(request(tmp_path))
    assert other.exists()


def test_unwritable_data_dir_is_a_structured_error(tmp_path):
    blocked = tmp_path / 'file'
    blocked.write_text('')
    with pytest.raises(CLIError, match='STORAGE_ERROR'):
        run(request(blocked))


def test_skill_install_writes_bootstrap_links_claude_and_removes_only_its_own(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app
    monkeypatch.setenv('HOME', str(tmp_path))
    result = CliRunner().invoke(app, ['skill', 'install'])
    assert result.exit_code == 0, result.output
    home = tmp_path / '.agents' / 'skills' / 'mediacrawler'
    text = (home / 'SKILL.md').read_text(encoding='utf-8')
    assert text.startswith('---\nname: mediacrawler\n') and 'mediacrawler skill show' in text
    link = tmp_path / '.claude' / 'skills' / 'mediacrawler'
    assert link.is_symlink() and link.resolve() == home.resolve() and not os.path.isabs(os.readlink(link))
    assert CliRunner().invoke(app, ['skill', 'install']).exit_code == 0  # 重复装没事
    assert CliRunner().invoke(app, ['skill', 'remove']).exit_code == 0
    assert not link.exists() and not home.exists()


def test_skill_install_leaves_someone_elses_skill_alone(tmp_path, monkeypatch):
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app
    monkeypatch.setenv('HOME', str(tmp_path))
    home = tmp_path / '.agents' / 'skills' / 'mediacrawler'
    home.mkdir(parents=True)
    (home / 'SKILL.md').write_text('别人的技能', encoding='utf-8')
    result = CliRunner().invoke(app, ['skill', 'install'])
    assert result.exit_code == 5 and 'SKILL_CONFLICT' in result.output
    CliRunner().invoke(app, ['skill', 'remove'])
    assert (home / 'SKILL.md').read_text(encoding='utf-8') == '别人的技能'


def test_unexpected_error_says_where_without_leaking_its_text():
    from mediacrawler_cli.worker import place_of
    from desktop.browse.douyin import look
    try:
        look.work({'images': 5})
    except TypeError as error:
        assert place_of(error).startswith('程序没料到的错误：TypeError，在 desktop/browse/douyin/look.py:')
    assert place_of(ValueError('https://x?token=1')) == '程序没料到的错误：ValueError'


def test_worker_imports_project_var_from_scheduler_directory(tmp_path, monkeypatch):
    # 模拟 launchd 在 / 启动，调用目录里的同名包不能影响 worker 导入
    (tmp_path / 'var').mkdir()
    monkeypatch.chdir(tmp_path)
    fake_worker(monkeypatch, 'from var import crawler_type_var; import json; print(json.dumps({"type":"complete","items":[]}))')
    assert run(request(tmp_path / 'data', headless=True)) == []
    assert Path.cwd() == tmp_path
