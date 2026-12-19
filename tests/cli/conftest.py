import pytest


@pytest.fixture(autouse=True)
def isolated_pacing(tmp_path, monkeypatch):
    # 节流状态是真实文件，测试不能占用真实额度
    monkeypatch.setenv('MEDIACRAWLER_DATA_DIR', str(tmp_path))


@pytest.fixture(autouse=True)
def no_resident_chrome(monkeypatch):
    # 测试不拉起真实的常驻 Chrome，走原来的 Playwright 路径（多数被假 worker 替掉）
    from mediacrawler_cli import chrome
    monkeypatch.setattr(chrome, 'enabled', lambda request: False)
