import json
import math
import os
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import psutil
from filelock import FileLock, Timeout
from mediacrawler_cli.state import paths, atomic_json, identity, alive, stop
from mediacrawler_cli.cleanup import clean, prune, KEEP_RUNS
from mediacrawler_cli import chrome


class CLIError(Exception):
    def __init__(self, code, run_id=None, candidates=None, retry_after=None, detail=None):
        self.code, self.run_id, self.candidates, self.retry_after = code, run_id, candidates or [], retry_after
        # worker 给的原始说明，比如“没有找到这条作品”，统一错误码说不清时用它
        self.detail = detail
        super().__init__(code)


ACTIONS = {'login': '登录', 'status': '查登录状态', 'logout': '退出登录', 'check': '体检', 'comments': '看评论',
           'feed': '看推荐', 'creator-search': '找博主', 'download': '下载或转写'}
MODES = {'search': '搜索', 'link': '看作品', 'creator': '看博主作品'}
# 到总时限前留一点时间：不再开始新动作，让手上这一步做完，剩下的才强制结束
WIND_DOWN_SECONDS = 15
# 要求停下后最多等这么久，比 worker 自己的宽限（pacing.STOP_GRACE_SECONDS）略长
STOP_SECONDS = 15
# 排队等这么久以上才说一声，正常的翻页间隔不刷屏
QUIET_WAIT_SECONDS = 5


def running(data_dir, platform, profile):
    """正占着这个 profile 的命令在做什么、跑了几秒；说不清就返回 None"""
    try:
        owner = json.loads(paths(data_dir, platform, profile)[2].with_suffix('.json').read_text())
        if alive(owner['supervisor']):
            return {'action': owner['action'], 'seconds': max(0, round(time.time() - owner['started']))}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def browse_mode(request, resident):
    """按动作和游标选路线，已发出的接口游标继续走接口"""
    asked = request.get('browse') or 'auto'
    if request['platform'] == 'dy' and request['action'] == 'collect' and request.get('mode') == 'search' and request.get('cursor'):
        from desktop.paging import CreatorError, decode_cursor
        try:
            state = decode_cursor(request['cursor'], 'search')
        except CreatorError:
            raise CLIError('INVALID_CURSOR') from None
        if state.get('h'):
            if asked == 'api' or not resident:
                raise CLIError('INVALID_CURSOR')
            return 'human'
    if request['platform'] in ('bili', 'xhs') and request['action'] in ('feed', 'comments', 'collect', 'download'):
        if request.get('cursor'):
            from desktop.paging import CreatorError, decode_cursor
            part = {'creator': 'posts', 'search': 'search'}.get(request.get('mode')) if request['action'] == 'collect' else request['action']
            kind = 'comments' if part == 'comments' else f"{request['platform']}-{part}"
            try:
                state = decode_cursor(request['cursor'], kind)
            except CreatorError:
                raise CLIError('INVALID_CURSOR') from None
            if 'h' not in state:
                if asked == 'human':
                    raise CLIError('INVALID_CURSOR')
                return 'api'
            if asked == 'api' or not resident or not isinstance(state['h'], str) or not state['h']:
                raise CLIError('INVALID_CURSOR')
            request['pageToken'] = state['h']
            return 'human'
        if asked == 'auto':
            return 'human' if resident and not request.get('filters') else 'api'
    if asked != 'auto':
        return asked
    looking = request['action'] in ('feed', 'comments') or request['action'] in ('collect', 'download') and request.get('mode') in ('link', 'creator')
    return 'human' if request['platform'] == 'dy' and resident and looking else 'api'


def visits_platform(request):
    """这条命令会不会访问平台；登录、查状态这类冷却期间也放行"""
    from desktop.pacing import PLATFORMS, SETUP_IN_COOLDOWN
    return (request['platform'] in PLATFORMS and request['action'] not in (*SETUP_IN_COOLDOWN, 'network-check')
            and not (request['action'] == 'download' and request.get('records')))


def refuse_early(request, run_id):
    """冷却中、走页面逛够了，都直接拒绝，不开浏览器；常驻窗口还开着时，连查登录的请求也不发"""
    from desktop.browse.stroll import Stroll
    from desktop.pacing import recheck
    from desktop.paging import CreatorError
    try:
        recheck(request['platform'])
        if request['browse'] == 'human':
            Stroll(request['platform']).check()
    except CreatorError as error:
        raise CLIError(error.code, run_id, retry_after=error.retry_after, detail=str(error)) from None


def give_way(state, run_id, until):
    """人正在用这个窗口就不去动它；愿意等的（--lock-timeout）等到人停手"""
    while chrome.in_use(state):
        if time.monotonic() >= until:
            raise CLIError('WINDOW_IN_USE', run_id, retry_after=chrome.USING_SECONDS, detail='你正在用采集窗口，这次没有动它；切到别的应用，或停手 1 分钟后再试')
        time.sleep(2)


def recover_locked(base):
    owner_path = base.with_suffix('.json')
    if not owner_path.exists():
        return
    try:
        owner = json.loads(owner_path.read_text())
        if alive(owner['supervisor']):
            raise CLIError('PROFILE_BUSY')
        stop(owner.get('processes', []))
        owner_path.unlink(missing_ok=True)
    except CLIError:
        raise
    except Exception:
        raise CLIError('RECOVERY_REQUIRED') from None


def recover(data_dir, platform, profile, lock_timeout=0):
    _, _, base = paths(data_dir, platform, profile)
    try:
        with FileLock(str(base) + '.recovery', timeout=lock_timeout):
            with FileLock(str(base) + '.lock', timeout=lock_timeout):
                recover_locked(base)
                with FileLock(str(base) + '.worker', timeout=0):
                    pass
    except Timeout:
        raise CLIError('PROFILE_BUSY') from None


def run(request):
    try:
        root, profile, base = paths(request.pop('data_dir'), request['platform'], request.pop('profile'))
        # 只清自己这个平台和 profile，不去碰别的 profile 的锁，并行跑别的平台不会被误判占用
        clean(root, request['platform'], profile.name, keep=KEEP_RUNS)
    except OSError:
        raise CLIError('STORAGE_ERROR') from None
    except KeyboardInterrupt:
        raise CLIError('CANCELLED') from None
    run_id = time.strftime('%Y%m%d-%H%M%S-') + uuid.uuid4().hex[:8]
    run_dir = root / 'runs' / request['platform'] / profile.name / run_id
    request.update(run_dir=str(run_dir), profile_dir=str(profile), supervisor=identity(os.getpid()), worker_lock=str(base) + '.worker')
    lock = FileLock(str(base) + '.lock')
    waiting_until = time.monotonic() + request['lock_timeout']
    try:
        with FileLock(str(base) + '.recovery', timeout=request['lock_timeout']):
            # 两把锁合起来等 lock_timeout，不是各等一遍
            lock.acquire(timeout=max(0, waiting_until - time.monotonic()))
            recover_locked(base)
            with FileLock(str(base) + '.worker', timeout=0):
                pass
    except Timeout:
        if lock.is_locked:
            lock.release()
        raise CLIError('PROFILE_BUSY', run_id) from None
    except KeyboardInterrupt:
        if lock.is_locked:
            lock.release()
        raise CLIError('CANCELLED', run_id) from None
    except BaseException:
        if lock.is_locked:
            lock.release()
        raise
    run_created = False
    session_file = None
    process = None
    stop_by = None
    stopped = False
    previous = {}

    def ask_to_stop(*_):
        """第一次 Ctrl+C（或 SIGTERM）：请 worker 做完手上这一步再停；再来一次就马上停"""
        nonlocal stop_by
        if stop_by is not None or process is None or process.poll() is not None:
            raise KeyboardInterrupt
        stop_by = time.monotonic() + STOP_SECONDS
        # 信号处理里不能用 print，正好打断另一次 print 会报错
        os.write(2, f'正在停下，等手上这一步做完，最多 {STOP_SECONDS} 秒；再按一次马上停\n'.encode())
        process.send_signal(signal.SIGINT)
    records = []
    # 没等到分页信息就失败时是“不知道”，不能说成已到末尾
    page = {'next_cursor': None, 'has_more': None}
    items = {}
    complete = False
    usage = None
    expired = False
    winding_down = False
    warnings = []
    started = time.time()
    label = MODES.get(request.get('mode'), '采集') if request['action'] == 'collect' else ACTIONS.get(request['action'], request['action'])
    error = None
    destination = request.get('output_dir')
    destination_created = False
    if request.get('save') and not destination:
        destination = str(Path.home() / 'Downloads' / 'MediaCrawler' / run_id)
    try:
        if (root / 'runs').is_symlink() or run_dir.parent.parent.is_symlink() or run_dir.parent.is_symlink():
            raise ValueError('工作目录不能是符号链接')
        run_dir.mkdir(parents=True, mode=0o700)
        run_created = True
        if destination:
            destination = Path(destination).expanduser().resolve() / run_id if request.get('output_dir') else Path(destination)
            destination.mkdir(parents=True, exist_ok=False)
            destination_created = True
        if request['action'] == 'download':
            request['download_dir'] = str(destination)
        profile.mkdir(parents=True, exist_ok=True, mode=0o700)
        visiting = visits_platform(request)
        resident = chrome.enabled(request) and request['action'] != 'network-check' and not (request['action'] == 'download' and request.get('records'))
        request['browse'] = browse_mode(request, resident)
        if visiting and not request.get('no_throttle'):
            usage = {'groups': {}, 'total': 0, 'budget': request.get('action_budget')}
            refuse_early(request, run_id)
        if visiting and resident and request['browse'] == 'human':
            give_way(chrome.read(chrome.session_path(root, request['platform'], profile.name)), run_id, waiting_until)
        # 常驻浏览器由这里（而不是 worker）启动：worker 退出时会结束自己的子进程，浏览器和看门进程要活得比一条命令久
        if resident:
            session_file = chrome.session_path(root, request['platform'], profile.name)
            try:
                browser = chrome.ensure(root, request['platform'], profile.name, profile, base)
            except Exception:
                raise CLIError('BROWSER_START_FAILED', run_id) from None
            request['cdp'] = {key: browser.get(key) for key in ('port', 'target', 'fresh', 'window', 'position', 'mouse', 'look_until')}
            request['cdp']['session'] = str(session_file)
        if visiting:
            stop_at = time.time() + request['timeout'] - min(WIND_DOWN_SECONDS, request['timeout'] * 0.1)
            # 调用方自己给了更早的截止时刻就照它的
            winding_down = not request.get('stop_at') or stop_at < request['stop_at']
            if winding_down:
                request['stop_at'] = stop_at
        request_path = run_dir / 'request.json'
        atomic_json(request_path, request)
        command = [sys.executable] if getattr(sys, 'frozen', False) else [sys.executable, '-m', 'mediacrawler_cli']
        # python -m 在导入前就把启动目录加入 sys.path。launchd 默认从 / 启动，/var 会遮住源码的 var.py。
        worker_dir = None if getattr(sys, 'frozen', False) else Path(__file__).resolve().parents[1]
        # worker 启动前让位或浏览器打不开，访问数确定为零。启动后须等 worker 报告实际用量。
        usage = None
        process = subprocess.Popen(command + ['_worker', str(request_path)], cwd=worker_dir, stdout=subprocess.PIPE,
                                   text=True, start_new_session=True)
        if threading.current_thread() is threading.main_thread() and sys.platform != 'win32':
            previous = {sig: signal.signal(sig, ask_to_stop) for sig in (signal.SIGINT, signal.SIGTERM)}
        parent = psutil.Process(process.pid)
        events = queue.Queue()
        def read():
            for line in process.stdout:
                try:
                    events.put(json.loads(line))
                except ValueError:
                    pass
        reader = threading.Thread(target=read, daemon=True)
        reader.start()
        deadline = time.monotonic() + request['timeout']
        last_tick = time.monotonic()
        grace = last_tick + 180
        while True:
            now = time.monotonic()
            if now - last_tick > 20:  # 系统休眠恢复，给事件循环一次重新写心跳的机会
                grace = now + 60
            last_tick = now
            if stop_by is not None and now > stop_by:
                raise CLIError('CANCELLED', run_id)
            if now > deadline:
                raise CLIError('TASK_TIMEOUT', run_id)
            try:
                descendants = parent.children(recursive=True)
                changed = False
                known = {(r['pid'], r['created']) for r in records}
                for p in [parent, *descendants]:
                    record = identity(p.pid)
                    if (record['pid'], record['created']) not in known:
                        records.append(record)
                        changed = True
                if changed:
                    atomic_json(base.with_suffix('.json'), {'supervisor': identity(os.getpid()), 'processes': records, 'run_id': run_id, 'action': label, 'started': started})
            except psutil.NoSuchProcess:
                pass
            heartbeat = run_dir / 'heartbeat.json'
            if now > grace and (not heartbeat.exists() or time.time() - json.loads(heartbeat.read_text())['time'] > 60):
                raise CLIError('WORKER_UNRESPONSIVE', run_id)
            try:
                event = events.get(timeout=0.2)
                if event['type'] == 'initialized':
                    grace = now + 60
                elif event['type'] in ('item', 'item-update'):
                    items[event['item']['id']] = event['item']
                elif event['type'] == 'complete':
                    items = {str(i): value for i, value in enumerate(event['items'])}
                    complete = True
                elif event['type'] == 'warning':
                    warnings.append(event.get('code') or '')
                    # 采集给的提示是给人看的，比如评论没取完要等多久
                    if event.get('message'):
                        print(event['message'], file=sys.stderr)
                elif event['type'] == 'page':
                    page.update(next_cursor=event.get('next_cursor'), has_more=event.get('has_more') is True)
                elif event['type'] == 'deadline':
                    expired = winding_down
                elif event['type'] == 'stopped':
                    stopped = True
                elif event['type'] == 'log' and event.get('event') == 'pacing-wait':
                    seconds = event['detail']['seconds']
                    if seconds >= QUIET_WAIT_SECONDS:
                        print(f'放慢节奏，{math.ceil(seconds)} 秒后继续', file=sys.stderr)
                elif event['type'] == 'usage':
                    usage = {key: value for key, value in event.items() if key != 'type'}
                elif event['type'] == 'creator':
                    page['creator'] = event.get('creator')
                elif event['type'] == 'download-progress':
                    if request.get('verbose'):
                        print(json.dumps(event), file=sys.stderr)
                elif event['type'] == 'diagnostic' and request.get('verbose'):
                    print(json.dumps(event, ensure_ascii=False), file=sys.stderr)
                elif event['type'] == 'state':
                    print(event.get('message', ''), file=sys.stderr)
                elif event['type'] == 'failure':
                    # 停下或到时间后，上层可能把拒绝包成别的错；但验证、冷却、掉登录要照实说
                    if event['code'] not in ('SEARCH_VERIFICATION_REQUIRED', 'VERIFICATION_REQUIRED', 'RATE_COOLDOWN', 'RESTING', 'AUTH_REQUIRED'):
                        if stopped:
                            raise CLIError('CANCELLED', run_id)
                        if expired or (event['code'] == 'DEADLINE_REACHED' and winding_down):
                            raise CLIError('TASK_TIMEOUT', run_id)
                    raise CLIError(event['code'], run_id, event.get('candidates'), event.get('retry_after'), event.get('message'))
            except queue.Empty:
                if process.poll() is not None and not reader.is_alive():
                    break
        if stopped or (stop_by is not None and not complete):
            raise CLIError('CANCELLED', run_id)
        if expired:
            raise CLIError('TASK_TIMEOUT', run_id)
        if warnings:
            # 下载、转写、识别一条都没成功且原因相同时，直接报这个原因，调用方不必逐条看
            codes = set(warnings)
            if len(codes) == 1 and '' not in codes and items and all(item.get('code') for item in items.values()):
                raise CLIError(codes.pop(), run_id)
            raise CLIError('PARTIAL_RESULT', run_id)
        if not complete or process.returncode:
            raise CLIError('WORKER_FAILED', run_id)
        if request['action'] == 'check' and any(item.get('status') != 'ok' for item in items.values()):
            raise CLIError('CHECK_FAILED', run_id)
    except KeyboardInterrupt:
        error = CLIError('CANCELLED', run_id)
    except CLIError as exc:
        error = exc
    except OSError:
        error = CLIError('OUTPUT_ERROR' if destination and not destination_created else 'STORAGE_ERROR', run_id)
    except Exception:
        error = CLIError('RUNTIME_ERROR', run_id)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)
        # 收尾要停浏览器、落盘结果，最多十来秒；这期间再按 Ctrl+C 不打断，否则结果和锁都留不下
        interrupt = signal.signal(signal.SIGINT, signal.SIG_IGN) if threading.current_thread() is threading.main_thread() else None
        try:
            stop(list(reversed(records)))
            if process:
                process.wait(timeout=5)
            base.with_suffix('.json').unlink(missing_ok=True)
            if session_file:
                verification = error is not None and error.code in ('SEARCH_VERIFICATION_REQUIRED', 'VERIFICATION_REQUIRED')
                state = chrome.update(session_file, last_active=time.time(), fresh=False, verification=verification)
                if state and verification:
                    from mediacrawler_cli import verify
                    verify.call_human(session_file, state)
                # 停在验证页的、session open 打开的不关，留给人用；退出登录要删资料目录，先关浏览器
                if state and ((request.get('close') and not verification and not state.get('hold')) or request['action'] == 'logout'):
                    chrome.close(state, session_file)
            if complete and request['action'] == 'logout':
                shutil.rmtree(profile)
                for item in items.values():
                    item['localCleared'] = True
                if any(item.get('remote') == 'not_confirmed' for item in items.values()):
                    error = CLIError('REMOTE_LOGOUT_UNCONFIRMED', run_id)
        except Exception:
            error = CLIError('RECOVERY_REQUIRED', run_id)
        try:
            # 文件失败不能覆盖原任务错误，也不能阻止 stdout 交付已有结果
            if destination_created:
                try:
                    (destination / 'results.jsonl').write_text(''.join(json.dumps(item, ensure_ascii=False) + '\n' for item in items.values()), encoding='utf-8')
                except OSError:
                    error = error or CLIError('OUTPUT_ERROR', run_id)
            metadata = {'run_id': run_id, 'complete': complete and error is None, 'count': len(items), 'error': error.code if error else None, 'usage': usage}
            if run_created:
                try:
                    atomic_json(run_dir / 'run.json', metadata)
                    if not error or error.code != 'RECOVERY_REQUIRED':
                        prune(run_dir.parent, KEEP_RUNS)
                except OSError:
                    error = error or CLIError('STORAGE_ERROR', run_id)
            if destination_created:
                try:
                    metadata.update(complete=complete and error is None, error=error.code if error else None)
                    atomic_json(destination / 'run.json', metadata)
                except OSError:
                    error = error or CLIError('OUTPUT_ERROR', run_id)
        finally:
            lock.release()
            if interrupt is not None:
                signal.signal(signal.SIGINT, interrupt)
    values = list(items.values())
    # 给调度脚本记账：这次实际放行了几次访问动作；worker 没报上来就是用量未知
    print(json.dumps({'type': 'run-summary', 'run_id': run_id, 'usage': usage, 'usage_complete': usage is not None, 'browse': request.get('browse'),
                      'error': error.code if error else None}, ensure_ascii=False), file=sys.stderr)
    if error is None and page['has_more'] is None:
        page['has_more'] = False
    # 博主和分页搜索需要分页位置；失败时也输出，已取结果可从该位置继续
    paged = request['action'] == 'creator-search' or request.get('mode') == 'creator' or request.get('paged') is True
    summary = {'type': 'page', **page, 'count': len(values), 'complete': error is None}
    if request['format'] == 'json':
        print(json.dumps({'items': values, 'page': summary} if paged else values, ensure_ascii=False))
    else:
        for item in values:
            print(json.dumps(item, ensure_ascii=False))
        if paged:
            print(json.dumps(summary, ensure_ascii=False))
    if error:
        raise error
    return values
