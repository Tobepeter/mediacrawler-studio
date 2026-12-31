"""文本框操作。输入与提交可以分开，便于客户端在提交前监听结果或新标签页。"""
import random

from playwright.async_api import TimeoutError as PlaywrightTimeout

from .hand import CannotClick, pause


class CannotInput(Exception):
    """目标不能编辑、焦点丢失或文字发生变化。"""


class TextInput:
    def __init__(self, hand):
        self.hand = hand

    async def focused(self, box, timeout):
        focused = await box.evaluate(
            'el => el === el.getRootNode().activeElement && el.matches(":focus") && !el.matches(":disabled") && !el.readOnly',
            timeout=timeout,
        )
        if not focused:
            raise CannotInput('输入焦点已改变，已停止输入')

    async def fill(self, box, value, *, sequential=False, timeout=5000):
        """普通文本框直接填值，依赖逐键事件的输入框可显式选择逐字输入。"""
        try:
            await box.wait_for(state='visible', timeout=timeout)
            await self.hand.click(box)
            await pause(0.3, 0.9)
            await self.focused(box, timeout)
            previous = await box.input_value(timeout=timeout)
            if previous == value:
                return
            if not sequential:
                await box.fill(value, timeout=timeout)
                return
            if previous:
                await box.fill('', timeout=timeout)
            for char in value:
                await self.focused(box, timeout)
                await self.hand.page.keyboard.type(char, delay=random.randint(70, 180))
                if char == ' ' or random.random() < 0.1:
                    await pause(0.2, 0.7)
        except CannotClick as error:
            raise CannotInput(str(error)) from error
        except PlaywrightTimeout as error:
            raise CannotInput(f'等了 {timeout / 1000:g} 秒，输入框消失或无法编辑，未提交') from error

    async def submit(self, box, value, *, timeout=5000):
        """仅在原输入框仍有焦点且内容一致时回车。"""
        try:
            if await box.input_value(timeout=timeout) != value:
                raise CannotInput('框里的内容与预期不符，未提交')
            await self.focused(box, timeout)
            await self.hand.page.keyboard.press('Enter')
        except PlaywrightTimeout as error:
            raise CannotInput('输入框消失，未提交') from error
