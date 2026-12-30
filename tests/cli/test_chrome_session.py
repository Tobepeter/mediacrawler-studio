import json
import time

import pytest

from mediacrawler_cli import chrome


MAIN_ONLY = [(0, 0, 2560, 1440, 1354)]
LEFT_SECONDARY = [(0, 0, 2560, 1440, 1354), (-2560, 0, 2560, 1440, 1440)]
RIGHT_SECONDARY = [(0, 0, 1728, 1117, 1117), (1728, 0, 2560, 1440, 1440)]


@pytest.mark.parametrize('layout, expected_left', [
    (MAIN_ONLY, 2560 - 160),
    (LEFT_SECONDARY, 2560 - 160),  # 副屏在左，放右下角
    (RIGHT_SECONDARY, 160 - 1280),  # 副屏在右，放左下角，免得窗口伸到副屏上
])
def test_corner_avoids_neighbouring_screen(monkeypatch, layout, expected_left):
    monkeypatch.setattr(chrome, 'screens', lambda: layout)
    bounds = chrome.corner([1280, 800])
    assert bounds['left'] == expected_left
    assert bounds['top'] == layout[0][4] - 100 and bounds['width'] == 1280


def test_window_size_is_random_once_then_fixed(tmp_path):
    first = chrome.window_size(tmp_path)
    assert 1240 <= first[0] <= 1360 and 770 <= first[1] <= 850
    assert chrome.window_size(tmp_path) == first


@pytest.fixture
def fake_chrome(monkeypatch, tmp_path):
    launched, closed, kept = [], [], []
    monkeypatch.setattr(chrome, 'launch', lambda profile_dir, sound=False: launched.append(sound) or (9222 + len(launched), 4242))
    monkeypatch.setattr(chrome, 'identity', lambda pid: {'pid': pid, 'created': 1.0})
    monkeypatch.setattr(chrome, 'responding', lambda port: True)
    monkeypatch.setattr(chrome, 'spawn_keeper', lambda path: kept.append(path))
    monkeypatch.setattr(chrome, 'close', lambda state, path=None: closed.append(state['port']) or (path and path.unlink(missing_ok=True)))
    state = {'alive': True}
    monkeypatch.setattr(chrome, 'alive', lambda record: state['alive'] and bool(record))
    return launched, closed, kept, state


def test_ensure_reuses_live_browser_and_relaunches_when_gone_or_updated(tmp_path, monkeypatch, fake_chrome):
    launched, closed, kept, liveness = fake_chrome
    profile = tmp_path / 'profiles' / 'dy' / 'default'
    profile.mkdir(parents=True)
    first = chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    assert first['fresh'] and len(launched) == 1 and len(kept) == 1
    chrome.update(chrome.session_path(tmp_path, 'dy', 'default'), fresh=False, target='T1')
    again = chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    assert len(launched) == 1 and again['target'] == 'T1' and not again['fresh']
    # 应用更新了：旧浏览器关掉重开
    monkeypatch.setattr(chrome, 'build_id', lambda: 'new-build')
    chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    assert len(launched) == 2 and closed == [9223]
    # 进程没了：重开
    liveness['alive'] = False
    chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    assert len(launched) == 3


def test_keeper_waits_for_idle_and_free_lock_then_closes(tmp_path, monkeypatch, fake_chrome):
    _, closed, _, _ = fake_chrome
    path = tmp_path / 'dy-default.json'
    now = {'t': 1000.0, 'sleeps': 0}

    def sleep(seconds):
        now['t'] += 30
        now['sleeps'] += 1
    monkeypatch.setattr(chrome.time, 'time', lambda: now['t'])
    monkeypatch.setattr(chrome.time, 'sleep', sleep)

    class Busy:
        """前 6 轮有命令占着 profile 锁"""
        def __init__(self, *args, **kwargs):
            pass

        def __enter__(self):
            if now['sleeps'] < 6:
                raise chrome.Timeout('busy')

        def __exit__(self, *args):
            return False
    monkeypatch.setattr(chrome, 'FileLock', Busy)
    path.write_text(json.dumps({'port': 1, 'chrome': {'pid': 1, 'created': 1.0}, 'last_active': 1000.0, 'keep': 100, 'lock': 'x'}))
    chrome.keep(path)
    assert closed == [1] and not path.exists() and now['sleeps'] == 6  # 第 4 轮起已空闲够久，但锁被占到第 6 轮


def test_keeper_gives_verification_page_more_time(tmp_path, monkeypatch, fake_chrome):
    _, closed, _, _ = fake_chrome
    path = tmp_path / 'dy-default.json'
    now = {'t': 0.0}
    monkeypatch.setattr(chrome.time, 'time', lambda: now['t'])
    monkeypatch.setattr(chrome.time, 'sleep', lambda seconds: now.__setitem__('t', now['t'] + 60))
    path.write_text(json.dumps({'port': 1, 'chrome': {'pid': 1, 'created': 1.0}, 'last_active': 0.0, 'keep': 100,
                                'verification': True, 'lock': str(tmp_path / 'l.lock')}))
    chrome.keep(path)
    assert closed == [1] and now['t'] >= chrome.VERIFY_KEEP


def test_held_browser_survives_idle_and_update_until_released(tmp_path, monkeypatch, fake_chrome):
    launched, closed, _, liveness = fake_chrome
    profile = tmp_path / 'profiles' / 'dy' / 'default'
    profile.mkdir(parents=True)
    path = chrome.session_path(tmp_path, 'dy', 'default')
    chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    chrome.update(path, hold=True)
    # 代码更新了也接着用
    monkeypatch.setattr(chrome, 'build_id', lambda: 'new-build')
    chrome.ensure(tmp_path, 'dy', 'default', profile, tmp_path / 'lockbase')
    assert len(launched) == 1 and closed == []
    assert chrome.status(tmp_path)[0]['hold'] and chrome.status(tmp_path)[0]['closes_after'] is None
    # 空闲一整天看门进程也不关；窗口被人关掉后看门进程自己退出
    now = {'t': time.time()}

    def sleep(seconds):
        now['t'] += 3600
        if now['t'] > start + 86400:
            liveness['alive'] = False
    start = now['t']
    monkeypatch.setattr(chrome.time, 'time', lambda: now['t'])
    monkeypatch.setattr(chrome.time, 'sleep', sleep)
    chrome.keep(path)
    assert closed == [] and now['t'] > start + 86400 and not path.exists()


def test_session_open_holds_window_and_reports_busy(tmp_path, monkeypatch, fake_chrome):
    from filelock import FileLock
    from typer.testing import CliRunner
    from mediacrawler_cli.__main__ import app
    from mediacrawler_cli.state import paths
    launched, closed, _, _ = fake_chrome
    centered = []
    monkeypatch.setattr(chrome, 'enabled', lambda request: True)
    monkeypatch.setattr(chrome, 'center', lambda state: centered.append(state['port']))
    command = ['session', 'open', '--platform', 'dy', '--data-dir', str(tmp_path)]
    result = CliRunner().invoke(app, command)
    assert result.exit_code == 0, result.output
    root, directory, base = paths(str(tmp_path), 'dy', 'default')
    state = chrome.read(chrome.session_path(root, 'dy', directory.name))
    assert state['hold'] and not state['fresh'] and centered == [9223]
    with FileLock(str(base) + '.lock', timeout=0):
        assert CliRunner().invoke(app, command).exit_code == 4
    # 默认静音；再开一次接着用，要声音才重开
    assert CliRunner().invoke(app, command).exit_code == 0 and launched == [False]
    assert CliRunner().invoke(app, [*command, '--sound']).exit_code == 0 and launched == [False, True]
    assert CliRunner().invoke(app, ['session', 'close', '--platform', 'dy', '--data-dir', str(tmp_path)]).exit_code == 0
    assert closed == [9223, 9224]


def test_launch_is_muted_unless_sound_requested(tmp_path, monkeypatch):
    commands = []

    def run(command, **kwargs):
        commands.append(command)
        (tmp_path / 'DevToolsActivePort').write_text('9222\n')
    monkeypatch.setattr(chrome.subprocess, 'run', run)
    monkeypatch.setattr(chrome, 'responding', lambda port: True)
    monkeypatch.setattr(chrome, 'chrome_pid', lambda profile_dir: 1)
    monkeypatch.setattr(chrome, 'frontmost', lambda: 1)
    monkeypatch.setattr(chrome, 'activate', lambda pid: None)
    chrome.launch(tmp_path)
    chrome.launch(tmp_path, sound=True)
    assert '--mute-audio' in commands[0] and '--mute-audio' not in commands[1]


def test_disabled_when_headless_or_env(monkeypatch):
    monkeypatch.setattr(chrome, 'enabled', chrome.enabled.__wrapped__ if hasattr(chrome.enabled, '__wrapped__') else chrome.enabled)
    assert not chrome.enabled({'headless': True})
    monkeypatch.setenv('MEDIACRAWLER_HEADLESS', '1')
    assert not chrome.enabled({})
