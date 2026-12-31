"""手：鼠标移动、点击和滚动，各平台共用"""
import asyncio
import math
import random
import time

from .dom import HIT_TEST
from .motion import plan

# 按下前看清鼠标底下是什么：被别的层盖住，或落在会改动账号的按钮上，都不按
UNDER = """(el, [x, y, cover]) => {
""" + HIT_TEST + """
  let inside = false
  for (let node = hit; node; node = parent(node)) {
    if (node === el) inside = true
    if (cover && (node.matches('button, [role="button"], input, [contenteditable="true"]') ||
        (node.matches('a') && (node !== el || (node.target && node.target !== '_self'))))) return '封面上有其他操作'

    const mark = node.dataset.e2e || ''
    if (/follow|digg|like|collect|share/.test(mark)) return '会改动账号：' + mark
    if (node.matches(':disabled, [aria-disabled="true" i], [inert]')) return '不可操作'
    // 有的导航链接使用 disabled="0" 表示可用，原生表单控件则只要带该属性就禁用
    if (node.hasAttribute('disabled') && !node.matches('a[href][disabled="0"]')) return '不可操作'
  }
  return inside ? '' : '被盖住了'
}"""

STILL = 4  # 连着几下没进展，才算滑不动


async def pause(low, high):
    await asyncio.sleep(random.uniform(low, high))


class CannotClick(Exception):
    """目标看不见、被盖住或不该点"""


class Hand:
    def __init__(self, page, at=None):
        self.page = page
        # 上次停的位置，跨命令接着用，不会凭空跳
        self.at = tuple(at) if at else (random.uniform(500, 800), random.uniform(300, 500))
        self.placed = False  # 新连接上的鼠标其实在左上角，动过一次才和 at 一致

    async def follow(self, points):
        """按时间点走完一条轨迹；慢了就跳过几个点，保住总时长"""
        started = time.monotonic()
        for index, (moment, x, y) in enumerate(points[1:], 2):
            late = (time.monotonic() - started) * 1000 - moment
            if late > 12 and index < len(points):
                continue
            if late < 0:
                await asyncio.sleep(-late / 1000)
            await self.place(x, y)

    async def place(self, x, y):
        await self.page.mouse.move(x, y)
        self.at, self.placed = (x, y), True

    async def move(self, x, y, width=60):
        distance = math.dist(self.at, (x, y))
        if distance < 2:
            if not self.placed:
                await self.place(x, y)
            return
        if distance > 250 and random.random() < 0.15:
            # 偶尔冲过头，停一下再修正
            extra = random.uniform(8, 22) / distance
            beyond = (x + (x - self.at[0]) * extra, y + (y - self.at[1]) * extra)
            await self.follow(self.route(beyond, width))
            await asyncio.sleep(random.uniform(0.06, 0.16))
        await self.follow(self.route((x, y), width))

    def route(self, target, width):
        return plan(self.at, target, width, side=random.choice((-1, 1)), bend=random.uniform(0.3, 2.5), size=random.uniform(0.08, 0.2))

    async def view(self):
        return await self.page.evaluate('() => [innerWidth, innerHeight]')

    async def rest(self):
        """放到内容区里，滚轮才滚得到正文；已经在里面就不动"""
        width, height = await self.view()
        inside = width * 0.3 < self.at[0] < width * 0.7 and height * 0.25 < self.at[1] < height * 0.85
        if not inside or not self.placed:
            await self.move(width * random.uniform(0.36, 0.62), height * random.uniform(0.4, 0.7), 200)

    async def click(self, target, look=(0.25, 0.9), *, cover=False):
        box = await target.bounding_box()
        if not box:
            raise CannotClick('看不见')
        x, y = self.spot(box['x'], box['width']), self.spot(box['y'], box['height'])
        width, height = await self.view()
        if not (0 < x < width and 0 < y < height):
            raise CannotClick('在屏幕外')
        await self.move(x, y, min(box['width'], box['height']))
        await asyncio.sleep(random.uniform(*look))
        problem = await target.evaluate(UNDER, [*self.at, cover])
        if problem:
            raise CannotClick(problem)
        await self.page.mouse.down()
        try:
            await asyncio.sleep(random.uniform(0.05, 0.12))
        finally:
            await self.page.mouse.up()

    @staticmethod
    def spot(start, size):
        """落点偏中间，但不总在正中"""
        return start + size * min(max(random.gauss(0.5, 0.13), 0.15), 0.85)

    async def flick(self, distance):
        """触控板一拨，带惯性"""
        sign, left = (1 if distance > 0 else -1), abs(distance)
        step = left * random.uniform(0.09, 0.13)
        while left > 1:
            part = min(left, max(step, 2))
            left -= part
            step *= 0.9
            await self.page.mouse.wheel(0, sign * part)
            await asyncio.sleep(random.uniform(0.012, 0.022))

    async def reach(self, target):
        """滑到目标露在屏幕中段。不限次数，只看有没有离得更近；连着几下没进展就报还差多远"""
        await self.rest()
        best, still, flicks = math.inf, 0, 0
        while True:
            box = await target.bounding_box()
            if not box:
                raise CannotClick('要点的东西从页面上消失了')
            _, height = await self.view()
            top, bottom = box['y'], box['y'] + min(box['height'], 60)
            if height * 0.15 < top and bottom < height * 0.85:
                return
            away = abs(top - height / 2)
            still = 0 if away < best - 2 else still + 1
            best = min(best, away)
            if still >= STILL:
                if 0 < top and bottom < height:
                    return  # 已经在页面边上，滑不到中段，但看得见
                raise CannotClick(f'滑了 {flicks} 下，还差 {round(away)} 像素就滑不动了')
            far = random.uniform(600, 1100)
            await self.flick(max(min(top - height * random.uniform(0.35, 0.6), far), -far))
            flicks += 1
            await asyncio.sleep(random.uniform(0.3, 0.8))
