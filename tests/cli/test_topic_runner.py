import importlib.util
import itertools
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'topic_runner.py'


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setenv('TOPIC_ROOT', str(tmp_path))
    spec = importlib.util.spec_from_file_location('topic_runner', SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    monkeypatch.setattr(module, 'notify', lambda message: None)
    monkeypatch.setattr(module, 'pause', lambda short=False: None)
    monkeypatch.setattr(module, 'watch', lambda: None)
    # 刷首页和一轮搜几次是随机的，各自单独测；这里固定成不刷首页、一轮只搜一次
    monkeypatch.setattr(module, 'FEED_FIRST', 0)
    monkeypatch.setattr(module, 'FEED_LAST', 0)
    monkeypatch.setattr(module.random, 'randint', lambda low, high: low)
    clock = {'t': 1_000_000.0}
    monkeypatch.setattr(module, 'now', lambda: clock['t'])
    module.clock_state = clock
    return module


def verification(runner, state, platform='dy', got=20):
    info = runner.platform_state(state, platform)
    info['history'].append([runner.now(), got])
    runner.apply_outcome(state, platform, 'error', {'code': 'SEARCH_VERIFICATION_REQUIRED'}, got)
    return info


def test_halve_follows_batch_size(runner):
    assert [runner.LEVELS[runner.halve(i)] for i in range(len(runner.LEVELS))] == [5, 5, 5, 8, 8, 12, 16, 20, 25]


def test_first_verification_sets_ceiling_and_daily_cap(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info['level'] = 4
    info['history'] = [[runner.now() - 3600 * hour, 16] for hour in (3, 6, 9, 30)]
    verification(runner, state)
    assert info['level'] == 1 and info['ceiling'] == 4
    # 30 小时前那批不算进 24 小时
    assert info['daily_cap'] == int((16 * 3 + 20) * 0.8)
    assert info['paused_until'] - runner.now() >= 2 * 3600


def test_second_verification_within_day_keeps_limits(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info['level'] = 4
    verification(runner, state)
    ceiling, cap = info['ceiling'], info['daily_cap']
    runner.clock_state['t'] += 3 * 3600
    info['level'] = 2
    verification(runner, state, got=5)
    assert (info['ceiling'], info['daily_cap'], info['level']) == (ceiling, cap, 0)
    assert info['pause_reason'].startswith('一天内第二次')


def test_daily_cap_skips_or_shrinks_batch(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(level=3, daily_cap=30, history=[[runner.now() - 600, 27]])
    calls = []
    monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args) or (0, '{}', {}))
    config = {'topics': [{'name': '题', 'keywords': ['词'], 'platforms': ['dy']}]}
    runner.run_platform(state, config, 'dy')
    assert calls == []
    info['history'] = [[runner.now() - 600, 20]]
    runner.run_platform(state, config, 'dy')
    assert calls[0][calls[0].index('--limit') + 1] == '10'


def test_relax_raises_ceiling_and_cap(runner):
    info = {'ceiling': 2, 'ceiling_at': runner.now() - 4 * 86400, 'daily_cap': 40}
    runner.relax_ceiling(info)
    assert (info['ceiling'], info['daily_cap']) == (3, 50)


def test_stale_cursor_coin_flips_restart_or_resume(runner, monkeypatch):
    state = runner.fresh_state()
    state['incidents'].append({'time': runner.now(), 'platform': 'dy', 'code': 'SEARCH_VERIFICATION_REQUIRED', 'level': 1})
    key = 'dy|题|词'
    state['cursors'][key] = 'old-cursor'
    state['cursor_at'] = {key: runner.now() - 7 * 3600}
    calls = []
    monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args) or (0, '{}', {}))
    config = {'topics': [{'name': '题', 'keywords': ['词'], 'platforms': ['dy']}]}
    # 每轮先掷一次刷不刷首页（已固定不刷），再掷翻页对照
    flips = itertools.chain([0.5, 0.2, 0.5, 0.8], itertools.repeat(0.5))
    monkeypatch.setattr(runner.random, 'random', lambda: next(flips))
    runner.run_platform(state, config, 'dy')
    runner.run_platform(state, config, 'dy')
    assert '--query' in calls[0] and '--cursor' in calls[1]
    # 新游标不到 6 小时就接着翻，不进对照
    state['cursor_at'][key] = runner.now() - 3600
    runner.run_platform(state, config, 'dy')
    assert '--cursor' in calls[2]
    # 没被要求验证过的平台不做对照
    state['cursors']['bili|题|词'] = 'old'
    config['topics'][0]['platforms'] = ['bili']
    runner.run_platform(state, config, 'bili')
    assert '--cursor' in calls[3]


def test_clue_rows_group_searches(runner):
    runner.RUN_DIR.mkdir(parents=True, exist_ok=True)
    rows = [
        {'time': '2026-12-07T13:38:00', 'event': 'search', 'platform': 'dy', 'keyword': 'a', 'asked': 20, 'got': 17, 'code': 'SEARCH_VERIFICATION_REQUIRED', 'arm': 'resume', 'vol24h': 90},
        {'time': '2026-12-07T19:04:00', 'event': 'search', 'platform': 'dy', 'keyword': 'b', 'asked': 5, 'got': 5, 'code': None, 'arm': 'fresh', 'vol24h': 30},
    ]
    runner.LOG.write_text('\n'.join(map(__import__('json').dumps, rows)) + '\n', encoding='utf-8')
    dy = runner.clue_rows()['dy']
    assert dy['翻页方式'] == {'接着旧搜索翻': [1, 1], '新词第一页': [1, 0]}
    assert dy['离上次出事'] == {'没出过或超过一天': [1, 1], '一天内': [1, 0]}
    assert dy['24 小时累计'] == {'≥80': [1, 1], '<40': [1, 0]}


def test_full_batch_over_local_quota_waits_longer_then_caps(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'bili')
    info.update(level=7, streak=1)
    payload = '{"items": [%s]}' % ','.join('{"id": "bili:%d", "platform": "bili", "title": "t"}' % n for n in range(40))
    waits = []
    def fake(args, timeout):
        if args[0] != 'search':
            return 0, '', {}
        waits.append(int(args[args.index('--max-wait') + 1]))
        return 5, payload, {'code': 'RATE_LIMITED', 'retry_after': 60}
    monkeypatch.setattr(runner, 'run_cli', fake)
    monkeypatch.setattr(runner, 'item_folder', lambda topic, record: runner.ROOT / record['id'].replace(':', '_'))
    config = {'topics': [{'name': '题', 'keywords': ['词'], 'platforms': ['bili']}]}
    for _ in range(2):
        runner.run_platform(state, config, 'bili')
    # 排队时长翻倍到 CLI 上限 600，档位不动，也不暂停；到顶还不够才退一档封顶
    assert waits == [300, 600] and info['paused_until'] == 0
    assert (info['level'], info['local_top']) == (6, 6)
    for _ in range(3):
        runner.apply_outcome(state, 'bili', 'ok', {}, 32)
    assert info['level'] == 6


def test_daily_cap_grows_when_saturated_and_clean(runner):
    info = {'daily_cap': 50, 'ceiling_at': runner.now() - 2 * 86400, 'history': [[runner.now() - 600, 48]]}
    runner.grow_cap(info)
    assert info['daily_cap'] == 60
    runner.grow_cap(info)
    assert info['daily_cap'] == 60  # 一天最多一次
    quiet = {'daily_cap': 50, 'ceiling_at': runner.now() - 2 * 86400, 'history': [[runner.now() - 600, 20]]}
    runner.grow_cap(quiet)
    assert quiet['daily_cap'] == 50  # 没顶到上限不用加
    fresh = {'daily_cap': 50, 'ceiling_at': runner.now() - 3600, 'history': [[runner.now() - 600, 50]]}
    runner.grow_cap(fresh)
    assert fresh['daily_cap'] == 50  # 刚出事不加


def test_pick_query_avoids_last_keyword_and_skips_finished(runner):
    state = runner.fresh_state()
    config = {'topics': [{'name': '题', 'keywords': ['a', 'b', 'c'], 'platforms': ['dy']}]}
    state['cursors']['dy|题|c'] = 'end'
    picks = [runner.pick_query(state, config, 'dy')[1] for _ in range(20)]
    assert set(picks) == {'a', 'b'} and all(x != y for x, y in zip(picks, picks[1:]))


def test_browse_opens_some_results_after_search(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'OPEN_COUNTS', ([2], [1]))
    monkeypatch.setattr(runner, 'READ_COMMENTS', 1)
    monkeypatch.setattr(runner, 'item_folder', lambda topic, record: runner.ROOT / record['id'].replace(':', '_'))
    payload = '{"items": [%s]}' % ','.join('{"id": "dy:%d", "platform": "dy", "title": "t", "url": "https://www.douyin.com/video/%d"}' % (n, n) for n in range(5))
    calls = []
    monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args[0]) or (0, payload if args[0] == 'search' else '', {}))
    config = {'topics': [{'name': '题', 'keywords': ['词'], 'platforms': ['dy']}]}
    runner.run_platform(state, config, 'dy')
    assert calls == ['search', 'collect', 'comments', 'collect', 'comments']
    # 点开时被要求验证：记一次出事，不再往下点，也不做转写识别
    calls.clear()
    monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args[0]) or
                        ((0, payload.replace('dy:', 'dy:x'), {}) if args[0] == 'search' else (0, '', {'code': 'SEARCH_VERIFICATION_REQUIRED'})))
    runner.run_platform(state, config, 'dy')
    assert calls == ['search', 'collect'] and runner.platform_state(state, 'dy')['pause_reason'] == '平台要求验证'


def test_session_scrolls_feed_and_searches_several_times(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'bili')
    info['level'] = 6
    monkeypatch.setattr(runner, 'FEED_FIRST', 1)
    monkeypatch.setattr(runner, 'FEED_LAST', 1)
    monkeypatch.setattr(runner, 'FEED_PAGES', [2])
    monkeypatch.setattr(runner, 'FEED_OPENS', ([1], [1]))
    monkeypatch.setattr(runner, 'OPEN_COUNTS', ([0], [1]))
    monkeypatch.setattr(runner, 'READ_COMMENTS', 0)
    monkeypatch.setattr(runner.random, 'randint', lambda low, high: high)
    monkeypatch.setattr(runner, 'item_folder', lambda topic, record: runner.ROOT / record['id'].replace(':', '_'))
    counter = itertools.count()
    def fake(args, timeout):
        calls.append(args[0])
        if args[0] == 'feed':
            return 0, '{"items": [{"id": "bili:f", "url": "https://www.bilibili.com/video/av1"}], "page": {"next_cursor": "n"}}', {}
        if args[0] == 'search':
            n = next(counter)
            return 0, '{"items": [{"id": "bili:%d", "platform": "bili", "title": "t"}]}' % n, {}
        return 0, '', {}
    calls = []
    monkeypatch.setattr(runner, 'run_cli', fake)
    config = {'topics': [{'name': '题', 'keywords': ['a', 'b'], 'platforms': ['bili']}]}
    runner.run_platform(state, config, 'bili')
    # 刷两页首页点开一条，档位 7 最多搜 3 次，最后再刷两页点开一条；整轮干净只算一次
    assert calls == ['feed', 'feed', 'collect', 'search', 'search', 'search', 'feed', 'feed', 'collect']
    assert info['streak'] == 1
    events = [__import__('json').loads(line) for line in runner.LOG.read_text(encoding='utf-8').splitlines()]
    assert [e['nth'] for e in events if e['event'] == 'search'] == [1, 2, 3] and all(e['fed'] for e in events if e['event'] == 'search')


def test_feed_verification_stops_session(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'FEED_FIRST', 1)
    calls = []
    monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args[0]) or (0, '', {'code': 'SEARCH_VERIFICATION_REQUIRED'}))
    runner.run_platform(state, {'topics': [{'name': '题', 'keywords': ['a'], 'platforms': ['dy']}]}, 'dy')
    assert calls == ['feed'] and runner.platform_state(state, 'dy')['pause_reason'] == '平台要求验证'


def test_every_command_the_runner_builds_parses_with_real_cli(runner, monkeypatch):
    """脚本拼出来的参数要过真实 CLI 的参数校验，不能只靠假 run_cli"""
    import mediacrawler_cli.__main__ as cli
    from typer.testing import CliRunner
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(level=6, max_wait=10 ** 6)
    state['incidents'].append({'time': runner.now(), 'platform': 'dy', 'code': 'SEARCH_VERIFICATION_REQUIRED', 'level': 1})
    state['cursors']['dy|题|a'] = 'c'
    for name, value in (('FEED_FIRST', 1), ('FEED_LAST', 1), ('FEED_PAGES', [2]), ('FEED_OPENS', ([1], [1])), ('OPEN_COUNTS', ([1], [1])), ('READ_COMMENTS', 1)):
        monkeypatch.setattr(runner, name, value)
    monkeypatch.setattr(runner, 'item_folder', lambda topic, record: runner.ROOT / record['id'].replace(':', '_'))
    built = []
    video = '{"id": "dy:1", "platform": "dy", "title": "t", "contentType": "video", "url": "https://www.douyin.com/video/1", "images": ["a", "b"]}'
    def fake(args, timeout):
        built.append(args)
        if args[0] == 'feed':
            return 0, '{"items": [{"id": "dy:f", "url": "https://www.douyin.com/video/2"}], "page": {"next_cursor": "n"}}', {}
        if args[0] == 'search':
            return 0, '{"items": [%s]}' % video, {}
        return 0, '', {}
    monkeypatch.setattr(runner, 'run_cli', fake)
    runner.run_platform(state, {'topics': [{'name': '题', 'keywords': ['a'], 'platforms': ['dy']}]}, 'dy')
    assert {args[0] for args in built} >= {'feed', 'search', 'collect', 'comments', 'transcribe'}
    calls = []
    monkeypatch.setattr(cli, 'invoke', lambda *a, **kw: calls.append(a))
    monkeypatch.setattr(cli, 'load_records', lambda input, platform: ([], platform or 'dy'), raising=False)
    for args in built:
        if args[0] in ('transcribe', 'ocr'):
            continue  # 这两个要读输入文件，参数另由 max-wait 校验覆盖
        result = CliRunner().invoke(cli.app, args)
        assert result.exit_code == 0, (args, result.output)
    assert all(int(args[args.index('--max-wait') + 1]) <= 600 for args in built if '--max-wait' in args)


def test_broken_state_stops_instead_of_resetting(runner, monkeypatch):
    runner.RUN_DIR.mkdir(parents=True, exist_ok=True)
    runner.STATE.write_text('{"batches": 3, "platforms": {', encoding='utf-8')
    notes = []
    monkeypatch.setattr(runner, 'notify', notes.append)
    for _ in range(2):
        with pytest.raises(SystemExit):
            runner.load_strict(runner.STATE, None)
    assert len(notes) == 1 and runner.STATE.read_text(encoding='utf-8').startswith('{"batches": 3')
    assert runner.load_strict(runner.ROOT / 'missing.json', {'ok': 1}) == {'ok': 1}


def test_verification_in_any_step_stops_follow_up_requests(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'OPEN_COUNTS', ([1], [1]))
    monkeypatch.setattr(runner, 'READ_COMMENTS', 0)
    monkeypatch.setattr(runner, 'item_folder', lambda topic, record: runner.ROOT / record['id'].replace(':', '_'))
    video = '{"items": [{"id": "dy:%s", "platform": "dy", "title": "t", "contentType": "video", "url": "https://www.douyin.com/video/1"}]}'
    config = {'topics': [{'name': '题', 'keywords': ['a'], 'platforms': ['dy']}]}
    cases = [
        # 搜索拿到一部分就被要求验证：不再点开、不再转写
        (lambda args: (5, video % 1, {'code': 'SEARCH_VERIFICATION_REQUIRED'}), ['search']),
        # 搜索本机额度用满，点开时被要求验证：按平台验证处理，不当本机额度
        (lambda args: (5, video % 2, {'code': 'RATE_LIMITED'}) if args[0] == 'search' else (5, '', {'code': 'SEARCH_VERIFICATION_REQUIRED'}), ['search', 'collect']),
        # 转写逐条报验证：也算出事
        (lambda args: (0, video % 3, {'code': 'PARTIAL_RESULT'}) if args[0] == 'search' else
            ((0, '{"id": "dy:3", "code": "SEARCH_VERIFICATION_REQUIRED"}', {}) if args[0] == 'transcribe' else (0, '', {})), ['search', 'collect', 'transcribe']),
    ]
    for respond, expected in cases:
        state['platforms'].clear()
        state['incidents'].clear()
        calls = []
        monkeypatch.setattr(runner, 'run_cli', lambda args, timeout: calls.append(args[0]) or respond(args))
        assert runner.search_once(state, config, 'dy', runner.platform_state(state, 'dy'), False, 0) == 'stop'
        assert calls == expected
        assert runner.platform_state(state, 'dy')['pause_reason'] == '平台要求验证'
