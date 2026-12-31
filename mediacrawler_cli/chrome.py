"""常驻的 Google Chrome：一个平台一个，命令之间不关，空闲一阵由看门进程关掉

- 用本机装的 Google Chrome 正常启动（单独的资料目录，不碰用户自己的 Chrome），命令经调试端口连上去，干完断开
- 有窗口，约 1280×800，放主屏不挨副屏的底角，只露一小块；启动时被抢的前台应用切回去
- 调试或人要长时间用时 session open 把窗口标成 hold：不空闲关、不因代码更新重开、不理 --close，直到 session close
- 状态文件记着进程、端口、标签页、版本和最后活动时间；版本不同、进程没了就重开
- 只在 macOS 且装了 Google Chrome 时启用，其余情况、或显式要无头时，走原来的 Playwright 启动
"""
import json
import os
import random
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from filelock import FileLock, Timeout

from mediacrawler_cli.state import atomic_json, identity, alive

CHROME_APP = Path('/Applications/Google Chrome.app')
KEEP = (8 * 60, 12 * 60)  # 空闲多久关，每次开浏览器时随机取一个
VERIFY_KEEP = 30 * 60  # 停在验证页时多留一会儿，给人手动处理
USING_SECONDS = 60  # 人停手这么久，才算不在用这个窗口
PEEK = (160, 100)  # 露在屏幕里的那一角
FLAGS = ('--remote-debugging-port=0', '--remote-debugging-address=127.0.0.1', '--no-first-run',
         '--no-default-browser-check',
         # 登录资料是 Playwright 建的，Cookie 用的是替身钥匙串加密；不加读不出登录，也免得弹钥匙串授权
         '--use-mock-keychain')


def enabled(request):
    if request.get('headless') or os.environ.get('MEDIACRAWLER_HEADLESS'):
        return False
    return sys.platform == 'darwin' and CHROME_APP.exists()


def session_path(root, platform, profile):
    return Path(root) / 'sessions' / f'{platform}-{profile}.json'


def build_id():
    """应用更新后旧版本开着的浏览器要关掉重开"""
    if getattr(sys, 'frozen', False):
        target = Path(sys.executable).resolve()
        return f'{target}:{int(target.stat().st_mtime)}'
    here = Path(__file__).resolve().parent
    return 'source:' + str(max(int(p.stat().st_mtime) for p in here.glob('*.py')))


def read(path):
    try:
        return json.loads(Path(path).read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None


def update(path, **fields):
    with FileLock(str(path) + '.lock', timeout=10):
        state = read(path)
        if state is None:
            return None
        state.update(fields)
        atomic_json(path, state)
        return state


def jxa(script):
    result = subprocess.run(['osascript', '-l', 'JavaScript', '-e', script], capture_output=True, text=True, timeout=10)
    return result.stdout.strip()


def frontmost():
    try:
        return int(jxa('ObjC.import("AppKit"); $.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier'))
    except (ValueError, subprocess.SubprocessError, OSError):
        return None


def activate(pid):
    if pid:
        try:
            jxa(f'ObjC.import("AppKit"); var a = $.NSRunningApplication.runningApplicationWithProcessIdentifier({int(pid)}); if (a) a.activateWithOptions(0)')
        except (subprocess.SubprocessError, OSError):
            pass


def in_use(state):
    """人正在这个窗口里操作：它在最前面，而且刚点过、打过字或滚过。看的是系统里的真实输入，程序的点击不算"""
    pid = ((state or {}).get('chrome') or {}).get('pid')
    if not pid:
        return False
    try:
        front, idle = json.loads(jxa('ObjC.import("AppKit"); ObjC.import("CoreGraphics");'
                                     ' JSON.stringify([$.NSWorkspace.sharedWorkspace.frontmostApplication.processIdentifier,'
                                     ' Math.min(...[1, 3, 10, 22].map(kind => $.CGEventSourceSecondsSinceLastEventType(1, kind)))])'))
    except (ValueError, TypeError, subprocess.SubprocessError, OSError):
        return False
    return front == pid and idle < USING_SECONDS


def screens():
    """各屏幕的全局坐标（左上原点）：[(left, top, width, height, visible_bottom)]，第一个是主屏"""
    try:
        raw = jxa('ObjC.import("AppKit"); var s = $.NSScreen.screens; var r = []; for (var i = 0; i < s.count; i++) {'
                  ' var f = s.objectAtIndex(i).frame, v = s.objectAtIndex(i).visibleFrame;'
                  ' r.push([f.origin.x, f.origin.y, f.size.width, f.size.height, v.origin.y]) } JSON.stringify(r)')
        frames = json.loads(raw)
    except (ValueError, subprocess.SubprocessError, OSError):
        return []
    main_height = frames[0][3]
    return [(x, main_height - (y + h), w, h, main_height - vy) for x, y, w, h, vy in frames]


def corner(size):
    """主屏底角，挑那一侧没挨着别的屏幕的；只露 PEEK 大小，其余伸到屏幕外"""
    found = screens()
    if not found:
        return None
    left, top, width, height, bottom = found[0]
    right = left + width
    def touches(side):
        for x, y, w, h, _ in found[1:]:
            overlaps = y < top + height and y + h > top
            if overlaps and (x == right if side == 'right' else x + w == left):
                return True
        return False
    side = 'right' if not touches('right') else 'left' if not touches('left') else 'right'
    x = right - PEEK[0] if side == 'right' else left + PEEK[0] - size[0]
    return {'left': int(x), 'top': int(bottom - PEEK[1]), 'width': size[0], 'height': size[1]}


def middle(size):
    """主屏中间，给人用"""
    found = screens()
    if not found:
        return None
    left, top, width, height, _ = found[0]
    return {'left': int(left + max(0, width - size[0]) / 2), 'top': int(top + max(0, height - size[1]) / 2),
            'width': size[0], 'height': size[1]}


def place(state, bounds):
    if not bounds:
        return
    from playwright.sync_api import sync_playwright
    with sync_playwright() as playwright:
        browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{state["port"]}', timeout=15000)
        context = browser.contexts[0]
        session = context.new_cdp_session(context.pages[0] if context.pages else context.new_page())
        window = session.send('Browser.getWindowForTarget')
        session.send('Browser.setWindowBounds', {'windowId': window['windowId'], 'bounds': bounds})
        browser.close()


def window_size(profile_dir):
    """随机一次后固定：同一个人的浏览器窗口不会天天变"""
    path = Path(profile_dir) / 'studio-window.json'
    saved = read(path)
    if saved and isinstance(saved.get('size'), list):
        return saved['size']
    size = [1280 + random.randrange(-40, 81, 8), 800 + random.randrange(-30, 51, 2)]
    atomic_json(path, {'size': size})
    return size


def responding(port):
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/version', timeout=2) as response:
            return response.status == 200
    except OSError:
        return False


def chrome_pid(profile_dir):
    import psutil
    marker = f'--user-data-dir={profile_dir}'
    for process in psutil.process_iter(['pid', 'cmdline']):
        cmdline = process.info.get('cmdline') or []
        if marker in cmdline and not any(arg.startswith('--type=') for arg in cmdline):
            return process.info['pid']
    return None


def launch(profile_dir, sound=False):
    profile_dir = Path(profile_dir)
    port_file = profile_dir / 'DevToolsActivePort'
    port_file.unlink(missing_ok=True)
    before = frontmost()
    subprocess.run(['open', '-g', '-n', '-a', str(CHROME_APP), '--args', f'--user-data-dir={profile_dir}', *FLAGS,
                    *([] if sound else ['--mute-audio']), 'about:blank'],
                   check=True, capture_output=True, timeout=20)
    deadline = time.monotonic() + 20
    port = None
    while time.monotonic() < deadline:
        try:
            port = int(port_file.read_text().split()[0])
            if responding(port):
                break
        except (OSError, ValueError, IndexError):
            pass
        time.sleep(0.1)
    else:
        raise RuntimeError('BROWSER_START_FAILED')
    pid = chrome_pid(profile_dir)
    # Chrome 有时会抢到前台，切回原来的应用
    for _ in range(20):
        if frontmost() == pid:
            activate(before)
            break
        time.sleep(0.1)
    return port, pid


def ensure(root, platform, profile, profile_dir, base, sound=None):
    """拿到一个能用的浏览器；没有、进程没了、版本不同就重开；默认静音，静音只能在启动时定，sound 指定了又和现在不同也重开。调用方已持有这个 profile 的锁"""
    path = session_path(root, platform, profile)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    state = read(path)
    current = state and (state.get('hold') or state.get('build') == build_id())
    same_sound = sound is None or (state and bool(state.get('sound')) == sound)
    if current and same_sound and alive(state.get('chrome', {})) and responding(state['port']):
        stale = state.get('keeper') != build_id()
        state = update(path, last_active=time.time(), keeper=build_id()) or state
        if stale:
            # 一直开着的窗口跨过了应用更新，看门进程换成新的，旧的自己会退
            spawn_keeper(path)
        return state
    if state:
        close(state, path)
    port, pid = launch(profile_dir, bool(sound))
    state = {'platform': platform, 'profile': profile, 'port': port, 'chrome': identity(pid) if pid else {},
             'profile_dir': str(profile_dir), 'build': build_id(), 'started': time.time(), 'last_active': time.time(),
             'keep': random.uniform(*KEEP), 'hold': bool(state and state.get('hold')), 'sound': bool(sound), 'target': None, 'fresh': True, 'window': window_size(profile_dir),
             'lock': str(base) + '.lock', 'keeper': build_id(), 'position': {'state': 'blank'}}
    atomic_json(path, state)
    spawn_keeper(path)
    return state


def spawn_keeper(path):
    command = [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, '-m', 'mediacrawler_cli']
    subprocess.Popen(command + ['_keep', str(path)], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def close(state, path=None):
    """先礼后兵：调试端口让 Chrome 正常退出，落盘 Cookie；不行再结束进程"""
    import psutil
    record = state.get('chrome') or {}
    if alive(record) and responding(state.get('port')):
        try:
            from playwright.sync_api import sync_playwright
            with sync_playwright() as playwright:
                browser = playwright.chromium.connect_over_cdp(f'http://127.0.0.1:{state["port"]}', timeout=5000)
                browser.new_browser_cdp_session().send('Browser.close')
        except Exception:
            pass
    if alive(record):
        try:
            process = psutil.Process(record['pid'])
            process.terminate()
            process.wait(10)
        except (psutil.NoSuchProcess, psutil.TimeoutExpired):
            if alive(record):
                psutil.Process(record['pid']).kill()
    if path:
        Path(path).with_suffix('.list.cache').unlink(missing_ok=True)
        Path(path).unlink(missing_ok=True)


def keep(path):
    """看门进程：浏览器空闲够久、且没有命令在用（拿得到 profile 锁）就关掉，自己也退出"""
    path = Path(path)
    mine = build_id()
    while True:
        time.sleep(random.uniform(15, 25))
        state = read(path)
        if state is None:
            return
        if not alive(state.get('chrome') or {}):
            path.with_suffix('.list.cache').unlink(missing_ok=True)
            path.unlink(missing_ok=True)
            return
        if state.get('keeper', mine) != mine:
            return
        if state.get('waiting'):
            from mediacrawler_cli import verify
            verify.watch(path, state)
            state = read(path) or state
        if state.get('hold'):
            continue
        limit = VERIFY_KEEP if state.get('verification') else state.get('keep', KEEP[0])
        if time.time() - state.get('last_active', 0) < limit:
            continue
        try:
            with FileLock(state['lock'], timeout=0):
                close(state, path)
            return
        except Timeout:
            continue


def status(root):
    found = []
    for path in sorted((Path(root) / 'sessions').glob('*.json')):
        state = read(path)
        if not state:
            continue
        found.append({'platform': state.get('platform'), 'profile': state.get('profile'), 'alive': alive(state.get('chrome') or {}),
                      'idle_seconds': round(time.time() - state.get('last_active', 0)), 'hold': bool(state.get('hold')),
                      'closes_after': None if state.get('hold') else round(VERIFY_KEEP if state.get('verification') else state.get('keep', 0)),
                      'position': state.get('position'), 'started': state.get('started')})
    return found
