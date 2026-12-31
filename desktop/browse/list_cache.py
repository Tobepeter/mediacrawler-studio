"""常驻窗口最近一次列表。只在同一文档里接着用，不把作品数据塞进命令游标"""
import json
import time
from pathlib import Path
from uuid import uuid4

from playwright.async_api import Error as PlaywrightError

from mediacrawler_cli.state import atomic_json

LIFETIME = 5 * 60


class ListCache:
    def __init__(self, page, session=None):
        self.page = page
        self.path = Path(session).with_suffix('.list.cache') if session else None
        self.data = None

    async def document(self):
        return await self.page.evaluate('[location.origin + location.pathname, performance.timeOrigin]')

    async def save(self, kind, content):
        token = uuid4().hex
        try:
            self.data = dict(kind=kind, content=content, token=token, document=await self.document(), expires=time.time() + LIFETIME)
            if self.path:
                atomic_json(self.path, self.data)
        except (PlaywrightError, OSError):
            # 列表仍然能用，但不能承诺下一条命令能接着读
            return None
        return token

    async def read(self, kind, token=None):
        try:
            if self.data is None and self.path and self.path.exists():
                self.data = json.loads(self.path.read_text(encoding='utf-8'))
            data = self.data
            if not isinstance(data, dict) or data.get('kind') != kind:
                return {}
            if token is not None and data.get('token') != token:
                return {}
            if data['expires'] > time.time() and data['document'] == await self.document() and isinstance(data['content'], dict):
                return data['content']
            self.data = None
            if self.path:
                self.path.unlink(missing_ok=True)
        except (KeyError, TypeError, ValueError, OSError, PlaywrightError):
            pass
        return {}
