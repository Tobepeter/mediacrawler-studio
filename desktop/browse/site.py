"""页面：收页面自己加载的数据，往下滑等下一页，发现验证就停；各平台共用"""
import asyncio
import random
import time
from collections import Counter
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlparse

from playwright.async_api import Error as PlaywrightError

from desktop.browse.hand import STILL
from desktop.pacing import start_cooldown
from desktop.paging import CreatorError

# 鼠标所在的那个滚动区：滑到哪了、露出多高、一共多高
POSITION = """([x, y]) => {
  let area = document.elementFromPoint(x, y)
  const scrolls = e => e.scrollHeight > e.clientHeight + 40 && /auto|scroll/.test(getComputedStyle(e).overflowY)
  while (area && !scrolls(area)) area = area.parentElement
  area = area || document.scrollingElement
  return [area.scrollTop, area.clientHeight, area.scrollHeight].map(Math.round)
}"""
BOTTOM_WAIT = 5  # 到底后再等多久，页面可能还在请求
UNKNOWN = 3  # 页面长出几次新内容都没认出数据，就算数据格式变了


class CannotScroll(Exception):
    """没到底，却滑不动或认不出新内容"""


@dataclass
class Load:
    """页面自己加载的一份数据"""
    kind: str
    query: dict
    data: dict


def at_bottom(position):
    top, view, height = position
    return top + view >= height - 8


async def pause(low, high):
    await asyncio.sleep(random.uniform(low, high))


class Site:
    def __init__(self, page, hand, kinds, note=lambda load: None, before_scroll=None):
        """kinds：数据种类到接口路径的映射，只收这些；note：每收到一份先过目一下"""
        self.note, self.before_scroll = note, before_scroll
        self.page, self.hand, self.kinds = page, hand, kinds
        self.loads, self.reading, self.arrived = [], set(), asyncio.Event()
        self.counts = Counter()
        page.on('response', self.receive)

    def close(self):
        self.page.remove_listener('response', self.receive)
        for task in self.reading:
            task.cancel()

    def receive(self, response):
        url = urlparse(response.url)
        path = url.path.rstrip('/')
        kind = next((kind for kind, end in self.kinds.items() if path.endswith(end)), None)
        if kind:
            task = asyncio.ensure_future(self.read(kind, dict(parse_qsl(url.query)), response))
            self.reading.add(task)
            task.add_done_callback(self.reading.discard)

    async def read(self, kind, query, response):
        try:
            data = await response.json()
        except Exception:
            # 页面已经跳走，或返回的不是数据
            return
        if isinstance(data, dict):
            load = Load(kind, query, data)
            self.note(load)
            self.loads.append(load)
            self.counts[kind] += 1
            self.arrived.set()

    def take(self, match):
        """取走第一份符合的数据；没有返回 None"""
        for index, load in enumerate(self.loads):
            if match(load):
                return self.loads.pop(index)
        return None

    async def wait(self, match, timeout):
        """等到一份符合的数据；超时返回 None"""
        deadline = time.monotonic() + timeout
        while True:
            self.arrived.clear()
            load = self.take(match)
            left = deadline - time.monotonic()
            if load or left <= 0:
                return load
            try:
                await asyncio.wait_for(self.arrived.wait(), left)
            except asyncio.TimeoutError:
                pass

    def reset(self):
        # 注销上一页还没读完的响应，尤其是相同网址的重开
        for task in self.reading:
            task.cancel()
        self.loads.clear()
        self.counts.clear()

    async def open(self, url):
        """打开一个地址，之前没用掉的数据作废"""
        self.reset()
        try:
            await self.page.goto(url, wait_until='domcontentloaded', timeout=20000)
        except PlaywrightError as error:
            # 页面正好自己跳走（作品不存在时会跳回首页），把这次打开顶掉了，再开一次
            if 'interrupted by another navigation' not in str(error):
                raise
            self.reset()
            await self.page.goto(url, wait_until='domcontentloaded', timeout=20000)

    async def scroll(self, match):
        """像看列表一样往下滑，滑出符合的数据就停；真到底了返回 None"""
        return await self.roll(lambda seconds: self.wait(match, seconds))

    async def roll(self, ready):
        """往下滑到 ready 给出东西。不限时长，只看页面：到底才返回 None，滑不动或认不出新内容就抛 CannotScroll"""
        await self.hand.rest()
        flicks, still, grown = 0, 0, 0
        last = await self.position()
        while True:
            if self.before_scroll:
                await self.before_scroll()
            back = random.random() < 0.06
            await self.hand.flick(-random.randint(90, 240) if back else random.randint(260, 640))
            flicks += 1
            # 多数扫一眼就接着滑，偶尔停下来看
            slow = random.random() < 0.15
            found = await ready(random.uniform(1.8, 4) if slow else random.uniform(0.5, 1.4))
            if found:
                return found
            here = await self.position()
            if at_bottom(here):
                found = await ready(BOTTOM_WAIT)
                here = await self.position()
                if found or at_bottom(here):
                    return found
            still = still + 1 if here == last else 0
            grown += here[2] - last[2] > here[1] / 2
            last = here
            where = f'滑了 {flicks} 下，停在 {here[0]}/{here[2]} 像素'
            if still >= STILL:
                raise CannotScroll(f'{where}，没到底却滑不动')
            if grown >= UNKNOWN:
                raise CannotScroll(f'{where}，页面出了新内容但认不出数据，格式可能变了；{self.received()}')

    async def position(self):
        return await self.page.evaluate(POSITION, list(self.hand.at))

    def received(self):
        """打开这一页以来认出过哪些数据，出错时一看就知道是没收到还是没对上"""
        got = '、'.join(f'{kind} {count} 份' for kind, count in self.counts.items())
        return f'收到过 {got}' if got else '没收到任何认识的数据'

    async def check(self, platform, name, emit):
        """弹出验证就进冷却并停下，窗口留在验证页给人处理；滑块只由人过"""
        from desktop.health import verification
        if (await verification(self.page))['status'] != 'detected':
            return
        seconds = start_cooldown(platform)
        emit('log', level='warn', event='browse-verification', detail={'url': self.page.url.split('?')[0]})
        raise CreatorError('SEARCH_VERIFICATION_REQUIRED', f'{name}要求验证，访问暂停约 {-(-seconds // 60)} 分钟', retry_after=seconds)
