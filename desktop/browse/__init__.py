"""平台浏览客户端、项目访问策略和通用页面交互。"""


def create_browser(runner, api):
    if runner.platform == 'bili':
        from .bilibili import BilibiliBrowser
        return BilibiliBrowser(runner, api)
    if runner.platform == 'xhs':
        from .xiaohongshu import XiaohongshuBrowser
        return XiaohongshuBrowser(runner, api)
    from .douyin import DouyinBrowser
    return DouyinBrowser(runner, api)
