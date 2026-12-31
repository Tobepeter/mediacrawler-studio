"""单页交互。只依赖 Python 标准库和 Playwright，页面的创建和关闭由调用方负责。"""
from .hand import CannotClick, Hand, pause
from .site import BOTTOM_WAIT, CannotScroll, Load, Site
from .text import CannotInput, TextInput

__all__ = ['Hand', 'Site', 'Load', 'TextInput', 'CannotClick', 'CannotScroll', 'CannotInput', 'BOTTOM_WAIT', 'pause']
