import importlib.util
import json
import math
import shutil
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / 'scripts' / 'topic_runner.py'
CONFIG = {'platforms': ['dy'], 'quiet_hours': [], 'topics': [{'name': '露营', 'keywords': ['冬季露营 保暖'], 'platforms': ['dy']}]}


def load_module(name='topic_runner'):
    spec = importlib.util.spec_from_file_location(name, SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def runner(tmp_path, monkeypatch):
    monkeypatch.setenv('TOPIC_ROOT', str(tmp_path))
    module = load_module()
    monkeypatch.setattr(module, 'notify', lambda message: None)
    monkeypatch.setattr(module, 'pause', lambda short=False: None)
    monkeypatch.setattr(module, 'watch', lambda: None)
    # 刷首页、点开、翻评论都是随机的，各自单独测；这里默认都不做
    for name, value in (('FEED_FIRST', 0), ('FEED_AGAIN', 0), ('READ_COMMENTS', 0), ('OPEN_PER_PAGE', ([0], [1]))):
        monkeypatch.setattr(module, name, value)
    clock = {'t': datetime(2026, 12, 11, 12).timestamp()}
    monkeypatch.setattr(module, 'now', lambda: clock['t'])
    module.clock_state = clock
    return module


def card(index, title='冬季露营 保暖 睡袋怎么选', text=''):
    return {'id': f'dy:{index}', 'platform': 'dy', 'title': title, 'text': text, 'contentType': 'video',
            'url': f'https://www.douyin.com/video/{index}'}


def page(rows, cursor=None):
    return json.dumps({'items': rows, 'page': {'next_cursor': cursor, 'has_more': bool(cursor)}}, ensure_ascii=False)


def fake_cli(runner, monkeypatch, respond, used=1):
    """假 CLI：respond(args) 返回 (stdout, 错误)；照常报上用量（used=None 表示没报）"""
    calls, closes = [], []
    runner.closes = closes

    def run(args, timeout):
        if args[:2] == ['session', 'close']:  # 一轮结束关浏览器，不是访问动作，单独记
            closes.append(args)
            return 0, '{"closed": true}', {}
        calls.append(args)
        stdout, error = respond(args)
        runner.LAST_SUMMARY.clear()
        if used is not None:
            runner.LAST_SUMMARY.update(type='run-summary', run_id='r', usage={'total': used}, usage_complete=True)
        return (5 if error else 0), stdout, error or {}
    monkeypatch.setattr(runner, 'run_cli', run)
    return calls


def allowance(args):
    return int(args[args.index('--action-budget') + 1])


def test_first_verification_halves_budget_second_pauses_a_day(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info['budget'] = 40
    runner.incident(state, 'dy', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['budget'] == 20 and info['paused_until'] - runner.now() >= 3 * 3600
    runner.clock_state['t'] += 5 * 3600
    runner.incident(state, 'dy', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    # 一天内第二次：不再减半，停一天
    assert info['budget'] == 20 and info['paused_until'] - runner.now() >= runner.DAY
    info['budget'] = 9
    runner.clock_state['t'] += 3 * runner.DAY
    runner.incident(state, 'dy', {'code': 'VERIFICATION_REQUIRED'})
    assert info['budget'] == runner.BUDGET_MIN


def test_verification_after_a_clean_session_counts_as_new(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    runner.incident(state, 'dy', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    # 停完恢复后干净跑过一轮，22 小时后又出事：按新的一次算，减半、只停几小时
    runner.clock_state['t'] += 5 * 3600
    info['sessions'].append({'t': runner.now(), 'clean': True, 'used': 10})
    runner.clock_state['t'] += 17 * 3600
    runner.incident(state, 'dy', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['budget'] == runner.BUDGET_MIN  # 24 → 12 → 8（最低 8）
    assert info['paused_until'] - runner.now() < 5 * 3600 and info['pause_reason'] == '平台要求验证'
    # 恢复后一轮都没跑通又出事：停一天
    info['sessions'].append({'t': runner.now() + 3600, 'clean': False, 'used': 3})
    runner.clock_state['t'] += 5 * 3600
    runner.incident(state, 'dy', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['paused_until'] - runner.now() >= runner.DAY and info['budget'] == runner.BUDGET_MIN


def test_old_state_migrates_keeping_pause_and_limits_calibration(runner):
    folder = runner.ROOT / 'old'
    folder.mkdir()
    (folder / 'item.json').write_text(json.dumps({**card(1), 'subtitles': {'status': 'failed'}}), encoding='utf-8')
    state = {'batches': 30, 'next_run_at': 5, 'cursors': {'a': 'b'}, 'rotation': {}, 'incidents': [
        {'time': runner.now() - 3600, 'platform': 'dy', 'code': 'SEARCH_VERIFICATION_REQUIRED', 'level': 3}],
        'platforms': {'dy': {'level': 3, 'ceiling': 4, 'daily_cap': 50, 'history': [[1, 2]], 'paused_until': runner.now() + 99,
                             'pause_reason': '平台要求验证', 'collected': 7}},
        'items': {'dy:1': {'topic': '露营', 'platform': 'dy', 'folder': str(folder)},
                  'dy:2': {'topic': '露营', 'platform': 'dy', 'folder': str(folder), 'transcript': True}}}
    runner.migrate(runner.validate_state(state), ['dy', 'bili'])
    info, bili = runner.platform_state(state, 'dy'), state['platforms']['bili']
    assert 'cursors' not in state and state['items']['dy:1']['topics'] == ['露营'] and state['version'] == runner.POLICY
    assert info['budget'] == 24 and 'level' not in info and 'history' not in info
    assert info['paused_until'] == runner.now() + 99 and info['collected'] == 7
    assert info['last_incident_at'] == runner.now() - 3600 and info['calibration_until'] > runner.now()
    # 校准期最多两份起始预算；已经跑了一阵的平台不再走头几轮的密集节奏
    assert info['calibration_left'] == 48 and bili['calibration_left'] == 128 and info['sessions_run'] == runner.EARLY_SESSIONS
    # 没拿到字幕的视频不算完整详情，再遇到可以重新点开；有文字稿的算
    assert state['items']['dy:1']['detail'] is False and state['items']['dy:2']['detail'] is True


def test_calibration_caps_session_budget(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(calibration_until=runner.now() + 3600, calibration_left=10)
    calls = fake_cli(runner, monkeypatch, lambda args: (page([card(i) for i in range(5)], 'c'), None), used=3)
    runner.run_platform(state, CONFIG, 'dy')
    # 留 2 给整理；校准额度按实际用量扣（第二次搜索 + 整理时重新点开补全的那次）
    expected = 10
    for _ in calls:  # 每次先按给的额度预扣，回来按实际用量 3 结算
        expected = max(0, expected - 3)
    assert allowance(calls[0]) == 10 - 2 and info['calibration_left'] == expected < runner.BUDGET_MIN
    calls.clear()
    runner.run_platform(state, CONFIG, 'dy')
    assert calls == []


@pytest.mark.parametrize('broken', [{}, {'version': 9, 'platforms': {}, 'items': {}, 'incidents': []},
                                    {'platforms': {'dy': {'paused_until': math.nan}}, 'items': {}, 'incidents': []},
                                    {'platforms': {'dy': {'usage': [[1, -5]]}}, 'items': {}, 'incidents': []}])
def test_invalid_state_is_rejected(runner, broken):
    with pytest.raises(ValueError):
        runner.validate_state(broken)


def test_invalid_state_file_stops_instead_of_resetting(runner, monkeypatch):
    runner.RUN_DIR.mkdir(parents=True, exist_ok=True)
    runner.STATE.write_text('{}', encoding='utf-8')
    notes = []
    monkeypatch.setattr(runner, 'notify', notes.append)
    for _ in range(2):
        with pytest.raises(SystemExit):
            runner.load_all()
    assert len(notes) == 1 and runner.STATE.read_text(encoding='utf-8') == '{}'
    runner.STATE.write_text('{"batches": 3, "platforms": {', encoding='utf-8')
    with pytest.raises(SystemExit):
        runner.load_all()
    runner.STATE.unlink()
    config, state = runner.load_all()
    assert state['version'] == runner.POLICY and not (runner.RUN_DIR / 'state.json.broken').exists()


def test_score_needs_a_core_term():
    module = load_module('topic_runner_score')
    camp = {'name': '露营', 'keywords': ['冬季露营 保暖'], 'exclude_terms': ['广告']}
    assert module.score({'title': '冬季露营 保暖 全攻略', 'text': ''}, camp) >= module.OPEN
    assert 0 < module.score({'title': '周末去哪', 'text': '可以去冬季露营'}, camp) < module.RELEVANT
    assert module.score({'title': '羽绒服保暖攻略', 'text': ''}, camp) == 0
    assert module.score({'title': '冬季露营 保暖 广告', 'text': ''}, camp) == 0
    dali = module.DEFAULT_CONFIG['topics'][0]
    assert module.score({'title': '大理古城真美', 'text': ''}, dali) >= module.OPEN
    for title in ('杭州住宿推荐', '纽约骑行路线', '大理石台面选购'):
        assert module.score({'title': title, 'text': ''}, dali) == 0, title
    assert module.score({'title': '洱海骑行路线分享', 'text': ''}, dali) >= module.OPEN
    # 全角和大小写不影响
    assert module.score({'title': 'ＣＡＭＰ 露营', 'text': ''}, {'name': 'camp'}) > 0


def test_call_reserves_before_running_and_settles_after(runner, monkeypatch):
    state = runner.fresh_state()
    session = runner.Session(state, CONFIG, 'dy', 24)
    fake_cli(runner, monkeypatch, lambda args: (page([]), None), used=3)
    _, stop = session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    assert stop is None and session.used == 3 and not session.unknown
    # 用量没报上来按给的额度全额记，失败计数加一
    calls = fake_cli(runner, monkeypatch, lambda args: ('', {'code': 'EXIT_1'}), used=None)
    _, stop = session.call(['search', '--platform', 'dy', '--query', 'q'], 60, cap=5)
    assert isinstance(stop, runner.Stop) and allowance(calls[0]) == 5
    assert session.used == 8 and session.unknown and session.info['failures'] == 1
    # 脚本跑到一半被杀：预留的额度已经存进状态
    session = runner.Session(state, CONFIG, 'dy', 24)

    def killed(args, timeout):
        raise KeyboardInterrupt
    monkeypatch.setattr(runner, 'run_cli', killed)
    with pytest.raises(KeyboardInterrupt):
        session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    saved = json.loads(runner.STATE.read_text(encoding='utf-8'))['platforms']['dy']
    assert sum(units for _, units in saved['usage']) == 8 + 20


def test_incomplete_or_odd_summary_counts_as_unknown(runner):
    for summary in ({'usage': {'total': 2}}, {'usage': {'total': True}, 'usage_complete': True},
                    {'usage': {'total': -1}, 'usage_complete': True}, {}):
        runner.LAST_SUMMARY.clear()
        runner.LAST_SUMMARY.update(summary)
        assert runner.reported_usage() is None
    runner.LAST_SUMMARY.update(usage={'total': 30}, usage_complete=True)
    assert runner.reported_usage() == 30


def test_session_deadline_goes_to_cli_and_stops_at_quiet_hours(runner, monkeypatch):
    state = runner.fresh_state()
    config = {**CONFIG, 'quiet_hours': [12, 18]}
    runner.clock_state['t'] = datetime(2026, 12, 11, 11, 50).timestamp()
    monkeypatch.setattr(runner, 'datetime', type('D', (datetime,), {'now': classmethod(lambda cls: datetime.fromtimestamp(runner.clock_state['t']))}))
    session = runner.Session(state, config, 'dy', 24)
    assert session.stop_at == datetime(2026, 12, 11, 12).timestamp()
    calls = fake_cli(runner, monkeypatch, lambda args: (page([]), {'code': 'DEADLINE_REACHED'}), used=0)
    _, stop = session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    assert int(calls[0][calls[0].index('--stop-at') + 1]) == int(session.stop_at) and str(stop) == '这一轮时间到了'
    runner.clock_state['t'] = session.stop_at
    calls.clear()
    _, stop = session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    assert calls == [] and stop


def test_search_reads_cards_only_and_stops_paging_on_low_yield(runner, monkeypatch):
    state = runner.fresh_state()
    pages = iter([page([card(i) for i in range(5)], 'c1'), page([card(i) for i in range(5)], 'c2'), page([card(1)], 'c3')])
    calls = fake_cli(runner, monkeypatch, lambda args: (next(pages), None))
    session = runner.Session(state, CONFIG, 'dy', 24)
    runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    # 第二页全是看过的、第三页也没新增：连续两页收益低就不翻了
    assert [args[0] for args in calls] == ['search', 'search', 'search']
    assert '--cards' in calls[0] and '--query' in calls[0] and calls[1][calls[1].index('--cursor') + 1] == 'c1'
    assert session.new_relevant == 5 and len(state['items']) == 5
    calls.clear()
    pages = iter([page([card(i) for i in range(10, 25)], 'c1')])
    runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    assert len(calls) == 1  # 新增相关的攒够 10 条就不翻


def test_open_merges_detail_and_keeps_topics(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    monkeypatch.setattr(runner, 'READ_COMMENTS', 1)
    detail = {**card(1), 'text': '睡袋温标要看舒适温度', 'subtitles': {'status': 'available'}, 'author': ''}

    def respond(args):
        if args[0] == 'search':
            return page([{**card(1), 'author': '老王'}, card(2, title='今天吃什么')]), None
        if args[0] == 'collect':
            return json.dumps(detail, ensure_ascii=False), None
        if args[0] == 'comments':
            return page([{'id': 'c', 'author': '甲', 'likes': '3', 'text': '有用'}]), None
        return '', None
    calls = fake_cli(runner, monkeypatch, respond)
    session = runner.Session(state, CONFIG, 'dy', 24)
    runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    assert [args[0] for args in calls] == ['search', 'collect', 'comments']
    meta = state['items']['dy:1']
    saved = json.loads((Path(meta['folder']) / 'item.json').read_text(encoding='utf-8'))
    # 详情补上正文，空作者不覆盖卡片里的作者；不相关的那条不收
    assert meta['detail'] and saved['text'].startswith('睡袋') and saved['author'] == '老王'
    assert 'dy:2' not in state['items'] and (Path(meta['folder']) / '评论.md').exists()
    # 后来拿到的“没有字幕”不覆盖已有字幕
    runner.archive(state, CONFIG['topics'][0], 'k', {**card(1), 'subtitles': {'status': 'failed', 'items': []}}, 9, full=True)
    saved = json.loads((Path(meta['folder']) / 'item.json').read_text(encoding='utf-8'))
    assert saved['subtitles']['status'] == 'available'
    runner.archive(state, {'name': '装备', 'keywords': ['睡袋 保暖']}, '睡袋 保暖', card(1), 6)
    assert meta['topics'] == ['露营', '装备']


def test_verification_in_any_step_stops_the_session_but_keeps_results(runner, monkeypatch):
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    cases = [('search', ['search']), ('collect', ['search', 'collect']), ('transcribe', ['search', 'collect', 'transcribe'])]
    for failing, expected in cases:
        state = runner.fresh_state()

        def respond(args, failing=failing):
            if args[0] == failing:
                if failing == 'transcribe':  # 逐条报验证也算
                    return json.dumps({'id': 'dy:1', 'code': 'SEARCH_VERIFICATION_REQUIRED'}), None
                return page([card(1)]), {'code': 'SEARCH_VERIFICATION_REQUIRED'}
            if args[0] == 'collect':
                return json.dumps({**card(1), 'subtitles': {'status': 'available'}}), None
            return page([card(1)]), None
        calls = fake_cli(runner, monkeypatch, respond)
        runner.run_platform(state, CONFIG, 'dy')
        info = runner.platform_state(state, 'dy')
        assert [args[0] for args in calls] == expected, failing
        assert info['pause_reason'] == '平台要求验证' and info['budget'] == 12
        assert info['sessions'][-1]['clean'] is False
        # 出事前已经拿到的那页照样收进题目
        assert 'dy:1' in state['items']


def test_crash_after_verification_keeps_the_longer_pause(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')

    def crash(state, config, platform):
        runner.incident(state, platform, {'code': 'SEARCH_VERIFICATION_REQUIRED'})
        raise RuntimeError('通知坏了')
    monkeypatch.setattr(runner, 'run_platform', crash)
    runner.run_due(state, CONFIG, 'dy', manual=True)
    assert info['paused_until'] - runner.now() >= 3 * 3600 and info['pause_reason'] == '平台要求验证'


def test_cooldown_and_local_quota_do_not_change_budget(runner, monkeypatch):
    for code, reason in (('RATE_COOLDOWN', '上次出事的冷却还没过'), ('RATE_LIMITED', '本机额度用满，稍后再来')):
        state = runner.fresh_state()
        fake_cli(runner, monkeypatch, lambda args, code=code: ('', {'code': code, 'retry_after': 900}), used=0)
        runner.run_platform(state, CONFIG, 'dy')
        info = runner.platform_state(state, 'dy')
        assert info['budget'] == 24 and info['pause_reason'] == reason and not state['incidents']
        assert info['paused_until'] - runner.now() >= 900
    assert info['max_wait'] == 600


def test_budget_exhausted_ends_session_cleanly_and_leaves_room_to_process(runner, monkeypatch):
    state = runner.fresh_state()
    runner.platform_state(state, 'dy')['budget'] = 8
    pages = iter(page([card(i)], f'c{i}') for i in range(100))
    calls = fake_cli(runner, monkeypatch, lambda args: (next(pages), None), used=3)
    config = {**CONFIG, 'topics': [{'name': '露营', 'keywords': ['冬季露营 a', '冬季露营 b', '冬季露营 c'], 'platforms': ['dy']}]}
    runner.run_platform(state, config, 'dy')
    last = runner.platform_state(state, 'dy')['sessions'][-1]
    # 8U 留 2 给整理：搜索阶段两次各 3，第二次只给剩下的 3；整理时用留下的 2 重新点开一条没字幕的视频
    assert [allowance(args) for args in calls] == [6, 3, 2] and calls[2][0] == 'collect'
    assert last['exhausted'] and last['pending'] and last['clean'] and last['used'] == 9


def test_budget_stays_below_incident_level_for_a_week(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'xhs')
    info['budget'] = 32
    runner.incident(state, 'xhs', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['budget'] == 16 and info['ceiling'] == 24
    # 没恢复又出事：线不动，期限顺延
    runner.clock_state['t'] += 5 * 3600
    runner.incident(state, 'xhs', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['budget'] == 16 and info['ceiling'] == 24 and info['ceiling_until'] == runner.now() + 7 * runner.DAY
    good = {'used': 32, 'new_relevant': 3, 'processed': 0, 'exhausted': True, 'pending': True, 'clean': True}

    def grow():
        runner.clock_state['t'] += 3 * runner.DAY
        info['sessions'] = [{**good, 't': runner.now() - runner.DAY * day - 60 * k} for day in (1, 2) for k in range(2)]
        runner.adjust_budget(info)

    grow()
    assert info['budget'] == 24
    grow()
    assert info['budget'] == 24  # 一周内不碰出事时的 32
    grow()
    assert info['budget'] == 32  # 过了一周照常涨
    # 一周内再出事：线取更低的那条
    info['ceiling'], info['ceiling_until'] = 40, runner.now() + runner.DAY
    info['sessions'].append({**good, 't': runner.now()})
    runner.clock_state['t'] += 60
    runner.incident(state, 'xhs', {'code': 'SEARCH_VERIFICATION_REQUIRED'})
    assert info['budget'] == 16 and info['ceiling'] == 24


def test_budget_grows_only_after_two_qualified_days(runner):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    good = {'used': 12, 'new_relevant': 3, 'processed': 0, 'exhausted': True, 'pending': True, 'clean': True}
    info['sessions'] = [{**good, 't': runner.now() - 3600 * hour} for hour in (30, 28)]
    runner.adjust_budget(info)
    assert info['budget'] == 24  # 只有一天
    info['sessions'] += [{**good, 't': runner.now() - 3600 * hour} for hour in (3, 1)]
    info['calibration_until'] = runner.now() + 60
    runner.adjust_budget(info)
    assert info['budget'] == 24  # 校准期内不动
    info['calibration_until'] = 0
    runner.adjust_budget(info)
    assert info['budget'] == 32 and info['last_adjustment_at'] == runner.now()
    runner.adjust_budget(info)
    assert info['budget'] == 32  # 一天最多一次
    # 干净的轮次没收获、收获都在出事的轮次里：不算
    runner.clock_state['t'] += 3 * runner.DAY
    empty, dirty = {**good, 'new_relevant': 0, 'used': 16}, {**good, 'clean': False, 'used': 1}
    info['sessions'] = [{**s, 't': runner.now() - runner.DAY * day - 60 * k} for day in (1, 2) for k, s in enumerate((empty, empty, dirty))]
    runner.adjust_budget(info)
    assert info['budget'] == 32
    # 只做了整理也算收获
    info['sessions'] = [{**empty, 'processed': 2, 't': runner.now() - runner.DAY * day - 60 * k} for day in (1, 2) for k in range(2)]
    runner.adjust_budget(info)
    assert info['budget'] == 40


def test_paused_or_quiet_platform_does_not_even_check_login(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(auth_lost=True, paused_until=runner.now() + 600, pause_reason='平台要求验证')
    calls = fake_cli(runner, monkeypatch, lambda args: (page([]), None))
    runner.run_platform(state, CONFIG, 'dy')
    assert calls == []
    info['paused_until'] = 0
    fake_cli(runner, monkeypatch, lambda args: ('', {'code': 'SEARCH_VERIFICATION_REQUIRED'}))
    runner.run_platform(state, CONFIG, 'dy')
    assert state['incidents'][-1]['code'] == 'SEARCH_VERIFICATION_REQUIRED' and info['auth_lost']
    # 登上了只清登录这一项，验证暂停不动
    fake_cli(runner, monkeypatch, lambda args: (json.dumps({'authenticated': True}), None) if args[0] == 'auth' else (page([]), None))
    assert runner.check_auth(state, 'dy') and not info['auth_lost'] and info['paused_until'] > runner.now()


def test_day_cap_and_quiet_hours_skip_without_requests(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info['usage'] = [[runner.now() - 600, runner.DAY_MAX - 3]]
    calls = fake_cli(runner, monkeypatch, lambda args: (page([]), None))
    runner.run_platform(state, CONFIG, 'dy')
    info['usage'] = []
    monkeypatch.setattr(runner, 'in_quiet', lambda config, moment: True)
    runner.run_platform(state, CONFIG, 'dy')
    assert calls == []


def test_feed_shares_one_sub_budget_with_its_opens(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'FEED_PAGES', [2])
    feed = [card(1), card(2, title='猫咪日常')]
    calls = fake_cli(runner, monkeypatch, lambda args: (page(feed, 'n'), None), used=4)
    session = runner.Session(state, CONFIG, 'dy', 24)
    runner.scroll_feed(session, CONFIG['topics'])
    # 24U 的四分之一是 6：第一页用了 4，第二页只给剩下的 2
    assert [args[0] for args in calls] == ['feed', 'feed'] and allowance(calls[1]) == 2
    assert state['items']['dy:1']['source'] == 'feed' and 'dy:2' not in state['items']
    # 页数整轮共用：再刷也不会多出页
    calls.clear()
    runner.scroll_feed(session, CONFIG['topics'])
    assert calls == []
    # 推荐里点开的也从同一份里扣，不会拿到整轮剩下的预算
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    calls = fake_cli(runner, monkeypatch, lambda args: (page([card(5)], 'n') if args[0] == 'feed' else json.dumps(card(5)), None), used=1)
    session = runner.Session(runner.fresh_state(), CONFIG, 'dy', 24)
    runner.scroll_feed(session, CONFIG['topics'])
    assert [(args[0], allowance(args)) for args in calls][:3] == [('feed', 6), ('feed', 5), ('collect', 4)]
    assert not session.exhausted


def test_process_retries_failures_later_then_gives_up(runner, monkeypatch):
    state = runner.fresh_state()
    runner.archive(state, CONFIG['topics'][0], 'k', {**card(1), 'subtitles': {'status': 'available'}}, 9)
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps({'id': 'dy:1', 'code': 'no_speech'}), None), used=0)
    for _ in range(4):
        runner.process(runner.Session(state, CONFIG, 'dy', 24))
        runner.clock_state['t'] += runner.DAY + 1
    assert len(calls) == 3 and state['items']['dy:1']['tries'] == 3
    state['items']['dy:1'].update(tries=0, next_try=0)
    fake_cli(runner, monkeypatch, lambda args: (json.dumps({'id': 'dy:1', 'transcript': {'text': '你好', 'source': 'subtitle'}}), None), used=0)
    session = runner.Session(state, CONFIG, 'dy', 24)
    runner.process(session)
    assert state['items']['dy:1']['transcript'] and session.processed == 1
    assert (Path(state['items']['dy:1']['folder']) / '文字稿.md').exists()


def test_video_without_audio_track_is_skipped_not_a_failure(runner, monkeypatch):
    state = runner.fresh_state()
    runner.archive(state, CONFIG['topics'][0], 'k', {**card(1), 'subtitles': {'status': 'available'}}, 9)
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps({'id': 'dy:1', 'code': 'no_audio'}), None), used=0)
    session = runner.Session(state, CONFIG, 'dy', 24)
    runner.process(session)
    info = runner.platform_state(state, 'dy')
    assert not session.failed and info['failures'] == 0 and info['paused_until'] <= runner.now()
    runner.clock_state['t'] += runner.DAY + 1
    runner.process(runner.Session(state, CONFIG, 'dy', 24))
    assert len(calls) == 1 and state['items']['dy:1']['tries'] == runner.MAX_TRIES


def test_process_stopped_midway_only_charges_attempted_items(runner, monkeypatch):
    state = runner.fresh_state()
    for index in (1, 2, 3):
        runner.archive(state, CONFIG['topics'][0], 'k', {**card(index), 'subtitles': {'status': 'available'}}, 9)
    rows = '\n'.join([json.dumps({'id': 'dy:1', 'transcript': {'text': '好'}}), json.dumps({'id': 'dy:2', 'code': 'no_speech'})])
    fake_cli(runner, monkeypatch, lambda args: (rows, {'code': 'BUDGET_EXHAUSTED'}), used=1)
    with pytest.raises(runner.Stop):
        runner.process(runner.Session(state, CONFIG, 'dy', 24))
    tries = {key: meta['tries'] for key, meta in state['items'].items()}
    assert tries == {'dy:1': 0, 'dy:2': 1, 'dy:3': 0} and state['items']['dy:1']['transcript']


def test_manual_run_for_one_platform_only_reschedules_it(runner, monkeypatch):
    state = runner.fresh_state()
    config = {**CONFIG, 'platforms': ['dy', 'bili']}
    runner.platform_state(state, 'bili')['next_run_at'] = runner.now() + 7200
    fake_cli(runner, monkeypatch, lambda args: (page([]), None))
    runner.run_due(state, config, 'dy', manual=True)
    assert runner.platform_state(state, 'bili')['next_run_at'] == runner.now() + 7200
    assert runner.platform_state(state, 'dy')['next_run_at'] > runner.now()
    assert state['next_run_at'] == min(runner.platform_state(state, p)['next_run_at'] for p in ('dy', 'bili'))


def test_every_command_the_runner_builds_parses_with_real_cli(runner, monkeypatch, tmp_path):
    """脚本拼出来的参数要过真实 CLI 的参数校验和请求构建，只替换最后真正执行的那一步"""
    import mediacrawler_cli.__main__ as cli
    from typer.testing import CliRunner
    state = runner.fresh_state()
    runner.platform_state(state, 'dy')['max_wait'] = 10 ** 6
    for name, value in (('FEED_FIRST', 1), ('FEED_PAGES', [2]), ('OPEN_PER_PAGE', ([1], [1])), ('READ_COMMENTS', 1)):
        monkeypatch.setattr(runner, name, value)
    kept = tmp_path / 'inputs'
    kept.mkdir()

    def respond(args):
        if '--input' in args:  # 输入文件用完就删，留一份给后面的真实解析
            index = args.index('--input')
            copy = kept / f'{args[0]}.json'
            shutil.copy(args[index + 1], copy)
            args[index + 1] = str(copy)
        if args[0] == 'feed':
            return page([card(9)], 'n'), None
        if args[0] == 'collect':
            identity = args[args.index('--url') + 1].rsplit('/', 1)[1]
            if identity == '2':
                return json.dumps(dict(card(2), contentType='normal', images=['a', 'b'])), None
            return json.dumps(dict(card(identity), subtitles={'status': 'available'})), None
        return page([card(1), {**card(2), 'contentType': 'normal', 'images': ['a', 'b']}]), None
    built = fake_cli(runner, monkeypatch, respond)
    runner.run_platform(state, CONFIG, 'dy')
    assert {args[0] for args in built} >= {'feed', 'search', 'collect', 'comments', 'transcribe', 'ocr'}
    requests = []
    monkeypatch.setattr(cli, 'run', lambda request: requests.append(request))
    for args in built:
        result = CliRunner().invoke(cli.app, args)
        assert result.exit_code == 0, (args, result.output)
    assert len(requests) == len(built)
    assert all(r['action_budget'] >= 1 and r['stop_at'] and r['max_wait'] <= 600 < r['timeout'] for r in requests)
    search = next(r for r in requests if r.get('listCards'))
    assert search['cardsOnly'] and search['max_pages'] == 1 and not search['media']


def test_report_counts_only_current_policy_actions(runner):
    state = runner.fresh_state()
    runner.log('search', platform='dy')  # 当前版本的 search 不算旧的
    with runner.LOG.open('a') as stream:
        stream.write('{"event": "search", "policy": 1}\nnot json\n')
    runner.log('action', platform='dy', action='search', code=None)
    runner.log('action', platform='dy', action='collect', code='SEARCH_VERIFICATION_REQUIRED')
    table, broken, legacy = runner.clue_rows()
    assert broken == 1 and legacy == 1
    assert sum(sum(row.values()) for row in table['dy'].values()) == 2
    runner.write_reports(state, CONFIG)
    assert '每轮预算' in runner.REPORT.read_text(encoding='utf-8')


def test_unwritable_log_does_not_lose_the_pause(runner, monkeypatch):
    state = runner.fresh_state()
    runner.RUN_DIR.mkdir(parents=True, exist_ok=True)
    runner.LOG.mkdir()  # 日志路径变成目录，写不进去
    fake_cli(runner, monkeypatch, lambda args: (page([card(1)]), {'code': 'SEARCH_VERIFICATION_REQUIRED'}))
    runner.run_platform(state, CONFIG, 'dy')
    saved = json.loads(runner.STATE.read_text(encoding='utf-8'))
    assert saved['incidents'][-1]['code'] == 'SEARCH_VERIFICATION_REQUIRED'
    assert saved['platforms']['dy']['paused_until'] - runner.now() >= 3 * 3600


@pytest.mark.parametrize('code', ['SEARCH_VERIFICATION_REQUIRED', 'AUTH_REQUIRED', 'RATE_LIMITED', 'EXIT_1'])
def test_failure_while_processing_after_budget_ran_out_is_not_clean(runner, monkeypatch, code):
    state = runner.fresh_state()
    runner.platform_state(state, 'dy')['budget'] = 8
    runner.archive(state, CONFIG['topics'][0], 'k', {**card(99), 'subtitles': {'status': 'available'}}, 9)

    def respond(args):
        if args[0] == 'transcribe':
            return '', {'code': code}
        return page([card(len(args))], 'c'), None
    fake_cli(runner, monkeypatch, respond, used=3)
    monkeypatch.setattr(runner, 'refresh', lambda session: None)
    runner.run_platform(state, CONFIG, 'dy')
    last = runner.platform_state(state, 'dy')['sessions'][-1]
    assert last['exhausted'] and last['clean'] is False and last['reason'] != '预算用完'


def test_feed_open_stopped_midway_still_counts_against_feed_share(runner, monkeypatch):
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    monkeypatch.setattr(runner, 'FEED_PAGES', [2])

    def respond(args):
        if args[0] == 'feed':
            return page([card(len(args))], 'n'), None
        return '', {'code': 'BUDGET_EXHAUSTED'}
    calls = fake_cli(runner, monkeypatch, respond, used=1)
    session = runner.Session(runner.fresh_state(), CONFIG, 'dy', 24)
    runner.scroll_feed(session, CONFIG['topics'])
    runner.scroll_feed(session, CONFIG['topics'])
    # 这一轮只刷了推荐，所有花销（含点开时被叫停的）都要从推荐那四分之一里扣
    assert session.feed_left == 6 - session.used and session.used <= 6


def test_interrupted_call_keeps_calibration_reserved(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(calibration_until=runner.now() + 3600, calibration_left=48)
    session = runner.Session(state, CONFIG, 'dy', 24, calibrating=True)

    def killed(args, timeout):
        raise KeyboardInterrupt
    monkeypatch.setattr(runner, 'run_cli', killed)
    with pytest.raises(KeyboardInterrupt):
        session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    assert json.loads(runner.STATE.read_text(encoding='utf-8'))['platforms']['dy']['calibration_left'] == 48 - 20
    # 正常结算按实际用量退回，不重复扣
    fake_cli(runner, monkeypatch, lambda args: (page([]), None), used=2)
    session.call(['search', '--platform', 'dy', '--query', 'q'], 60)
    assert info['calibration_left'] == 48 - 20 - 2


def test_detail_cut_short_is_not_treated_as_complete(runner, monkeypatch):
    state = runner.fresh_state()
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    fake_cli(runner, monkeypatch, lambda args: (page([card(1)]), None) if args[0] == 'search' else (json.dumps(card(1)), {'code': 'BUDGET_EXHAUSTED'}))
    session = runner.Session(state, CONFIG, 'dy', 24)
    with pytest.raises(runner.Stop):
        runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    assert state['items']['dy:1']['detail'] is False


def test_transcribe_media_unavailable_sends_item_back_to_refresh(runner, monkeypatch):
    state = runner.fresh_state()
    meta, _ = runner.archive(state, CONFIG['topics'][0], 'k', card(1), 11)
    meta['detail'] = True
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps({'id': 'dy:1', 'code': 'unavailable'}), None), used=0)
    runner.process(runner.Session(state, CONFIG, 'dy', 24))
    assert [args[0] for args in calls] == ['transcribe'] and meta['detail'] is False and meta['tries'] == 1
    runner.clock_state['t'] += 3600
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps({**card(1), 'subtitles': {'status': 'available'}}), None)
                     if args[0] == 'collect' else (json.dumps({'id': 'dy:1', 'transcript': {'text': '好'}}), None), used=1)
    runner.process(runner.Session(state, CONFIG, 'dy', 24))
    assert [args[0] for args in calls] == ['collect', 'transcribe'] and meta['transcript'] and meta['tries'] == 0


def test_round_leaves_browser_to_idle_timer(runner, monkeypatch):
    state = runner.fresh_state()
    fake_cli(runner, monkeypatch, lambda args: (page([card(1)]), None))
    runner.run_platform(state, CONFIG, 'dy')
    assert runner.closes == []
    runner.clock_state['t'] += runner.DAY
    runner.platform_state(state, 'dy')['next_run_at'] = 0
    fake_cli(runner, monkeypatch, lambda args: ('', {'code': 'SEARCH_VERIFICATION_REQUIRED'}))
    runner.run_platform(state, CONFIG, 'dy')
    assert runner.closes == []  # 停在验证页，留给人处理


TRAVEL = {'name': '大理旅行', 'keywords': ['大理 12月 攻略', '洱海 骑行 路线'], 'exclude_terms': ['大理石'], 'facets': ['喜洲', '民宿']}


def test_bank_seeds_from_keywords_and_facets(runner):
    state = runner.fresh_state()
    words = runner.bank(state, TRAVEL)
    assert {'大理 12月 攻略', '洱海 骑行 路线', '大理 喜洲', '洱海 喜洲', '大理 民宿', '洱海 民宿'} == set(words)
    assert all(e['source'] == 'seed' for e in words.values())


def test_grow_takes_on_topic_tags_and_title_pieces_only(runner):
    state = runner.fresh_state()
    record = {'title': '2h大理洱海骑行路线｜每一张都是壁纸', 'text': '超好看 #洱海环海公路 #旅行大玩家 #大理石材 #大理[话题]#'}
    added = runner.grow(state, TRAVEL, record)
    assert '洱海环海公路' in added and '大理洱海骑行路线' in added
    assert not any('旅行大玩家' in w or '大理石' in w or w == '大理' for w in added)  # 没核心词、命中排除词、太短都不要
    assert runner.grow(state, TRAVEL, record) == []  # 已有的不重复


def test_pick_keywords_avoids_recent_repeats_and_drops_dead_words(runner, monkeypatch):
    state = runner.fresh_state()
    words = runner.bank(state, TRAVEL)
    for word in words:
        runner.searched(state, TRAVEL, 'xhs', word, 1)
    runner.grow(state, TRAVEL, {'title': '喜洲古镇早餐', 'text': '#大理喜洲古镇'})
    picked = runner.pick_keywords(state, TRAVEL, 'xhs')
    assert picked == ['大理喜洲古镇']  # 别的 30 天内都搜过
    assert '大理 喜洲' in runner.pick_keywords(state, TRAVEL, 'dy', count=10)  # 换个平台照常搜
    runner.clock_state['t'] += 31 * runner.DAY
    assert len(runner.pick_keywords(state, TRAVEL, 'xhs', count=10)) == 7
    # 搜了 3 次都没收获的淘汰
    for _ in range(3):
        runner.searched(state, TRAVEL, 'bili', '大理 民宿', 0)
    words['大理 民宿']['stats'].pop('xhs')
    assert '大理 民宿' not in runner.pick_keywords(state, TRAVEL, 'xhs', count=10)


def test_pick_keywords_revisits_good_words_and_never_comes_back_empty(runner, monkeypatch):
    state = runner.fresh_state()
    topic = {'name': 't', 'keywords': ['露营 装备', '露营 帐篷']}
    runner.searched(state, topic, 'xhs', '露营 装备', 8)
    runner.searched(state, topic, 'xhs', '露营 帐篷', 1)
    runner.clock_state['t'] += 8 * runner.DAY
    monkeypatch.setattr(runner.random, 'random', lambda: 0.1)
    assert runner.pick_keywords(state, topic, 'xhs') == ['露营 装备']  # 收获好的回头，差的不回头
    monkeypatch.setattr(runner.random, 'random', lambda: 0.9)
    assert set(runner.pick_keywords(state, topic, 'xhs')) == {'露营 装备', '露营 帐篷'}  # 没得挑时挑最久没搜的


def test_session_searches_from_bank_and_records_gain(runner, monkeypatch):
    state = runner.fresh_state()
    config = {**CONFIG, 'topics': [{**CONFIG['topics'][0], 'facets': ['民宿']}]}
    queried = []

    def respond(args):
        if args[0] == 'search' and '--query' in args:
            queried.append(args[args.index('--query') + 1])
        return page([card(len(queried) * 10 + 1)]), None
    fake_cli(runner, monkeypatch, respond)
    monkeypatch.setattr(runner, 'FEED_FIRST', 0)
    monkeypatch.setattr(runner, 'FEED_AGAIN', 0)
    runner.run_platform(state, config, 'dy')
    words = state['keywords'][config['topics'][0]['name']]
    assert queried and all(word in words for word in queried)
    assert all(words[word]['last'].get('dy') == runner.now() for word in queried)


def test_searchable_strips_counts_emoji_and_chatty_phrases(runner):
    assert runner.searchable('5天4晚冬日漫游大理') == '冬日漫游大理'
    assert runner.searchable('12月的大理洱海两条路线') == '大理洱海两条路线'
    assert runner.searchable('10件私藏露营好物') == '私藏露营好物'
    assert runner.searchable('❄️大雪中的冬日露营') == '大雪中的冬日露营'
    assert runner.searchable('我爱上冬天的大理') == '' and runner.searchable('大理真的值得去吗') == ''


def test_processing_still_runs_after_search_used_up_the_time(runner, monkeypatch):
    """搜索把 20 分钟用光后，整理有自己的时限；到了静默时段照样不跑"""
    state = runner.fresh_state()
    record = {**card(1), 'subtitles': {'status': 'available'}}
    runner.archive(state, CONFIG['topics'][0], '冬季露营 保暖', record, 8, full=True)
    calls = fake_cli(runner, monkeypatch, lambda args: ('', None), used=0)
    session = runner.Session(state, {**CONFIG, 'quiet_hours': []}, 'dy', 24)
    runner.clock_state['t'] = session.stop_at + 5
    assert session.call(['search'], 60)[1] and calls == []
    runner.process(session)
    assert [args[0] for args in calls] == ['transcribe']
    assert int(calls[0][calls[0].index('--stop-at') + 1]) == int(runner.now() + runner.PROCESS_SECONDS)
    monkeypatch.setattr(runner, 'in_quiet', lambda config, moment: True)
    assert str(session.call(['transcribe'], 60)[1]) == '进入静默时段'


@pytest.mark.parametrize('platform', ['bili', 'xhs'])
def test_finish_list_before_detail_replaces_page_snapshot(runner, monkeypatch, platform):
    monkeypatch.setattr(runner, 'OPEN_PER_PAGE', ([1], [1]))
    monkeypatch.setattr(runner, 'READ_COMMENTS', 1)
    session = runner.Session(runner.fresh_state(), CONFIG, platform, 24)
    cards = [dict(card(i), id=f'{platform}:{i}', platform=platform) for i in (1, 2)]

    def respond(args):
        if args[0] == 'search':
            return (page(cards[1:]) if '--cursor' in args else page(cards[:1], 'next')), None
        if args[0] == 'collect':
            return json.dumps(next(c for c in cards if c['url'] in args)), None
        return page([]), None

    calls = fake_cli(runner, monkeypatch, respond)
    runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    assert [a[0] for a in calls] == ['search', 'search', 'collect', 'comments', 'collect', 'comments']
    assert session.state['keywords']['露营']['冬季露营 保暖']['stats'][platform] == [1, 2]


def test_unstarted_search_does_not_consume_keyword(runner, monkeypatch):
    session = runner.Session(runner.fresh_state(), CONFIG, 'dy', 8)
    session.used = 6
    calls = fake_cli(runner, monkeypatch, lambda args: (page([]), None))
    with pytest.raises(runner.Stop):
        runner.search_keyword(session, CONFIG['topics'][0], '冬季露营 保暖')
    assert calls == [] and 'dy' not in runner.bank(session.state, CONFIG['topics'][0])['冬季露营 保暖']['last']


@pytest.mark.parametrize('status', ['invalid', '[{"platform":"dy","profile":"default","alive":true}]'])
def test_tick_defers_if_profile_busy_or_status_unavailable(runner, monkeypatch, status):
    state = runner.fresh_state()
    calls = fake_cli(runner, monkeypatch, lambda args: (status, None))
    runner.run_due(state, CONFIG)
    assert calls == [['session', 'status']]
    assert state['batches'] == 0 and state['next_run_at'] == runner.now() + 900
    assert runner.closes == []


def test_tick_ignores_unrelated_sessions(runner, monkeypatch):
    state = runner.fresh_state()
    windows = [dict(platform='dy', profile='other', alive=True), dict(platform='bili', profile='default', alive=True)]
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps(windows) if args[0] == 'session' else page([]), None))
    runner.run_due(state, CONFIG)
    assert [a[0] for a in calls] == ['session', 'search']
    assert state['batches'] == 1 and runner.closes == []


def test_xhs_refresh_shares_two_slots_and_uses_latest_card_url(runner, monkeypatch):
    state = runner.fresh_state()
    topic = CONFIG['topics'][0]
    note = dict(card(1), id='xhs:1', platform='xhs', contentType='note', url='old', images=['cover'])
    meta, _ = runner.archive(state, topic, 'k', note, 6)
    runner.archive(state, topic, 'k', dict(note, url='fresh'), 6)
    videos = [dict(card(i), id=f'xhs:{i}', platform='xhs') for i in (2, 3)]
    for item in videos:
        runner.archive(state, topic, 'k', item, 10)

    def respond(args):
        if args[0] == 'collect':
            url = args[args.index('--url') + 1]
            result = dict(note, url='detail', contentType='normal', text='图文内容', images=['a', 'b']) if url == 'fresh' else videos[0]
            return json.dumps([result]), None
        assert args[0] == 'ocr'
        assert json.loads(Path(args[args.index('--input') + 1]).read_text())['items'][0]['text'] == '图文内容'
        return json.dumps(dict(id='xhs:1', ocr=dict(text='图片内容'))), None

    calls = fake_cli(runner, monkeypatch, respond)
    runner.process(runner.Session(state, dict(CONFIG, transcribe_without_subtitles=0), 'xhs', 12))
    assert [a[0] for a in calls] == ['collect', 'collect', 'ocr']
    assert 'fresh' in calls[0] and videos[0]['url'] in calls[1]
    assert meta['type'] == 'normal' and meta['url'] == 'detail' and meta['ocr']
    assert '图文内容' in (Path(meta['folder']) / '正文.md').read_text()


def test_wrong_detail_cannot_replace_card_or_retry_forever(runner, monkeypatch):
    state = runner.fresh_state()
    meta, _ = runner.archive(state, CONFIG['topics'][0], 'k', card(1), 9)
    calls = fake_cli(runner, monkeypatch, lambda args: (json.dumps([card(2)]), None))
    for _ in range(4):
        runner.refresh(runner.Session(state, CONFIG, 'dy', 24))
        runner.clock_state['t'] += runner.DAY
    assert len(calls) == 3 and meta['detail_failures'] == 3 and not meta['detail']
    assert list(state['items']) == ['dy:1'] and not runner.detail_due(meta)


def test_interrupted_detail_does_not_cost_a_retry(runner, monkeypatch):
    state = runner.fresh_state()
    meta, _ = runner.archive(state, CONFIG['topics'][0], 'k', card(1), 9)
    fake_cli(runner, monkeypatch, lambda args: ('', {'code': 'BUDGET_EXHAUSTED'}))
    with pytest.raises(runner.Stop):
        runner.refresh(runner.Session(state, CONFIG, 'dy', 24))
    assert not meta.get('detail_failures') and runner.detail_due(meta)


def test_report_counts_saved_records_and_separates_routes(runner):
    state = runner.fresh_state()
    runner.platform_state(state, 'dy')['collected'] = 99
    runner.archive(state, CONFIG['topics'][0], 'k', card(1), 9, full=True)
    runner.store_processed(state, 'transcribe', [dict(id='dy:1', transcript={'text': '内容'})])
    for route in ['human', 'api', None]:
        runner.log('action', platform='dy', action='search', browse=route)
    runner.write_reports(state, CONFIG)
    text = runner.REPORT.read_text()
    assert '| 抖音 | 1 | 1 | 1 | 0 |' in text and '| 99 |' not in text
    assert all(f'| search | {name} |' in text for name in ['页面', '接口', '未记录'])


def test_calibration_reschedules_to_end_when_remainder_too_small(runner):
    info = runner.platform_state(runner.fresh_state(), 'bili')
    info.update(calibration_left=7, calibration_until=datetime.now().timestamp() + runner.DAY)
    runner.schedule_next(info, CONFIG)
    assert info['next_run_at'] == info['calibration_until']


def test_platform_error_keeps_only_worker_location(runner, monkeypatch):
    error = {'code': 'PLATFORM_ERROR', 'message': '程序没料到的错误：ImportError，在 desktop/crawler.py:22'}
    fake_cli(runner, monkeypatch, lambda args: ('', error), used=0)
    state = runner.fresh_state()
    runner.run_platform(state, CONFIG, 'dy')
    events = [json.loads(line) for line in runner.LOG.read_text().splitlines()]
    action = next(event for event in events if event['event'] == 'action')
    assert action['location'] == 'ImportError desktop/crawler.py:22'
    assert action['location'] in state['platforms']['dy']['pause_reason']
    assert runner.error_location(dict(error, message=error['message'] + '?secret=example')) is None
    assert runner.error_location(dict(error, message='https://example.org/private')) is None


def test_zero_visit_import_failure_retries_on_local_schedule(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    error = {'code': 'PLATFORM_ERROR', 'message': '程序没料到的错误：ImportError，在 desktop/crawler.py:22'}
    notices = []
    monkeypatch.setattr(runner, 'notify', notices.append)
    fake_cli(runner, monkeypatch, lambda args: ('', error), used=0)
    for seconds in [900, 1800, 3600, 3600]:
        runner.run_due(state, CONFIG, manual=True)
        assert info['next_run_at'] == info['paused_until'] == runner.now() + seconds
        assert info['failures'] == 0 and info['budget'] == 24 and not state['incidents']
        runner.clock_state['t'] += seconds
    assert len(notices) == 1
    fake_cli(runner, monkeypatch, lambda args: (page([]), None))
    runner.run_due(state, CONFIG, manual=True)
    assert not info.get('start_failures')


@pytest.mark.parametrize('code', ['WINDOW_IN_USE', 'PROFILE_BUSY', 'RESTING'])
def test_busy_or_rest_is_not_a_failed_round(runner, monkeypatch, code):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    fake_cli(runner, monkeypatch, lambda args: ('', {'code': code, 'retry_after': 2700}), used=0)
    runner.run_due(state, CONFIG, manual=True)
    assert info['next_run_at'] == info['paused_until'] == runner.now() + 2700
    assert not info['failures'] and not info.get('start_failures') and not state['incidents']


@pytest.mark.parametrize('used, message', [(None, 'ImportError'), (1, 'ImportError'), (0, 'TimeoutError')])
def test_unknown_or_nonlocal_error_does_not_take_short_retry(runner, monkeypatch, used, message):
    state = runner.fresh_state()
    error = {'code': 'PLATFORM_ERROR', 'message': f'程序没料到的错误：{message}，在 desktop/crawler.py:22'}
    fake_cli(runner, monkeypatch, lambda args: ('', error), used=used)
    runner.run_due(state, CONFIG, manual=True)
    info = runner.platform_state(state, 'dy')
    assert info['failures'] == 1 and not info.get('start_failures')


def test_local_retry_respects_quiet_hours(runner):
    info = runner.platform_state(runner.fresh_state(), 'dy')
    runner.schedule_next(info, {'quiet_hours': [2, 7]}, datetime(2027, 1, 2, 2, 10).timestamp())
    assert datetime.fromtimestamp(info['next_run_at']).hour == 7


def test_profile_lock_conflict_before_worker_does_not_spend_allowance(runner, monkeypatch):
    state = runner.fresh_state()
    info = runner.platform_state(state, 'dy')
    info.update(calibration_left=16, calibration_until=runner.now() + runner.DAY)
    fake_cli(runner, monkeypatch, lambda args: ('', {'code': 'PROFILE_BUSY'}), used=None)
    runner.run_platform(state, CONFIG, 'dy')
    assert runner.used_today(info) == 0 and info['calibration_left'] == 16
    assert not info['sessions'][-1]['unknown']
