"""定时检索：按题目定期去抖音、小红书、B 站搜内容，整理正文、视频文字稿和图中文字

只用标准库，调用打包版 mediacrawler CLI；所有平台请求仍由 CLI 内的 pacing 节流
- 题目在 <根目录>/题目.json，自己编辑；物料按 题目/平台/作品 归档，每个题目有索引，根目录有汇总
- 节奏：每个平台一个速度档（每批取几条），干净跑两批升一档；被要求验证立刻停这个平台，
  每批条数减半，记下天花板（之后最多升到前一档）和出事前 24 小时的总量（之后 24 小时最多取它的八成）；
  一天内再出事说明平台还在盯着，不再压低上限，直接停到第二天；批与批之间、命令与命令之间的间隔有长有短
- 每批每个平台是一次“刷手机”：可能先刷首页推荐，搜一到几个词，搜完随手点开几条看一会儿，可能最后再刷会儿首页
- 前 8 批每 30 到 60 分钟一批，方便观察；之后每 1.5 到 4 小时一批，深夜休息

用法：
  python scripts/topic_runner.py tick                 定时任务调用，没到时间就直接退出
  python scripts/topic_runner.py now [--platform dy]  立刻跑一批，不看时间
  python scripts/topic_runner.py report               只重写汇总
  python scripts/topic_runner.py install / uninstall  挂上或摘掉 launchd 定时任务（每 15 分钟检查一次）
"""
import argparse
import fcntl
import json
import math
import os
import random
import re
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(os.environ.get('TOPIC_ROOT') or Path.home() / 'Downloads' / 'MediaCrawler-检索')
RUN_DIR = ROOT / '_运行'
CONFIG = ROOT / '题目.json'
STATE = RUN_DIR / 'state.json'
LOG = RUN_DIR / 'runs.jsonl'
REPORT = ROOT / '汇总.md'
APP_CLI = Path('/Applications/MediaCrawler Studio.app/Contents/Resources/mediacrawler/mediacrawler')
REPO = Path(__file__).resolve().parents[1]
LABEL = 'com.tobe.mediacrawler-topics'
PLIST = Path.home() / 'Library' / 'LaunchAgents' / f'{LABEL}.plist'

NAMES = {'dy': '抖音', 'xhs': '小红书', 'bili': 'B 站'}
# 每批每个平台取几条；第 1 档远低于 10 分钟额度
LEVELS = [5, 8, 12, 16, 20, 25, 32, 40, 50]
EARLY_BATCHES = 8
RISK = {'SEARCH_VERIFICATION_REQUIRED', 'RATE_COOLDOWN', 'VERIFICATION_REQUIRED'}
LOCAL_QUOTA = {'RATE_LIMITED', 'RATE_WAIT_EXCEEDED'}
DAY = 86400
# 出事后 24 小时总量最多取出事前的几成；连续几天没再出事就放宽一档天花板、总量上限加两成五
DAILY_CAP_RATIO = 0.8
RELAX_DAYS = 3
# 猜想：接着几小时前的旧搜索往后翻页不像真人（抖音三次出事都是这样）；
# 在被要求验证过的平台上做对照：游标放了这么久以后，轮流“接着翻”和“重新从第一页搜”，看哪边出事多
STALE_CURSOR = 6 * 3600
# 一批太大超出本机 10 分钟额度时，先让它多排队等额度恢复（请求节奏不变，只是这一批慢些），
# 排队时长每次翻倍，到顶还不够才退一档封顶；CLI 的 --max-wait 最多 600 秒
WAIT_START, WAIT_MAX = 300, 600
# 不像机器的几处随机：每批条数上下浮动；每个平台偶尔歇一批；搜完像人一样随手点开几条，偶尔翻一页评论
JITTER = (0.75, 1.15)
SIT_OUT = 0.15
OPEN_COUNTS = ([0, 1, 2, 3], [2, 4, 3, 1])  # 搜完点开几条和对应权重
READ_COMMENTS = 0.3
# 先刷会儿首页再搜的概率（也是对照：刷没刷都记下来），搜完再刷一会儿的概率；刷几页、点开几条
FEED_FIRST, FEED_LAST = 0.6, 0.3
FEED_PAGES = [1, 1, 2, 2, 3]
FEED_OPENS = ([0, 1, 2], [3, 4, 2])
WATCH_MEDIAN, WATCH_MAX = 40, 300  # 点开后看多久（秒）

DEFAULT_CONFIG = {
    'platforms': ['dy', 'xhs', 'bili'],
    # 这几个小时内不开新批次，像人一样休息；不想休息就改成 []
    'quiet_hours': [2, 7],
    # 每批每个平台最多给几条没有平台字幕的视频做语音转写，转写吃 CPU
    'transcribe_without_subtitles': 2,
    'topics': [
        {'name': '大理旅行', 'keywords': ['大理 12月 攻略', '大理 住宿 推荐', '洱海 骑行 路线'], 'platforms': ['dy', 'xhs', 'bili']},
        {'name': '露营入门', 'keywords': ['露营 新手 装备清单', '冬季露营 保暖'], 'platforms': ['dy', 'xhs', 'bili']},
    ],
}


def now():
    return time.time()


def stamp(seconds=None):
    return datetime.fromtimestamp(seconds or now()).strftime('%m-%d %H:%M')


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return default


def load_strict(path, default):
    """文件不存在就用默认值；存在但读不了或坏了就停下，不能悄悄重置掉暂停、天花板和游标"""
    if not path.exists():
        return default
    try:
        value = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(value, dict):
            raise ValueError('顶层不是对象')
        return value
    except (OSError, ValueError) as error:
        marker = RUN_DIR / f'{path.name}.broken'
        if not marker.exists():  # 每 15 分钟都会撞上，只提醒一次
            marker.write_text(str(error), encoding='utf-8')
            notify(f'{path.name} 读不了，定时检索已停下，修好或删掉这个文件后会自动恢复')
        log('file-error', file=path.name, error=str(error)[:200])
        raise SystemExit(f'{path} 读不了：{error}')


def save_json(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix('.tmp')
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
    temporary.replace(path)


def log(event, **detail):
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    with LOG.open('a', encoding='utf-8') as stream:
        stream.write(json.dumps({'time': datetime.now().isoformat(timespec='seconds'), 'event': event, **detail}, ensure_ascii=False) + '\n')


def notify(message):
    # 登录掉了、被要求验证这类要人处理的事，弹一条系统通知
    script = f'display notification {json.dumps(message, ensure_ascii=False)} with title "MediaCrawler 检索"'
    subprocess.run(['osascript', '-e', script], capture_output=True)


def cli_command():
    override = os.environ.get('MEDIACRAWLER_CLI')
    if override:
        return [override]
    if APP_CLI.exists():
        return [str(APP_CLI)]
    return [str(REPO / '.venv' / 'bin' / 'mediacrawler')]


# 最近一次 CLI 调用的 run-summary（run_id、实际放行的访问动作数）；没报上来就是 None，按用量未知处理
LAST_SUMMARY = {}


def run_cli(args, timeout):
    """返回 (退出码, stdout, 错误 JSON)；stderr 里 type=run-summary 的是用量，没有 type、带 code 的是错误"""
    LAST_SUMMARY.clear()
    try:
        # 定时任务的 PATH 只有系统目录，B 站视频合流要的 FFmpeg 在 Homebrew 里
        env = {**os.environ, 'PATH': os.pathsep.join(['/opt/homebrew/bin', '/usr/local/bin', os.environ.get('PATH', '')])}
        result = subprocess.run(cli_command() + args, capture_output=True, text=True, timeout=timeout + 120, env=env)
    except subprocess.TimeoutExpired:
        return 6, '', {'code': 'TASK_TIMEOUT'}
    error = {}
    for line in result.stderr.splitlines():
        line = line.strip()
        if not line.startswith('{'):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if not isinstance(value, dict):
            continue
        if value.get('type') == 'run-summary':
            LAST_SUMMARY.update(value)
        elif 'type' not in value and value.get('code'):
            error = value
    if result.returncode and not error:
        error = {'code': 'EXIT_' + str(result.returncode), 'message': result.stderr.strip()[-300:]}
    return result.returncode, result.stdout, error


def parse_lines(text):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        rows.extend(value if isinstance(value, list) else [value])
    return rows


def pause(short=False):
    """命令之间像人一样停一下：多数几十秒，偶尔停好几分钟"""
    if os.environ.get('TOPIC_FAST'):
        return
    seconds = random.lognormvariate(math.log(25 if short else 45), 0.6)
    if not short and random.random() < 0.12:
        seconds += random.uniform(150, 360)
    time.sleep(min(seconds, 600))


def safe_name(text, limit=28):
    text = re.sub(r'[\\/:*?"<>|\n\r\t#]+', ' ', text or '').strip()
    return (text[:limit].strip() or '无标题')


def fresh_state():
    return {'batches': 0, 'next_run_at': 0, 'platforms': {}, 'cursors': {}, 'rotation': {}, 'items': {}, 'incidents': []}


def platform_state(state, platform):
    info = state['platforms'].setdefault(platform, {})
    for key, value in {'level': 0, 'ceiling': None, 'ceiling_at': None, 'daily_cap': None, 'local_top': None, 'max_wait': WAIT_START, 'history': [], 'streak': 0,
                       'failures': 0, 'empty': 0, 'paused_until': 0, 'pause_reason': '', 'collected': 0, 'last_run': None}.items():
        info.setdefault(key, value)
    info['max_wait'] = min(max(int(info['max_wait'] or WAIT_START), WAIT_START), WAIT_MAX)
    return info


def volume(info):
    """近 24 小时这个平台搜到的条数；顺手丢掉更早的记录"""
    info['history'] = [entry for entry in info['history'] if now() - entry[0] < DAY]
    return sum(count for _, count in info['history'])


def halve(level):
    # 出事后每批条数减半（取不超过一半的最高档），比固定退两档更跟着出事时的量走
    target = LEVELS[level] / 2
    return max([index for index, size in enumerate(LEVELS) if size <= target], default=0)


def topics_for(config, platform):
    return [topic for topic in config.get('topics', []) if platform in topic.get('platforms', config.get('platforms', []))]


def pick_query(state, config, platform):
    """随手挑一个题目和关键词，不按固定顺序，尽量不和上次一样；翻到底的跳过，全翻完就从头再来"""
    topics = topics_for(config, platform)
    if not topics:
        return None
    options = [(topic, keyword, f'{platform}|{topic["name"]}|{keyword}')
               for topic in topics for keyword in (topic.get('keywords') or [topic['name']])]
    open_options = [option for option in options if state['cursors'].get(option[2]) != 'end']
    if not open_options:
        for option in options:
            state['cursors'].pop(option[2], None)
        open_options = options
    last = state['rotation'].get(platform)
    topic, keyword, key = random.choice([option for option in open_options if option[2] != last] or open_options)
    state['rotation'][platform] = key
    return topic, keyword, state['cursors'].get(key)


def item_folder(topic, record):
    published = (record.get('publishedAt') or '')[:10] or datetime.now().strftime('%Y-%m-%d')
    short = record['id'].split(':')[-1][-8:]
    return ROOT / safe_name(topic['name'], 40) / NAMES[record['platform']] / f'{published} {safe_name(record.get("title"))} {short}'


def write_item(folder, topic, keyword, record):
    folder.mkdir(parents=True, exist_ok=True)
    save_json(folder / 'item.json', record)
    stats = record.get('statistics') or {}
    lines = [f'# {record.get("title") or "无标题"}', '',
             f'- 平台：{NAMES.get(record["platform"], record["platform"])} · {record.get("contentType") or ""}',
             f'- 作者：{record.get("author") or "未知"}',
             f'- 发布：{(record.get("publishedAt") or "未知")[:16].replace("T", " ")}',
             f'- 点赞：{stats.get("likes", record.get("likes", "未知"))}',
             f'- 链接：{record.get("url") or ""}',
             f'- 来自：{topic["name"]} / {keyword}', '', '## 正文', '', (record.get('text') or '（没有正文）').strip(), '']
    (folder / '正文.md').write_text('\n'.join(lines), encoding='utf-8')


def clock(seconds):
    seconds = int(seconds or 0)
    return f'{seconds // 60:02d}:{seconds % 60:02d}'


def enrich(state, platform, records, config):
    """视频转文字（有平台字幕直接用，没有的每批只转几条）、图文帖识别图中文字"""
    videos = [r for r in records if r.get('contentType') == 'video']
    with_subtitles = [r for r in videos if (r.get('subtitles') or {}).get('status') == 'available']
    without = [r for r in videos if r not in with_subtitles][: int(config.get('transcribe_without_subtitles', 2))]
    # 和 ocr --auto 同一条规则：图多、正文短才识别，正文长的不白起一次进程
    galleries = [r for r in records if r.get('contentType') != 'video' and len(r.get('images') or []) >= 2
                 and len((r.get('text') or '').strip()) < 100]
    results, stop = {}, {}
    for kind, chosen, extra in (('transcribe', with_subtitles + without, []), ('ocr', galleries, ['--auto'])):
        if stop:
            break
        if not chosen:
            continue
        pause(short=True)
        with tempfile.NamedTemporaryFile('w', suffix='.json', dir=RUN_DIR, delete=False, encoding='utf-8') as stream:
            json.dump({'items': chosen}, stream, ensure_ascii=False)
            source = stream.name
        try:
            code, stdout, error = run_cli([kind, '--input', source, *extra, '--non-interactive', '--max-wait', '300'], 1800)
        finally:
            os.unlink(source)
        rows = [row for row in parse_lines(stdout) if isinstance(row, dict) and row.get('id')]
        for row in rows:
            results.setdefault(row['id'], {})[kind] = row
        failed = {}
        for row in rows:
            if row.get('code'):
                failed[row['code']] = failed.get(row['code'], 0) + 1
        log(kind, platform=platform, asked=len(chosen), done=sum(1 for row in rows if not row.get('code')), code=error.get('code'), failed=failed)
        # 顶层和逐条都看：哪一条被要求验证都算出事
        stop = worst([error, *({'code': code} for code in failed)])
        if stop.get('code') not in RISK | {'AUTH_REQUIRED'}:
            stop = {}
    for record_id, parts in results.items():
        meta = state['items'].get(record_id)
        if not meta:
            continue
        folder = Path(meta['folder'])
        transcript = (parts.get('transcribe') or {}).get('transcript')
        if transcript and transcript.get('text'):
            segments = transcript.get('segments') or []
            body = '\n'.join(f'[{clock(s.get("start"))}] {s.get("text", "").strip()}' for s in segments) or transcript['text']
            source = '平台字幕' if transcript.get('source') == 'subtitle' else '语音转写'
            (folder / '文字稿.md').write_text(f'# 文字稿（{source}）\n\n{body}\n', encoding='utf-8')
            meta['transcript'] = True
        ocr = (parts.get('ocr') or {}).get('ocr')
        if ocr and ocr.get('text'):
            (folder / '图中文字.md').write_text(f'# 图中文字\n\n{ocr["text"].strip()}\n', encoding='utf-8')
            meta['ocr'] = True
    return results, stop


def worst(errors):
    """几个阶段的错误里挑最要紧的：平台验证 > 掉登录 > 本机额度 > 其他"""
    def rank(error):
        code = (error or {}).get('code') or ''
        return 4 if code in RISK else 3 if code == 'AUTH_REQUIRED' else 2 if code in LOCAL_QUOTA else 1 if code else 0
    return max(errors, key=rank, default={}) if any(rank(e) for e in errors) else {}


def apply_outcome(state, platform, outcome, error, count):
    """档位：干净两批升一档；被要求验证减半并记天花板和 24 小时总量；连续空结果退一档；其他失败按次数加长暂停"""
    info = platform_state(state, platform)
    code = error.get('code') or ''
    retry_after = int(error.get('retry_after') or 0)
    info['last_run'] = now()
    if outcome == 'ok':
        info['failures'] = info['empty'] = 0
        info['auth_lost'] = False
        info['streak'] += 1
        top = len(LEVELS) - 1 if info['ceiling'] is None else info['ceiling'] - 1
        if info['local_top'] is not None:
            top = min(top, info['local_top'])
        if info['streak'] >= 2 and info['level'] < top:
            info['level'] += 1
            info['streak'] = 0
            log('level-up', platform=platform, level=info['level'] + 1)
        return
    info['streak'] = 0
    if code in RISK:
        failed_at = info['level']
        recent = [i for i in state['incidents'] if i['platform'] == platform and i['code'] in RISK and now() - i['time'] < DAY]
        state['incidents'].append({'time': now(), 'platform': platform, 'code': code, 'level': failed_at + 1, 'volume': volume(info)})
        info['ceiling_at'] = now()
        if recent:
            # 一天内再出事：平台还在盯着这个号，这时撞上不代表量大，不拿它压低上限；今天不再跑，明早从最低档来
            info['level'] = 0
            tomorrow = (datetime.now() + timedelta(days=1)).replace(hour=9, minute=0, second=0)
            info['paused_until'] = max(tomorrow.timestamp() + random.uniform(0, 3600), now() + retry_after)
            info['pause_reason'] = '一天内第二次要求验证，明早再跑'
        else:
            info['level'] = halve(failed_at)
            info['ceiling'] = failed_at if info['ceiling'] is None else min(info['ceiling'], failed_at)
            # 可能是这一批太大，也可能是一天累计太多，两个上限都记
            cap = max(int(volume(info) * DAILY_CAP_RATIO), LEVELS[0] * 2)
            info['daily_cap'] = cap if info['daily_cap'] is None else min(info['daily_cap'], cap)
            # 刚出事那几个小时平台更敏感，歇久一点
            info['paused_until'] = now() + max(retry_after, random.uniform(2, 3) * 3600)
            info['pause_reason'] = '平台要求验证'
        notify(f'{NAMES[platform]}要求验证，降到第 {info["level"] + 1} 档，暂停到 {stamp(info["paused_until"])}')
    elif code == 'AUTH_REQUIRED':
        info['paused_until'] = now() + 6 * 3600
        # 同一次掉线只提醒和记录一次，重新登上跑通后才会再提醒
        if not info.get('auth_lost'):
            info['auth_lost'] = True
            state['incidents'].append({'time': now(), 'platform': platform, 'code': code, 'level': info['level'] + 1})
            notify(f'{NAMES[platform]}的 CLI 登录失效了，需要重新扫码')
        info['pause_reason'] = '登录失效，要重新扫码'
    elif code in LOCAL_QUOTA:
        info['paused_until'] = now() + max(retry_after, 600)
        info['pause_reason'] = '本地额度用满'
    elif code == 'PROFILE_BUSY':
        info['pause_reason'] = '登录档案被占用，下批再试'
    elif outcome == 'empty':
        info['empty'] += 1
        # 连着搜不出东西，可能是平台在悄悄限流
        if info['empty'] >= 2:
            info['level'] = max(0, info['level'] - 1)
            info['empty'] = 0
            log('level-down', platform=platform, level=info['level'] + 1, reason='连续空结果')
    else:
        info['failures'] += 1
        minutes = min(30 * 2 ** (info['failures'] - 1), 8 * 60)
        info['paused_until'] = now() + minutes * 60
        info['pause_reason'] = f'失败 {info["failures"]} 次（{code or "未知"}），暂停 {minutes} 分钟'
    if code not in RISK:
        log('setback', platform=platform, code=code, outcome=outcome)


def relax_ceiling(info):
    # 连续三天没再出事，允许再试一次天花板那一档，24 小时总量也放宽一些
    if info['ceiling'] is not None and info['ceiling_at'] and now() - info['ceiling_at'] > RELAX_DAYS * DAY:
        info['ceiling'] = min(info['ceiling'] + 1, len(LEVELS))
        if info['daily_cap']:
            info['daily_cap'] = int(info['daily_cap'] * 1.25)
        info['ceiling_at'] = now()


def grow_cap(info):
    # 24 小时上限是从出事推出来的猜测，不一定是平台的线：出事后满一天没再出事、量又顶到了上限，就加两成试探，每天最多一次
    cap = info['daily_cap']
    if not cap or not info['ceiling_at'] or now() - info['ceiling_at'] < DAY or now() - info.get('cap_raised_at', 0) < DAY:
        return
    if volume(info) >= cap - LEVELS[0]:
        info['daily_cap'] = int(cap * 1.2)
        info['cap_raised_at'] = now()
        log('cap-up', daily_cap=info['daily_cap'])


def watch():
    """点开后像人一样看一会儿：多数几十秒，偶尔看好几分钟"""
    if os.environ.get('TOPIC_FAST'):
        return
    time.sleep(min(random.lognormvariate(math.log(WATCH_MEDIAN), 0.8), WATCH_MAX))


def open_some(platform, records, counts=None):
    """随手点开几条看看，偶尔翻一页评论；点几条、点哪条、看多久都随机。平台要求验证或掉登录时返回错误"""
    choices, weights = counts or OPEN_COUNTS
    picks = random.sample(records, min(random.choices(choices, weights)[0], len(records)))
    for record in picks:
        if not record.get('url'):
            continue
        pause(short=True)
        steps = [['collect', '--platform', platform, '--url', record['url'], '--format', 'json']]
        if random.random() < READ_COMMENTS:
            steps.append(['comments', '--platform', platform, '--source', record['url']])
        for index, step in enumerate(steps):
            if index:
                pause(short=True)
            started = now()
            _, _, error = run_cli(step + ['--non-interactive', '--max-wait', '300', '--timeout', '600'], 600)
            log('browse', platform=platform, action=step[0], seconds=round(now() - started), code=error.get('code'))
            if error.get('code') in RISK | {'AUTH_REQUIRED'}:
                return error
            if step[0] == 'collect':
                watch()
    return {}


def scroll_feed(platform):
    """刷 1 到 3 页首页推荐，顺手点开其中几条；推荐的内容不存，只是像人一样逛"""
    cursor, cards = None, []
    for index in range(random.choice(FEED_PAGES)):
        if index:
            pause(short=True)
        args = ['feed', '--platform', platform, '--format', 'json', '--non-interactive', '--max-wait', '300', '--timeout', '600']
        _, stdout, error = run_cli(args + (['--cursor', cursor] if cursor else []), 600)
        log('feed', platform=platform, page=index + 1, code=error.get('code'))
        if error.get('code') in RISK | {'AUTH_REQUIRED'}:
            return error
        try:
            payload = json.loads(stdout) if stdout.strip() else {}
        except ValueError:
            payload = {}
        if error.get('code') or not isinstance(payload, dict):
            break  # 旧版 CLI 没有 feed、或者别的小毛病：这次不逛了，不算出事
        cards += [card for card in payload.get('items', []) if isinstance(card, dict)]
        cursor = (payload.get('page') or {}).get('next_cursor')
        if not cursor:
            break
    return open_some(platform, cards, FEED_OPENS) if cards else {}


def run_platform(state, config, platform):
    """一个平台的一次“刷手机”：可能先刷会儿首页，搜一到几个词，每次搜完点开几条看看，可能最后再刷会儿首页
    档位决定每次搜几条、最多搜几个词；整轮都干净才算一次干净"""
    info = platform_state(state, platform)
    if now() < info['paused_until']:
        log('skip', platform=platform, reason=info['pause_reason'], until=stamp(info['paused_until']))
        return
    relax_ceiling(info)
    grow_cap(info)
    fed = random.random() < FEED_FIRST
    if fed:
        error = scroll_feed(platform)
        if error:
            return apply_outcome(state, platform, 'error', error, 0)
        pause(short=True)
    results = []
    for index in range(random.randint(1, 1 + info['level'] // 3)):
        if index:
            pause()
        result = search_once(state, config, platform, info, fed, index)
        if result == 'stop':
            return
        if result == 'skip':
            break
        results.append(result)
    if results and random.random() < FEED_LAST:
        pause(short=True)
        error = scroll_feed(platform)
        if error:
            return apply_outcome(state, platform, 'error', error, 0)
    if results and all(result == 'ok' for result in results):
        apply_outcome(state, platform, 'ok', {}, 0)
    elif results:
        # 拿到了一部分，不升档也不降档
        info['streak'] = 0


def search_once(state, config, platform, info, fed, index):
    """搜一次并点开几条；返回 ok、partial（拿到一部分）、skip（量用完）或 stop（出事，已按规则处理）"""
    limit = max(3, round(LEVELS[info['level']] * random.uniform(*JITTER)))
    if info['daily_cap']:
        left = info['daily_cap'] - volume(info)
        if left < LEVELS[0]:
            # 量用完不算失败，不动档位，等旧记录滑出 24 小时
            log('skip', platform=platform, reason='近 24 小时的量已到上限', cap=info['daily_cap'])
            return 'skip'
        limit = min(limit, left)
    picked = pick_query(state, config, platform)
    if not picked:
        return 'skip'
    topic, keyword, cursor = picked
    risky = any(i['platform'] == platform and i['code'] in RISK for i in state['incidents'])
    key = f'{platform}|{topic["name"]}|{keyword}'
    cursor_at = state.setdefault('cursor_at', {})
    age = now() - cursor_at.get(key, 0) if cursor else None
    arm = 'resume' if cursor else 'fresh'
    if cursor and age > STALE_CURSOR and risky:
        # 掷硬币分组，不固定轮流
        arm = 'restart' if random.random() < 0.5 else 'resume'
        if arm == 'restart':
            cursor = None
    before = volume(info)
    wait = info['max_wait']
    args = ['search', '--platform', platform, '--limit', str(limit), '--format', 'json', '--non-interactive',
            '--max-wait', str(wait), '--timeout', str(wait + 1200)]
    args += ['--cursor', cursor] if cursor else ['--query', keyword]
    started = now()
    code, stdout, error = run_cli(args, wait + 1200)
    payload = {}
    try:
        payload = json.loads(stdout) if stdout.strip() else {}
    except ValueError:
        pass
    records = [r for r in payload.get('items', []) if isinstance(r, dict) and r.get('id')] if isinstance(payload, dict) else []
    page = payload.get('page') or {} if isinstance(payload, dict) else {}
    if page.get('next_cursor'):
        state['cursors'][key] = page['next_cursor']
        cursor_at[key] = now()
    elif page.get('has_more') is False:
        state['cursors'][key] = 'end'
        cursor_at.pop(key, None)
    fresh = [r for r in records if r['id'] not in state['items']]
    for record in fresh:
        folder = item_folder(topic, record)
        write_item(folder, topic, keyword, record)
        state['items'][record['id']] = {
            'topic': topic['name'], 'platform': platform, 'title': record.get('title') or '', 'author': record.get('author') or '',
            'url': record.get('url') or '', 'folder': str(folder), 'collected_at': now(), 'type': record.get('contentType') or '',
        }
    info['collected'] += len(fresh)
    if records:
        info['history'].append([now(), len(records)])
    log('search', platform=platform, topic=topic['name'], keyword=keyword, level=info['level'] + 1, asked=limit,
        got=len(records), new=len(fresh), seconds=round(now() - started), code=error.get('code'),
        arm=arm, cursor_age_h=None if age is None else round(age / 3600, 1), vol24h=before, fed=fed, nth=index + 1)
    save_json(STATE, state)  # 网络结果已经发生，先记账再做后面的
    stop = error if error.get('code') in RISK | {'AUTH_REQUIRED'} else {}
    if records and not stop:
        stop = open_some(platform, records)
    if fresh and not stop:
        _, stop = enrich(state, platform, fresh, config)
    if stop:
        # 任何一步被要求验证或掉登录：立刻按规则停下，后面不再联网
        apply_outcome(state, platform, 'error', worst([error, stop]), len(records))
        return 'stop'
    risk = error
    if records and error.get('code') in LOCAL_QUOTA:
        # 拿到了东西，只是这么大一批超出本机 10 分钟额度（B 站每条还要查详情和字幕）；不是平台的问题，不暂停
        info['streak'] = 0
        if wait < WAIT_MAX:
            info['max_wait'] = min(wait * 2, WAIT_MAX)
            log('wait-up', platform=platform, max_wait=info['max_wait'])
        else:
            info['local_top'] = info['level'] = max(0, info['level'] - 1)
            log('level-down', platform=platform, level=info['level'] + 1, reason='排队到顶也等不够本机额度')
        return 'partial'
    if risk.get('code') and not (records and risk.get('code') == 'PARTIAL_RESULT'):
        apply_outcome(state, platform, 'error', risk, len(records))
        return 'stop'
    if not records:
        apply_outcome(state, platform, 'empty', {}, 0)
        return 'stop'
    return 'partial' if error.get('code') == 'PARTIAL_RESULT' else 'ok'


def in_quiet(config, moment):
    quiet = config.get('quiet_hours') or []
    if len(quiet) != 2:
        return False
    start, end = quiet
    hour = moment.hour
    return start <= hour < end if start < end else hour >= start or hour < end


def schedule_next(state, config):
    if state['batches'] < EARLY_BATCHES:
        delay = random.uniform(30, 60) * 60
    else:
        delay = min(max(random.lognormvariate(math.log(2.4 * 3600), 0.3), 1.5 * 3600), 4 * 3600)
    moment = datetime.now() + timedelta(seconds=delay)
    if in_quiet(config, moment):
        end = moment.replace(hour=config['quiet_hours'][1], minute=0, second=0)
        if end <= moment:
            end += timedelta(days=1)
        moment = end + timedelta(minutes=random.uniform(5, 50))
    state['next_run_at'] = moment.timestamp()


def run_batch(state, config, only=None):
    platforms = [p for p in config.get('platforms', []) if p in NAMES and (not only or p == only)]
    random.shuffle(platforms)
    log('batch-start', batch=state['batches'] + 1, platforms=platforms)
    for index, platform in enumerate(platforms):
        if not only and len(platforms) > 1 and random.random() < SIT_OUT:
            log('skip', platform=platform, reason='这批随机歇一下')
            continue
        if index:
            pause()
        try:
            run_platform(state, config, platform)
        except Exception as error:  # 单个平台出错不影响其他平台，记下来早上看
            log('crash', platform=platform, error=f'{type(error).__name__}: {error}'[:300])
            apply_outcome(state, platform, 'error', {'code': 'SCRIPT_ERROR'}, 0)
        save_json(STATE, state)
    state['batches'] += 1
    schedule_next(state, config)
    save_json(STATE, state)
    log('batch-end', batch=state['batches'], next_run=stamp(state['next_run_at']))
    write_reports(state, config)


def clue_rows():
    """把历次搜索按几个猜想分组：每批条数、24 小时累计、出事后多久、几点、怎么翻页，看被要求验证集中在哪"""
    try:
        events = [json.loads(line) for line in LOG.read_text(encoding='utf-8').splitlines() if line.strip()]
    except (OSError, ValueError):
        return {}
    searches = [e for e in events if e.get('event') == 'search' or (e.get('event') in ('browse', 'feed') and e.get('code') in RISK)]
    table, seen, last_risk, done = {}, {}, {}, []
    for event in searches:
        platform = event['platform']
        moment = datetime.fromisoformat(event['time'])
        t = moment.timestamp()
        risky = event.get('code') in RISK
        if event['event'] in ('browse', 'feed'):
            bucket = '刷首页时被拦' if event['event'] == 'feed' else '点开或看评论时被拦'
            cell = table.setdefault(platform, {}).setdefault('刷首页和点开', {}).setdefault(bucket, [0, 0])
            cell[0] += 1
            cell[1] += 1
            last_risk[platform] = t
            continue
        vol = event.get('vol24h')
        if vol is None:  # 老记录没存，按之前的搜索推出来
            vol = sum(e[2] for e in done if e[0] == platform and 0 < t - e[1] < DAY)
        since = (t - last_risk[platform]) / 3600 if platform in last_risk else None
        paging = event.get('arm') or ('resume' if seen.get((platform, event.get('keyword')), 0) else 'fresh')
        asked = event.get('asked') or 0
        groups = {
            '每批条数': '≤8' if asked <= 8 else '12–16' if asked <= 16 else '≥20',
            '24 小时累计': '<40' if vol < 40 else '40–79' if vol < 80 else '≥80',
            '离上次出事': '没出过或超过一天' if since is None or since >= 24 else '一天内',
            '时段': '凌晨 0–7' if moment.hour < 7 else '上午 7–12' if moment.hour < 12 else '下午 12–18' if moment.hour < 18 else '晚上 18–24',
            '翻页方式': {'fresh': '新词第一页', 'resume': '接着旧搜索翻', 'restart': '旧词重新从第一页'}.get(paging, paging),
        }
        if event.get('fed') is not None:
            groups['搜之前刷没刷首页'] = '刷了' if event['fed'] else '没刷'
            groups['这轮第几次搜'] = '第 1 次' if event.get('nth', 1) == 1 else '第 2 次以后'
        for name, bucket in groups.items():
            cell = table.setdefault(platform, {}).setdefault(name, {}).setdefault(bucket, [0, 0])
            cell[0] += 1
            cell[1] += risky
        seen[(platform, event.get('keyword'))] = seen.get((platform, event.get('keyword')), 0) + (event.get('got') or 0)
        done.append((platform, t, event.get('got') or 0))
        if risky:
            last_risk[platform] = t
    return table


def write_reports(state, config):
    items = state['items']
    day = now() - 86400
    lines = ['# 定时检索汇总', '', f'更新：{stamp()} · 已跑 {state["batches"]} 批 · 下一批约 {stamp(state["next_run_at"])}', '',
             '| 平台 | 档位（每批条数） | 天花板 | 24 小时上限 | 累计 | 近 24 小时 | 状态 |', '| --- | --- | --- | --- | --- | --- | --- |']
    for platform in config.get('platforms', []):
        info = platform_state(state, platform)
        recent = sum(1 for meta in items.values() if meta['platform'] == platform and meta['collected_at'] > day)
        ceiling = '—' if info['ceiling'] is None else f'第 {info["ceiling"] + 1} 档'
        status = f'暂停到 {stamp(info["paused_until"])}：{info["pause_reason"]}' if now() < info['paused_until'] else '正常'
        cap = '—' if not info['daily_cap'] else f'{info["daily_cap"]} 条'
        lines.append(f'| {NAMES[platform]} | 第 {info["level"] + 1} 档（{LEVELS[info["level"]]} 条） | {ceiling} | {cap} | {info["collected"]} | {recent} | {status} |')
    lines += ['', '## 题目', '']
    for topic in config.get('topics', []):
        count = sum(1 for meta in items.values() if meta['topic'] == topic['name'])
        lines.append(f'- [{topic["name"]}]({safe_name(topic["name"], 40)}/索引.md)：{count} 条')
    lines += ['', '## 需要留意的事', '']
    incidents = state['incidents'][-10:]
    lines += [f'- {stamp(i["time"])} {NAMES.get(i["platform"], i["platform"])}：{i["code"]}（当时第 {i["level"]} 档）' for i in reversed(incidents)] or ['- 暂时没有']
    lines += ['', '## 风控线索', '', '每次搜索按几个猜想分组，格子里是“搜索次数 / 其中被要求验证”；哪组出事比例明显高，哪个猜想就更可信', '']
    clues = clue_rows()
    for platform in config.get('platforms', []):
        groups = clues.get(platform) or {}
        if not any(cell[1] for buckets in groups.values() for cell in buckets.values()):
            lines += ['', f'- {NAMES[platform]}：没被要求验证过，暂时没有可比的']
            continue
        lines += ['', f'### {NAMES[platform]}', '', '| 猜想 | 分组 |', '| --- | --- |']
        for name, buckets in groups.items():
            cells = ' · '.join(f'{bucket} {count}/{risky}' for bucket, (count, risky) in sorted(buckets.items()))
            lines.append(f'| {name} | {cells} |')
    lines += ['', '逐批明细在 `_运行/runs.jsonl`，题目在 `题目.json`', '']
    REPORT.write_text('\n'.join(lines), encoding='utf-8')
    for topic in config.get('topics', []):
        folder = ROOT / safe_name(topic['name'], 40)
        rows = sorted((meta for meta in items.values() if meta['topic'] == topic['name']), key=lambda m: m['collected_at'], reverse=True)
        if not rows:
            continue
        body = [f'# {topic["name"]}', '', f'关键词：{"、".join(topic.get("keywords") or [])} · 共 {len(rows)} 条，新的在前', '']
        for meta in rows:
            relative = Path(meta['folder']).relative_to(folder)
            marks = ''.join([' 🎙️' if meta.get('transcript') else '', ' 🖼️' if meta.get('ocr') else ''])
            body.append(f'- {NAMES[meta["platform"]]} · [{meta["title"] or "无标题"}]({relative.as_posix().replace(" ", "%20")}/正文.md) · {meta["author"]}{marks} · [原文]({meta["url"]})')
        (folder / '索引.md').write_text('\n'.join(body) + '\n\n🎙️ 有文字稿 · 🖼️ 有图中文字\n', encoding='utf-8')


def install():
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    python = sys.executable
    plist = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{LABEL}</string>
<key>ProgramArguments</key><array><string>{python}</string><string>{Path(__file__).resolve()}</string><string>tick</string></array>
<key>StartInterval</key><integer>900</integer>
<key>RunAtLoad</key><true/>
<key>StandardOutPath</key><string>{RUN_DIR / 'launchd.log'}</string>
<key>StandardErrorPath</key><string>{RUN_DIR / 'launchd.log'}</string>
</dict></plist>
'''
    PLIST.write_text(plist, encoding='utf-8')
    subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    subprocess.run(['launchctl', 'bootstrap', f'gui/{os.getuid()}', str(PLIST)], check=True)
    print(f'已挂上定时任务，每 15 分钟检查一次：{PLIST}')


def uninstall():
    subprocess.run(['launchctl', 'bootout', f'gui/{os.getuid()}/{LABEL}'], capture_output=True)
    PLIST.unlink(missing_ok=True)
    print('已摘掉定时任务')


def main():
    parser = argparse.ArgumentParser(description='定时检索')
    parser.add_argument('command', choices=['tick', 'now', 'report', 'install', 'uninstall'])
    parser.add_argument('--platform', choices=list(NAMES))
    options = parser.parse_args()
    if options.command == 'install':
        return install()
    if options.command == 'uninstall':
        return uninstall()
    RUN_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG.exists():
        save_json(CONFIG, DEFAULT_CONFIG)
    config = load_strict(CONFIG, DEFAULT_CONFIG)
    with (RUN_DIR / 'lock').open('w') as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return  # 上一批还在跑
        state = load_strict(STATE, None) or fresh_state()
        for name in (STATE.name, CONFIG.name):
            (RUN_DIR / f'{name}.broken').unlink(missing_ok=True)
        if options.command == 'report':
            return write_reports(state, config)
        if options.command == 'tick' and (now() < state['next_run_at'] or in_quiet(config, datetime.now())):
            return
        run_batch(state, config, options.platform)


if __name__ == '__main__':
    main()
