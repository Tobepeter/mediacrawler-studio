"""页面：收页面自己加载的数据，往下滑等下一页，发现验证就停；各平台共用"""
import asyncio
import random
import time
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlparse

from playwright.async_api import Error as PlaywrightError

from desktop.pacing import start_cooldown
from desktop.paging import CreatorError

# 鼠标所在的那个滚动区到底了没有
AT_BOTTOM = """([x, y]) => {
  let area = document.elementFromPoint(x, y)
  const scrolls = e => e.scrollHeight > e.clientHeight + 40 && /auto|scroll/.test(getComputedStyle(e).overflowY)
  while (area && !scrolls(area)) area = area.parentElement
  area = area || document.scrollingElement
  return area.scrollTop + area.clientHeight >= area.scrollHeight - 8
}"""


@dataclass
class Load:
    """页面自己加载的一份数据"""
    kind: str
    query: dict
    data: dict


async def pause(low, high):
    await asyncio.sleep(random.uniform(low, high))


class Site:
    def __init__(self, page, hand, kinds, note=lambda load: None):
        """kinds：数据种类到接口路径的映射，只收这些；note：每收到一份先过目一下"""
        self.note = note
        self.page, self.hand, self.kinds = page, hand, kinds
        self.loads, self.reading, self.arrived = [], set(), asyncio.Event()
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

    async def open(self, url):
        """打开一个地址，之前没用掉的数据作废"""
        self.loads.clear()
        try:
            await self.page.goto(url, wait_until='domcontentloaded', timeout=20000)
        except PlaywrightError as error:
            # 页面正好自己跳走（作品不存在时会跳回首页），把这次打开顶掉了，再开一次
            if 'interrupted by another navigation' not in str(error):
                raise
            self.loads.clear()
            await self.page.goto(url, wait_until='domcontentloaded', timeout=20000)

    async def scroll(self, match, seconds=40):
        """像看列表一样往下滑，滑出符合的数据就停；到底了还没有返回 None"""
        await self.hand.rest()
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            back = random.random() < 0.06
            await self.hand.flick(-random.randint(90, 240) if back else random.randint(260, 640))
            # 多数扫一眼就接着滑，偶尔停下来看
            slow = random.random() < 0.15
            load = await self.wait(match, random.uniform(1.8, 4) if slow else random.uniform(0.5, 1.4))
            if load:
                return load
            if await self.at_bottom():
                load = await self.wait(match, 5)
                if load or await self.at_bottom():
                    return load
        return None

    async def at_bottom(self):
        return await self.page.evaluate(AT_BOTTOM, list(self.hand.at))

    async def check(self, platform, name, emit):
        """弹出验证就进冷却并停下，窗口留在验证页给人处理；滑块只由人过"""
        from desktop.health import verification
        if (await verification(self.page))['status'] != 'detected':
            return
        seconds = start_cooldown(platform)
        emit('log', level='warn', event='browse-verification', detail={'url': self.page.url.split('?')[0]})
        raise CreatorError('SEARCH_VERIFICATION_REQUIRED', f'{name}要求验证，访问暂停约 {-(-seconds // 60)} 分钟', retry_after=seconds)
