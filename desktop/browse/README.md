# 页面交互

从 [interaction](interaction/) 导入单页操作。项目里的平台客户端继承 [BrowserClient](client.py)，由它统一处理访问额度、验证、窗口占用和会话缓存。CLI 通过 [create_browser](./__init__.py) 按平台选择实现

| 代码                                      | 职责                                                               |
| ----------------------------------------- | ------------------------------------------------------------------ |
| `interaction/`                            | 鼠标移动、点击命中检查、滚轮、文本框输入和提交、页面导航、等待响应 |
| `client.py`、`stroll.py`、`list_cache.py` | 接入项目的节流和冷却、窗口让位、连续浏览上限及短期列表缓存         |
| `douyin/`                                 | 识别作品、选卡、搜索、评论、回复、博主、停留和抖音数据格式         |
| `pages.py`                                | B 站与小红书的列表快照、临时详情页、局部滚动和评论续页             |
| `bilibili/`                               | 搜索结果标签、推荐、视频、评论楼层与投稿                           |
| `xiaohongshu.py`                          | 笔记卡片、搜索左栏、笔记弹层、评论与作者主页                       |

## 独立使用

交互库只依赖标准库和 Playwright 的异步接口。每个 `Site` 绑定一个页面，调用方管理浏览器和页面的生命周期。下例适用于本地测试页

```python
from desktop.browse.interaction import Site

async def search(page, query):
    ui = Site(page)
    try:
        box = page.get_by_role('searchbox')
        await ui.text.fill(box, query)
        await ui.text.submit(box, query)
        await page.get_by_role('list').wait_for()
    finally:
        ui.close()
```

- `ui.hand.move(x, y)` 移到指定位置。`reach(locator)` 滚到目标附近，`click(locator)` 检查落点再点击。支持开放的 Shadow DOM。账号操作标记检查只能作为补充，客户端仍要确认目标和允许的动作
- `ui.text.fill(box, value)` 先点击和检查焦点，默认直接填入文本。需要逐键事件时传 `sequential=True`。`submit` 检查焦点和内容再回车。若页面会打开新标签，客户端在提交前用 `page.expect_popup()` 监听，核对新页面后再操作
- `ui.hand.flick(distance)` 用滚轮移动。`ui.roll(ready)` 边滚动边等结果，`ready(seconds)` 在给定时间内返回结果或空值。确认到底后返回 `None`，卡住或认不出新内容会抛出 `CannotScroll`
- `Site(page, {'items': '/items'})` 按响应路径后缀收集 JSON 对象。`wait(match, timeout)` 等待并取走一份匹配结果，单位为秒。`take(match)` 只从已有结果中取。客户端核对内容编号、游标等条件。特殊的流式响应由对应平台解析
- `close()` 移除本实例注册的监听器并取消尚在读取的任务，不关闭页面。新标签页应创建自己的 `Site`，不与来源页混用鼠标和响应队列

## 接入项目

每个平台独立建模块，沿用当前 client 的方法签名和结果格式。平台标识与访问分组来自 [pacing.py](../pacing.py) 的 `PLATFORMS`。所有触发平台访问的动作先进入 `step`，在动作里核对加载结果。下面是单页搜索示意，选择器和完成条件由平台提供

```python
from desktop.browse.client import BrowserClient

class SearchClient(BrowserClient):
    async def search(self, box, query, result):
        async with self.step('search'):
            await self.site.text.fill(box, query)
            await self.guard()
            await self.site.text.submit(box, query)
            await result.wait_for(state='visible')
```

调用方传入 `runner` 和平台标识，可继续传入响应路径映射与 `note` 回调。访问结束调用 `client.close()`。页面要求验证时停止并交给用户，客户端不自动操作验证控件。列表缓存使用、弹层关闭、来源标签页恢复和业务错误判断由平台决定

## B 站与小红书

沿用 `desktop/*_paging.py` 的条目转换和页内进度。页面模式通过 `page_cursor` 附上本机快照标记，接口模式保留原游标。列表只缓存当前一批，续页时核对平台、来源、地址和文档。评论还要匹配作品、父评论与下一页位置。更换会话或离开原页面后返回 `INVALID_CURSOR`，避免在新排序下继续旧位置。

B 站用搜索页首屏数据与下一页响应。搜索标签由浏览器自行打开，跨命令复用前核对目标 ID、地址和文档时间。小红书首页和作者页可能已有首屏数据，搜索要核对输入框与关键词，正文和评论在弹层右侧滚动。列表内临时打开的详情与批量评论页独立处理，验证时保留现场。

## 验证

- `desktop/tests/test_browse_platforms.py` 覆盖两站首屏、游标、去重与验证中止
- `desktop/tests/test_interaction.py` 覆盖通用组件和跨平台配置隔离
- `desktop/tests/test_browse_douyin.py` 使用本地模拟页面验证抖音行为
- `desktop/tests/test_dy_browse.py` 和 `test_browse_rhythm.py` 覆盖搜索、游标、停留与休息
- [鼠标轨迹](interaction/motion.py) 移植自 Cua Cursor Motion，保留同目录下的 [MIT 许可](interaction/cua-cursor-motion.LICENSE)。复制或打包该目录时需一起保留
