"""看多久、逛多久：按内容停留，连续逛一阵就歇，一天有总量"""
import asyncio
import time

import pytest

from desktop import pacing
from desktop.browse import stroll
from desktop.browse.douyin import look
from desktop.browse.stroll import Stroll
from desktop.paging import CreatorError


@pytest.fixture(autouse=True)
def fresh(tmp_path, monkeypatch):
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))
    pacing.configure_cli(reset_usage=True)
    yield
    pacing.configure_cli(reset_usage=True)


def noon():
    return time.mktime((2026, 12, 31, 12, 0, 0, 0, 0, -1))


def test_strolls_for_a_while_then_rests(monkeypatch):
    monkeypatch.setattr(stroll.random, 'uniform', lambda low, high: low)
    start = noon()
    for minute in range(15):
        Stroll('dy').turn(now=start + minute * 60)
    with pytest.raises(CreatorError) as error:
        Stroll('dy').turn(now=start + 15 * 60)
    assert error.value.code == 'RESTING' and error.value.retry_after == 8 * 60
    with pytest.raises(CreatorError):
        Stroll('dy').check(now=start + 22 * 60)
    # 歇够了，重新开始算一次
    Stroll('dy').turn(now=start + 24 * 60)
    Stroll('dy').turn(now=start + 30 * 60)
    assert Stroll('dy').status(now=start + 30 * 60) == {'minutes': 6, 'rest_seconds': 0, 'today': 17, 'daily_limit': stroll.DAILY}


def test_a_break_taken_by_oneself_counts_as_rest(monkeypatch):
    monkeypatch.setattr(stroll.random, 'uniform', lambda low, high: low)
    start = noon()
    Stroll('dy').turn(now=start)
    Stroll('dy').turn(now=start + 9 * 60)
    Stroll('dy').turn(now=start + 16 * 60)
    assert Stroll('dy').status(now=start + 16 * 60)['minutes'] == 7


def test_daily_total_resets_at_midnight(monkeypatch):
    monkeypatch.setattr(stroll, 'DAILY', 2)
    start = noon()
    Stroll('dy').turn(now=start)
    Stroll('dy').turn(now=start + 1)
    with pytest.raises(CreatorError, match='明天') as error:
        Stroll('dy').turn(now=start + 2)
    assert error.value.retry_after == 12 * 3600 - 2
    Stroll('dy').turn(now=start + 12 * 3600 + 60)


def test_skipping_throttle_still_counts(monkeypatch):
    monkeypatch.setattr(stroll, 'DAILY', 1)
    pacing.configure_cli(bypass=True)
    Stroll('dy').turn()
    Stroll('dy').turn()
    assert Stroll('dy').status()['today'] == 2


def test_stroll_keeps_the_rest_of_the_pacing_state():
    pacing.start_cooldown('dy')
    Stroll('dy').turn()
    assert pacing.quota('dy')['cooldown_seconds'] > 1700


def test_look_depends_on_content():
    short = [look.work({'video': {'duration': 5000}}) for _ in range(200)]
    long = [look.work({'video': {'duration': 600000}}) for _ in range(200)]
    assert max(short) <= 5 and min(long) >= 3 and 20 < max(long) <= 45
    assert look.work({'images': [{}] * 12, 'desc': ''}) > look.work({'images': [{}], 'desc': ''})
    few, many = [{'text': '好看'}] * 3, [{'text': '一段不算太短的评论，要读一会儿才看得完'}] * 40
    assert look.comments(few) < 4 and 15 < look.comments(many) <= 40
    assert look.cards(0) == 2 and look.comments([{'text': None}]) >= 2


async def test_linger_waits_only_what_is_left(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(round(seconds))
    monkeypatch.setattr(pacing, 'queue_sleep', sleep)
    await pacing.linger('dy', time.time() + 8)
    await pacing.linger('dy', time.time() - 5)
    await pacing.linger('dy', time.time() + 99999)  # 时钟乱跳也不会等很久
    assert waits == [8, pacing.LINGER_SECONDS]
    pacing.configure_cli(deadline=time.time() + 5)
    with pytest.raises(CreatorError) as error:
        await pacing.linger('dy', time.time() + 8)
    assert error.value.code == 'DEADLINE_REACHED' and len(waits) == 2


async def test_stop_while_looking_is_immediate():
    task = asyncio.create_task(pacing.linger('dy', time.time() + 30))
    await asyncio.sleep(0.05)
    began = time.monotonic()
    pacing.request_stop(task)
    with pytest.raises(CreatorError) as error:
        await task
    assert error.value.code == 'CANCELLED' and time.monotonic() - began < 1


def test_cooldown_eases_after_a_human_passes_but_strikes_stay():
    pacing.start_cooldown('dy')
    left = pacing.ease_cooldown('dy')
    assert 118 <= left <= 300 and pacing.quota('dy')['cooldown_seconds'] == left
    time_after = time.time() + 400
    assert pacing.start_cooldown('dy', now=time_after) == 3600  # 再弹照样翻倍
    assert pacing.ease_cooldown('bili') == 0  # 没在冷却就什么都不变
