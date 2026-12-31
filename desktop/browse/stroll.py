"""逛多久：连续逛一阵就歇，一天有总量；跨命令共用，记在平台的节流状态里

只管走页面的动作；接口方式有自己的额度，不受这里限制"""
import math
import random
import time
from datetime import datetime, timedelta

from filelock import Timeout

from desktop.pacing import cli_policy, locked, mapping, number, read_state, state_path, write_state
from desktop.paging import CreatorError

LENGTH = (15 * 60, 25 * 60)  # 一次连续逛多久
REST = (8 * 60, 15 * 60)  # 逛完歇多久；自己停下这么久也算歇过了
DAILY = 400  # 一天最多多少个动作


def today(now):
    return datetime.fromtimestamp(now).strftime('%Y-%m-%d')


def until_tomorrow(now):
    tomorrow = datetime.fromtimestamp(now).replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(days=1)
    return tomorrow.timestamp() - now


class Stroll:
    def __init__(self, platform):
        self.platform = platform

    def check(self, now=None):
        """能不能接着逛，不记次数"""
        self.turn(0, now)

    def turn(self, count=1, now=None):
        """记一个动作；该歇了或今天够了就不放行"""
        now = time.time() if now is None else now
        path = state_path(self.platform)
        try:
            with locked(path):
                state = read_state(path)
                stroll = mapping(state, 'stroll')
                refusal = None if cli_policy['bypass'] else self.refusal(stroll, now)
                if not refusal and count:
                    self.record(stroll, count, now)
                write_state(path, {**state, 'stroll': stroll})
        except (OSError, Timeout):
            raise CreatorError('RATE_LIMITED', '节流状态正忙，稍后再试', retry_after=5) from None
        if refusal:
            raise refusal

    def refusal(self, stroll, now):
        if stroll.get('day') == today(now) and number(stroll.get('count')) >= DAILY:
            return self.resting('今天逛得够多了，明天再来', until_tomorrow(now))
        rest_until = number(stroll.get('rest_until'))
        started, last, length = (number(stroll.get(key)) for key in ('started', 'last', 'length'))
        going = started and 0 <= now - last < REST[0]
        if not rest_until and going and now - started >= length:
            rest_until = stroll['rest_until'] = now + random.uniform(*REST)
        # 时钟往回调过，离现在太远的不算
        if now < rest_until <= now + REST[1]:
            return self.resting('连续逛了一阵，歇一会儿再来', rest_until - now)
        return None

    def record(self, stroll, count, now):
        if stroll.get('day') != today(now):
            stroll.update(day=today(now), count=0)
        if stroll.get('rest_until') or not 0 <= now - number(stroll.get('last')) < REST[0]:
            stroll.update(started=now, length=random.uniform(*LENGTH), rest_until=0)
        stroll.update(last=now, count=number(stroll.get('count')) + count)

    @staticmethod
    def resting(message, seconds):
        return CreatorError('RESTING', f'{message}，约 {math.ceil(seconds / 60)} 分钟后；急用可以加 --browse api', retry_after=math.ceil(seconds))

    def status(self, now=None):
        now = time.time() if now is None else now
        stroll = mapping(read_state(state_path(self.platform)), 'stroll')
        going = 0 <= now - number(stroll.get('last')) < REST[0] and not stroll.get('rest_until')
        return {'minutes': round((now - number(stroll.get('started'))) / 60) if going else 0,
                'rest_seconds': max(0, math.ceil(number(stroll.get('rest_until')) - now)),
                'today': number(stroll.get('count')) if stroll.get('day') == today(now) else 0, 'daily_limit': DAILY}
