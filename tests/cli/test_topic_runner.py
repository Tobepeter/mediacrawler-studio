import importlib.util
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
    assert [runner.LEVELS[runner.halve(i)] for i in range(len(runner.LEVELS))] == [5, 5, 5, 8, 8, 12]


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
